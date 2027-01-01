"""OpenSciDesk SSH and BioNeMo HTTP routes."""

from __future__ import annotations

import inspect
import os
import platform
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openscidesk.osd import compute_states as registry
from openscidesk.osd import compute_states as team_policy
from openscidesk.osd.accelerators import LocalAcceleratorService
from openscidesk.osd.egress_sync import EgressBlocked
from openscidesk.osd.errors import OsdError

from .bionemo_nim import BioNemoNimClient, NimError, catalog
from .host_runbook import (
    _save_runbook,
    compute_details,
    delete_runbook,
    discover_ssh_hosts,
    list_runbooks,
)
from .ssh_setup import (
    managed_aliases,
    read_or_create_ssh_key,
    remove_managed_ssh_host,
    test_ssh_host,
    upsert_ssh_host,
    validate_alias,
)

_KEY = "NVIDIA_API_KEY"
_SCOPE = "bionemo"
_SSH_HOST_WRITE_LOCK = threading.Lock()
_REMOTE_COMPUTE_CACHE: dict[str, Any] = {}


class SecretBrokerError(RuntimeError):
    """Raised when the credential store is unavailable or rejects a secret."""


class ArtifactOperationError(RuntimeError):
    """Raised when registering a compute artifact fails."""


class _SessionNotFoundError(FileNotFoundError):
    """Raised when an explicit session_id cannot be resolved."""


@dataclass(frozen=True, slots=True)
class PromotionTarget:
    """Minimal artifact promotion target accepted by ``OsdRunner.artifacts``."""

    root_frame_id: str
    project_id: str
    workspace: Path

    @property
    def session_id(self) -> str:
        return self.root_frame_id


def _accepts_scope(fn: Any) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "scope" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _get_secret_setting(store: Any, key: str, *, scope: str | None = None) -> str:
    getter = getattr(store, "get_secret_setting", None)
    if not callable(getter):
        return ""
    try:
        val = getter(key, scope=scope) if (scope is not None and _accepts_scope(getter)) else getter(key)
    except OsdError as exc:
        raise SecretBrokerError(exc.message) from exc
    return str(val or "")


def _set_secret_setting(
    store: Any, key: str, value: str, *, scope: str | None = None
) -> None:
    setter = getattr(store, "set_secret_setting", None)
    if not callable(setter):
        raise SecretBrokerError("NVIDIA credential store is unavailable")
    try:
        if scope is not None and _accepts_scope(setter):
            setter(key, value, scope=scope)
        else:
            setter(key, value)
    except OsdError as exc:
        raise SecretBrokerError(exc.message) from exc
_ROUTES = {
    ("GET", "/local-host"),
    ("GET", "/ssh-key"),
    ("POST", "/ssh-key"),
    ("GET", "/ssh-hosts"),
    ("POST", "/ssh-hosts"),
    ("POST", "/ssh-hosts/test"),
    ("POST", "/ssh-bootstrap"),
    ("POST", "/ssh-probe"),
    ("GET", "/env-presets"),
    ("POST", "/env-presets/plan"),
    ("DELETE", "/ssh-hosts"),
    ("GET", "/runbook"),
    ("PUT", "/runbook"),
    ("GET", "/bionemo/catalog"),
    ("PUT", "/bionemo/key"),
    ("POST", "/bionemo/invoke"),
}
_RUNBOOK_FIELDS = {
    "memory_md",
    "environments",
    "data_roots",
    "scheduler",
    "remote_residency_threshold_mb",
}


def _api_key(store) -> tuple[str, str | None]:
    injected = os.environ.get(_KEY, "").strip()
    if injected:
        return injected, "environment"
    saved = _get_secret_setting(store, _KEY, scope=_SCOPE)
    return saved, "secret_store" if saved else None


def _status(key: str, source: str | None) -> dict:
    return {
        "configured": bool(key),
        "has_api_key": bool(key),
        "masked": "********" if key else None,
        "source": source,
    }


def _clear_ssh_probe_cache(alias: str) -> None:
    _REMOTE_COMPUTE_CACHE.pop(alias, None)


def _ssh_hosts(store, cfg=None) -> dict:
    runbooks = list_runbooks(store)
    by_provider = {row["provider"]: row for row in runbooks}
    reg_hosts = (
        registry.list_hosts(Path(cfg.data_dir))
        if cfg is not None and getattr(cfg, "data_dir", None)
        else {}
    )
    managed = managed_aliases()
    hosts = discover_ssh_hosts()
    known = {host["provider"] for host in hosts}
    for host in hosts:
        alias = host["alias"]
        reg_row = reg_hosts.get(alias) or {}
        host["runbook"] = by_provider.get(host["provider"])
        host["managed"] = alias in managed
        host["registered"] = alias in reg_hosts
        if reg_row.get("gpus"):
            host["gpus"] = reg_row["gpus"]
        if reg_row.get("gpu_count") is not None:
            host["gpu_count"] = reg_row.get("gpu_count", 0)
    extra_aliases = {row["provider"][4:] for row in runbooks} | set(reg_hosts)
    for alias in sorted(extra_aliases):
        provider = f"ssh:{alias}"
        if provider not in known:
            reg_row = reg_hosts.get(alias) or {}
            hosts.append(
                {
                    "alias": alias,
                    "provider": provider,
                    "runbook": by_provider.get(provider),
                    "managed": alias in managed,
                    "registered": alias in reg_hosts,
                    "gpus": reg_row.get("gpus"),
                    "gpu_count": reg_row.get("gpu_count", 0),
                }
            )
    return {"hosts": hosts, "runbooks": runbooks}


def _invoke(body, cfg, store, runner) -> dict:
    key, _ = _api_key(store)
    if not key:
        raise ValueError("NVIDIA_API_KEY is not configured")
    session = body.get("session_id")
    workspace = Path(cfg.artifacts_dir)
    target = None
    if session is not None:
        if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", session):
            raise ValueError("invalid session_id")
        frame = store.get_frame(session)
        if frame is None or frame.get("root_frame_id") not in (None, session):
            raise _SessionNotFoundError("session")
        workspace = Path(runner.active_workspace_for(session)).resolve()
        target = PromotionTarget(
            session, frame.get("project_id") or "default", workspace
        )

    client = BioNemoNimClient(key)
    model = body.get("model", body.get("capability"))
    request_id = body.get("request_id", body.get("requestId"))
    max_polls = body.get("max_polls", 1 if request_id is not None else 0)
    if request_id is not None:
        result = client.poll(model, request_id, workspace, max_polls=max_polls)
    else:
        result = client.invoke(
            model,
            body.get("inputs", body.get("payload", {})),
            workspace,
            max_polls=max_polls,
        )

    if target is not None:
        for artifact in result["artifacts"]:
            registered = runner.artifacts.register_file(
                target,
                workspace / artifact["path"],
                None,
                runner.hub.emitter(session),
                expected_checksum=artifact["sha256"],
            )
            if registered is None:
                raise OSError("could not register BioNeMo artifact")
            artifact.update(
                {
                    key: registered[key]
                    for key in ("artifact_id", "version_id", "filename")
                }
            )
    return result


def _memory_metrics() -> dict:
    meminfo: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, _, rest = line.partition(":")
            parts = rest.strip().split()
            if parts and parts[0].isdigit():
                meminfo[key] = int(parts[0]) * 1024
    except OSError:
        meminfo = {}
    total = meminfo.get("MemTotal")
    avail = meminfo.get("MemAvailable")
    if avail is None and "MemFree" in meminfo:
        avail = (
            meminfo.get("MemFree", 0)
            + meminfo.get("Buffers", 0)
            + meminfo.get("Cached", 0)
        )
    if total is None:
        try:
            page = os.sysconf("SC_PAGE_SIZE")
            pages = os.sysconf("SC_PHYS_PAGES")
            total = page * pages
        except (ValueError, OSError, AttributeError):
            total = None
    if total is None or total <= 0:
        return {"total_gb": None, "used_gb": None, "available_gb": None, "used_pct": None}
    used = max(0, total - avail) if avail is not None else None
    return {
        "total_gb": round(total / 1e9, 1),
        "used_gb": round(used / 1e9, 1) if used is not None else None,
        "available_gb": round(avail / 1e9, 1) if avail is not None else None,
        "used_pct": round(min(100.0, max(0.0, used / total * 100.0)), 1)
        if used is not None
        else None,
    }


def _active_kernel_count(runner) -> int:
    sessions = getattr(runner, "_sessions", None)
    if not isinstance(sessions, dict):
        return 0
    count = 0
    for st in list(sessions.values()):
        kernels = getattr(st, "kernels", None)
        slots = getattr(kernels, "_slots", None)
        if not isinstance(slots, dict):
            continue
        for slot in list(slots.values()):
            kernel = getattr(slot, "kernel", None)
            if kernel is not None and (not hasattr(kernel, "is_alive") or kernel.is_alive()):
                count += 1
    return count


def _local_host(cfg, runner) -> dict:
    release = platform.release().split("-", 1)[0]
    os_label = f"{platform.system()} {release} ({platform.machine()})".strip()
    cores = os.cpu_count() or 1
    load_1m = load_5m = load_15m = None
    try:
        l1, l5, l15 = os.getloadavg()
        load_1m, load_5m, load_15m = round(l1, 2), round(l5, 2), round(l15, 2)
    except (AttributeError, OSError):
        pass

    data_dir = Path(getattr(cfg, "data_dir", "/"))
    disk_target = data_dir if data_dir.exists() else Path("/")
    usage = shutil.disk_usage(disk_target)
    disk = {
        "total_gb": round(usage.total / 1e9, 1),
        "used_gb": round(usage.used / 1e9, 1),
        "free_gb": round(usage.free / 1e9, 1),
        "used_pct": round(usage.used / usage.total * 100.0, 1)
        if usage.total > 0
        else 0.0,
    }

    raw_gpu = LocalAcceleratorService(
        which=shutil.which, run=subprocess.run
    ).legacy_web_status()
    gpu = {
        "available": bool(raw_gpu.get("available")),
        "name": raw_gpu.get("gpu_name"),
        "count": int(raw_gpu.get("gpu_count") or 0),
    }

    bwrap = shutil.which("bwrap")
    environments: list[dict[str, Any]] = []

    return {
        "os_label": os_label,
        "python_version": platform.python_version(),
        "cpu": {
            "cores": cores,
            "load_1m": load_1m,
            "load_5m": load_5m,
            "load_15m": load_15m,
        },
        "memory": _memory_metrics(),
        "disk": disk,
        "gpu": gpu,
        "sandbox": {
            "backend": "bubblewrap" if bwrap else "none",
            "available": bool(bwrap),
        },
        "active_kernels": _active_kernel_count(runner),
        "environments": environments,
    }


def handle(handler, method, rest, query, cfg, store, runner) -> bool:
    if (method, rest) not in _ROUTES:
        return False
    if not team_policy.may_change_instance_config(handler):
        handler._json({"error": "admin only", "code": "admin_only"}, 403)
        return True
    try:
        if rest == "/local-host":
            result = _local_host(cfg, runner)
        elif rest == "/ssh-key":
            identity_file = (
                (query.get("identity_file") or [None])[0] if method == "GET" else None
            )
            result = read_or_create_ssh_key(
                create=(method == "POST"),
                identity_file=identity_file,
            )
        elif rest == "/ssh-hosts" and method == "GET":
            result = _ssh_hosts(store, cfg)
        elif rest == "/ssh-hosts" and method == "POST":
            body = handler._body()
            with _SSH_HOST_WRITE_LOCK:
                entry = upsert_ssh_host(
                    alias=body.get("alias"),
                    hostname=body.get("hostname"),
                    user=body.get("user"),
                    port=body.get("port", 22),
                    identity_file=body.get("identity_file", ""),
                    proxy_jump=body.get("proxy_jump", ""),
                )
                alias = entry["alias"]
                try:
                    test_result = (
                        test_ssh_host(alias, data_dir=Path(cfg.data_dir), store=store)
                        if body.get("test", True)
                        else None
                    )
                finally:
                    _clear_ssh_probe_cache(alias)
                hosts_payload = _ssh_hosts(store, cfg)
            result = {
                "ok": True,
                "host": entry,
                "test": test_result,
                "hosts": hosts_payload["hosts"],
                "runbooks": hosts_payload["runbooks"],
            }
        elif rest == "/ssh-hosts" and method == "DELETE":
            raw_alias = (query.get("alias") or [None])[0]
            if not raw_alias:
                raw_alias = handler._body().get("alias")
            alias = validate_alias(raw_alias)
            # A probe writes the registry and runbook. Wait for in-flight
            # probes before removing those records.
            with _SSH_HOST_WRITE_LOCK:
                removed_cfg = remove_managed_ssh_host(alias)
                removed_reg = registry.remove_host(alias, Path(cfg.data_dir))
                removed_runbook = delete_runbook(store, f"ssh:{alias}")
                _clear_ssh_probe_cache(alias)
                hosts_payload = _ssh_hosts(store, cfg)
            result = {
                "ok": True,
                "alias": alias,
                "removed_config": removed_cfg,
                "removed_registry": removed_reg,
                "removed_runbook": removed_runbook,
                "hosts": hosts_payload["hosts"],
                "runbooks": hosts_payload["runbooks"],
            }
        elif rest == "/ssh-hosts/test":
            body = handler._body()
            alias = validate_alias(body.get("alias"))
            with _SSH_HOST_WRITE_LOCK:
                try:
                    probe = test_ssh_host(
                        alias, data_dir=Path(cfg.data_dir), store=store
                    )
                finally:
                    _clear_ssh_probe_cache(alias)
                hosts_payload = _ssh_hosts(store, cfg)
            result = {
                **probe,
                "hosts": hosts_payload["hosts"],
                "runbooks": hosts_payload["runbooks"],
            }
        elif rest == "/ssh-bootstrap":
            from .ssh_bootstrap import deploy_ssh_key_with_onetime_password

            body = handler._body()
            alias = validate_alias(body.get("alias"))
            with _SSH_HOST_WRITE_LOCK:
                try:
                    deployed = deploy_ssh_key_with_onetime_password(
                        alias=alias,
                        hostname=body.get("hostname"),
                        user=body.get("user"),
                        password=body.get("password"),
                        port=body.get("port", 22),
                        proxy_jump=body.get("proxy_jump", ""),
                    )
                finally:
                    _clear_ssh_probe_cache(alias)
                hosts_payload = _ssh_hosts(store, cfg)
            result = {
                **deployed,
                "hosts": hosts_payload["hosts"],
                "runbooks": hosts_payload["runbooks"],
            }
        elif rest == "/ssh-probe":
            from .ssh_bootstrap import probe_remote_research_env

            body = handler._body()
            alias = validate_alias(body.get("alias"))
            result = probe_remote_research_env(alias)
        elif rest == "/env-presets":
            from .mirror_presets import list_mirrors, list_presets

            raw_mirror = (query.get("mirror") or ["tsinghua"])[0] or "tsinghua"
            result = {
                "mirror": raw_mirror,
                "presets": list_presets(mirror=raw_mirror),
                "mirrors": list_mirrors(),
            }
        elif rest == "/env-presets/plan":
            from openscidesk.osd.conda import discover_conda_exe
            from .mirror_presets import build_preset_install_plan

            body = handler._body()
            conda_exe, _flavor = discover_conda_exe(getattr(cfg, "data_dir", None))
            uv_exe = shutil.which("uv")
            include_r = body.get("include_r", False)
            if not isinstance(include_r, bool):
                raise ValueError("include_r must be a boolean")
            result = build_preset_install_plan(
                body.get("preset_id"),
                mirror=body.get("mirror") or "tsinghua",
                data_dir=getattr(cfg, "data_dir", None),
                conda_exe=conda_exe,
                uv_exe=uv_exe,
                include_r=include_r,
            )
        elif rest == "/runbook":
            values = query.get("provider") or [None]
            provider = values[0] if isinstance(values, list) else values
            if method == "GET":
                result = compute_details(store, provider)
            else:
                body = handler._body()
                result = _save_runbook(
                    store,
                    provider or body.get("provider"),
                    body.get("mode", "update"),
                    {key: body[key] for key in _RUNBOOK_FIELDS if key in body},
                )
        elif rest == "/bionemo/catalog":
            try:
                status = _status(*_api_key(store))
            except SecretBrokerError:
                status = _status("", None)
            capabilities = catalog()
            models = [{**item, "input_schema": item["schema"]} for item in capabilities]
            result = {
                "capabilities": capabilities,
                "models": models,
                "key_status": status,
            }
        elif rest == "/bionemo/key":
            key = handler._body().get("api_key")
            if not isinstance(key, str) or not re.fullmatch(r"[!-~]*", key.strip()):
                raise ValueError("api_key must be a string without whitespace")
            _set_secret_setting(store, _KEY, key.strip(), scope=_SCOPE)
            status = _status(*_api_key(store))
            result = {**status, "key_status": status}
        else:
            result = _invoke(handler._body(), cfg, store, runner)
    except ValueError as exc:
        handler._json({"error": str(exc)}, 400)
    except _SessionNotFoundError:
        handler._json({"error": "session not found", "code": "session_not_found"}, 404)
    except FileNotFoundError as exc:
        missing = str(getattr(exc, "filename", "") or "")
        if (
            rest.startswith("/ssh")
            or missing in {"ssh", "ssh-keygen"}
            or "ssh" in str(exc).lower()
        ):
            handler._json(
                {
                    "error": f"SSH executable unavailable: {missing or exc}",
                    "code": "ssh_unavailable",
                },
                503,
            )
        else:
            handler._json(
                {"error": str(exc) or "resource not found", "code": "not_found"}, 404
            )
    except SecretBrokerError:
        handler._json({"error": "NVIDIA credential store is unavailable"}, 503)
    except EgressBlocked:
        handler._json({"error": "NVIDIA endpoint is blocked by the egress policy"}, 403)
    except OsdError as exc:
        payload = {"error": exc.message}
        if exc.error_code:
            payload["code"] = exc.error_code
        handler._json(payload, exc.code)
    except NimError as exc:
        status = 429 if exc.status == 429 else 502
        handler._json({"error": str(exc), "code": "bionemo_upstream_error"}, status)
    except subprocess.TimeoutExpired as exc:
        # str(exc) would repeat the whole remote command.
        handler._json(
            {"error": f"SSH connection timed out after {exc.timeout:g} seconds."}, 504
        )
    except (OSError, ArtifactOperationError, RuntimeError) as exc:
        handler._json({"error": str(exc) or "compute data could not be read or written"}, 500)
    else:
        handler._json(result, 202 if result.get("status") == "pending" else 200)
    return True
