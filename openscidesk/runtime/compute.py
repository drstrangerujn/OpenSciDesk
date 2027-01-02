"""openscidesk/runtime/compute.py - Idempotent Slurm-over-SSH ComputePort.

Executes remote commands through an injectable ``SshRunner`` protocol
(defaulting to ``ssh``/``scp`` with ``ControlMaster=auto`` and ``BatchMode=yes``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import shlex
import tempfile
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol

from msgspec import Struct

from openscidesk.runtime.ports import ComputePort, FileStat, JobSpec, JobState

__all__ = [
    "CommandResult", "ComputeConnectionError", "ComputeError",
    "ComputePathError", "RemoteComputeManager", "SshRunner",
    "SubprocessSshRunner", "job_name_for",
]

_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:\[\]-]{0,253}$")
_REF_RE = re.compile(r"^[0-9]+(?:_[0-9]+)?$")
_SAFE_FETCH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._+@~-]{1,255}$")
_UNSAFE_REMOTE_PATH_CHARS_RE = re.compile(r"[\s\x00-\x1f\x7f;|&$()`*?\[\]'\"<>\\]")
_MANIFEST_SCHEMA = 1
_DEFAULT_CONTROL_DIR = Path(tempfile.gettempdir()) / "osd-ssh-ctrl"

StateKind = Literal["queued", "running", "ok", "error", "cancelled", "unknown"]
_SQUEUE_STATES: dict[str, StateKind] = {
    "PENDING": "queued", "PD": "queued", "CONFIGURING": "queued", "CF": "queued",
    "RESIZING": "queued", "REQUEUE_HOLD": "queued", "REQUEUED": "queued", "SUSPENDED": "queued",
    "RUNNING": "running", "R": "running", "COMPLETING": "running", "CG": "running",
    "STAGE_OUT": "running", "SIGNALING": "running",
    "COMPLETED": "ok", "CD": "ok", "CANCELLED": "cancelled", "CA": "cancelled",
    "FAILED": "error", "F": "error", "TIMEOUT": "error", "TO": "error",
    "OUT_OF_MEMORY": "error", "OOM": "error", "NODE_FAIL": "error", "NF": "error",
    "BOOT_FAIL": "error", "BF": "error", "DEADLINE": "error", "DL": "error",
    "PREEMPTED": "error", "PR": "error",
}


class ComputeError(RuntimeError):
    """Base error raised by :class:`RemoteComputeManager`."""


class ComputeConnectionError(ComputeError):
    """Raised when SSH/SCP transport fails or drops."""


class ComputePathError(ComputeError, PermissionError):
    """Raised on unsafe local or remote path traversal or symlink escape."""


class CommandResult(Struct, frozen=True):
    """Captured result of one SSH/SCP invocation."""

    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""


class SshRunner(Protocol):
    """Injectable transport runner executing SSH/SCP argv."""

    async def run(
        self, argv: Sequence[str], *, stdin: bytes = b"", timeout_s: float = 30.0
    ) -> CommandResult: ...


class SubprocessSshRunner:
    """Default :class:`SshRunner` executing real ``ssh``/``scp`` subprocesses."""

    def __init__(self, *, control_dir: Path | None = None) -> None:
        self._control_dir = control_dir

    async def run(
        self, argv: Sequence[str], *, stdin: bytes = b"", timeout_s: float = 30.0
    ) -> CommandResult:
        if self._control_dir is not None:
            self._control_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(stdin if stdin else None),
                timeout=max(0.1, float(timeout_s)),
            )
        except asyncio.TimeoutError:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            raise ComputeConnectionError(f"command timed out after {timeout_s}s: {argv[0]}") from None
        return CommandResult(returncode=proc.returncode or 0, stdout=stdout, stderr=stderr)


def _validate_host(host: str) -> str:
    h = (host or "").strip()
    if not h or h.startswith("-") or not _HOST_RE.fullmatch(h):
        raise ValueError(f"invalid SSH host: {host!r}")
    return h


def _validate_run_id(run_id: str) -> str:
    rid = (run_id or "").strip()
    if ".." in rid or not _TOKEN_RE.fullmatch(rid):
        raise ValueError(f"invalid run_id: {run_id!r}")
    return rid


def _validate_ref(ref: str) -> str:
    r = (ref or "").strip()
    if not (_REF_RE.fullmatch(r) or (_TOKEN_RE.fullmatch(r) and ".." not in r)):
        raise ValueError(f"invalid job ref: {ref!r}")
    return r


def _validate_remote_workdir(workdir: str) -> str:
    wd = (workdir or "").strip()
    if not wd or "\x00" in wd or "\n" in wd or "\r" in wd or wd.startswith("-"):
        raise ComputePathError(f"invalid remote workdir: {workdir!r}")
    if any(part == ".." for part in PurePosixPath(wd).parts):
        raise ComputePathError(f"parent traversal forbidden in workdir: {workdir!r}")
    return wd.rstrip("/") or "/"


def _validate_fetch_relpath(raw: str) -> PurePosixPath:
    if not isinstance(raw, str) or not raw or "\x00" in raw or "\\" in raw:
        raise ComputePathError(f"invalid fetch path: {raw!r}")
    if raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha()):
        raise ComputePathError(f"absolute fetch path forbidden: {raw!r}")
    cleaned: list[str] = []
    for part in raw.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            raise ComputePathError(f"path traversal forbidden in fetch path: {raw!r}")
        if part.startswith("-") or not _SAFE_FETCH_SEGMENT_RE.fullmatch(part):
            raise ComputePathError(f"unsafe characters in fetch path: {raw!r}")
        cleaned.append(part)
    if not cleaned:
        raise ComputePathError(f"empty fetch path: {raw!r}")
    return PurePosixPath(*cleaned)


def _check_local_dest_path(dest_root: Path, rel: PurePosixPath) -> Path:
    cur = dest_root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ComputePathError(f"symlink forbidden along fetch destination: {rel}")
    resolved = cur.resolve(strict=False)
    try:
        resolved.relative_to(dest_root)
    except ValueError:
        raise ComputePathError(f"fetch destination escapes root: {rel}") from None
    if resolved == dest_root:
        raise ComputePathError(f"fetch destination must be a file inside {dest_root}: {rel}")
    return resolved


def job_name_for(run_id: str) -> str:
    """Return the deterministic scheduler job name for ``run_id``."""
    return f"osd-{_validate_run_id(run_id)}"


def _map_slurm_state(raw: str) -> StateKind:
    head = (raw or "").strip().upper().split()[0].rstrip("+") if (raw or "").strip() else ""
    return _SQUEUE_STATES.get(head, "unknown")


def _parse_exit_code(raw: str) -> int | None:
    text = (raw or "").strip()
    if ":" not in text:
        return None
    left, _, right = text.partition(":")
    try:
        code, sig = int(left), int(right)
    except ValueError:
        return None
    return code if code != 0 else ((128 + sig) if sig > 0 else 0)


def _parse_squeue_lines(text: str) -> dict[str, tuple[str, str]]:
    out: dict[str, tuple[str, str]] = {}
    for line in text.splitlines():
        parts = line.strip().split("|")
        if len(parts) >= 2 and (jid := parts[0].strip().split(";", 1)[0].split(".", 1)[0]):
            out[jid] = (parts[1].strip(), parts[2].strip() if len(parts) > 2 else "")
    return out


def _parse_sacct_lines(text: str) -> dict[str, JobState]:
    out: dict[str, JobState] = {}
    for line in text.splitlines():
        parts = line.strip().split("|")
        if len(parts) < 2:
            continue
        jid = parts[0].strip().split(".", 1)[0]
        if not jid or jid in out:
            continue
        exit_code = _parse_exit_code(parts[2]) if len(parts) > 2 else None
        core_hours = int(parts[3].strip()) / 3600.0 if len(parts) > 3 and parts[3].strip().isdigit() else 0.0
        out[jid] = JobState(ref=jid, state=_map_slurm_state(parts[1]), exit_code=exit_code, core_hours=core_hours)
    return out


def _base_job_id(jid: str) -> str:
    return jid.split("_", 1)[0]


def _aggregate_array_states(ref: str, tasks: Sequence[JobState]) -> JobState:
    states = {t.state for t in tasks}
    core_hours = sum(t.core_hours for t in tasks)
    if "running" in states:
        return JobState(ref=ref, state="running", core_hours=core_hours)
    if "queued" in states:
        return JobState(ref=ref, state="queued", core_hours=core_hours)
    if "error" in states:
        err_code = next((t.exit_code for t in tasks if t.state == "error" and t.exit_code), None)
        return JobState(ref=ref, state="error", exit_code=err_code, core_hours=core_hours)
    if "cancelled" in states:
        return JobState(ref=ref, state="cancelled", core_hours=core_hours)
    if states == {"ok"}:
        return JobState(ref=ref, state="ok", exit_code=0, core_hours=core_hours)
    return JobState(ref=ref, state="unknown", core_hours=core_hours)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65_536):
            h.update(chunk)
    return h.hexdigest()


class RemoteComputeManager:
    """``ComputePort`` implementation over Slurm CLI tools and SSH/SCP."""

    def __init__(
        self,
        *,
        runner: SshRunner | None = None,
        control_dir: str | Path | None = None,
        control_persist_s: int = 60,
        connect_timeout_s: int = 10,
        command_timeout_s: float = 30.0,
        transfer_timeout_s: float = 300.0,
        strict_host_key_checking: str = "accept-new",
        ssh_executable: str = "ssh",
        scp_executable: str = "scp",
    ) -> None:
        self._control_dir = Path(control_dir) if control_dir is not None else _DEFAULT_CONTROL_DIR
        self._control_persist_s = max(0, int(control_persist_s))
        self._connect_timeout_s = max(1, int(connect_timeout_s))
        self._command_timeout_s = max(0.1, float(command_timeout_s))
        self._transfer_timeout_s = max(self._command_timeout_s, float(transfer_timeout_s))
        self._strict_hkc = strict_host_key_checking
        self._ssh_bin, self._scp_bin = ssh_executable, scp_executable
        self._runner: SshRunner = runner or SubprocessSshRunner(control_dir=self._control_dir)
        self._run_dirs: dict[tuple[str, str], str] = {}

    def _ssh_options(self) -> list[str]:
        opts = [
            "-o", "BatchMode=yes", "-o", "ControlMaster=auto",
            "-o", f"ControlPersist={self._control_persist_s}",
            "-o", f"ControlPath={self._control_dir}/osd-ssh-%C",
            "-o", f"ConnectTimeout={self._connect_timeout_s}",
        ]
        if self._strict_hkc:
            opts.extend(["-o", f"StrictHostKeyChecking={self._strict_hkc}"])
        return opts

    async def _ssh(self, host: str, remote_cmd: str, *, stdin: bytes = b"") -> CommandResult:
        argv = [self._ssh_bin, *self._ssh_options(), "--", host, remote_cmd]
        return await self._runner.run(argv, stdin=stdin, timeout_s=self._command_timeout_s)

    def _record_job(self, host: str, ref: str, run_id: str, run_dir: str) -> None:
        del run_id
        self._run_dirs[(host, ref)] = run_dir

    async def _lookup_existing_job(self, host: str, job_name: str, run_dir: str) -> str | None:
        q_name = shlex.quote(job_name)
        sq = await self._ssh(host, f"squeue -h -n {q_name} -o '%i|%T|%j' 2>/dev/null")
        if sq.returncode == 255:
            raise ComputeConnectionError(
                f"SSH connection failed during squeue lookup for {job_name!r} on {host!r}"
            )
        squeue_ok = sq.returncode == 0
        if squeue_ok:
            for jid, (_st, name) in _parse_squeue_lines(sq.stdout.decode("utf-8", "replace")).items():
                if not name or name == job_name:
                    return _base_job_id(jid)
        mf = await self._ssh(host, f"cat {shlex.quote(run_dir + '/manifest.json')} 2>/dev/null")
        if mf.returncode == 255:
            raise ComputeConnectionError(
                f"SSH connection failed during manifest lookup for {job_name!r} on {host!r}"
            )
        if mf.returncode == 0 and mf.stdout.strip():
            with contextlib.suppress(ValueError, TypeError):
                data = json.loads(mf.stdout.decode("utf-8", "replace"))
                if isinstance(data, dict) and data.get("job_name") == job_name and data.get("job_id"):
                    return str(data["job_id"])
        sa = await self._ssh(host, f"sacct -n -P -X --name={q_name} --format=JobIDRaw,State 2>/dev/null")
        if sa.returncode == 255:
            raise ComputeConnectionError(
                f"SSH connection failed during sacct lookup for {job_name!r} on {host!r}"
            )
        if sa.returncode == 0 and (parsed := _parse_sacct_lines(sa.stdout.decode("utf-8", "replace"))):
            return _base_job_id(next(iter(parsed.keys())))
        if not squeue_ok:
            raise ComputeConnectionError(
                f"cannot verify existing jobs for {job_name!r} on {host!r}: squeue failed (rc={sq.returncode})"
            )
        return None

    async def _resolve_run_dir(self, host: str, ref: str) -> str:
        if cached := self._run_dirs.get((host, ref)):
            return cached
        res = await self._ssh(host, f"sacct -n -P -X -j {shlex.quote(ref)} --format=WorkDir 2>/dev/null | head -n 1")
        if res.returncode == 0:
            wd = res.stdout.decode("utf-8", "replace").strip()
            if wd and not wd.startswith("-") and ".." not in PurePosixPath(wd).parts:
                self._run_dirs[(host, ref)] = wd.rstrip("/") or "/"
                return self._run_dirs[(host, ref)]
        raise ComputeError(f"cannot determine remote run directory for job {ref!r} on {host!r}")

    def _render_sbatch_script(self, job: JobSpec, job_name: str, run_dir: str) -> bytes:
        lines = [
            "#!/usr/bin/env bash",
            f"#SBATCH --job-name={job_name}", f"#SBATCH --cpus-per-task={job.cpus}",
            f"#SBATCH --mem={job.mem_mb}M", f"#SBATCH --time={job.wall_min}",
            f"#SBATCH --chdir={run_dir}", f"#SBATCH --output={run_dir}/slurm.out",
            f"#SBATCH --error={run_dir}/slurm.err",
        ]
        if job.gpus > 0:
            lines.append(f"#SBATCH --gres=gpu:{job.gpus}")
        if job.array > 1:
            lines.append(f"#SBATCH --array=1-{job.array}")
        lines.extend(["", "set -euo pipefail", "", job.script.rstrip("\n"), ""])
        return "\n".join(lines).encode("utf-8")

    # ------------------------------------------------------------ ComputePort
    async def probe(self, host: str) -> dict[str, Any]:
        h = _validate_host(host)
        cmd = (
            "printf 'HOSTNAME=%s\\n' \"$(hostname)\"; printf 'OS=%s\\n' \"$(uname -srm)\"; "
            "printf 'CPUS=%s\\n' \"$(nproc 2>/dev/null || echo 0)\"; "
            "awk '/MemTotal:/ {printf \"MEM_MB=%d\\n\", int($2/1024)}' /proc/meminfo 2>/dev/null || true; "
            "for t in sbatch squeue sacct scancel nvidia-smi; do "
            "command -v \"$t\" >/dev/null 2>&1 && printf 'TOOL_%s=1\\n' \"$t\" || printf 'TOOL_%s=0\\n' \"$t\"; done; "
            "command -v nvidia-smi >/dev/null 2>&1 && "
            "printf 'GPUS=%s\\n' \"$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | wc -l)\" || printf 'GPUS=0\\n'"
        )
        res = await self._ssh(h, cmd)
        if res.returncode != 0:
            return {"host": h, "reachable": False, "scheduler": "none", "cpus": 0, "mem_mb": 0, "gpus": 0, "tools": {}}
        kv: dict[str, str] = {}
        tools: dict[str, bool] = {}
        for line in res.stdout.decode("utf-8", "replace").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                (tools.__setitem__(k[5:], v.strip() == "1") if k.startswith("TOOL_") else kv.__setitem__(k.strip(), v.strip()))
        return {
            "host": h, "reachable": True, "hostname": kv.get("HOSTNAME", ""), "os": kv.get("OS", ""),
            "scheduler": "slurm" if (tools.get("sbatch") and tools.get("squeue")) else "none",
            "cpus": int(kv["CPUS"]) if kv.get("CPUS", "").isdigit() else 0,
            "mem_mb": int(kv["MEM_MB"]) if kv.get("MEM_MB", "").isdigit() else 0,
            "gpus": int(kv["GPUS"]) if kv.get("GPUS", "").isdigit() else 0,
            "tools": tools,
        }

    async def submit(self, job: JobSpec) -> str:
        host, run_id = _validate_host(job.host), _validate_run_id(job.run_id)
        if job.cpus < 1 or job.mem_mb < 1 or job.gpus < 0 or job.wall_min < 1 or job.array < 1:
            raise ValueError("job resource limits must be positive (gpus >= 0)")
        workdir = _validate_remote_workdir(job.workdir)
        job_name = job_name_for(run_id)
        run_dir = f"{workdir.rstrip('/')}/{job_name}"

        # 1. Idempotency check BEFORE creating/submitting anything new.
        if (existing := await self._lookup_existing_job(host, job_name, run_dir)) is not None:
            self._record_job(host, existing, run_id, run_dir)
            return existing

        # 2. Provision isolated per-run_id directory and upload declared inputs.
        q_dir = shlex.quote(run_dir)
        if (mk := await self._ssh(host, f"mkdir -p -- {q_dir} && chmod 700 -- {q_dir}")).returncode != 0:
            raise ComputeConnectionError(f"failed to create remote run dir {run_dir!r} on {host!r} (rc={mk.returncode})")
        input_names: list[str] = []
        if job.inputs:
            scp_argv = [self._scp_bin, *self._ssh_options(), "--", *job.inputs, f"{host}:{run_dir}/"]
            if (scp_res := await self._runner.run(scp_argv, timeout_s=self._transfer_timeout_s)).returncode != 0:
                raise ComputeConnectionError(f"failed to upload job inputs to {host!r} (rc={scp_res.returncode})")
            input_names = [Path(p).name for p in job.inputs]

        # 3. Stage run.sh, run sbatch --parsable, and atomically record manifest.json.
        script_bytes = self._render_sbatch_script(job, job_name, run_dir)
        manifest_tpl = json.dumps({
            "schema": _MANIFEST_SCHEMA, "run_id": run_id, "job_name": job_name,
            "job_id": "__JOB_ID__", "host": host, "workdir": workdir, "run_dir": run_dir,
            "script_sha256": hashlib.sha256(script_bytes).hexdigest(), "inputs": input_names,
            "files": sorted({"run.sh", "manifest.json", "slurm.out", "slurm.err", *input_names}),
        }, sort_keys=True)
        remote_submit = (
            f"set -euo pipefail; cat > {q_dir}/run.sh; chmod 700 -- {q_dir}/run.sh; "
            f"raw_id=$(sbatch --parsable {q_dir}/run.sh); jid=${{raw_id%%;*}}; "
            f"printf '%s\\n' {shlex.quote(manifest_tpl)} | sed \"s/__JOB_ID__/$jid/g\" > {q_dir}/manifest.json.tmp; "
            f"mv -f -- {q_dir}/manifest.json.tmp {q_dir}/manifest.json; printf 'OSD_JOB_ID=%s\\n' \"$jid\""
        )
        sub_exc: BaseException | None = None
        sub_res: CommandResult | None = None
        try:
            sub_res = await self._ssh(host, remote_submit, stdin=script_bytes)
        except Exception as exc:
            sub_exc = exc

        if sub_res is not None and sub_res.returncode == 0:
            for line in sub_res.stdout.decode("utf-8", "replace").splitlines():
                if line.startswith("OSD_JOB_ID="):
                    jid = _validate_ref(line.split("=", 1)[1].strip())
                    self._record_job(host, jid, run_id, run_dir)
                    return jid

        # 4. Dropped connection or lost reply: recover via idempotent lookup before failing.
        try:
            recovered = await self._lookup_existing_job(host, job_name, run_dir)
        except ComputeError:
            recovered = None
        if recovered is not None:
            self._record_job(host, recovered, run_id, run_dir)
            return recovered
        if sub_exc is not None:
            raise ComputeConnectionError(f"submit failed on {host!r} and no remote job was found: {sub_exc}") from sub_exc
        rc = sub_res.returncode if sub_res is not None else -1
        if rc == 255:
            raise ComputeConnectionError(f"SSH connection dropped during submit on {host!r} and no job was found")
        raise ComputeError(f"sbatch failed on {host!r} (rc={rc})")

    async def poll(self, host: str, refs: Sequence[str]) -> list[JobState]:
        h = _validate_host(host)
        if not refs:
            return []
        clean_refs = [_validate_ref(r) for r in refs]
        found: dict[str, JobState] = {}
        sq = await self._ssh(h, f"squeue -h -j {shlex.quote(','.join(clean_refs))} -o '%i|%T|%M' 2>/dev/null || true")
        if sq.returncode == 0:
            for jid, (raw_state, _t) in _parse_squeue_lines(sq.stdout.decode("utf-8", "replace")).items():
                found[jid] = JobState(ref=jid, state=_map_slurm_state(raw_state))

        def _has_match(ref: str) -> bool:
            if ref in found:
                return True
            if "_" not in ref:
                return any(_base_job_id(k) == ref for k in found)
            return False

        if missing := [r for r in clean_refs if not _has_match(r)]:
            sa = await self._ssh(
                h,
                f"sacct -n -P -X -j {shlex.quote(','.join(missing))} "
                "--format=JobIDRaw,State,ExitCode,CPUTimeRAW,AllocCPUS 2>/dev/null || true",
            )
            if sa.returncode == 0:
                found.update(_parse_sacct_lines(sa.stdout.decode("utf-8", "replace")))

        results: list[JobState] = []
        for r in clean_refs:
            if r in found:
                results.append(found[r])
            elif "_" not in r and (tasks := [st for k, st in found.items() if _base_job_id(k) == r]):
                results.append(_aggregate_array_states(r, tasks))
            else:
                # Missing from both squeue and sacct stays "unknown" (never "error").
                results.append(JobState(ref=r, state="unknown"))
        return results

    async def tail(self, host: str, ref: str, max_bytes: int = 65_536) -> str:
        h, r, cap = _validate_host(host), _validate_ref(ref), max(1, int(max_bytes))
        q_out = shlex.quote(f"{await self._resolve_run_dir(h, r)}/slurm.out")
        res = await self._ssh(h, f"if [ -f {q_out} ]; then tail -c {cap} -- {q_out}; fi")
        if res.returncode != 0:
            raise ComputeError(f"failed to tail output for job {r!r} on {h!r} (rc={res.returncode})")
        return res.stdout[:cap].decode("utf-8", "replace")

    async def fetch(self, host: str, ref: str, paths: Sequence[str], dest: str) -> list[FileStat]:
        h, r = _validate_host(host), _validate_ref(ref)
        if not paths:
            return []
        dest_root = Path(dest).resolve(strict=False)
        dest_root.mkdir(parents=True, exist_ok=True)
        dest_root = dest_root.resolve(strict=True)
        run_dir = await self._resolve_run_dir(h, r)
        validated = [(rel := _validate_fetch_relpath(raw), _check_local_dest_path(dest_root, rel)) for raw in paths]
        stats: list[FileStat] = []
        q_root = shlex.quote(run_dir)
        for rel, local_target in validated:
            remote_path = f"{run_dir}/{rel.as_posix()}"
            if _UNSAFE_REMOTE_PATH_CHARS_RE.search(remote_path):
                raise ComputePathError(f"unsafe characters in remote fetch path: {remote_path!r}")
            q_rem = shlex.quote(remote_path)
            check_cmd = (
                f"if [ -L {q_rem} ] || [ ! -f {q_rem} ]; then exit 2; fi; "
                f"rp=$(realpath -e -- {q_rem}); base=$(realpath -e -- {q_root}); "
                f"case \"$rp\" in \"$base\"/*) ;; *) exit 3 ;; esac"
            )
            if (await self._ssh(h, check_cmd)).returncode != 0:
                raise ComputePathError(f"remote fetch path rejected or unsafe: {rel.as_posix()}")
            local_target.parent.mkdir(parents=True, exist_ok=True)
            _check_local_dest_path(dest_root, rel)
            scp_argv = [self._scp_bin, *self._ssh_options(), "--", f"{h}:{remote_path}", str(local_target)]
            if (scp := await self._runner.run(scp_argv, timeout_s=self._transfer_timeout_s)).returncode != 0:
                raise ComputeConnectionError(f"scp failed for {rel.as_posix()} (rc={scp.returncode})")
            if local_target.is_symlink():
                local_target.unlink(missing_ok=True)
                raise ComputePathError(f"refused symlink materialized at fetch destination: {rel}")
            try:
                local_target.resolve(strict=True).relative_to(dest_root)
            except ValueError:
                with contextlib.suppress(OSError):
                    local_target.unlink(missing_ok=True)
                raise ComputePathError(f"fetched file escaped destination root: {rel}") from None
            st = os.lstat(local_target)
            stats.append(FileStat(path=rel.as_posix(), size=st.st_size, mtime_ns=st.st_mtime_ns, sha256=_sha256_file(local_target)))
        return stats

    async def cancel(self, host: str, ref: str) -> None:
        h, r = _validate_host(host), _validate_ref(ref)
        res = await self._ssh(h, f"scancel -- {shlex.quote(r)}")
        if res.returncode == 255:
            raise ComputeConnectionError(f"SSH connection dropped during cancel of {r!r} on {h!r}")
        if res.returncode != 0:
            err = res.stderr.decode("utf-8", "replace").lower()
            if not any(tok in err for tok in ("invalid job id", "already", "completed")):
                raise ComputeError(f"scancel failed for {r!r} on {h!r} (rc={res.returncode})")

    async def cleanup(self, host: str, ref: str) -> None:
        """Delete ONLY files explicitly listed in ``manifest.json``, then ``rmdir`` if empty."""
        h, r = _validate_host(host), _validate_ref(ref)
        run_dir = await self._resolve_run_dir(h, r)
        res = await self._ssh(h, f"cat -- {shlex.quote(f'{run_dir}/manifest.json')}")
        if res.returncode != 0 or not res.stdout.strip():
            raise ComputeError(f"manifest missing for job {r!r} on {h!r}; refusing cleanup")
        try:
            manifest = json.loads(res.stdout.decode("utf-8", "replace"))
        except ValueError as exc:
            raise ComputeError(f"invalid manifest.json for job {r!r}: {exc}") from None
        if not isinstance(manifest, dict) or manifest.get("schema") != _MANIFEST_SCHEMA or not isinstance(manifest.get("files"), list):
            raise ComputeError(f"invalid manifest schema for job {r!r}")
        targets: list[str] = []
        for entry in manifest["files"]:
            if not isinstance(entry, str) or not entry or "/" in entry or "\\" in entry or entry in (".", ".."):
                raise ComputePathError(f"unsafe manifest file entry: {entry!r}")
            targets.append(shlex.quote(f"{run_dir}/{entry}"))
        rm_cmd = "; ".join([*(f"rm -f -- {t}" for t in targets), f"rmdir -- {shlex.quote(run_dir)} 2>/dev/null || true"])
        if (rm := await self._ssh(h, rm_cmd)).returncode != 0:
            raise ComputeError(f"manifest cleanup failed for job {r!r} on {h!r} (rc={rm.returncode})")


_PORT_CHECK: type[ComputePort] = ComputePort
