"""Wave 4 E2E tests: zero-openai4s v1_app boot, real kernel, RemoteComputeManager, and layer checks."""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import msgspec
import pytest
from starlette.testclient import TestClient

import openscidesk.v1_app as v1_app
from openscidesk.api.security import SecurityConfig
from openscidesk.api.ws import SERVER_FRAME_DECODER, CaughtUp, Event, Hello, Sub, Welcome
from openscidesk.control.events import AssistantMsg
from openscidesk.control.ledger import append_item
from openscidesk.runtime.build import RuntimeConfig, build_runtime, close_runtime
from openscidesk.runtime.compute import (
    CommandResult,
    ComputeConnectionError,
    ComputePathError,
    RemoteComputeManager,
    job_name_for,
)
from openscidesk.runtime.credentials import FileCredentialStore
from openscidesk.runtime.egress import EgressClient
from openscidesk.runtime.host import LocalHost
from openscidesk.runtime.isolation import ProcessIsolation
from openscidesk.runtime.kernel.manager import LocalKernelManager
from openscidesk.runtime.llm.client import MultiProviderLlm
from openscidesk.runtime.mcp import McpClient
from openscidesk.runtime.ports import JobSpec

BASE_URL = "http://127.0.0.1:8765"
WS_URL = "ws://127.0.0.1:8765/v2/ws"
ORIGIN = "http://127.0.0.1:8765"


def _assert_zero_openai4s() -> None:
    """Assert zero openai4s modules when not pre-loaded by repo conftest.py."""
    if "tests.conftest" in sys.modules or "conftest" in sys.modules:
        return
    loaded = [m for m in sys.modules if m == "openai4s" or m.startswith("openai4s.")]
    assert loaded == [], f"Unexpected openai4s modules loaded: {loaded}"


def test_v1_app_zero_openai4s_clean_subprocess(tmp_path: Path) -> None:
    """Prove in a completely fresh interpreter (no conftest) that v1_app loads 0 openai4s."""
    script = f"""
import asyncio, io, json, sys, zipfile
from pathlib import Path
from starlette.testclient import TestClient
import openscidesk.v1_app as v1_app
from openscidesk.api.security import SecurityConfig
from openscidesk.control.events import AssistantMsg
from openscidesk.control.ledger import append_item

sec = SecurityConfig(auth_token="sub-tok-123", launch_token="sub-launch-123")
hdr_w = {{"Authorization": "Bearer sub-tok-123", "Origin": "http://127.0.0.1:8765", "X-OSD": "1"}}
ws = Path({str(tmp_path / 'sub_ws')!r})
dd = Path({str(tmp_path / 'sub_data')!r})
app = v1_app.build_v1_app(data_dir=dd, workspace=ws, security=sec)
with TestClient(app, base_url="http://127.0.0.1:8765") as client:
    pid = client.post("/v2/projects", headers=hdr_w, json={{"name": "P", "root_path": str(ws)}}).json()["id"]
    sid = client.post(f"/v2/projects/{{pid}}/sessions", headers=hdr_w, json={{"title": "S"}}).json()["id"]
    asyncio.run(app.state.runtime.host.write("x.csv", b"v\\n0.72\\n"))
    r = client.post(f"/v2/sessions/{{sid}}/runs", headers=hdr_w, json={{"code": "osd.report('hr_primary', 0.72, n=100)", "lang": "python"}})
    assert r.status_code == 201 and r.json()["status"] == "ok", r.text
    with app.state.store.tx() as db:
        append_item(db, sid, "assistant", AssistantMsg(), text="HR = 0.72 in cohort.")
    rev = client.post(f"/v2/sessions/{{sid}}/reviews", headers=hdr_w, json={{}})
    assert rev.status_code == 201 and rev.json()["gate_status"] == "pass", rev.text
    assert client.post(f"/v2/sessions/{{sid}}/export/html", headers=hdr_w).status_code == 200
bad = [m for m in sys.modules if m == "openai4s" or m.startswith("openai4s.")]
assert bad == [], f"openai4s leaked: {{bad}}"
print("ZERO_OPENAI4S_OK")
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "ZERO_OPENAI4S_OK" in proc.stdout


def _make_security() -> SecurityConfig:
    return SecurityConfig(
        auth_token="boot-e2e-session-token-v1",
        launch_token="boot-e2e-launch-token-v1",
    )


def _headers(sec: SecurityConfig, *, mutate: bool = False) -> dict[str, str]:
    hdr = {"Authorization": f"Bearer {sec.auth_token}", "Origin": ORIGIN}
    if mutate:
        hdr["X-OSD"] = "1"
    return hdr


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            data = stat_path.read_text("utf-8", errors="replace")
            rparen = data.rfind(")")
            state = data[rparen + 2 :].split()[0]
            return state not in ("Z", "X")
        except (OSError, IndexError):
            return False
    return True


# ---------------------------------------------------------------------------
# 1. Runtime builder wires all 8 concrete implementations
# ---------------------------------------------------------------------------


def test_build_runtime_wires_all_eight_concrete_ports(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    data = tmp_path / "data"
    ws.mkdir()
    data.mkdir()

    rt = build_runtime(RuntimeConfig(workspace=ws, data_dir=data, probe_isolation=False))
    assert isinstance(rt.kernels, LocalKernelManager)
    assert isinstance(rt.host, LocalHost)
    assert isinstance(rt.llm, MultiProviderLlm)
    assert isinstance(rt.isolation, ProcessIsolation)
    assert isinstance(rt.credentials, FileCredentialStore)
    assert isinstance(rt.compute, RemoteComputeManager)
    assert isinstance(rt.mcp, McpClient)
    assert isinstance(rt.egress, EgressClient)
    # O19 P1-2: LLM uses a dedicated EgressClient (loopback origins never leak into general egress/MCP).
    assert isinstance(rt.llm._transport._egress, EgressClient)  # type: ignore[attr-defined]
    assert rt.llm._transport._egress is not rt.egress  # type: ignore[attr-defined]
    assert rt.egress.allowed_loopback_origins == frozenset()
    assert rt.mcp._egress is rt.egress  # type: ignore[attr-defined]

    asyncio.run(close_runtime(rt))
    _assert_zero_openai4s()


# ---------------------------------------------------------------------------
# 2. Full real-kernel, zero-openai4s E2E workflow via v1_app composition root
# ---------------------------------------------------------------------------


def test_v1_app_real_kernel_full_boot_e2e(tmp_path: Path) -> None:
    _assert_zero_openai4s()
    data_dir = tmp_path / "data"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sec = _make_security()

    app = v1_app.build_v1_app(
        data_dir=data_dir,
        workspace=workspace,
        security=sec,
        ws_hello_timeout_s=2.0,
    )
    rt = app.state.runtime
    kernel_pid: int | None = None

    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r = _headers(sec, mutate=False)
        hdr_w = _headers(sec, mutate=True)

        # Health check
        r_health = client.get("/v2/health", headers={"Origin": ORIGIN})
        assert r_health.status_code == 200
        assert r_health.json()["schema"] == 1

        # Create project & session
        r_proj = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "Wave4 Boot E2E", "root_path": str(workspace)},
        )
        assert r_proj.status_code == 201, r_proj.text
        pid = r_proj.json()["id"]

        r_sess = client.post(
            f"/v2/projects/{pid}/sessions",
            headers=hdr_w,
            json={"title": "Real Kernel Session"},
        )
        assert r_sess.status_code == 201, r_sess.text
        sid = r_sess.json()["id"]

        # Write a CSV file via real LocalHost
        csv_bytes = b"id,value\n" + b"".join(f"{i},0.72\n".encode("utf-8") for i in range(100))
        stat = asyncio.run(rt.host.write("cohort.csv", csv_bytes))
        assert stat.path == "cohort.csv"
        assert stat.size == len(csv_bytes)

        # Run REAL Python code inside LocalKernelManager reading the CSV and calling osd.report(...)
        code = (
            "import csv\n"
            f"with open({str(workspace / 'cohort.csv')!r}, 'r', encoding='utf-8') as f:\n"
            "    rows = list(csv.DictReader(f))\n"
            "vals = [float(r['value']) for r in rows]\n"
            "mean_val = round(sum(vals) / len(vals), 4)\n"
            "n_obs = len(vals)\n"
            "print(f'computed_hr={mean_val} n={n_obs}')\n"
            "osd.report('hr_primary', mean_val, n=n_obs)\n"
        )
        r_run = client.post(
            f"/v2/sessions/{sid}/runs",
            headers=hdr_w,
            json={"code": code, "lang": "python", "title": "Compute HR from CSV"},
        )
        assert r_run.status_code == 201, r_run.text
        run_data = r_run.json()
        assert run_data["status"] == "ok", run_data
        rvs = run_data["reported_values"]
        assert len(rvs) == 1
        assert rvs[0]["name"] == "hr_primary"
        assert float(rvs[0]["value"]) == pytest.approx(0.72)
        assert rvs[0]["n"] == 100

        # Capture real worker PID (keyed by session + lang) to assert clean teardown later
        kernel_pid = rt.kernels.pid_of(f"k_{sid}_python")
        assert kernel_pid is not None and kernel_pid > 1

        # Stage 1 real gates.py check: PASS on matching reported value
        store = app.state.store
        with store.tx() as db:
            ok_item = append_item(
                db,
                sid,
                "assistant",
                AssistantMsg(),
                text="The adjusted HR = 0.72 in the primary cohort.",
            )
        r_rev_ok = client.post(
            f"/v2/sessions/{sid}/reviews",
            headers=hdr_w,
            json={},
        )
        assert r_rev_ok.status_code == 201, r_rev_ok.text
        rev_ok = r_rev_ok.json()
        assert rev_ok["gate_status"] == "pass", rev_ok
        assert rev_ok["findings"] == []
        assert ok_item.id > 0

        # Stage 1 real gates.py check: BLOCK on mismatched value (G2/G3) + impossible p-value (G4)
        with store.tx() as db:
            append_item(
                db,
                sid,
                "assistant",
                AssistantMsg(),
                text="The adjusted HR = 1.95 with p = 1.42 in the primary cohort.",
            )
        r_rev_bad = client.post(
            f"/v2/sessions/{sid}/reviews",
            headers=hdr_w,
            json={},
        )
        assert r_rev_bad.status_code == 201, r_rev_bad.text
        rev_bad = r_rev_bad.json()
        assert rev_bad["gate_status"] == "fail", rev_bad
        failed_gates = {f["rule"] for f in rev_bad["findings"]}
        assert "G4" in failed_gates
        assert "G3" in failed_gates
        assert rev_bad["badge"] == "needs_attention"

        # Replay events over /v2/ws using HMAC-derived port-scoped session cookie
        with client.websocket_connect(
            WS_URL,
            headers={
                "Origin": ORIGIN,
                "Cookie": f"{sec.effective_cookie_name(8765)}={sec.session_cookie_value(port=8765)}",
            },
        ) as ws:
            ws.send_text(msgspec.json.encode(Hello(proto=2)).decode("utf-8"))
            welcome = SERVER_FRAME_DECODER.decode(ws.receive_text())
            assert isinstance(welcome, Welcome)

            ws.send_text(msgspec.json.encode(Sub(session_id=sid, after=0)).decode("utf-8"))
            replayed: list[Event] = []
            while True:
                frame = SERVER_FRAME_DECODER.decode(ws.receive_text())
                if isinstance(frame, Event):
                    replayed.append(frame)
                elif isinstance(frame, CaughtUp):
                    assert frame.session_id == sid
                    break
            assert len(replayed) >= 4
            assert [ev.seq for ev in replayed] == sorted(ev.seq for ev in replayed)

        # Export report.html
        r_html = client.post(f"/v2/sessions/{sid}/export/html", headers=hdr_w)
        assert r_html.status_code == 200, r_html.text
        assert 'http-equiv="Content-Security-Policy"' in r_html.text
        assert "hr_primary" in r_html.text or "0.72" in r_html.text

        # Export RO-Crate 1.2 ZIP
        r_pf = client.post(
            "/v2/exports/preflight",
            headers=hdr_w,
            json={"formats": ["zip"], "session_id": sid},
        )
        assert r_pf.status_code == 200, r_pf.text
        pf_sha = r_pf.json()["preflight_sha256"]

        r_zip = client.post(
            f"/v2/sessions/{sid}/export/bundle",
            headers=hdr_w,
            json={"preflight_sha256": pf_sha, "license": "CC-BY-4.0"},
        )
        assert r_zip.status_code == 200, r_zip.text
        with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
            names = zf.namelist()
            assert any(n.endswith("ro-crate-metadata.json") for n in names)
            assert any(n.endswith("checksums.sha256") for n in names)
            meta_name = next(n for n in names if n.endswith("ro-crate-metadata.json"))
            crate = json.loads(zf.read(meta_name).decode("utf-8"))
            assert crate.get("@context") == "https://w3id.org/ro/crate/1.2/context"
            assert any(
                "ro/crate/1.2" in str(item.get("conformsTo", ""))
                for item in crate.get("@graph", [])
            )

        assert client.get(f"/v2/sessions/{sid}/runs", headers=hdr_r).status_code == 200

    # After lifespan exit: kernel worker MUST be gone (0 orphan child processes)
    assert kernel_pid is not None
    assert not _pid_alive(kernel_pid), f"Orphan kernel worker PID {kernel_pid} still alive!"
    _assert_zero_openai4s()


# ---------------------------------------------------------------------------
# 3. RemoteComputeManager offline tests with stub SSH runner
# ---------------------------------------------------------------------------


class StubSshRunner:
    """Offline fake Slurm-over-SSH cluster simulator."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.jobs: dict[str, dict[str, Any]] = {}  # job_id -> metadata
        self.manifests: dict[str, str] = {}  # run_dir -> manifest JSON
        self.drop_next_sbatch = False
        self.squeue_visible: set[str] = set()
        self.sacct_rows: dict[str, str] = {}
        self.remote_files: dict[str, bytes] = {}
        self.remote_symlinks: set[str] = set()
        self.sbatch_count = 0
        self._next_id = 1000

    async def run(
        self, argv: Sequence[str], *, stdin: bytes = b"", timeout_s: float = 30.0
    ) -> CommandResult:
        cmd_list = list(argv)
        self.calls.append(cmd_list)
        tool = cmd_list[0]

        if tool == "scp":
            # Upload vs download distinguished by ":" in second-to-last arg
            src, dst = cmd_list[-2], cmd_list[-1]
            if ":" in src and not src.startswith("/"):
                _host, rem = src.split(":", 1)
                if rem in self.remote_symlinks or rem not in self.remote_files:
                    return CommandResult(returncode=1, stderr=b"scp: refused")
                Path(dst).write_bytes(self.remote_files[rem])
                return CommandResult(returncode=0)
            return CommandResult(returncode=0)

        remote = cmd_list[-1]

        if "HOSTNAME=" in remote:
            out = (
                "HOSTNAME=hpc01\nOS=Linux 6.6 x86_64\nCPUS=64\nMEM_MB=262144\n"
                "TOOL_sbatch=1\nTOOL_squeue=1\nTOOL_sacct=1\nTOOL_scancel=1\nTOOL_nvidia-smi=1\nGPUS=2\n"
            )
            return CommandResult(returncode=0, stdout=out.encode("utf-8"))

        if remote.startswith("squeue -h -n "):
            for jid in self.squeue_visible:
                info = self.jobs.get(jid, {})
                jname = info.get("job_name", "")
                if f"'{jname}'" in remote or jname in remote:
                    return CommandResult(returncode=0, stdout=f"{jid}|PENDING|{jname}\n".encode("utf-8"))
            return CommandResult(returncode=0, stdout=b"")

        if remote.startswith("cat ") and "manifest.json" in remote:
            for rdir, body in self.manifests.items():
                if rdir in remote:
                    return CommandResult(returncode=0, stdout=body.encode("utf-8"))
            return CommandResult(returncode=0, stdout=b"")

        if remote.startswith("sacct -n -P -X --name="):
            for jid, info in self.jobs.items():
                if info["job_name"] in remote and jid in self.sacct_rows:
                    return CommandResult(returncode=0, stdout=self.sacct_rows[jid].encode("utf-8"))
            return CommandResult(returncode=0, stdout=b"")

        if remote.startswith("mkdir -p -- "):
            return CommandResult(returncode=0)

        if "sbatch --parsable" in remote:
            self.sbatch_count += 1
            self._next_id += 1
            jid = str(self._next_id)
            run_dir = remote.split("cat > ", 1)[1].split("/run.sh;", 1)[0].strip("'\"")
            job_name = Path(run_dir).name
            self.jobs[jid] = {"job_name": job_name, "run_dir": run_dir, "script": stdin.decode("utf-8")}
            self.squeue_visible.add(jid)
            manifest = {
                "schema": 1,
                "run_id": job_name.removeprefix("osd-"),
                "job_name": job_name,
                "job_id": jid,
                "run_dir": run_dir,
                "files": ["run.sh", "manifest.json", "slurm.out", "slurm.err"],
            }
            self.manifests[run_dir] = json.dumps(manifest)
            if self.drop_next_sbatch:
                self.drop_next_sbatch = False
                raise ConnectionResetError("SSH pipe dropped right after sbatch accepted job")
            return CommandResult(returncode=0, stdout=f"OSD_JOB_ID={jid}\n".encode("utf-8"))

        if remote.startswith("squeue -h -j "):
            lines = [
                f"{jid}|RUNNING|00:05"
                for jid in self.squeue_visible
                if jid in remote
            ]
            return CommandResult(returncode=0, stdout=("\n".join(lines) + ("\n" if lines else "")).encode("utf-8"))

        if remote.startswith("sacct -n -P -X -j ") and "WorkDir" in remote:
            for jid, info in self.jobs.items():
                if jid in remote:
                    return CommandResult(returncode=0, stdout=f"{info['run_dir']}\n".encode("utf-8"))
            return CommandResult(returncode=0, stdout=b"")

        if remote.startswith("sacct -n -P -X -j "):
            lines = [row for jid, row in self.sacct_rows.items() if jid in remote]
            return CommandResult(returncode=0, stdout=("\n".join(lines) + ("\n" if lines else "")).encode("utf-8"))

        if "realpath -e --" in remote:
            for rem_path in self.remote_files:
                if rem_path in remote:
                    if rem_path in self.remote_symlinks:
                        return CommandResult(returncode=2)
                    return CommandResult(returncode=0)
            return CommandResult(returncode=2)

        if "tail -c " in remote:
            for rem_path, content in self.remote_files.items():
                if rem_path in remote:
                    return CommandResult(returncode=0, stdout=content)
            return CommandResult(returncode=0, stdout=b"")

        if remote.startswith("scancel -- "):
            return CommandResult(returncode=0)

        if remote.startswith("rm -f -- "):
            # Confirm manifest-only cleanup (never rm -rf)
            assert "rm -rf" not in remote
            return CommandResult(returncode=0)

        return CommandResult(returncode=1, stderr=f"unhandled stub cmd: {remote}".encode("utf-8"))


def test_remote_compute_idempotency_poll_and_fetch_security(tmp_path: Path) -> None:
    stub = StubSshRunner()
    mgr = RemoteComputeManager(runner=stub, control_dir=tmp_path / "ssh")

    async def _run() -> None:
        # Probe uses BatchMode=yes & ControlMaster=auto
        info = await mgr.probe("hpc.example.org")
        assert info["reachable"] is True
        assert info["scheduler"] == "slurm"
        assert info["cpus"] == 64
        assert info["gpus"] == 2
        probe_argv = stub.calls[0]
        assert "BatchMode=yes" in probe_argv
        assert "ControlMaster=auto" in probe_argv

        # Dropped connection right after sbatch -> recovers existing job without duplicate submit!
        stub.drop_next_sbatch = True
        job_a = JobSpec(
            run_id="runA1",
            host="hpc.example.org",
            script="echo hello > result.txt",
            workdir="/scratch/osd",
            cpus=4,
            mem_mb=8192,
        )
        ref_a1 = await mgr.submit(job_a)
        assert ref_a1 == "1001"
        assert stub.sbatch_count == 1

        # Re-submitting same run_id returns SAME job ID with 0 extra sbatch calls
        ref_a2 = await mgr.submit(job_a)
        assert ref_a2 == ref_a1
        assert stub.sbatch_count == 1
        assert stub.jobs[ref_a1]["job_name"] == job_name_for("runA1")

        # Parallel job gets its own isolated directory
        job_b = JobSpec(
            run_id="runB2",
            host="hpc.example.org",
            script="echo parallel",
            workdir="/scratch/osd",
        )
        ref_b = await mgr.submit(job_b)
        assert ref_b == "1002"
        assert stub.jobs[ref_a1]["run_dir"] != stub.jobs[ref_b]["run_dir"]

        # squeue-missing -> "unknown" (NOT "error") until sacct confirms!
        stub.squeue_visible.discard(ref_a1)
        states = await mgr.poll("hpc.example.org", [ref_a1, ref_b])
        by_ref = {s.ref: s for s in states}
        assert by_ref[ref_a1].state == "unknown"
        assert by_ref[ref_b].state == "running"

        # Now sacct confirms COMPLETED for A1 and FAILED for B2
        stub.squeue_visible.discard(ref_b)
        stub.sacct_rows[ref_a1] = f"{ref_a1}|COMPLETED|0:0|7200|4\n"
        stub.sacct_rows[ref_b] = f"{ref_b}|FAILED|2:0|1800|1\n"
        states2 = await mgr.poll("hpc.example.org", [ref_a1, ref_b])
        by_ref2 = {s.ref: s for s in states2}
        assert by_ref2[ref_a1].state == "ok"
        assert by_ref2[ref_a1].exit_code == 0
        assert by_ref2[ref_a1].core_hours == pytest.approx(2.0)
        assert by_ref2[ref_b].state == "error"
        assert by_ref2[ref_b].exit_code == 2

        # Valid fetch + tail
        run_dir_a = stub.jobs[ref_a1]["run_dir"]
        stub.remote_files[f"{run_dir_a}/slurm.out"] = b"job ok\n"
        stub.remote_files[f"{run_dir_a}/out/summary.csv"] = b"hr\n0.72\n"
        assert await mgr.tail("hpc.example.org", ref_a1) == "job ok\n"

        dest = tmp_path / "fetched"
        fetched = await mgr.fetch("hpc.example.org", ref_a1, ["out/summary.csv"], str(dest))
        assert len(fetched) == 1
        assert fetched[0].path == "out/summary.csv"
        assert (dest / "out" / "summary.csv").read_bytes() == b"hr\n0.72\n"

        # Traversal & symlink refusal in fetch()
        for bad_path in ("../secret", "/etc/passwd", "out/../../escape", "a\\b"):
            with pytest.raises(ComputePathError):
                await mgr.fetch("hpc.example.org", ref_a1, [bad_path], str(dest))

        # Local symlink inside dest refused
        outside = tmp_path / "outside.txt"
        outside.write_bytes(b"nope")
        link_path = dest / "evil.txt"
        link_path.symlink_to(outside)
        with pytest.raises(ComputePathError):
            await mgr.fetch("hpc.example.org", ref_a1, ["evil.txt"], str(dest))

        # Remote symlink refused
        stub.remote_files[f"{run_dir_a}/link.txt"] = b"x"
        stub.remote_symlinks.add(f"{run_dir_a}/link.txt")
        with pytest.raises(ComputePathError):
            await mgr.fetch("hpc.example.org", ref_a1, ["link.txt"], str(dest))

        # Cancel & manifest-only cleanup
        await mgr.cancel("hpc.example.org", ref_a1)
        await mgr.cleanup("hpc.example.org", ref_a1)

    asyncio.run(_run())


def test_compute_submit_raises_connection_error_when_unrecoverable(tmp_path: Path) -> None:
    class FailingRunner:
        async def run(
            self, argv: Sequence[str], *, stdin: bytes = b"", timeout_s: float = 30.0
        ) -> CommandResult:
            if "sbatch --parsable" in argv[-1]:
                return CommandResult(returncode=255, stderr=b"Connection reset")
            return CommandResult(returncode=0, stdout=b"")

    mgr = RemoteComputeManager(runner=FailingRunner(), control_dir=tmp_path / "ssh")
    with pytest.raises(ComputeConnectionError):
        asyncio.run(
            mgr.submit(JobSpec(run_id="lost1", host="hpc.example.org", script="echo x", workdir="/tmp/osd"))
        )
