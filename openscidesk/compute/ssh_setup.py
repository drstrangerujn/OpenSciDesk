"""Safe SSH key generation, managed ~/.ssh/config updates, and host probing."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .host_runbook import _save_runbook, compute_details, discover_ssh_hosts

_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,253}$")
_USER_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
_JUMP_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.@:-]{0,127}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\"'\t]")

_MANAGED_BEGIN = "# >>> OpenSciDesk managed: "
_MANAGED_END = "# <<< OpenSciDesk managed: "
_KEY_CANDIDATES = ("id_ed25519", "id_ecdsa", "id_rsa")


def ssh_dir_path(ssh_dir: Path | str | None = None) -> Path:
    if ssh_dir is not None:
        return Path(ssh_dir).expanduser()
    return Path.home() / ".ssh"


def validate_alias(alias: Any) -> str:
    text = str(alias or "").strip()
    if not _ALIAS_RE.fullmatch(text):
        raise ValueError(
            "Server name may only contain letters, numbers, '.', '_' or '-', and must start with a letter or number."
        )
    return text


def validate_hostname(hostname: Any) -> str:
    text = str(hostname or "").strip()
    if not _HOST_RE.fullmatch(text):
        raise ValueError("Host address must be a valid IP address or domain name.")
    return text


def validate_user(user: Any) -> str:
    text = str(user or "").strip()
    if not _USER_RE.fullmatch(text):
        raise ValueError("Username contains invalid characters.")
    return text


def validate_port(port: Any) -> int:
    if isinstance(port, bool):
        raise ValueError("Port must be a number between 1 and 65535.")
    if port is None or port == "":
        return 22
    try:
        value = int(str(port).strip())
    except ValueError as exc:
        raise ValueError("Port must be a number between 1 and 65535.") from exc
    if not 1 <= value <= 65535:
        raise ValueError("Port must be between 1 and 65535.")
    return value


def validate_proxy_jump(proxy_jump: Any) -> str:
    text = str(proxy_jump or "").strip()
    if not text:
        return ""
    if not _JUMP_RE.fullmatch(text):
        raise ValueError("Jump host must be a valid SSH alias or user@host.")
    return text


def validate_identity_file(identity_file: Any) -> str:
    text = str(identity_file or "").strip()
    if not text:
        return ""
    if text.startswith("-") or _CONTROL_RE.search(text):
        raise ValueError("Identity file path contains invalid characters.")
    return text


def _chmod_best_effort(path: Path, mode: int) -> None:
    if os.name == "posix":
        os.chmod(path, mode)


def _ensure_ssh_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _chmod_best_effort(path, 0o700)
    return path


def _strip_managed_blocks(text: str) -> str:
    kept: list[str] = []
    in_alias: str | None = None
    for line in text.splitlines():
        if in_alias is not None:
            if line.strip() == f"{_MANAGED_END}{in_alias}":
                in_alias = None
            continue
        if line.startswith(_MANAGED_BEGIN):
            in_alias = line[len(_MANAGED_BEGIN) :].strip()
            continue
        kept.append(line)
    return "\n".join(kept) + ("\n" if kept else "")


def _remove_managed_block(text: str, alias: str) -> tuple[str, bool]:
    begin_marker = f"{_MANAGED_BEGIN}{alias}"
    end_marker = f"{_MANAGED_END}{alias}"
    lines = text.splitlines()
    out: list[str] = []
    skipping = False
    removed = False
    for line in lines:
        if not skipping and line.strip() == begin_marker:
            skipping = True
            removed = True
            continue
        if skipping:
            if line.strip() == end_marker:
                skipping = False
            continue
        out.append(line)
    while out and not out[-1].strip():
        out.pop()
    new_text = ("\n".join(out) + "\n") if out else ""
    return new_text, removed


def managed_aliases(ssh_dir: Path | str | None = None) -> set[str]:
    cfg = ssh_dir_path(ssh_dir) / "config"
    if not cfg.is_file():
        return set()
    aliases: set[str] = set()
    for line in cfg.read_text("utf-8", errors="replace").splitlines():
        if line.startswith(_MANAGED_BEGIN):
            name = line[len(_MANAGED_BEGIN) :].strip()
            if _ALIAS_RE.fullmatch(name):
                aliases.add(name)
    return aliases


def _atomic_write_config(config_path: Path, content: str) -> None:
    _ensure_ssh_dir(config_path.parent)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".config-", suffix=".tmp", dir=str(config_path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        _chmod_best_effort(tmp_path, 0o600)
        os.replace(tmp_path, config_path)
        _chmod_best_effort(config_path, 0o600)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _pubkey_fingerprint(pub_path: Path, pub_line: str) -> str:
    parts = pub_line.split()
    if len(parts) >= 2:
        try:
            blob = base64.b64decode(parts[1].encode("ascii"), validate=True)
            digest = base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
            return f"SHA256:{digest}"
        except Exception:  # noqa: BLE001
            pass
    keygen = shutil.which("ssh-keygen")
    if keygen:
        proc = subprocess.run(
            [keygen, "-lf", str(pub_path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode == 0:
            tokens = proc.stdout.strip().split()
            if len(tokens) >= 2:
                return tokens[1]
    return ""


def _install_command(pub_line: str) -> str:
    quoted = shlex.quote(pub_line)
    return (
        "mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
        f"grep -qxF {quoted} ~/.ssh/authorized_keys 2>/dev/null || "
        f"printf '%s\\n' {quoted} >> ~/.ssh/authorized_keys && "
        "chmod 600 ~/.ssh/authorized_keys"
    )


def _find_public_key(ssh_root: Path) -> Path | None:
    for stem in _KEY_CANDIDATES:
        pub = ssh_root / f"{stem}.pub"
        if pub.is_file():
            return pub
    return None


def read_or_create_ssh_key(
    ssh_dir: Path | str | None = None, *, create: bool = False
) -> dict[str, Any]:
    ssh_root = ssh_dir_path(ssh_dir)
    ssh_available = shutil.which("ssh") is not None
    keygen_bin = shutil.which("ssh-keygen")
    keygen_available = keygen_bin is not None

    pub_path = _find_public_key(ssh_root)
    if pub_path is None and create:
        if not keygen_bin:
            raise RuntimeError("ssh-keygen is not installed in this environment")
        _ensure_ssh_dir(ssh_root)
        priv_path = ssh_root / "id_ed25519"
        pub_path = ssh_root / "id_ed25519.pub"
        if not priv_path.exists():
            proc = subprocess.run(
                [keygen_bin, "-t", "ed25519", "-N", "", "-C", "openscidesk", "-f", str(priv_path)],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip() or "ssh-keygen failed"
                raise RuntimeError(detail)
        elif not pub_path.exists():
            proc = subprocess.run(
                [keygen_bin, "-y", "-f", str(priv_path)],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                raise RuntimeError("Could not derive public key from existing private key")
            pub_path.write_text(proc.stdout.strip() + "\n", encoding="utf-8")
        if priv_path.exists():
            _chmod_best_effort(priv_path, 0o600)
        if pub_path.exists():
            _chmod_best_effort(pub_path, 0o644)

    if pub_path is None or not pub_path.is_file():
        return {
            "has_key": False,
            "key_path": None,
            "public_key": None,
            "fingerprint": None,
            "install_command": None,
            "ssh_available": ssh_available,
            "keygen_available": keygen_available,
        }

    pub_line = " ".join(pub_path.read_text("utf-8", errors="replace").strip().splitlines())
    if not pub_line:
        return {
            "has_key": False,
            "key_path": None,
            "public_key": None,
            "fingerprint": None,
            "install_command": None,
            "ssh_available": ssh_available,
            "keygen_available": keygen_available,
        }
    return {
        "has_key": True,
        "key_path": str(pub_path.with_suffix("")),
        "public_key": pub_line,
        "fingerprint": _pubkey_fingerprint(pub_path, pub_line),
        "install_command": _install_command(pub_line),
        "ssh_available": ssh_available,
        "keygen_available": keygen_available,
    }


def upsert_ssh_host(
    *,
    alias: Any,
    hostname: Any,
    user: Any,
    port: Any = 22,
    identity_file: Any = "",
    proxy_jump: Any = "",
    ssh_dir: Path | str | None = None,
) -> dict[str, Any]:
    clean_alias = validate_alias(alias)
    clean_host = validate_hostname(hostname)
    clean_user = validate_user(user)
    clean_port = validate_port(port)
    clean_identity = validate_identity_file(identity_file)
    clean_jump = validate_proxy_jump(proxy_jump)

    ssh_root = _ensure_ssh_dir(ssh_dir_path(ssh_dir))
    config_path = ssh_root / "config"
    existing_text = config_path.read_text("utf-8", errors="replace") if config_path.is_file() else ""

    stripped_unmanaged = _strip_managed_blocks(existing_text)
    if stripped_unmanaged.strip():
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=str(ssh_root), delete=False
        ) as tmp:
            tmp.write(stripped_unmanaged)
            probe_cfg = Path(tmp.name)
        try:
            unmanaged = {row["alias"] for row in discover_ssh_hosts(probe_cfg)}
        finally:
            probe_cfg.unlink(missing_ok=True)
        if clean_alias in unmanaged:
            raise ValueError(
                f"SSH server '{clean_alias}' already exists in manual ~/.ssh/config; choose a different name."
            )

    cleaned_text, _ = _remove_managed_block(existing_text, clean_alias)
    block_lines = [
        f"{_MANAGED_BEGIN}{clean_alias}",
        f"Host {clean_alias}",
        f"  HostName {clean_host}",
        f"  User {clean_user}",
        f"  Port {clean_port}",
    ]
    if clean_identity:
        block_lines.append(f"  IdentityFile {clean_identity}")
    if clean_jump:
        block_lines.append(f"  ProxyJump {clean_jump}")
    block_lines.extend(
        [
            "  ServerAliveInterval 60",
            "  ServerAliveCountMax 3",
            f"{_MANAGED_END}{clean_alias}",
        ]
    )
    prefix = (cleaned_text.rstrip() + "\n\n") if cleaned_text.strip() else ""
    _atomic_write_config(config_path, prefix + "\n".join(block_lines) + "\n")

    return {
        "alias": clean_alias,
        "provider": f"ssh:{clean_alias}",
        "hostname": clean_host,
        "user": clean_user,
        "port": clean_port,
        "proxy_jump": clean_jump or None,
        "managed": True,
    }


def remove_managed_ssh_host(alias: Any, *, ssh_dir: Path | str | None = None) -> bool:
    clean_alias = validate_alias(alias)
    config_path = ssh_dir_path(ssh_dir) / "config"
    if not config_path.is_file():
        return False
    existing_text = config_path.read_text("utf-8", errors="replace")
    new_text, removed = _remove_managed_block(existing_text, clean_alias)
    if not removed:
        return False
    _atomic_write_config(config_path, new_text)
    return True


_PROBE_SCRIPT = """
echo "OSD_OK"
echo "OS=$(uname -snm 2>/dev/null || echo unknown)"
echo "CPUS=$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 0)"
MEM_KB=$(awk '/^MemTotal:/ {print $2; exit}' /proc/meminfo 2>/dev/null || echo 0)
echo "MEM_MB=$((MEM_KB / 1024))"
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | sed 's/^/GPU=/' || true
fi
if command -v conda >/dev/null 2>&1; then
  conda env list 2>/dev/null | awk 'NF && $1 !~ /^#/ {print "ENV=" $1}' | head -n 12 || true
elif command -v micromamba >/dev/null 2>&1; then
  micromamba env list 2>/dev/null | awk 'NF && $1 !~ /^#/ && $1 !~ /^-+$/ && $1 != "Name" {print "ENV=" $1}' | head -n 12 || true
fi
""".strip()


def _classify_ssh_failure(stderr: str) -> tuple[str, str, str]:
    lower = stderr.lower()
    if "permission denied" in lower or "publickey" in lower or "authentication fail" in lower:
        return (
            "auth_failed",
            "这台服务器还没有放行本机公钥。请复制上方“一键授权命令”，在服务器终端粘贴执行一次后再点“测试连接”。",
            "The server rejected key authentication. Copy the authorization command, run it once on the server, then click Test Connection.",
        )
    if "could not resolve hostname" in lower or "name or service not known" in lower:
        return (
            "dns_failed",
            "找不到这个主机地址，请检查 IP 或域名有没有填错，以及网络或 VPN 是否连通。",
            "Could not resolve hostname. Check the host address and network or VPN connection.",
        )
    if (
        "connection timed out" in lower
        or "operation timed out" in lower
        or "connection refused" in lower
        or "no route to host" in lower
    ):
        return (
            "host_unreachable",
            "连不上服务器。请检查 IP、SSH 端口，确认服务器已开机且需要时已连接 VPN 或校园网。",
            "Could not reach the host. Verify the IP, SSH port, firewall rules, and VPN if required.",
        )
    return (
        "unknown",
        "连接未通过，请查看上方报错信息并核对主机地址、用户名、端口与授权状态。",
        "SSH connection failed. Check the error message above, host details, and key authorization.",
    )


def _format_gpu_summary(gpu_names: list[str]) -> tuple[str | None, int]:
    cleaned = [name.strip() for name in gpu_names if name.strip()]
    if not cleaned:
        return None, 0
    count = len(cleaned)
    return f"{count}× {cleaned[0]}", count


def test_ssh_host(
    alias: Any,
    *,
    ssh_dir: Path | str | None = None,
    data_dir: Path | str | None = None,
    store: Any = None,
    timeout: int = 15,
) -> dict[str, Any]:
    from openai4s.compute import registry

    clean_alias = validate_alias(alias)
    ssh_root = ssh_dir_path(ssh_dir)
    config_path = ssh_root / "config"
    configured_aliases = {row["alias"] for row in discover_ssh_hosts(config_path)}
    registered = (
        registry.get_host(clean_alias, Path(data_dir)) is not None
        if data_dir is not None
        else False
    )
    if clean_alias not in configured_aliases and not registered:
        raise ValueError(f"Unknown SSH server '{clean_alias}'. Save the server first.")

    ssh_bin = shutil.which("ssh")
    if not ssh_bin:
        return {
            "ok": False,
            "alias": clean_alias,
            "error_code": "ssh_missing",
            "error": "ssh executable not found",
            "hint_zh": "当前运行环境缺少 ssh 客户端，请更新安装包或安装 openssh-client。",
            "hint_en": "OpenSSH client (`ssh`) is missing from this runtime.",
        }

    cmd = [ssh_bin]
    if ssh_dir is not None:
        cmd.extend(["-F", str(config_path)])
    cmd.extend(
        [
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=8",
            "-o",
            "StrictHostKeyChecking=accept-new",
            clean_alias,
            _PROBE_SCRIPT,
        ]
    )

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "alias": clean_alias,
            "error_code": "timeout",
            "error": f"SSH connection timed out after {timeout}s",
            "hint_zh": "连接超时。请确认主机地址和端口可达，或按需连接 VPN 后重试。",
            "hint_en": "Connection timed out. Check host reachability, port, and VPN connection.",
        }

    if proc.returncode != 0 or "OSD_OK" not in proc.stdout:
        detail = (proc.stderr or proc.stdout).strip() or f"ssh exited with status {proc.returncode}"
        code, hint_zh, hint_en = _classify_ssh_failure(detail)
        return {
            "ok": False,
            "alias": clean_alias,
            "error_code": code,
            "error": detail,
            "hint_zh": hint_zh,
            "hint_en": hint_en,
        }

    os_label = ""
    cpus = 0
    mem_mb = 0
    gpu_names: list[str] = []
    envs: list[str] = []
    for line in proc.stdout.splitlines():
        if line.startswith("OS="):
            os_label = line[3:].strip()
        elif line.startswith("CPUS="):
            try:
                cpus = max(0, int(line[5:].strip()))
            except ValueError:
                pass
        elif line.startswith("MEM_MB="):
            try:
                mem_mb = max(0, int(line[7:].strip()))
            except ValueError:
                pass
        elif line.startswith("GPU="):
            gpu_names.append(line[4:].strip())
        elif line.startswith("ENV="):
            env_name = line[4:].strip()
            if env_name and env_name not in envs:
                envs.append(env_name)

    gpus_summary, gpu_count = _format_gpu_summary(gpu_names)
    if data_dir is not None:
        registry.add_host(
            clean_alias,
            gpus=gpus_summary,
            gpu_count=gpu_count,
            data_dir=Path(data_dir),
        )

    if store is not None:
        provider = f"ssh:{clean_alias}"
        existing = compute_details(store, provider)
        changes: dict[str, Any] = {}
        if not (existing.get("memory_md") or "").strip():
            lines = ["## Resources"]
            if os_label:
                lines.append(f"os: {os_label}")
            if cpus > 0:
                lines.append(f"cpus: {cpus}")
            if mem_mb > 0:
                lines.append(f"mem_mb: {mem_mb}")
            lines.append(f"gpus: {gpu_count}")
            changes["memory_md"] = "\n".join(lines)
        if envs and not existing.get("environments"):
            changes["environments"] = envs
        if changes:
            _save_runbook(store, provider, "update", changes)

    return {
        "ok": True,
        "alias": clean_alias,
        "os": os_label or None,
        "cpus": cpus,
        "mem_mb": mem_mb,
        "gpus": gpus_summary,
        "gpu_count": gpu_count,
        "environments": envs,
    }
