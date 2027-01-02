"""openscidesk/api/tools.py - concrete ToolRegistry, approval classification, and ContextTurnLoop."""

from __future__ import annotations

import contextlib
import contextvars
import fnmatch
import json
import os
import stat
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openscidesk.api.cell_exec import execute_cell_run
from openscidesk.api.context import ApiContext
from openscidesk.api.http_util import (
    assert_not_sensitive_path,
    assert_resolved_not_sensitive,
    is_sensitive_name,
    is_sensitive_rel_path,
    resolve_workspace_path,
    validate_rel_path,
)
from openscidesk.api.review_util import gather_review_payload
from openscidesk.api.security import ApiHttpError
from openscidesk.control.ledger import (
    record_run_start,
    sha256_bytes,
    sha256_text,
)
from openscidesk.control.turns import (
    Budget,
    ToolNeedApproval,
    ToolOutcome,
    TurnLoop,
    TurnOutcome,
    TurnRequest,
)
from openscidesk.runtime.ports import JobSpec, UnsafeRegexError, validate_safe_regex

_MAX_READ_BYTES = 200_000
_MAX_PREVIEW_CHARS = 12_000
_MAX_GREP_FILE_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class ToolRunContext:
    session_id: str
    project_id: str
    root_path: str
    origin: str = "user"
    budget: Budget | None = None
    model: str | None = None


_CURRENT_TOOL_CTX: contextvars.ContextVar[ToolRunContext | None] = (
    contextvars.ContextVar("osd_tool_ctx", default=None)
)


class ContextTurnLoop(TurnLoop):
    """TurnLoop subclass that binds per-task ``ToolRunContext`` for concrete tool execution."""

    def active_turn_for_session(self, session_id: str) -> str | None:
        for tid, act in self._active.items():
            if act.session_id == session_id:
                return tid
        return None

    async def cell_host_call(
        self,
        *,
        session_id: str,
        project_id: str,
        turn_id: str | None,
        budget: Budget,
        method: str,
        args: dict[str, Any],
        approval_policy: Any = "ask",
        default_model_override: str | None = None,
    ) -> Any:
        row = self.db.execute(
            "SELECT root_path FROM project WHERE id = ?", (project_id,)
        ).fetchone()
        root_path = str(row[0]) if row is not None else "."
        eff_model: str | None = default_model_override or self.default_model
        if default_model_override is None and turn_id is not None:
            trow = self.db.execute(
                "SELECT model FROM turn WHERE id = ?", (turn_id,)
            ).fetchone()
            if trow is not None and trow[0]:
                eff_model = str(trow[0])
        tctx = ToolRunContext(
            session_id=session_id,
            project_id=project_id,
            root_path=root_path,
            origin="user",
            budget=budget,
            model=eff_model,
        )
        tok = _CURRENT_TOOL_CTX.set(tctx)
        try:
            return await super().cell_host_call(
                session_id=session_id,
                project_id=project_id,
                turn_id=turn_id,
                budget=budget,
                method=method,
                args=args,
                approval_policy=approval_policy,
                default_model_override=default_model_override,
            )
        finally:
            _CURRENT_TOOL_CTX.reset(tok)

    async def run_turn(self, req: TurnRequest, budget: Budget) -> TurnOutcome:
        row = self.db.execute(
            """SELECT s.project_id, p.root_path
               FROM session s JOIN project p ON p.id = s.project_id
               WHERE s.id = ?""",
            (req.session_id,),
        ).fetchone()
        if row is not None:
            tctx = ToolRunContext(
                session_id=req.session_id,
                project_id=str(row[0]),
                root_path=str(row[1]),
                origin=req.origin,
                budget=budget,
                model=req.model or self.default_model,
            )
            tok = _CURRENT_TOOL_CTX.set(tctx)
            try:
                return await super().run_turn(req, budget)
            finally:
                _CURRENT_TOOL_CTX.reset(tok)
        return await super().run_turn(req, budget)


def _tool_spec(
    name: str, description: str, properties: dict[str, Any], required: list[str]
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": required,
        },
    }


def _path_escapes(rel_path: str) -> bool:
    p = rel_path.strip()
    if not p:
        return False
    if p.startswith("/") or "\\" in p or "\x00" in p or ":" in p:
        return True
    return any(part == ".." for part in p.split("/"))


class ToolRegistry:
    """Concrete tool registry wired into ``TurnLoop`` with ``ApprovalGate`` classification."""

    def __init__(self, ctx_getter: Callable[[], ApiContext]) -> None:
        self._ctx_getter = ctx_getter

    def specs(
        self,
        *,
        include_subagent: bool = True,
        include_mcp: bool = False,
        include_compute: bool = False,
        include_r: bool = False,
    ) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {
            "run_python": _tool_spec(
                "run_python",
                "Execute Python code in the persistent session kernel; call osd.report(name, value) for numbers.",
                {"code": {"type": "string"}, "title": {"type": "string"}},
                ["code"],
            ),
            "run_bash": _tool_spec(
                "run_bash",
                "Run a shell command inside the project workspace.",
                {"script": {"type": "string"}, "cwd": {"type": "string"}, "title": {"type": "string"}},
                ["script"],
            ),
            "read_file": _tool_spec(
                "read_file",
                "Read a UTF-8 file relative to the project workspace.",
                {"path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}},
                ["path"],
            ),
            "write_file": _tool_spec(
                "write_file",
                "Atomically write a UTF-8 file relative to the project workspace.",
                {"path": {"type": "string"}, "content": {"type": "string"}},
                ["path", "content"],
            ),
            "ls": _tool_spec(
                "ls",
                "List files in a directory inside the project workspace.",
                {"path": {"type": "string"}, "glob": {"type": "string"}, "limit": {"type": "integer"}},
                [],
            ),
            "grep": _tool_spec(
                "grep",
                "Search for a regular expression pattern inside the project workspace.",
                {"pattern": {"type": "string"}, "path": {"type": "string"}, "glob": {"type": "string"}, "limit": {"type": "integer"}},
                ["pattern"],
            ),
            "auto_finish": _tool_spec(
                "auto_finish",
                "Finish an Auto Mode run when Done-when is met or proven impossible.",
                {"met": {"type": "boolean"}, "summary": {"type": "string"}},
                ["met", "summary"],
            ),
            "auto_ask": _tool_spec(
                "auto_ask",
                "Pause and ask the user a question that requires human judgment.",
                {"question": {"type": "string"}, "options": {"type": "array", "items": {"type": "string"}}},
                ["question"],
            ),
        }
        if include_r:
            out["run_r"] = _tool_spec(
                "run_r",
                "Execute R code in the session R kernel.",
                {"code": {"type": "string"}, "title": {"type": "string"}},
                ["code"],
            )
        if include_subagent:
            out["subagent"] = _tool_spec(
                "subagent",
                "Delegate a bounded read-only sub-task to a single-level subagent.",
                {
                    "task": {"type": "string"},
                    "context_refs": {"type": "array", "items": {"type": "string"}},
                    "expected": {"type": "string"},
                },
                ["task"],
            )
        if include_mcp:
            out["mcp_call"] = _tool_spec(
                "mcp_call",
                "Invoke a configured MCP server tool.",
                {"server": {"type": "string"}, "tool": {"type": "string"}, "args": {"type": "object"}},
                ["server", "tool"],
            )
        if include_compute:
            out["compute_submit"] = _tool_spec(
                "compute_submit",
                "Submit a remote compute job via ComputePort.",
                {
                    "host": {"type": "string"},
                    "script": {"type": "string"},
                    "workdir": {"type": "string"},
                    "inputs": {"type": "array", "items": {"type": "string"}},
                    "cpus": {"type": "integer"},
                    "mem_mb": {"type": "integer"},
                    "gpus": {"type": "integer"},
                    "wall_min": {"type": "integer"},
                },
                ["host", "script"],
            )
        return out

    def classify_approval(
        self, name: str, args: dict[str, Any]
    ) -> ToolNeedApproval | None:
        if name == "auto_ask":
            q = str(args.get("question", "Question for user"))
            return ToolNeedApproval(
                trigger="question",
                rule="question:auto_ask",
                summary=q,
                action={"question": q, "options": list(args.get("options", ()))},
            )
        if name in ("read_file", "ls", "grep"):
            raw_path = str(args.get("path", ""))
            if _path_escapes(raw_path):
                return ToolNeedApproval(
                    trigger="outside_workspace",
                    rule=f"outside_workspace:{raw_path}",
                    summary=f"{name} outside workspace: {raw_path}",
                    action={"tool": name, "path": raw_path},
                )
            return None
        if name in ("auto_finish", "subagent"):
            return None
        if name in ("run_python", "run_r"):
            code = str(args.get("code", ""))
            return ToolNeedApproval(
                trigger="tool",
                rule=f"tool:{name}",
                summary=f"Execute {name} cell",
                action={"tool": name, "code": code[:2000], "code_sha256": sha256_text(code)},
            )
        if name == "run_bash":
            script = str(args.get("script") or args.get("code") or args.get("command") or "")
            raw_cwd = str(args.get("cwd") or "")
            trigger = "outside_workspace" if _path_escapes(raw_cwd) else "tool"
            act: dict[str, Any] = {
                "tool": "run_bash",
                "script": script[:2000],
                "script_sha256": sha256_text(script),
            }
            if raw_cwd:
                act["cwd"] = raw_cwd
            return ToolNeedApproval(
                trigger=trigger,
                rule=f"{trigger}:run_bash",
                summary="Run shell command in workspace",
                action=act,
            )
        if name == "write_file":
            path = str(args.get("path", ""))
            content = str(args.get("content", ""))
            trigger = "outside_workspace" if _path_escapes(path) else "tool"
            return ToolNeedApproval(
                trigger=trigger,
                rule=f"{trigger}:write_file:{path}",
                summary=f"Write file {path}",
                action={"tool": "write_file", "path": path, "content_sha256": sha256_text(content)},
            )
        if name == "mcp_call":
            server = str(args.get("server", ""))
            mtool = str(args.get("tool", ""))
            return ToolNeedApproval(
                trigger="network",
                rule=f"mcp:{server}:{mtool}",
                summary=f"Call MCP tool {server}.{mtool}",
                action={"tool": "mcp_call", "server": server, "mcp_tool": mtool, "args": args.get("args", {})},
            )
        if name == "compute_submit":
            host = str(args.get("host", ""))
            script = str(args.get("script", ""))
            return ToolNeedApproval(
                trigger="remote_job",
                rule=f"remote_job:{host}",
                summary=f"Submit remote job on {host}",
                action={"tool": "compute_submit", "host": host, "script_sha256": sha256_text(script)},
            )
        return ToolNeedApproval(
            trigger="tool",
            rule=f"tool:{name}",
            summary=f"Execute tool {name}",
            action={"tool": name, "args": dict(args)},
        )

    async def execute(
        self, name: str, args: dict[str, Any], timeout_s: float
    ) -> ToolOutcome:
        ctx = self._ctx_getter()
        tctx = _CURRENT_TOOL_CTX.get()
        if tctx is None:
            return ToolOutcome(
                status="error",
                preview="No active session context for tool execution.",
                error_name="MissingContext",
            )
        turn_id = (
            ctx.turn_loop.active_turn_for_session(tctx.session_id)
            if isinstance(ctx.turn_loop, ContextTurnLoop)
            else None
        )

        if name in ("run_python", "run_r", "run_bash"):
            lang = {"run_python": "python", "run_r": "r", "run_bash": "bash"}[name]
            code = (
                str(args.get("script") or args.get("code") or args.get("command") or "")
                if lang == "bash"
                else str(args.get("code", ""))
            )
            title = str(args.get("title") or f"{name} cell")
            cwd = str(args.get("cwd") or "") if lang == "bash" else ""
            res = await execute_cell_run(
                ctx,
                session_id=tctx.session_id,
                project_id=tctx.project_id,
                project_root=tctx.root_path,
                lang=lang,  # type: ignore[arg-type]
                code=code,
                title=title,
                turn_id=turn_id,
                timeout_s=max(1.0, min(timeout_s, 120.0)),
                budget=tctx.budget,
                cwd=cwd,
                turn_model=tctx.model,
            )
            out_txt = str(res.get("output") or "")
            if res.get("error"):
                out_txt = (out_txt + "\n" + str(res["error"])).strip()
            # N-P1-9: emit content-addressed run:{result_digest} ONLY for status == 'ok'.
            ev_set: set[str] = set()
            if res.get("status") == "ok":
                digest = res.get("result_digest")
                if digest:
                    ev_set.add(f"run:{digest}")
                for rv in res.get("reported_values", ()):
                    ev_set.add(f"rv:{rv['name']}={rv['raw']}")
            fallback_preview = (
                "(no output)" if res["status"] == "ok" else f"run {res['status']}"
            )
            return ToolOutcome(
                status="ok" if res["status"] == "ok" else "error",
                preview=out_txt[:_MAX_PREVIEW_CHARS] or fallback_preview,
                evidence=frozenset(ev_set),
                error_name="" if res["status"] == "ok" else str(res.get("error_name") or "RunError"),
                run_id=str(res["id"]),
            )

        if name == "read_file":
            try:
                rel = validate_rel_path(str(args.get("path", "")))
                assert_not_sensitive_path(rel)
            except ApiHttpError as exc:
                return ToolOutcome(
                    status="error",
                    preview=exc.message,
                    error_name="SensitivePathError" if exc.code == "sensitive_path_blocked" else "InvalidPath",
                )
            offset = max(0, int(args.get("offset", 0)))
            limit = max(1, min(int(args.get("limit", _MAX_READ_BYTES)), _MAX_READ_BYTES))
            host_port = ctx.get_host_for_root(tctx.root_path)
            if host_port is not None:
                try:
                    raw = await host_port.read(rel, offset=offset, limit=limit)
                except FileNotFoundError:
                    return ToolOutcome(
                        status="error",
                        preview=f"File not found: {rel}",
                        error_name="FileNotFoundError",
                    )
                except PermissionError as exc:
                    return ToolOutcome(
                        status="error",
                        preview=str(exc),
                        error_name=type(exc).__name__,
                    )
            else:
                try:
                    target = resolve_workspace_path(tctx.root_path, rel)
                    assert_resolved_not_sensitive(tctx.root_path, target, rel)
                except ApiHttpError as exc:
                    return ToolOutcome(
                        status="error",
                        preview=exc.message,
                        error_name="SensitivePathError" if exc.code == "sensitive_path_blocked" else "InvalidPath",
                    )
                if not target.is_file():
                    return ToolOutcome(
                        status="error",
                        preview=f"File not found: {rel}",
                        error_name="FileNotFoundError",
                    )
                raw = target.read_bytes()[offset : offset + limit]
            return ToolOutcome(
                status="ok",
                preview=raw.decode("utf-8", "replace")[:_MAX_PREVIEW_CHARS],
                evidence=frozenset({f"file:{rel}:{sha256_bytes(raw)[:12]}"}),
            )

        if name == "write_file":
            try:
                rel = validate_rel_path(str(args.get("path", "")))
                assert_not_sensitive_path(rel)
            except ApiHttpError as exc:
                return ToolOutcome(
                    status="error",
                    preview=exc.message,
                    error_name="SensitivePathError" if exc.code == "sensitive_path_blocked" else "InvalidPath",
                )
            data = str(args.get("content", "")).encode("utf-8")
            host_port = ctx.get_host_for_root(tctx.root_path)
            if host_port is not None:
                try:
                    expect_sha: str | None = None
                    try:
                        existing_chunks: list[bytes] = []
                        offset = 0
                        chunk_size = 1_000_000
                        while True:
                            chunk = await host_port.read(rel, offset=offset, limit=chunk_size)
                            if not chunk:
                                break
                            existing_chunks.append(chunk)
                            if len(chunk) < chunk_size:
                                break
                            offset += len(chunk)
                        expect_sha = sha256_bytes(b"".join(existing_chunks))
                    except FileNotFoundError:
                        expect_sha = None
                    st = await host_port.write(rel, data, expect_sha)
                    digest = st.sha256 or sha256_bytes(data)
                except PermissionError as exc:
                    return ToolOutcome(
                        status="error",
                        preview=str(exc),
                        error_name=type(exc).__name__,
                    )
            else:
                try:
                    target = resolve_workspace_path(tctx.root_path, rel)
                    assert_resolved_not_sensitive(tctx.root_path, target, rel)
                except ApiHttpError as exc:
                    return ToolOutcome(
                        status="error",
                        preview=exc.message,
                        error_name="SensitivePathError" if exc.code == "sensitive_path_blocked" else "InvalidPath",
                    )
                async with ctx.file_lock(str(target)):
                    orig_mode = (target.stat().st_mode & 0o7777) if target.is_file() else None
                    target.parent.mkdir(parents=True, exist_ok=True)
                    tmp = target.parent / f".{target.name}.{uuid.uuid4().hex[:8]}.tmp"
                    try:
                        tmp.write_bytes(data)
                        if orig_mode is not None:
                            os.chmod(tmp, orig_mode)
                        os.replace(tmp, target)
                    except BaseException:
                        with contextlib.suppress(OSError):
                            tmp.unlink()
                        raise
                digest = sha256_bytes(data)
            return ToolOutcome(
                status="ok",
                preview=json.dumps({"path": rel, "size": len(data), "sha256": digest}),
                evidence=frozenset({f"write:{rel}:{digest[:12]}"}),
            )

        if name == "ls":
            sub = str(args.get("path") or "")
            glob_pat = str(args.get("glob") or "*")
            limit = max(1, min(int(args.get("limit", 500)), 1000))
            if sub:
                try:
                    sub = validate_rel_path(sub)
                    assert_not_sensitive_path(sub)
                except ApiHttpError as exc:
                    return ToolOutcome(
                        status="error",
                        preview=exc.message,
                        error_name="SensitivePathError" if exc.code == "sensitive_path_blocked" else "InvalidPath",
                    )
            host_port = ctx.get_host_for_root(tctx.root_path)
            if host_port is not None:
                try:
                    stats = await host_port.ls(sub, glob=glob_pat, limit=limit)
                except PermissionError as exc:
                    return ToolOutcome(
                        status="error",
                        preview=str(exc),
                        error_name=type(exc).__name__,
                    )
                except FileNotFoundError:
                    return ToolOutcome(status="ok", preview="(empty)")
                entries = [
                    f"{st.path}/" if st.is_dir else f"{st.path} ({st.size}B)"
                    for st in stats
                    if not is_sensitive_rel_path(st.path)
                ][:limit]
                return ToolOutcome(status="ok", preview="\n".join(entries) or "(empty)")

            root = Path(tctx.root_path).resolve()
            try:
                base = resolve_workspace_path(tctx.root_path, sub) if sub else root
                if sub:
                    assert_resolved_not_sensitive(tctx.root_path, base, sub)
            except ApiHttpError as exc:
                return ToolOutcome(
                    status="error",
                    preview=exc.message,
                    error_name="SensitivePathError" if exc.code == "sensitive_path_blocked" else "InvalidPath",
                )
            entries = []
            if base.is_dir():
                for entry in sorted(base.iterdir(), key=lambda p: p.name):
                    if is_sensitive_name(entry.name):
                        continue
                    if not fnmatch.fnmatch(entry.name, glob_pat):
                        continue
                    rel = entry.relative_to(root).as_posix()
                    if is_sensitive_rel_path(rel):
                        continue
                    try:
                        st = entry.stat()
                        suffix = "/" if stat.S_ISDIR(st.st_mode) else f" ({st.st_size}B)"
                    except OSError:
                        suffix = " [broken-symlink]"
                    entries.append(f"{rel}{suffix}")
                    if len(entries) >= limit:
                        break
            return ToolOutcome(status="ok", preview="\n".join(entries) or "(empty)")

        if name == "grep":
            pat_str = str(args.get("pattern", ""))
            sub = str(args.get("path") or "")
            glob_pat = str(args.get("glob") or "*")
            limit = max(1, min(int(args.get("limit", 100)), 200))
            if sub:
                try:
                    sub = validate_rel_path(sub)
                    assert_not_sensitive_path(sub)
                except ApiHttpError as exc:
                    return ToolOutcome(
                        status="error",
                        preview=exc.message,
                        error_name="SensitivePathError" if exc.code == "sensitive_path_blocked" else "InvalidPath",
                    )
            host_port = ctx.get_host_for_root(tctx.root_path)
            if host_port is not None:
                try:
                    hits = await host_port.grep(pat_str, sub, glob=glob_pat, limit=limit)
                except PermissionError as exc:
                    return ToolOutcome(
                        status="error",
                        preview=str(exc),
                        error_name=type(exc).__name__,
                    )
                lines = [
                    f"{p}:{ln}: {txt}"
                    for p, ln, txt in hits
                    if not is_sensitive_rel_path(p)
                ]
                return ToolOutcome(status="ok", preview="\n".join(lines)[:_MAX_PREVIEW_CHARS] or "(no matches)")
            try:
                rx = validate_safe_regex(pat_str)
            except UnsafeRegexError as exc:
                return ToolOutcome(
                    status="error",
                    preview=f"Invalid or unsafe regex: {exc}",
                    error_name="InvalidRegex",
                )
            root = Path(tctx.root_path).resolve()
            try:
                base = resolve_workspace_path(tctx.root_path, sub) if sub else root
                if sub:
                    assert_resolved_not_sensitive(tctx.root_path, base, sub)
            except ApiHttpError as exc:
                return ToolOutcome(
                    status="error",
                    preview=exc.message,
                    error_name="SensitivePathError" if exc.code == "sensitive_path_blocked" else "InvalidPath",
                )
            if base.is_symlink():
                return ToolOutcome(
                    status="error",
                    preview="Symlink targets are not allowed in grep.",
                    error_name="InvalidPath",
                )
            hits_out: list[str] = []
            candidates = [base] if base.is_file() else sorted(base.rglob("*"))
            for p in candidates:
                if len(hits_out) >= limit or p.is_symlink() or not p.is_file() or not fnmatch.fnmatch(p.name, glob_pat):
                    continue
                try:
                    rel_raw = p.relative_to(root)
                except ValueError:
                    continue
                # Reject any symlink ancestor between workspace root and candidate.
                cur = root
                has_symlink_ancestor = False
                for part in rel_raw.parts:
                    cur = cur / part
                    if cur.is_symlink():
                        has_symlink_ancestor = True
                        break
                if has_symlink_ancestor:
                    continue
                rel_p = rel_raw.as_posix()
                if is_sensitive_rel_path(rel_p):
                    continue
                try:
                    if not p.resolve().is_relative_to(root):
                        continue
                    if p.stat().st_size > _MAX_GREP_FILE_BYTES:
                        continue
                    for lineno, line in enumerate(p.read_text("utf-8", errors="replace").splitlines(), 1):
                        if rx.search(line):
                            hits_out.append(f"{rel_p}:{lineno}: {line}")
                            if len(hits_out) >= limit:
                                break
                except OSError:
                    continue
            return ToolOutcome(status="ok", preview="\n".join(hits_out)[:_MAX_PREVIEW_CHARS] or "(no matches)")

        if name == "subagent":
            if ctx.subagent_runner is None or tctx.budget is None:
                return ToolOutcome(status="error", preview="SubagentRunner is not enabled.", error_name="SubagentDisabled")
            res = await ctx.subagent_runner.delegate(
                parent_session_id=tctx.session_id,
                parent_origin=tctx.origin,
                budget=tctx.budget,
                task=str(args.get("task", "")),
                context_refs=tuple(str(x) for x in args.get("context_refs", ())),
                expected=str(args.get("expected", "")),
                model=tctx.model,
            )
            output_text = res.summary or (res.error or res.status)
            sub_ev = (
                frozenset({f"subagent:{sha256_text(output_text)[:16]}"})
                if res.status == "ok"
                else frozenset()
            )
            return ToolOutcome(
                status="ok" if res.status == "ok" else "error",
                preview=output_text,
                evidence=sub_ev,
                error_name="" if res.status == "ok" else (res.stop_reason or "SubagentError"),
            )

        if name == "mcp_call":
            if ctx.mcp is None:
                return ToolOutcome(status="error", preview="McpPort is not configured.", error_name="McpDisabled")
            res = await ctx.mcp.call(
                str(args["server"]), str(args["tool"]), dict(args.get("args") or {}), timeout_s
            )
            return ToolOutcome(status="ok", preview=json.dumps(res, ensure_ascii=False)[:_MAX_PREVIEW_CHARS])

        if name == "compute_submit":
            if ctx.compute is None:
                return ToolOutcome(status="error", preview="ComputePort is not configured.", error_name="ComputeDisabled")
            run_id = f"rj_{uuid.uuid4().hex[:10]}"
            job = JobSpec(
                run_id=run_id,
                host=str(args["host"]),
                script=str(args["script"]),
                workdir=str(args.get("workdir") or tctx.root_path),
                inputs=tuple(str(x) for x in args.get("inputs", ())),
                cpus=int(args.get("cpus", 1)),
                mem_mb=int(args.get("mem_mb", 4096)),
                gpus=int(args.get("gpus", 0)),
                wall_min=int(args.get("wall_min", 60)),
            )
            ref = await ctx.compute.submit(job)
            # N-P1-4: record durable remote run row in the project ledger.
            with ctx.store._lock:
                record_run_start(
                    ctx.store.conn,
                    run_id=run_id,
                    project_id=tctx.project_id,
                    session_id=tctx.session_id,
                    turn_id=turn_id,
                    title=f"Remote job on {job.host}",
                    lang="bash",
                    code=job.script,
                    target=job.host,
                    remote_ref=ref,
                    inputs=[{"path": p} for p in job.inputs],
                    status="queued",
                    blob_dir=ctx.store.blobs_dir,
                )
            ctx.ws_hub.notify(tctx.session_id)
            return ToolOutcome(
                status="ok",
                preview=json.dumps({"job_ref": ref, "host": job.host, "run_id": run_id}),
                evidence=frozenset({f"job:{ref}"}),
                run_id=run_id,
            )

        return ToolOutcome(status="error", preview=f"Unknown tool: {name}", error_name="UnknownTool")

    def make_unverified_fn(self) -> Callable[[str], tuple[str, ...]]:
        """Return a Stage 1 unverified-claim checker for ``TurnLoop.unverified_fn``."""

        def _check(text: str) -> tuple[str, ...]:
            if not text:
                return ()
            ctx = self._ctx_getter()
            if ctx.stage1_reviewer is None:
                return ()
            tctx = _CURRENT_TOOL_CTX.get()
            if tctx is None:
                return ()
            try:
                turn_id = (
                    ctx.turn_loop.active_turn_for_session(tctx.session_id)
                    if isinstance(ctx.turn_loop, ContextTurnLoop)
                    else None
                )
                payload, _ = gather_review_payload(
                    ctx.store,
                    sid=tctx.session_id,
                    pid=tctx.project_id,
                    subject_text=text,
                    subject_item_id=None,
                    subject_av_id=None,
                    turn_id=turn_id,
                    include_stage2_context=False,
                )
                res = ctx.stage1_reviewer(payload)
                if "unverified" in res:
                    return tuple(str(x) for x in res["unverified"])
                return tuple(
                    str(f.get("quote", ""))
                    for f in res.get("failures", ())
                    if f.get("gate") in ("G3", "G15") or f.get("rule") in ("G3", "G15")
                )
            except Exception:
                return ()

        return _check

    def make_review_fn(self) -> Callable[[str], Awaitable[list[str]]]:
        """Return an async review callback for ``AutoMode`` ``auto_finish`` (P2-22)."""

        async def _review(summary: str) -> list[str]:
            ctx = self._ctx_getter()
            if ctx.stage1_reviewer is None:
                return []
            tctx = _CURRENT_TOOL_CTX.get()
            if tctx is None:
                return []
            turn_id = (
                ctx.turn_loop.active_turn_for_session(tctx.session_id)
                if isinstance(ctx.turn_loop, ContextTurnLoop)
                else None
            )
            run_stage2 = False
            if ctx.stage2_reviewer is not None:
                prow = ctx.store.fetchone(
                    "SELECT data_class FROM project WHERE id = ?", (tctx.project_id,)
                )
                restricted = prow is not None and str(prow["data_class"]) == "restricted"
                local_ok = (
                    ctx.is_model_local(ctx.reviewer_model or ctx.default_model)
                    if ctx.is_model_local is not None
                    else False
                )
                run_stage2 = not restricted or local_ok

            payload, subject_sha = gather_review_payload(
                ctx.store,
                sid=tctx.session_id,
                pid=tctx.project_id,
                subject_text=summary,
                subject_item_id=None,
                subject_av_id=None,
                turn_id=turn_id,
                include_stage2_context=run_stage2,
                include_known_dismissed=True,
                include_subject_sha=run_stage2,
            )
            known_dismissed = set(payload.get("known_dismissed", ()))
            stage1_out = ctx.stage1_reviewer(payload)
            findings: list[str] = []
            for gf in stage1_out.get("failures", ()):
                rule = str(gf.get("rule") or gf.get("gate") or "gate")
                sev = str(gf.get("severity") or "major_methodological")
                quote = str(gf.get("quote") or "").strip() or "<subject>"
                fp = str(gf.get("fingerprint") or sha256_text(f"gate|{rule}|{quote}")[:16])
                if fp in known_dismissed or sev == "advisory":
                    continue
                findings.append(f"[{rule}/{sev}] {quote}: {gf.get('problem', 'Check failed.')}")

            # Run Stage 2 review if configured and permitted for project data_class.
            if run_stage2 and ctx.stage2_reviewer is not None:
                try:
                    s2_out = await ctx.stage2_reviewer(
                        {
                            **payload,
                            "stage1": stage1_out,
                            "subject_sha256": subject_sha,
                            "user_clicked": False,
                        }
                    )
                    for mf in s2_out.get("findings", ()):
                        rule = str(mf.get("rule") or "model")
                        sev = str(mf.get("severity") or "major_methodological")
                        quote = str(mf.get("quote") or "").strip() or "<subject>"
                        fp = str(
                            mf.get("fingerprint")
                            or sha256_text(f"model|{rule}|{quote}")[:16]
                        )
                        if fp in known_dismissed or sev == "advisory":
                            continue
                        findings.append(
                            f"[{rule}/{sev}] {quote}: {mf.get('problem', 'Model review finding.')}"
                        )
                except Exception:
                    pass
            return findings

        return _review
