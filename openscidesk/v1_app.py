"""openscidesk/v1_app.py - Top-level zero-``openai4s`` composition root for v1.0.

Wires ``DataDirLock``, ``StoreDB`` (``openscidesk.db``), all eight concrete
``openscidesk.runtime`` implementations, full Stage 1 deterministic pre-gates
(``gates`` + ``lookups`` + ``tokens``), and pluggable Stage 2 review into
``openscidesk.api.app.create_app(...)``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import signal
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from openscidesk import __version__
from openscidesk import chatgpt_plan_auth as _plan_auth
from openscidesk.api.app import (
    create_app,
    emit_launch_credentials,
    remove_server_json,
    run_server,
    write_server_json,
)
from openscidesk.api.context import Stage1ReviewerFn, Stage2ReviewerFn
from openscidesk.api.http_util import is_local_base_url
from openscidesk.api.routes.system import _FALLBACK_PROVIDER_PRESETS
from openscidesk.api.security import SecurityConfig
from openscidesk.control.events import Binding
from openscidesk.control.tokens import render as render_tokens
from openscidesk.control.turns import _actual_cost, estimate_tokens
from openscidesk.osd.mount import mount_osd
from openscidesk.review.gates import GateFail, Reported, numbers, run_stage1
from openscidesk.review.lookups import OfflineCitationLookup, SqliteCitationCache, cited
from openscidesk.review.packet import (
    FigureBlock,
    ItemBlock,
    RunBlock,
    SourceBlock,
    TableBlock,
    build_packet,
)
from openscidesk.review.reviewer import ReviewerInvoke, run_model_review
from openscidesk.runtime.build import (
    RuntimeConfig,
    build_runtime,
    close_runtime,
    loopback_origins_for_providers,
)
from openscidesk.runtime.credentials import FileCredentialStore
from openscidesk.runtime.egress import (
    EgressClient,
    format_origin,
    parse_loopback_origin,
)
from openscidesk.runtime.host import LocalHost
from openscidesk.runtime.kernel.manager import KernelLostError
from openscidesk.runtime.llm.chatgpt_plan import (
    PLAN_BASE,
    PLAN_MESSAGES,
    PLAN_PROVIDER,
    PlanAccessError,
    clear_plan_catalog,
    local_plan_status,
    plan_catalog_full_async,
    plan_token,
)
from openscidesk.runtime.llm.client import (
    LlmClientError,
    MultiProviderLlm,
    ProviderConfig,
)
from openscidesk.runtime.llm.discovery import probe_provider_models
from openscidesk.runtime.llm.providers import ProviderKind
from openscidesk.runtime.ports import (
    EFFORT_LEVELS,
    SPEED_TIERS,
    CellEvent,
    CellHost,
    CredentialPort,
    EgressPort,
    HostPort,
    KernelPort,
    LlmPort,
    LlmRequest,
    Runtime,
    SandboxSpec,
    VarInfo,
)
from openscidesk.store import (
    DEFAULT_DB_FILENAME,
    DataDirLock,
    InstanceLockedError,
    StoreDB,
)

__all__ = [
    "build_v1_app",
    "emit_launch_credentials",
    "main",
    "make_stage1_reviewer",
    "make_stage2_reviewer",
    "mount_frontend",
    "remove_server_json",
    "resolve_provider_setup",
    "write_server_json",
]

_NO_VALUE_RE = re.compile(r"\[no value:\s*([a-z][a-z0-9_.]{0,79})\]")

_BUILTIN_PROVIDERS: tuple[tuple[str, ProviderKind, str, tuple[str, ...], tuple[str, ...], str, str, str], ...] = (
    (
        "anthropic",
        "anthropic",
        "https://api.anthropic.com",
        ("ANTHROPIC_API_KEY",),
        ("anthropic_api_key", "ANTHROPIC_API_KEY", "anthropic"),
        "ANTHROPIC_BASE_URL",
        "claude-sonnet-4-6",
        "claude-haiku-4-5",
    ),
    (
        "openai",
        "openai_responses",
        "https://api.openai.com",
        ("OPENAI_API_KEY",),
        ("openai_api_key", "OPENAI_API_KEY", "openai"),
        "OPENAI_BASE_URL",
        "gpt-5.4",
        "gpt-5-mini",
    ),
    (
        "gemini",
        "gemini",
        "https://generativelanguage.googleapis.com",
        ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        ("gemini_api_key", "GEMINI_API_KEY", "gemini", "google_api_key"),
        "GEMINI_BASE_URL",
        "gemini-2.5-pro",
        "gemini-2.5-flash",
    ),
)

_BUILTIN_DEFAULTS: dict[str, tuple[str, str]] = {
    **{
        name: (def_model, rev_model)
        for name, _kind, _url, _envs, _creds, _burl_env, def_model, rev_model in _BUILTIN_PROVIDERS
    },
    PLAN_PROVIDER: ("gpt-5.4", "gpt-5-mini"),
}


@dataclass(frozen=True)
class ResolvedProviderSetup:
    """Resolved provider map, default provider, default model, and reviewer model."""

    providers: dict[str, ProviderConfig]
    default_provider: str | None
    default_model: str
    reviewer_model: str | None


def _read_settings_map(store: StoreDB) -> dict[str, Any]:
    rows = store.fetchall("SELECT key, value FROM setting")
    out: dict[str, Any] = {}
    for r in rows:
        try:
            out[str(r["key"])] = json.loads(r["value"])
        except (ValueError, TypeError):
            continue
    return out


def _coerce_kind(raw: Any, default: ProviderKind = "openai_chat") -> ProviderKind:
    val = str(raw or "").strip().lower()
    if val in ("anthropic", "openai_responses", "openai_chat", "gemini", "chatgpt_plan"):
        return val  # type: ignore[return-value]
    if val == "codex_oauth":
        return "chatgpt_plan"
    if val in ("openai", "openai-compatible", "openai_compatible"):
        return "openai_chat"
    return default


def _infer_provider_for_model(
    model: str | None, providers: Mapping[str, ProviderConfig]
) -> str | None:
    if not model:
        return None
    if "/" in model:
        prefix = model.split("/", 1)[0]
        if prefix in providers:
            return prefix
        if prefix == "codex_oauth" and PLAN_PROVIDER in providers:
            return PLAN_PROVIDER
    for name, cfg in providers.items():
        if model in cfg.models:
            return name
    low = model.lower()
    if low.startswith("claude") and "anthropic" in providers:
        return "anthropic"
    if low.startswith("gemini") and "gemini" in providers:
        return "gemini"
    if low.startswith(("gpt-", "o1", "o3", "o4", "chatgpt")):
        if "openai" in providers:
            return "openai"
        if PLAN_PROVIDER in providers:
            return PLAN_PROVIDER
    return None


def resolve_provider_setup(
    *,
    store: StoreDB | None = None,
    credentials: CredentialPort | None = None,
    base_providers: Mapping[str, ProviderConfig] | None = None,
    base_default_provider: str | None = None,
    cli_model: str | None = None,
    cli_reviewer_model: str | None = None,
    environ: Mapping[str, str] | None = None,
    data_dir: Path | None = None,
) -> ResolvedProviderSetup:
    """Resolve providers, default model, and reviewer model from creds, settings, env, & CLI."""
    env = os.environ if environ is None else environ
    settings = _read_settings_map(store) if store is not None else {}
    llm_cfg = settings.get("llm") if isinstance(settings.get("llm"), dict) else {}

    cred_names: set[str] = set()
    if credentials is not None:
        try:
            cred_names = set(credentials.names())
        except Exception:
            cred_names = set()

    providers: dict[str, ProviderConfig] = dict(base_providers or {})

    # 1. Built-in cloud providers discovered from FileCredentialStore or environment variables.
    for (
        pname,
        pkind,
        default_url,
        env_keys,
        cred_aliases,
        base_url_env,
        _def_m,
        _rev_m,
    ) in _BUILTIN_PROVIDERS:
        if pname in providers:
            continue
        matched_cred = next((alias for alias in cred_aliases if alias in cred_names), None)
        env_key = next((env.get(ek, "").strip() for ek in env_keys if env.get(ek, "").strip()), "")
        if matched_cred is None and not env_key:
            continue
        base_url = env.get(base_url_env, "").strip() or default_url
        providers[pname] = ProviderConfig(
            name=pname,
            kind=pkind,
            base_url=base_url,
            api_key=env_key,
            credential_name=matched_cred,
        )

    # 1b. Auto-register ChatGPT plan provider when owner OAuth session is connected.
    if data_dir is not None and PLAN_PROVIDER not in providers:
        try:
            plan_state, _acct = local_plan_status(data_dir)
        except Exception:
            plan_state = "authorization_unavailable"
        if plan_state == "connected":
            providers[PLAN_PROVIDER] = ProviderConfig(
                name=PLAN_PROVIDER,
                kind="chatgpt_plan",
                base_url=PLAN_BASE,
                data_dir=data_dir,
            )

    # 2. Custom / override providers from setting table ("providers" or "llm.providers").
    raw_providers = settings.get("providers")
    if raw_providers is None:
        raw_providers = llm_cfg.get("providers")
    provider_entries: list[tuple[str, Mapping[str, Any]]] = []
    if isinstance(raw_providers, Mapping):
        for k, v in raw_providers.items():
            if isinstance(v, Mapping):
                provider_entries.append((str(k), v))
    elif isinstance(raw_providers, list):
        for item in raw_providers:
            if isinstance(item, Mapping) and item.get("name"):
                provider_entries.append((str(item["name"]), item))

    for pname, entry in provider_entries:
        existing = providers.get(pname)
        default_kind: ProviderKind = (
            "chatgpt_plan"
            if pname in (PLAN_PROVIDER, "codex_oauth")
            else (existing.kind if existing is not None else "openai_chat")
        )
        kind = _coerce_kind(entry.get("kind"), default=default_kind)
        base_url = str(
            entry.get("base_url")
            or (existing.base_url if existing else (PLAN_BASE if kind == "chatgpt_plan" else ""))
        ).strip()
        if not base_url:
            continue
        cred_name = entry.get("credential_name")
        if kind == "chatgpt_plan":
            cred_name = None
        elif cred_name is not None:
            cred_name = str(cred_name).strip() or None
        elif existing is not None and existing.credential_name:
            cred_name = existing.credential_name
        else:
            for cand in (f"{pname}_api_key", f"{pname.upper()}_API_KEY", pname):
                if cand in cred_names:
                    cred_name = cand
                    break
        models_raw = entry.get("models")
        models: tuple[str, ...] = (
            tuple(str(m) for m in models_raw if str(m).strip())
            if isinstance(models_raw, (list, tuple))
            else (existing.models if existing is not None else ())
        )
        headers_raw = entry.get("extra_headers")
        extra_headers: dict[str, str] = (
            {str(hk): str(hv) for hk, hv in headers_raw.items()}
            if isinstance(headers_raw, Mapping)
            else (dict(existing.extra_headers) if existing is not None else {})
        )
        providers[pname] = ProviderConfig(
            name=pname,
            kind=kind,
            base_url=base_url,
            api_key=existing.api_key if existing is not None else "",
            credential_name=cred_name,
            models=models,
            extra_headers=extra_headers,
            data_dir=(
                data_dir
                if kind == "chatgpt_plan" and data_dir is not None
                else (existing.data_dir if existing is not None else None)
            ),
        )

    # 3. Resolve default_model, default_provider, and reviewer_model.
    setting_default_model = (
        settings.get("default_model")
        or settings.get("model")
        or llm_cfg.get("default_model")
        or llm_cfg.get("model")
    )
    setting_reviewer_model = settings.get("reviewer_model") or llm_cfg.get("reviewer_model")
    setting_default_provider = settings.get("default_provider") or llm_cfg.get("default_provider")

    explicit_model = (
        str(cli_model).strip()
        if cli_model
        else (str(setting_default_model).strip() if setting_default_model else None)
    )
    explicit_reviewer = (
        str(cli_reviewer_model).strip()
        if cli_reviewer_model
        else (str(setting_reviewer_model).strip() if setting_reviewer_model else None)
    )

    default_provider: str | None = None
    if base_default_provider and base_default_provider in providers:
        default_provider = base_default_provider
    elif setting_default_provider and str(setting_default_provider) in providers:
        default_provider = str(setting_default_provider)
    elif (inferred := _infer_provider_for_model(explicit_model, providers)) is not None:
        default_provider = inferred
    elif providers:
        default_provider = next(iter(providers))

    if explicit_model:
        default_model = explicit_model
    elif default_provider is not None:
        pcfg = providers[default_provider]
        if pcfg.models:
            default_model = pcfg.models[0]
        elif default_provider in _BUILTIN_DEFAULTS:
            default_model = _BUILTIN_DEFAULTS[default_provider][0]
        else:
            default_model = f"{default_provider}/default"
    else:
        default_model = "default"

    if explicit_reviewer:
        reviewer_model: str | None = explicit_reviewer
    elif default_provider is not None:
        pcfg = providers[default_provider]
        if default_provider in _BUILTIN_DEFAULTS:
            reviewer_model = _BUILTIN_DEFAULTS[default_provider][1]
        elif pcfg.models:
            reviewer_model = pcfg.models[0]
        else:
            reviewer_model = default_model
    else:
        reviewer_model = None

    return ResolvedProviderSetup(
        providers=providers,
        default_provider=default_provider,
        default_model=default_model,
        reviewer_model=reviewer_model,
    )


class _LazyStartKernel:
    """Per-(session, lang) workspace-scoped kernel manager with crash recovery & epoch tracking."""

    def __init__(self, inner: KernelPort, workspace: Path) -> None:
        self._inner = inner
        self._default_workspace = str(workspace.resolve())
        self._configs: dict[str, tuple[Literal["python", "r"], str]] = {}
        self._started: dict[str, tuple[Literal["python", "r"], str]] = {}
        self._epochs: dict[str, int] = {}
        self._lock = asyncio.Lock()

    def supports_lang(self, lang: str) -> bool:
        if lang == "python":
            return True
        if lang == "r":
            return getattr(self._inner, "_r_driver", None) is not None
        return False

    def configure_kernel(
        self, kernel_id: str, *, lang: Literal["python", "r"], cwd: str
    ) -> None:
        self._configs[kernel_id] = (lang, str(Path(cwd).resolve()))

    def epoch_of(self, kernel_id: str) -> int:
        return self._epochs.get(kernel_id, 0)

    def _is_inner_dead(self, kernel_id: str) -> bool:
        sessions = getattr(self._inner, "_sessions", None)
        if isinstance(sessions, dict):
            sess = sessions.get(kernel_id)
            if sess is not None and (
                getattr(sess, "lost", False)
                or getattr(getattr(sess, "proc", None), "returncode", None) is not None
            ):
                return True
        return False

    def _mark_lost_and_bump_epoch(self, kernel_id: str) -> int:
        self._started.pop(kernel_id, None)
        epoch = self._epochs.get(kernel_id, 0) + 1
        self._epochs[kernel_id] = epoch
        return epoch

    async def _ensure_started(
        self,
        kernel_id: str,
        lang: Literal["python", "r"] | None = None,
        cwd: str | None = None,
    ) -> None:
        cfg_lang, cfg_cwd = self._configs.get(
            kernel_id, ("python", self._default_workspace)
        )
        target_lang: Literal["python", "r"] = lang or cfg_lang
        target_cwd = str(Path(cwd).resolve()) if cwd else cfg_cwd
        async with self._lock:
            cur = self._started.get(kernel_id)
            if cur is not None:
                if self._is_inner_dead(kernel_id):
                    self._mark_lost_and_bump_epoch(kernel_id)
                elif cur == (target_lang, target_cwd):
                    return
                else:
                    await self._inner.stop(kernel_id)
                    self._started.pop(kernel_id, None)
            env = {
                "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                "HOME": target_cwd,
                "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
                "PYTHONUNBUFFERED": "1",
            }
            await self._inner.start(
                kernel_id,
                target_lang,
                sys.executable,
                SandboxSpec(rw=(target_cwd,), network="none", env=env),
            )
            self._started[kernel_id] = (target_lang, target_cwd)

    async def restart(
        self,
        kernel_id: str,
        *,
        lang: Literal["python", "r"] | None = None,
        cwd: str | None = None,
    ) -> int:
        if lang is not None or cwd is not None:
            prev_lang, prev_cwd = self._configs.get(
                kernel_id, ("python", self._default_workspace)
            )
            self._configs[kernel_id] = (
                lang or prev_lang,
                str(Path(cwd).resolve()) if cwd else prev_cwd,
            )
        async with self._lock:
            self._started.pop(kernel_id, None)
            await self._inner.stop(kernel_id)
            epoch = self._epochs.get(kernel_id, 0) + 1
            self._epochs[kernel_id] = epoch
        await self._ensure_started(kernel_id)
        return epoch

    async def start(
        self,
        kernel_id: str,
        lang: Literal["python", "r"],
        env: str,
        sandbox: SandboxSpec,
    ) -> None:
        cwd = sandbox.rw[0] if sandbox.rw else self._default_workspace
        await self._inner.start(kernel_id, lang, env, sandbox)
        self._configs[kernel_id] = (lang, cwd)
        self._started[kernel_id] = (lang, cwd)

    async def execute(
        self,
        kernel_id: str,
        run_id: str,
        code: str,
        timeout_s: float,
        host: CellHost,
    ) -> AsyncIterator[CellEvent]:
        await self._ensure_started(kernel_id)
        yielded = False
        try:
            async for ev in self._inner.execute(kernel_id, run_id, code, timeout_s, host):
                yielded = True
                # N-P1-5: NEVER inspect ev.error text for "lost"; check explicit dead state only.
                if ev.kind == "done" and self._is_inner_dead(kernel_id):
                    self._mark_lost_and_bump_epoch(kernel_id)
                yield ev
        except KernelLostError:
            self._mark_lost_and_bump_epoch(kernel_id)
            if yielded:
                raise
            await self._ensure_started(kernel_id)
            async for ev in self._inner.execute(kernel_id, run_id, code, timeout_s, host):
                if ev.kind == "done" and self._is_inner_dead(kernel_id):
                    self._mark_lost_and_bump_epoch(kernel_id)
                yield ev

    async def interrupt(self, kernel_id: str) -> None:
        if kernel_id in self._started:
            await self._inner.interrupt(kernel_id)

    async def variables(self, kernel_id: str, limit: int = 200) -> list[VarInfo]:
        await self._ensure_started(kernel_id)
        try:
            return await self._inner.variables(kernel_id, limit=limit)
        except KernelLostError:
            self._mark_lost_and_bump_epoch(kernel_id)
            await self._ensure_started(kernel_id)
            return await self._inner.variables(kernel_id, limit=limit)

    async def env_lock(self, kernel_id: str) -> bytes:
        await self._ensure_started(kernel_id)
        try:
            raw = await self._inner.env_lock(kernel_id)
        except KernelLostError:
            self._mark_lost_and_bump_epoch(kernel_id)
            raise
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return raw
        pkgs = data.get("packages") if isinstance(data, dict) else None
        if isinstance(pkgs, list):
            data["packages"] = [
                [str(p["name"]), str(p.get("version", ""))]
                if isinstance(p, dict) and "name" in p
                else p
                for p in pkgs
            ]
            return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return raw

    async def stop(self, kernel_id: str) -> None:
        self._started.pop(kernel_id, None)
        await self._inner.stop(kernel_id)

    async def stop_all(self) -> None:
        self._started.clear()
        if (stop_all := getattr(self._inner, "stop_all", None)) is not None:
            await stop_all()


def make_stage1_reviewer(store: StoreDB) -> Stage1ReviewerFn:
    """Adapt real ``openscidesk.review.gates`` + ``lookups`` + ``tokens`` to API routes."""
    citation_lookup = OfflineCitationLookup(SqliteCitationCache(store.conn))

    def _run(payload: dict[str, Any]) -> dict[str, Any]:
        raw_text = str(payload.get("text", ""))
        now = int(payload.get("now_ms") or int(time.time() * 1000))
        project_id = str(payload.get("project_id", ""))
        reported_raw = list(payload.get("reported", ()))

        reported = tuple(
            Reported(
                name=str(rv["name"]),
                raw=str(rv["raw"]),
                value=None if rv.get("value") is None else float(rv["value"]),
                run_id=str(rv["run_id"]),
                latest=bool(rv.get("latest", True)),
            )
            for rv in reported_raw
        )

        # Build complete lookup tables for G1, G8, G9, G10, G11, G12, G13, G14, G16.
        latest_rows: dict[str, dict[str, Any]] = {}
        latest_finite_map: dict[str, tuple[int, float]] = {}
        value_rows: dict[int, dict[str, Any]] = {}
        for idx, rv in enumerate(reported_raw, start=1):
            vid = int(rv.get("id", idx))
            row_info = {
                "id": vid,
                "name": str(rv["name"]),
                "raw": str(rv["raw"]),
                "value": rv.get("value"),
                "n": rv.get("n"),
                "run_id": str(rv["run_id"]),
                "run_status": str(rv.get("run_status", "ok")),
            }
            value_rows[vid] = row_info
            if rv.get("latest", True):
                latest_rows[row_info["name"]] = row_info
                if row_info["value"] is not None:
                    latest_finite_map[row_info["name"]] = (vid, float(row_info["value"]))

        rendered_text, fresh_bindings, missing_tokens = render_tokens(
            raw_text, latest_finite_map
        )
        # P2-2: retain persisted bindings when reviewing an already-rendered AssistantMsg.
        bindings: list[Binding] = list(fresh_bindings)
        if not bindings and payload.get("bindings"):
            for raw_b in payload.get("bindings", ()):
                if isinstance(raw_b, Binding):
                    bindings.append(raw_b)
                elif isinstance(raw_b, Mapping):
                    try:
                        bindings.append(
                            Binding(
                                start=int(raw_b["start"]),
                                end=int(raw_b["end"]),
                                name=str(raw_b["name"]),
                                value_id=int(raw_b["value_id"]),
                                shown=str(raw_b["shown"]),
                            )
                        )
                    except (KeyError, TypeError, ValueError):
                        continue
        # Also detect previously rendered "[no value: <name>]" placeholders for G1/G9.
        missing_all = list(missing_tokens)
        seen_missing = set(missing_all)
        for m in _NO_VALUE_RE.finditer(rendered_text):
            mname = m.group(1)
            if mname not in seen_missing:
                seen_missing.add(mname)
                missing_all.append(mname)

        source_arrays = tuple(
            numbers(str(src)) for src in payload.get("source_texts", ()) if src
        )

        linked_files, cite_keys = cited(rendered_text)
        files: dict[str, dict[str, Any] | None] = {}
        if linked_files and project_id:
            unique_paths = list(dict.fromkeys(linked_files))
            for rel_path in unique_paths:
                files[rel_path] = None
            placeholders = ",".join("?" for _ in unique_paths)
            with store._lock:
                arows = store.conn.execute(
                    f"""SELECT a.path, av.meta, b.size, r.status AS run_status, av.version_no
                        FROM artifact a
                        JOIN artifact_version av ON av.artifact_id = a.id
                        JOIN blob b ON b.sha256 = av.sha256
                        LEFT JOIN run r ON r.id = av.run_id
                        WHERE a.project_id = ? AND a.deleted_at IS NULL
                          AND a.path IN ({placeholders})
                        ORDER BY av.version_no DESC""",
                    (project_id, *unique_paths),
                ).fetchall()
            seen_paths: set[str] = set()
            for arow in arows:
                rel_path = str(arow["path"])
                if rel_path in seen_paths:
                    continue
                seen_paths.add(rel_path)
                files[rel_path] = {
                    "meta": arow["meta"],
                    "size": int(arow["size"]),
                    "run_status": arow["run_status"],
                }

        cites: Mapping[str, Any] = {}
        if cite_keys:
            with store._lock:
                cites, _stale = citation_lookup.read_cached(cite_keys, now)

        res = run_stage1(
            rendered_text,
            reported=reported,
            source_arrays=source_arrays,
            any_ok_run=bool(payload.get("any_ok_run", False)),
            bindings=bindings,
            missing_tokens=missing_all,
            latest_rows=latest_rows,
            value_rows=value_rows,
            files=files,
            cites=cites,
            now_ms=now,
        )
        return {
            "failures": [
                {
                    "gate": f.gate,
                    "rule": f.gate,
                    "severity": f.severity,
                    "quote": f.quote,
                    "problem": f.problem,
                    "fix": f.fix,
                }
                for f in res.failures
            ],
            "settled": sorted(res.settled),
            "unverified": list(res.unverified),
            "citation_queue": list(res.citation_queue),
            "claims_count": res.claims_count,
            "gate_status": res.gate_status,
            "elapsed_ms": res.elapsed_ms,
        }

    return _run


def make_stage2_reviewer(
    invoke: ReviewerInvoke | None = None,
    *,
    llm: LlmPort | None = None,
    model_name: str | None = None,
) -> Stage2ReviewerFn:
    """Adapt a pluggable Stage 2 ``ReviewerInvoke`` (or ``LlmPort``) with full packet & cost."""
    if invoke is None and llm is None:
        raise ValueError("Provide either invoke or llm to make_stage2_reviewer.")

    async def _run(payload: dict[str, Any]) -> dict[str, Any]:
        s1 = payload.get("stage1") or {}
        gate_fails = tuple(
            GateFail(
                gate=str(f.get("gate", "gate")),
                severity=str(f.get("severity", "major_methodological")),
                quote=str(f.get("quote", "")),
                problem=str(f.get("problem", "")),
                fix=str(f.get("fix", "")),
            )
            for f in s1.get("failures", ())
        )
        subject_id = (
            payload.get("subject_item_id")
            or payload.get("subject_artifact_version_id")
            or "subj"
        )
        req_raw = payload.get("request_item")
        req_block = (
            ItemBlock(
                item_id=req_raw["item_id"],
                role="request",
                text=str(req_raw.get("text", "")),
            )
            if isinstance(req_raw, dict) and "item_id" in req_raw
            else None
        )
        run_blocks = tuple(
            RunBlock(
                run_id=str(r["run_id"]),
                status=str(r.get("status", "ok")),
                lang=str(r.get("lang", "python")),
                code=str(r.get("code", "")),
                output=str(r.get("output", "")),
            )
            for r in payload.get("runs", ())
        )
        table_blocks = tuple(
            TableBlock(
                artifact_version_id=str(t["artifact_version_id"]),
                artifact_id=str(t["artifact_id"]),
                path=str(t["path"]),
                rows=int(t.get("rows", 0)),
                cols=int(t.get("cols", 0)),
                snippet=str(t.get("snippet", "")),
            )
            for t in payload.get("tables", ())
        )
        figure_blocks = tuple(
            FigureBlock(
                artifact_version_id=str(fg["artifact_version_id"]),
                artifact_id=str(fg["artifact_id"]),
                path=str(fg["path"]),
                metadata_text=str(fg.get("metadata_text", "")),
            )
            for fg in payload.get("figures", ())
        )
        source_blocks = tuple(
            SourceBlock(key=str(s["key"]), snippet=str(s.get("snippet", "")))
            for s in payload.get("sources", ())
        )
        user_clicked = bool(payload.get("user_clicked", True))
        built = build_packet(
            subject=ItemBlock(
                item_id=subject_id, role="answer", text=str(payload.get("text", ""))
            ),
            request=req_block,
            runs=run_blocks,
            tables=table_blocks,
            figures=figure_blocks,
            sources=source_blocks,
            settled=tuple(s1.get("settled", ())),
            gate_failures=gate_fails,
            max_chars=40_000 if user_clicked else 24_000,
        )

        recorded_cost = 0
        eff_model = model_name or "default"

        async def _tracked_invoke(
            sys_prompt: str, pkt_text: str, schema_bytes: bytes, timeout_s: float
        ) -> bytes:
            nonlocal recorded_cost
            if invoke is not None:
                raw_out = await invoke(sys_prompt, pkt_text, schema_bytes, timeout_s)
                explicit = getattr(invoke, "last_cost_uusd", None)
                if explicit is not None:
                    recorded_cost = max(0, int(explicit))
                elif llm is not None:
                    price = llm.price(eff_model)
                    in_tok = estimate_tokens(sys_prompt) + estimate_tokens(pkt_text)
                    out_tok = estimate_tokens(raw_out.decode("utf-8", "replace"))
                    recorded_cost = _actual_cost(price, in_tok, out_tok, 0, 0) or 0
                return raw_out
            assert llm is not None
            low_model = (eff_model.split("/", 1)[1] if "/" in eff_model else eff_model).lower()
            reviewer_max_tokens = (
                2048 if ("opus" in low_model or "fable" in low_model) else 1024
            )
            req = LlmRequest(
                model=eff_model,
                system=sys_prompt,
                messages=[{"role": "user", "content": pkt_text}],
                max_output_tokens=reviewer_max_tokens,
                effort="low",
                thinking=False,
                timeout_s=timeout_s,
            )
            raw_out, ev = await llm.json(req, json.loads(schema_bytes.decode("utf-8")))
            recorded_cost = _actual_cost(llm.price(eff_model), ev.usage) or 0
            return raw_out

        known_dismissed = frozenset(str(x) for x in payload.get("known_dismissed", ()))
        res = await run_model_review(
            built.text,
            built.packet,
            _tracked_invoke,
            user_clicked=user_clicked,
            known_dismissed=known_dismissed,
        )
        return {
            "llm_status": res.llm_status,
            "model": model_name,
            "findings": [
                {
                    "rule": f.rule,
                    "severity": f.severity,
                    "quote": f.quote,
                    "evidence": list(f.evidence),
                    "problem": f.problem,
                    "fix": f.fix,
                    "fingerprint": f.fingerprint,
                }
                for f in res.findings
            ],
            "dropped": list(res.dropped),
            "latency_ms": res.latency_ms,
            "cost_uusd": recorded_cost,
        }

    return _run


def mount_frontend(app: Starlette, static_dir: Path) -> None:
    """Mount built WebUI static assets and SPA index fallback onto a Starlette app."""
    root = Path(static_dir).expanduser().resolve()
    dist_root = (root / "dist") if (root / "dist" / "index.html").is_file() else root
    assets_dir = dist_root / "assets"
    favicon_file = (
        dist_root / "favicon.ico"
        if (dist_root / "favicon.ico").is_file()
        else root / "favicon.ico"
    )
    ketcher_index = root / "vendor" / "ketcher" / "index.html"
    index_file = dist_root / "index.html"

    if (root / "style.css").is_file() or (root / "vendor").is_dir():
        app.router.routes.append(
            Mount("/static", app=StaticFiles(directory=str(root)), name="webui-static")
        )

    if assets_dir.is_dir():
        app.router.routes.append(
            Mount("/assets", app=StaticFiles(directory=str(assets_dir)), name="webui-assets")
        )

    if favicon_file.is_file():

        async def _favicon(request: Request) -> Response:
            return FileResponse(favicon_file)

        app.router.routes.append(Route("/favicon.ico", _favicon, methods=["GET", "HEAD"]))

    if ketcher_index.is_file():

        async def _ketcher(request: Request) -> Response:
            return FileResponse(
                ketcher_index,
                headers={"X-Frame-Options": "SAMEORIGIN"},
            )

        app.router.routes.append(Route("/ketcher", _ketcher, methods=["GET", "HEAD"]))

    if index_file.is_file():

        async def _index(request: Request) -> Response:
            return FileResponse(index_file)

        app.router.routes.append(Route("/", _index, methods=["GET", "HEAD"]))
        app.router.routes.append(Route("/index.html", _index, methods=["GET", "HEAD"]))
        app.router.routes.append(
            Route("/projects/{path:path}", _index, methods=["GET", "HEAD"])
        )


def _default_lifeline_eof() -> None:
    if os.name == "posix":
        os.kill(os.getpid(), signal.SIGTERM)
    else:
        os._exit(0)


def _start_lifeline(
    stream: Any | None = None,
    on_eof: Callable[[], None] | None = None,
) -> threading.Thread | None:
    """Monitor stdin (or a test stream) for EOF and trigger graceful shutdown."""
    if stream is None:
        if os.environ.get("OPENSCIDESK_LIFELINE", "").strip().lower() != "stdin":
            return None
        stream = getattr(sys.stdin, "buffer", sys.stdin)
        if stream is None:
            return None

    callback = on_eof if on_eof is not None else _default_lifeline_eof

    def _watch() -> None:
        try:
            while True:
                chunk = stream.read(1)
                if not chunk:
                    break
        except Exception:
            pass
        callback()

    thread = threading.Thread(target=_watch, name="osd-lifeline", daemon=True)
    thread.start()
    return thread


class _ChatGptPlanOps:
    """Composition-root adapter bridging ChatGPT plan OAuth & catalog into /v2/auth/chatgpt-plan."""

    def __init__(self, data_dir: Path, egress: EgressPort | None = None) -> None:
        self._data_dir = data_dir
        self._egress = egress

    def local_summary(self) -> dict[str, Any]:
        raw = _plan_auth.plan_status(self._data_dir)
        state, account_id = local_plan_status(self._data_dir)
        return {
            "state": state,
            "available": state == "connected",
            "account_id": account_id or raw.get("account_id"),
            "accounts": list(raw.get("accounts") or ()),
        }

    async def status(self, *, refresh: bool = False) -> dict[str, Any]:
        raw = _plan_auth.plan_status(self._data_dir)
        state, account_id = local_plan_status(self._data_dir)
        available = state == "connected"
        models: list[dict[str, Any]] = []
        message: str | None = None
        if available:
            try:
                token = await asyncio.to_thread(plan_token, self._data_dir)
                pairs, meta = await plan_catalog_full_async(
                    token,
                    refresh=refresh,
                    egress=self._egress,
                )
                for slug, display_name in pairs:
                    info = meta.get(slug) or {}
                    models.append(
                        {
                            "slug": slug,
                            "display_name": display_name,
                            "default_reasoning_level": info.get(
                                "default_reasoning_level"
                            ),
                            "supported_reasoning_levels": list(
                                info.get("supported_reasoning_levels") or ()
                            ),
                            "service_tiers": list(info.get("service_tiers") or ()),
                        }
                    )
            except PlanAccessError as exc:
                message = str(exc)
                if exc.state == "reauthorization_required":
                    state = "reauthorization_required"
                    available = False
        else:
            message = PLAN_MESSAGES.get(state)
        out: dict[str, Any] = {
            "state": state,
            "available": available,
            "account_id": account_id or raw.get("account_id"),
            "accounts": list(raw.get("accounts") or ()),
            "models": models,
        }
        if message:
            out["message"] = message
        return out

    def start_login(
        self,
        *,
        mode: str = "loopback",
        reconsent: bool = False,
        add: bool = False,
        account: str | None = None,
        timeout: float = 300.0,
    ) -> dict[str, Any]:
        return _plan_auth.start_web_login(
            self._data_dir,
            mode=mode,
            reconsent=reconsent,
            add=add,
            account=account,
            timeout=timeout,
        )

    def login_status(self) -> dict[str, Any]:
        return _plan_auth.web_login_status(self._data_dir)

    def claim_activation(self) -> bool:
        return _plan_auth.claim_web_login_activation(self._data_dir)

    def complete_login(self, *, attempt_id: str, callback_url: str) -> dict[str, Any]:
        return _plan_auth.complete_web_login(
            self._data_dir, attempt_id=attempt_id, callback_url=callback_url
        )

    def cancel_login(self) -> dict[str, Any]:
        return _plan_auth.cancel_web_login()

    def disconnect(self, *, account: str | None = None) -> dict[str, Any]:
        res = _plan_auth.disconnect_plan(self._data_dir, account=account)
        clear_plan_catalog()
        return res


def build_v1_app(
    *,
    data_dir: str | Path,
    workspace: str | Path,
    store: StoreDB | None = None,
    runtime: Runtime | None = None,
    runtime_config: RuntimeConfig | None = None,
    security: SecurityConfig | None = None,
    stage2_reviewer: Stage2ReviewerFn | None = None,
    reviewer_invoke: ReviewerInvoke | None = None,
    default_model: str | None = None,
    reviewer_model: str | None = None,
    auto_drive: bool = True,
    lock_data_dir: bool | None = None,
    allow_non_loopback: bool = False,
    server_port: int | None = None,
    app_version: str = __version__,
    ws_hello_timeout_s: float = 5.0,
    webui_dir: str | Path | None = None,
) -> Starlette:
    """Build the fully wired OpenSciDesk v1.0 ASGI app with zero ``openai4s`` imports."""
    data_path = Path(data_dir).expanduser().resolve()
    ws_path = Path(workspace).expanduser().resolve()
    data_path.mkdir(parents=True, exist_ok=True)
    ws_path.mkdir(parents=True, exist_ok=True)

    owns_store, owns_runtime = store is None, runtime is None
    should_lock = owns_store if lock_data_dir is None else bool(lock_data_dir)
    data_lock: DataDirLock | None = None
    if should_lock:
        data_lock = DataDirLock(data_path)
        data_lock.acquire()

    store_obj: StoreDB | None = None
    rt: Runtime | None = None
    try:
        store_obj = (
            store if store is not None else StoreDB(data_path / DEFAULT_DB_FILENAME)
        )
        base_cfg = runtime_config or RuntimeConfig(workspace=ws_path, data_dir=data_path)
        base_providers = dict(base_cfg.providers)
        base_default_provider = base_cfg.default_provider

        creds_path = (
            Path(base_cfg.credentials_path)
            if base_cfg.credentials_path is not None
            else data_path / "credentials.json"
        )
        probe_creds: CredentialPort = (
            runtime.credentials if runtime is not None else FileCredentialStore(creds_path)
        )
        initial_setup = resolve_provider_setup(
            store=store_obj,
            credentials=probe_creds,
            base_providers=base_providers,
            base_default_provider=base_default_provider,
            cli_model=default_model,
            cli_reviewer_model=reviewer_model,
            data_dir=data_path,
        )
        rt_cfg = replace(
            base_cfg,
            providers=initial_setup.providers,
            default_provider=initial_setup.default_provider,
        )
        rt = runtime if runtime is not None else build_runtime(rt_cfg)
        sec = security if security is not None else SecurityConfig()
        if allow_non_loopback or server_port is not None:
            sec.bind_server(
                port=server_port,
                allow_non_loopback=allow_non_loopback if allow_non_loopback else None,
            )

        explicit_s2 = stage2_reviewer is not None or reviewer_invoke is not None
        if stage2_reviewer is not None:
            s2: Stage2ReviewerFn | None = stage2_reviewer
        elif reviewer_invoke is not None:
            s2 = make_stage2_reviewer(
                reviewer_invoke, llm=rt.llm, model_name=initial_setup.reviewer_model
            )
        elif initial_setup.reviewer_model is not None:
            s2 = make_stage2_reviewer(
                llm=rt.llm, model_name=initial_setup.reviewer_model
            )
        else:
            s2 = None

        app_holder: list[Starlette] = []

        def _is_model_configured(model_name: str | None) -> bool:
            assert rt is not None
            cur_llm = (
                app_holder[0].state.ctx.turn_loop.llm if app_holder else rt.llm
            )
            if not isinstance(cur_llm, MultiProviderLlm):
                return True
            target = model_name or (
                app_holder[0].state.ctx.default_model
                if app_holder
                else initial_setup.default_model
            ) or "default"
            try:
                cur_llm._route(target)
                return True
            except LlmClientError:
                return False

        def _is_model_local(model_name: str | None) -> bool:
            assert rt is not None
            cur_llm = (
                app_holder[0].state.ctx.turn_loop.llm if app_holder else rt.llm
            )
            target = model_name or (
                app_holder[0].state.ctx.default_model
                if app_holder
                else initial_setup.default_model
            ) or "default"
            if isinstance(cur_llm, MultiProviderLlm):
                try:
                    cfg, _m = cur_llm._route(target)
                except LlmClientError:
                    return False
                return is_local_base_url(cfg.base_url)
            if getattr(cur_llm, "is_local", False):
                return True
            burl = getattr(cur_llm, "base_url", "")
            return is_local_base_url(str(burl)) if burl else False

        def _reload_providers() -> dict[str, Any]:
            assert store_obj is not None and rt is not None
            setup = resolve_provider_setup(
                store=store_obj,
                credentials=rt.credentials,
                base_providers=base_providers,
                base_default_provider=base_default_provider,
                cli_model=default_model,
                cli_reviewer_model=reviewer_model,
                data_dir=data_path,
            )
            if isinstance(rt.llm, MultiProviderLlm):
                rt.llm._providers = dict(setup.providers)
                rt.llm._default_provider = setup.default_provider
                llm_egress = getattr(getattr(rt.llm, "_transport", None), "_egress", None)
                set_loopback = getattr(llm_egress, "set_allowed_loopback_origins", None)
                if callable(set_loopback):
                    set_loopback(loopback_origins_for_providers(setup.providers))
            if app_holder:
                cur_ctx = app_holder[0].state.ctx
                cur_ctx.default_model = setup.default_model
                cur_ctx.reviewer_model = setup.reviewer_model
                cur_ctx.turn_loop.default_model = setup.default_model
                cur_ctx.turn_loop.provider = setup.default_provider or "default"
                if not explicit_s2:
                    if setup.reviewer_model is not None and _is_model_configured(
                        setup.reviewer_model
                    ):
                        cur_ctx.stage2_reviewer = make_stage2_reviewer(
                            llm=rt.llm, model_name=setup.reviewer_model
                        )
                    else:
                        cur_ctx.stage2_reviewer = None
            return {
                "providers": sorted(setup.providers.keys()),
                "default_provider": setup.default_provider,
                "default_model": setup.default_model,
                "reviewer_model": setup.reviewer_model,
            }

        host_cache: dict[str, HostPort] = {str(ws_path): rt.host}

        def _host_for_root(root_path: str) -> HostPort:
            resolved = str(Path(root_path).resolve())
            cached = host_cache.get(resolved)
            if cached is not None:
                return cached
            h = LocalHost(resolved, isolation=rt.isolation)
            host_cache[resolved] = h
            return h

        async def _on_shutdown() -> None:
            try:
                if owns_runtime and rt is not None:
                    await close_runtime(rt)
            finally:
                try:
                    if owns_store and store_obj is not None:
                        store_obj.close()
                finally:
                    remove_server_json(data_path)
                    if data_lock is not None:
                        data_lock.release()

        plan_ops = _ChatGptPlanOps(data_path, egress=rt.egress)

        def _list_providers() -> dict[str, Any]:
            assert rt is not None
            plan_summary = plan_ops.local_summary()
            cred_names: set[str] = set()
            try:
                cred_names = set(rt.credentials.names())
            except Exception:
                cred_names = set()
            raw_providers = (
                rt.llm._providers if isinstance(rt.llm, MultiProviderLlm) else {}
            )
            providers_out: list[dict[str, Any]] = []
            for pname, cfg in sorted(raw_providers.items()):
                if cfg.kind == "chatgpt_plan":
                    has_cred = bool(cfg.api_key) or bool(plan_summary.get("available"))
                else:
                    has_cred = bool(cfg.api_key) or (
                        bool(cfg.credential_name) and cfg.credential_name in cred_names
                    )
                providers_out.append(
                    {
                        "name": cfg.name,
                        "kind": cfg.kind,
                        "base_url": cfg.base_url,
                        "models": list(cfg.models),
                        "has_credential": has_cred,
                        "credential_name": cfg.credential_name,
                        "is_local": is_local_base_url(cfg.base_url),
                    }
                )
            cur_ctx = app_holder[0].state.ctx if app_holder else None
            def_provider = (
                rt.llm._default_provider
                if isinstance(rt.llm, MultiProviderLlm)
                else initial_setup.default_provider
            )
            return {
                "providers": providers_out,
                "presets": list(_FALLBACK_PROVIDER_PRESETS),
                "default_provider": def_provider,
                "default_model": (
                    cur_ctx.default_model if cur_ctx is not None else initial_setup.default_model
                ),
                "reviewer_model": (
                    cur_ctx.reviewer_model if cur_ctx is not None else initial_setup.reviewer_model
                ),
                "chatgpt_plan": plan_summary,
                "effort_levels": list(EFFORT_LEVELS),
                "speed_tiers": list(SPEED_TIERS),
            }

        async def _probe_provider(
            *,
            kind: ProviderKind,
            base_url: str,
            api_key: str = "",
            extra_headers: Mapping[str, str] | None = None,
            timeout_s: float = 8.0,
        ) -> list[dict[str, Any]]:
            assert rt is not None
            loopback_orig = parse_loopback_origin(base_url) if base_url else None
            if (
                loopback_orig is not None
                and isinstance(rt.egress, EgressClient)
                and getattr(rt.egress, "_transport", None) is None
                and getattr(rt.egress, "_owns_client", False)
            ):
                async with EgressClient(
                    allowed_loopback_origins=(format_origin(loopback_orig),),
                    max_redirects=0,
                ) as probe_egress:
                    return await probe_provider_models(
                        probe_egress,
                        kind=kind,
                        base_url=base_url,
                        api_key=api_key,
                        data_dir=data_path,
                        extra_headers=extra_headers,
                        timeout_s=timeout_s,
                    )
            return await probe_provider_models(
                rt.egress,
                kind=kind,
                base_url=base_url,
                api_key=api_key,
                data_dir=data_path,
                extra_headers=extra_headers,
                timeout_s=timeout_s,
            )

        app = create_app(
            store_obj,
            security=sec,
            llm=rt.llm,
            kernel=_LazyStartKernel(rt.kernels, ws_path),
            isolation=rt.isolation,
            host=rt.host,
            host_for_root=_host_for_root,
            credentials=rt.credentials,
            compute=rt.compute,
            mcp=rt.mcp,
            stage1_reviewer=make_stage1_reviewer(store_obj),
            stage2_reviewer=s2,
            default_model=initial_setup.default_model,
            provider=initial_setup.default_provider or "default",
            reviewer_model=initial_setup.reviewer_model,
            reload_providers=_reload_providers,
            is_model_configured=_is_model_configured,
            is_model_local=_is_model_local,
            chatgpt_plan_ops=plan_ops,
            list_providers=_list_providers,
            probe_provider=_probe_provider,
            app_version=app_version,
            auto_drive=auto_drive,
            ws_hello_timeout_s=ws_hello_timeout_s,
            on_shutdown=_on_shutdown,
        )
        app_holder.append(app)
        app.state.runtime = rt
        app.state.runtime_config = rt_cfg
        app.state.data_dir = data_path
        app.state.data_dir_lock = data_lock
        mount_osd(app, data_dir=data_path, workspace=ws_path)
        resolved_webui = (
            Path(webui_dir).expanduser().resolve()
            if webui_dir is not None
            else (Path(__file__).parent / "webui")
        )
        if resolved_webui.is_dir():
            mount_frontend(app, resolved_webui)
        return app
    except BaseException:
        if owns_runtime and rt is not None:
            with contextlib.suppress(BaseException):
                try:
                    running_loop = asyncio.get_running_loop()
                except RuntimeError:
                    asyncio.run(close_runtime(rt))
                else:
                    running_loop.create_task(close_runtime(rt))
        if owns_store and store_obj is not None:
            store_obj.close()
        if data_lock is not None:
            data_lock.release()
        raise


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint starting OpenSciDesk v1.0 via uvicorn."""
    parser = argparse.ArgumentParser(
        description="Run OpenSciDesk v1.0 server (zero openai4s)."
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument(
        "--data-dir",
        default=str(Path.home() / ".openscidesk" / "v1"),
        help="State directory",
    )
    parser.add_argument("--workspace", default=str(Path.cwd()), help="Workspace directory")
    parser.add_argument("--model", default=None, help="Default LLM model name")
    parser.add_argument(
        "--reviewer-model", default=None, help="Stage 2 reviewer LLM model name"
    )
    parser.add_argument("--log-level", default="info", help="uvicorn log level")
    parser.add_argument("--allow-non-loopback", action="store_true")
    parser.add_argument("--no-browser", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--token-file",
        default=None,
        help="Optional path to write the one-time launch URL with mode 0600",
    )
    args = parser.parse_args(argv)
    try:
        app = build_v1_app(
            data_dir=args.data_dir,
            workspace=args.workspace,
            default_model=args.model,
            reviewer_model=args.reviewer_model,
            auto_drive=True,
            allow_non_loopback=args.allow_non_loopback,
            server_port=args.port,
            app_version=__version__,
        )
    except InstanceLockedError:
        sys.stderr.write('OSD_STARTUP_ERROR {"code":"data_dir_locked"}\n')
        sys.stderr.flush()
        return 1
    _start_lifeline()
    run_server(
        app,
        host=args.host,
        port=args.port,
        log_level=args.log_level,
        allow_non_loopback=args.allow_non_loopback,
        token_file=args.token_file,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
