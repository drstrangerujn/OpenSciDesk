"""Blank generic SSH one-time key bootstrap and remote environment probing.

This module helps a user connect their own Linux server for the first time with
a one-time SSH password, deploy the local public key through stdin, and inspect
the remote Python/R/Conda/GPU environment. It intentionally ships no SSH host
presets, never writes the password to disk, and never puts the password in
argv, logs, error messages, or return values.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

from .ssh_setup import (
    read_or_create_ssh_key,
    ssh_dir_path,
    test_ssh_host,
    upsert_ssh_host,
    validate_alias,
    validate_hostname,
    validate_port,
    validate_proxy_jump,
    validate_user,
)

_REDACTED = "[redacted]"
_SECTION_MARKER = "@@OSD_SECTION@@"
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_NUMBER_RE = re.compile(r"(\d+(?:\.\d+)?)")
_MEMORY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([A-Za-z]+)?")
_DEFAULT_RUNNER = subprocess.run
_ERROR_LINE_TOKENS = (
    "command not found",
    "not found",
    "no such file",
    "cannot execute",
    "has failed",
)

# The password is read from an environment variable by this tiny askpass
# helper; it is NEVER written into the script template itself.
_ASKPASS_TEMPLATE = "#!/bin/sh\nprintf '%s\\n' \"$OSD_SSH_ONETIME_PASS\"\n"

# With a jump host, ssh starts a second ssh that inherits this environment and
# may ask the same helper for the *jump host's* password.  Answer only prompts
# that OpenSSH itself labels with the target login.
_JUMP_ASKPASS_TEMPLATE = (
    "#!/bin/sh\n"
    'case "$1" in\n'
    "  \"$OSD_SSH_TARGET's password:\"*|\"($OSD_SSH_TARGET) \"*) ;;\n"
    "  *) exit 1 ;;\n"
    "esac\n"
    "printf '%s\\n' \"$OSD_SSH_ONETIME_PASS\"\n"
)

# Public key arrives over stdin, so the line is never interpolated into argv or
# a remote shell command. Appending is idempotent and only touches the managed
# user's own ~/.ssh/authorized_keys with strict permissions.
_REMOTE_APPEND_COMMAND = (
    "set -eu\n"
    "umask 077\n"
    'mkdir -p "$HOME/.ssh"\n'
    'chmod 700 "$HOME/.ssh"\n'
    'touch "$HOME/.ssh/authorized_keys"\n'
    'chmod 600 "$HOME/.ssh/authorized_keys"\n'
    "IFS= read -r KEY\n"
    '[ -n "$KEY" ] || { printf "%s\\n" "OSD_SSH_EMPTY_KEY" >&2; exit 2; }\n'
    'if ! grep -Fqx -- "$KEY" "$HOME/.ssh/authorized_keys"; then\n'
    # A last line without a newline would otherwise swallow the new key.
    '  if [ -n "$(tail -c 1 "$HOME/.ssh/authorized_keys")" ]; then\n'
    "    printf '\\n' >> \"$HOME/.ssh/authorized_keys\"\n"
    "  fi\n"
    "  printf '%s\\n' \"$KEY\" >> \"$HOME/.ssh/authorized_keys\"\n"
    "fi\n"
    'printf "%s\\n" "OSD_SSH_KEY_DEPLOYED"\n'
)

_SECTION_ALIASES = {
    "OS": "OS",
    "CPUS": "CPUS",
    "CPU": "CPUS",
    "MEM": "MEM",
    "RAM": "MEM",
    "GPU": "GPU",
    "GPUS": "GPU",
    "PYTHON": "PYTHON",
    "PYTHON_VERSION": "PYTHON",
    "R": "R",
    "R_VERSION": "R",
    "ENVS": "ENVS",
    "ENV": "ENVS",
    "CONDA": "ENVS",
    "CONDA_ENVS": "ENVS",
    "ENV_LIST": "ENVS",
    "END": "END",
}


def _resolve_runner(runner: Callable | None) -> Callable:
    if runner is None or runner is _DEFAULT_RUNNER:
        return subprocess.run
    return runner


def _timeouts(timeout: Any, total_timeout: Any, extra: int) -> tuple[int, int]:
    """Seconds to reach the server, and seconds for the whole ssh command.

    Logging in and running the remote command take time after the connection
    stands. With one shared limit a slow network used up all of it.
    """
    try:
        connect = max(1, int(timeout))
        total = connect + extra if total_timeout is None else int(total_timeout)
    except (TypeError, ValueError) as exc:
        raise ValueError("Timeout must be a positive number of seconds.") from exc
    return connect, max(connect, total)


def _scrub_password(text: Any, password: str) -> str:
    value = "" if text is None else str(text)
    if not password:
        return value
    replacement = _REDACTED
    if password in replacement:
        replacement = "***"
    if password in replacement:
        replacement = ""
    return value.replace(password, replacement)


def _validate_password(password: Any) -> str:
    if not isinstance(password, str) or not password:
        raise ValueError("Password must be a non-empty string.")
    if "\x00" in password or "\n" in password or "\r" in password:
        raise ValueError("Password contains unsupported control characters.")
    return password


def _validate_public_key(raw: Any) -> str:
    line = str(raw or "").strip()
    if not line or "\n" in line or "\r" in line or _CONTROL_RE.search(line):
        raise RuntimeError("Local public key is missing or malformed.")
    return line


def _sanitized_exception(exc: BaseException, password: str) -> Exception:
    if isinstance(exc, subprocess.TimeoutExpired):
        cmd = exc.cmd
        if isinstance(cmd, (list, tuple)):
            safe_cmd: Any = [_scrub_password(part, password) for part in cmd]
        else:
            safe_cmd = _scrub_password(cmd, password)
        wrapped = subprocess.TimeoutExpired(cmd=safe_cmd, timeout=exc.timeout)
        if exc.output is not None:
            wrapped.output = _scrub_password(exc.output, password)
        stderr = getattr(exc, "stderr", None)
        if stderr is not None:
            wrapped.stderr = _scrub_password(stderr, password)
        return wrapped
    message = _scrub_password(str(exc), password) or exc.__class__.__name__
    return RuntimeError(message)


def deploy_ssh_key_with_onetime_password(
    *,
    alias: str,
    hostname: str,
    user: str,
    password: str,
    port: int = 22,
    proxy_jump: str = "",
    ssh_dir: Path | str | None = None,
    timeout: int = 20,
    runner: Callable = subprocess.run,
    total_timeout: int | None = None,
) -> dict[str, Any]:
    """Deploy the local public key once using a one-time password at runtime.

    The password is only passed to the child process environment for the
    short-lived askpass helper. It is never persisted, echoed in errors, or
    returned. On a successful key deployment the managed SSH config alias is
    saved and passwordless login is verified.

    ``timeout`` limits the connection, ``total_timeout`` (default 15 seconds
    more) the login and the remote command as well.
    """

    clean_alias = validate_alias(alias)
    clean_host = validate_hostname(hostname)
    clean_user = validate_user(user)
    clean_port = validate_port(port)
    clean_jump = validate_proxy_jump(proxy_jump)
    secret = _validate_password(password)
    timeout_s, total_s = _timeouts(timeout, total_timeout, 15)

    key_info = read_or_create_ssh_key(ssh_dir=ssh_dir, create=True)
    if not key_info.get("has_key") or not key_info.get("public_key"):
        raise RuntimeError("Could not create or read a local SSH key for deployment.")
    pubkey = _validate_public_key(key_info.get("public_key"))
    key_path = key_info.get("key_path")

    tmp_dir = tempfile.mkdtemp(prefix="osd-ssh-bootstrap-")
    env = dict(os.environ)
    try:
        if os.name == "posix":
            os.chmod(tmp_dir, 0o700)
        askpass_path = Path(tmp_dir) / "askpass.sh"
        askpass_path.write_text(
            _JUMP_ASKPASS_TEMPLATE if clean_jump else _ASKPASS_TEMPLATE, encoding="utf-8"
        )
        if os.name == "posix":
            os.chmod(askpass_path, 0o700)

        ssh_bin = shutil.which("ssh") or "ssh"
        cmd: list[str] = [
            ssh_bin,
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "PubkeyAuthentication=no",
            "-o",
            "PreferredAuthentications=keyboard-interactive,password",
            "-o",
            "NumberOfPasswordPrompts=1",
            "-o",
            f"ConnectTimeout={timeout_s}",
            "-p",
            str(clean_port),
        ]
        if clean_jump:
            cmd.extend(["-J", clean_jump])
        cmd.extend(["-l", clean_user, clean_host, _REMOTE_APPEND_COMMAND])

        env["SSH_ASKPASS"] = str(askpass_path)
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env["DISPLAY"] = "none"
        env["OSD_SSH_ONETIME_PASS"] = secret
        env["OSD_SSH_TARGET"] = f"{clean_user}@{clean_host.lower()}"

        try:
            proc = _resolve_runner(runner)(
                cmd,
                input=pubkey + "\n",
                capture_output=True,
                text=True,
                check=False,
                timeout=total_s,
                env=env,
            )
        except Exception as exc:
            raise _sanitized_exception(exc, secret) from None

        returncode = int(getattr(proc, "returncode", 1))
        stdout = _scrub_password(getattr(proc, "stdout", "") or "", secret)
        stderr = _scrub_password(getattr(proc, "stderr", "") or "", secret)
        if returncode != 0:
            detail = (stderr or stdout).strip() or f"ssh exited with status {returncode}"
            return {
                "ok": False,
                "alias": clean_alias,
                "hostname": clean_host,
                "user": clean_user,
                "port": clean_port,
                "key_deployed": False,
                "passwordless_verified": False,
                "detail": detail,
            }

        upsert_kwargs: dict[str, Any] = {
            "alias": clean_alias,
            "hostname": clean_host,
            "user": clean_user,
            "port": clean_port,
            "proxy_jump": clean_jump,
            "ssh_dir": ssh_dir,
        }
        if key_path:
            upsert_kwargs["identity_file"] = str(key_path)
        upsert_ssh_host(**upsert_kwargs)

        verified = False
        try:
            check = test_ssh_host(clean_alias, ssh_dir=ssh_dir, timeout=timeout_s)
            if isinstance(check, dict):
                verified = bool(check.get("ok"))
                raw_error = str(check.get("error") or check.get("detail") or "")
            else:
                verified = bool(check)
                raw_error = ""
            if verified:
                detail = "SSH key deployed and passwordless login verified."
            else:
                detail = _scrub_password(raw_error, secret).strip()
                if not detail:
                    detail = (
                        "SSH key deployed, but passwordless login verification "
                        "failed."
                    )
        except Exception as exc:
            verified = False
            detail = (
                "SSH key deployed, but passwordless login verification failed: "
                + _scrub_password(str(exc), secret)
            )

        return {
            "ok": bool(verified),
            "alias": clean_alias,
            "hostname": clean_host,
            "user": clean_user,
            "port": clean_port,
            "key_deployed": True,
            "passwordless_verified": verified,
            "detail": detail,
        }
    finally:
        env.pop("OSD_SSH_ONETIME_PASS", None)
        shutil.rmtree(tmp_dir, ignore_errors=True)


def build_remote_probe_command() -> str:
    """Return the single read-only remote shell probe script."""

    return "\n".join(
        [
            "set +e",
            f"printf '%s\\n' '{_SECTION_MARKER}OS'",
            "uname -srm 2>/dev/null || true",
            f"printf '%s\\n' '{_SECTION_MARKER}CPUS'",
            "nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 0",
            f"printf '%s\\n' '{_SECTION_MARKER}MEM'",
            "awk '/^MemTotal:/ {print $2; exit}' /proc/meminfo 2>/dev/null || echo 0",
            f"printf '%s\\n' '{_SECTION_MARKER}GPU'",
            "if command -v nvidia-smi >/dev/null 2>&1; then",
            "  nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>/dev/null || true",
            "fi",
            f"printf '%s\\n' '{_SECTION_MARKER}PYTHON'",
            "if command -v python3 >/dev/null 2>&1; then",
            "  python3 --version 2>&1",
            "elif command -v python >/dev/null 2>&1; then",
            "  python --version 2>&1",
            "fi",
            f"printf '%s\\n' '{_SECTION_MARKER}R'",
            "if command -v Rscript >/dev/null 2>&1; then",
            "  Rscript --version 2>&1 | head -n 1",
            "elif command -v R >/dev/null 2>&1; then",
            "  R --version 2>&1 | head -n 1",
            "fi",
            f"printf '%s\\n' '{_SECTION_MARKER}ENVS'",
            'if [ -n "${CONDA_EXE:-}" ]; then',
            "  printf 'CONDA_EXE=%s\\n' \"$CONDA_EXE\"",
            "fi",
            "if command -v conda >/dev/null 2>&1; then",
            "  printf 'CONDA_BIN=%s\\n' \"$(command -v conda 2>/dev/null)\"",
            "  conda env list 2>/dev/null | awk 'NF && $1 !~ /^#/ {print \"CONDA_ENV=\" $1}'",
            'elif [ -n "${CONDA_EXE:-}" ] && [ -x "$CONDA_EXE" ]; then',
            "  \"$CONDA_EXE\" env list 2>/dev/null | awk 'NF && $1 !~ /^#/ {print \"CONDA_ENV=\" $1}'",
            "fi",
            "if command -v micromamba >/dev/null 2>&1; then",
            "  printf 'MAMBA_BIN=%s\\n' \"$(command -v micromamba 2>/dev/null)\"",
            "  micromamba env list 2>/dev/null | awk 'NF && $1 !~ /^#/ && $1 != \"Name\" && $1 !~ /^-+$/ {print \"CONDA_ENV=\" $1}'",
            "fi",
            'for envroot in "$HOME/miniforge3/envs" "$HOME/miniconda3/envs" "$HOME/anaconda3/envs"; do',
            '  if [ -d "$envroot" ]; then',
            '    for envdir in "$envroot"/*; do',
            '      if [ -d "$envdir" ]; then',
            "        basename \"$envdir\" | sed 's/^/CONDA_ENV=/'",
            "      fi",
            "    done",
            "  fi",
            "done",
            'if [ -n "${VIRTUAL_ENV:-}" ]; then',
            "  printf 'VENV=%s\\n' \"$VIRTUAL_ENV\"",
            "fi",
            'for venvroot in "$HOME/.venvs" "$HOME/venvs" "$HOME/.virtualenvs"; do',
            '  if [ -d "$venvroot" ]; then',
            '    for venvdir in "$venvroot"/*; do',
            '      if [ -d "$venvdir" ]; then',
            "        basename \"$venvdir\" | sed 's/^/VENV=/'",
            "      fi",
            "    done",
            "  fi",
            "done",
            "if command -v python3 >/dev/null 2>&1; then",
            "  printf 'PYTHON_EXE=%s\\n' \"$(command -v python3 2>/dev/null)\"",
            "elif command -v python >/dev/null 2>&1; then",
            "  printf 'PYTHON_EXE=%s\\n' \"$(command -v python 2>/dev/null)\"",
            "fi",
            f"printf '%s\\n' '{_SECTION_MARKER}END'",
        ]
    )


def _parse_sections(output: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for raw_line in str(output or "").splitlines():
        line = raw_line.rstrip("\r")
        stripped = line.strip()
        if stripped.startswith(_SECTION_MARKER):
            key = stripped[len(_SECTION_MARKER) :].strip()
            if key.endswith("@@"):
                key = key[:-2].strip()
            key = key.strip(": ").upper()
            mapped = _SECTION_ALIASES.get(key)
            if mapped is None:
                continue
            current = mapped
            sections.setdefault(current, [])
            continue
        if current is not None:
            sections[current].append(line)
    return sections


def _first_nonempty(lines: list[str]) -> str:
    for line in lines:
        text = line.strip()
        if text:
            return text
    return ""


def _first_version_line(lines: list[str]) -> str:
    for line in lines:
        text = line.strip()
        if not text:
            continue
        lowered = text.lower()
        if any(token in lowered for token in _ERROR_LINE_TOKENS):
            continue
        return text
    return ""


def _first_int(text: str) -> int:
    match = _NUMBER_RE.search(text or "")
    if not match:
        return 0
    try:
        return max(0, int(float(match.group(1))))
    except (TypeError, ValueError):
        return 0


def _parse_memory_mb(text: str) -> int:
    match = _MEMORY_RE.search(text or "")
    if not match:
        return 0
    try:
        value = float(match.group(1))
    except (TypeError, ValueError):
        return 0
    unit = (match.group(2) or "kb").lower()
    if unit in {"kb", "kib"}:
        return max(0, int(value // 1024))
    if unit in {"mb", "mib"}:
        return max(0, int(value))
    if unit in {"gb", "gib"}:
        return max(0, int(value * 1024))
    return max(0, int(value // 1024))


def _parse_gpu_line(line: str) -> dict[str, Any] | None:
    text = line.strip()
    if not text:
        return None
    lowered = text.lower()
    if "no devices were found" in lowered:
        return None
    if any(token in lowered for token in _ERROR_LINE_TOKENS):
        return None
    if lowered.startswith("nvidia-smi"):
        return None
    if "," in text:
        name, _, memory = text.rpartition(",")
        name = name.strip()
        memory = memory.strip()
    else:
        name = text
        memory = ""
    if not name:
        return None
    memory_mb = 0
    if memory:
        match = _MEMORY_RE.search(memory)
        if match:
            try:
                value = float(match.group(1))
            except (TypeError, ValueError):
                value = 0.0
            unit = (match.group(2) or "mib").lower()
            if unit in {"gib", "gb"}:
                memory_mb = max(0, int(round(value * 1024)))
            else:
                memory_mb = max(0, int(round(value)))
    return {
        "name": name,
        "memory": memory,
        "memory_mb": memory_mb,
        "memory_gb": round(memory_mb / 1024.0, 1) if memory_mb else 0.0,
    }


def parse_remote_env_probe(output: str) -> dict[str, Any]:
    """Parse structured output from :func:`build_remote_probe_command`."""

    sections = _parse_sections(output)

    os_label = _first_nonempty(sections.get("OS", [])) or None
    cpus = _first_int(_first_nonempty(sections.get("CPUS", [])))
    mem_text = _first_nonempty(sections.get("MEM", []))
    mem_mb = _parse_memory_mb(mem_text) if mem_text else 0
    ram_gb = round(mem_mb / 1024.0, 1) if mem_mb else 0.0

    gpus: list[dict[str, Any]] = []
    for line in sections.get("GPU", []):
        parsed = _parse_gpu_line(line)
        if parsed is not None:
            gpus.append(parsed)
    gpu_summary = f"{len(gpus)}× {gpus[0]['name']}" if gpus else None

    python_version = _first_version_line(sections.get("PYTHON", [])) or None
    r_version = _first_version_line(sections.get("R", [])) or None
    python_exe: str | None = None

    conda_exe: str | None = None
    environments: list[str] = []
    for raw_line in sections.get("ENVS", []):
        text = raw_line.strip()
        if not text or text.startswith("#"):
            continue
        if "=" in text:
            key, _, value = text.partition("=")
            key = key.strip().upper()
            value = value.strip()
            if not value:
                continue
            if key in {"CONDA_EXE", "CONDA_BIN", "MAMBA_BIN", "MICROMAMBA_BIN"}:
                if conda_exe is None:
                    conda_exe = value
            elif key == "PYTHON_EXE":
                python_exe = value
            elif key in {"CONDA_ENV", "ENV", "VENV", "VIRTUAL_ENV"}:
                if value not in environments:
                    environments.append(value)
            continue
        tokens = text.split()
        if not tokens:
            continue
        name = tokens[0]
        if name in {"Name", "NAME"} or set(name) <= {"-"}:
            continue
        if name not in environments:
            environments.append(name)

    return {
        "os": os_label,
        "cpus": cpus,
        "cpu_cores": cpus,
        "mem_mb": mem_mb,
        "ram_gb": ram_gb,
        "gpus": gpus,
        "gpu_names": [gpu["name"] for gpu in gpus],
        "gpu_count": len(gpus),
        "gpu_summary": gpu_summary,
        "gpus_summary": gpu_summary,
        "has_gpu": bool(gpus),
        "python_version": python_version,
        "python": python_version,
        "python_exe": python_exe,
        "r_version": r_version,
        "r": r_version,
        "has_r": bool(r_version),
        "conda_exe": conda_exe,
        "environments": environments,
        "has_conda": bool(conda_exe) or bool(environments),
    }


def _empty_probe_result() -> dict[str, Any]:
    return {
        "os": None,
        "cpus": 0,
        "cpu_cores": 0,
        "mem_mb": 0,
        "ram_gb": 0.0,
        "gpus": [],
        "gpu_names": [],
        "gpu_count": 0,
        "gpu_summary": None,
        "gpus_summary": None,
        "has_gpu": False,
        "python_version": None,
        "python": None,
        "python_exe": None,
        "r_version": None,
        "r": None,
        "has_r": False,
        "conda_exe": None,
        "environments": [],
        "has_conda": False,
    }


def _classify_probe_failure(detail: str) -> str:
    lower = detail.lower()
    if (
        "permission denied" in lower
        or "publickey" in lower
        or "authentication fail" in lower
    ):
        return "auth_failed"
    if "could not resolve hostname" in lower or "name or service not known" in lower:
        return "dns_failed"
    if (
        "connection timed out" in lower
        or "operation timed out" in lower
        or "connection refused" in lower
        or "no route to host" in lower
    ):
        return "host_unreachable"
    return "unknown"


def probe_remote_research_env(
    alias: str,
    *,
    ssh_dir: Path | str | None = None,
    timeout: int = 15,
    runner: Callable = subprocess.run,
    total_timeout: int | None = None,
) -> dict[str, Any]:
    """Run one read-only SSH probe and return parsed research environment info.

    ``timeout`` limits the connection, ``total_timeout`` (default 30 seconds
    more, for ``conda env list`` on a cold network disk) the whole probe.
    """

    clean_alias = validate_alias(alias)
    timeout_s, total_s = _timeouts(timeout, total_timeout, 30)

    ssh_bin = shutil.which("ssh")
    if not ssh_bin:
        return {
            **_empty_probe_result(),
            "ok": False,
            "alias": clean_alias,
            "error_code": "ssh_missing",
            "error": "ssh executable not found",
        }

    cmd: list[str] = [ssh_bin]
    if ssh_dir is not None:
        cmd.extend(["-F", str(ssh_dir_path(ssh_dir) / "config")])
    cmd.extend(
        [
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={timeout_s}",
            "-o",
            "StrictHostKeyChecking=accept-new",
            clean_alias,
            build_remote_probe_command(),
        ]
    )

    try:
        proc = _resolve_runner(runner)(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=total_s,
        )
    except subprocess.TimeoutExpired:
        return {
            **_empty_probe_result(),
            "ok": False,
            "alias": clean_alias,
            "error_code": "timeout",
            "error": f"SSH probe timed out after {total_s}s",
        }
    except Exception as exc:
        return {
            **_empty_probe_result(),
            "ok": False,
            "alias": clean_alias,
            "error_code": "ssh_failed",
            "error": str(exc) or exc.__class__.__name__,
        }

    returncode = int(getattr(proc, "returncode", 1))
    stdout = getattr(proc, "stdout", "") or ""
    stderr = getattr(proc, "stderr", "") or ""
    if returncode != 0:
        detail = (stderr or stdout).strip() or f"ssh exited with status {returncode}"
        return {
            **_empty_probe_result(),
            "ok": False,
            "alias": clean_alias,
            "error_code": _classify_probe_failure(detail),
            "error": detail,
        }

    return {**parse_remote_env_probe(stdout), "ok": True, "alias": clean_alias}
