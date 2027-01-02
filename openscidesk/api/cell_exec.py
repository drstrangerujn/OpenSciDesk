"""openscidesk/api/cell_exec.py - shared 12-method CellHostBridge & cell execution service."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import csv
import io
import json
import mimetypes
import time
import uuid
from pathlib import Path
from typing import Any, Literal

from openscidesk.api.context import ApiContext
from openscidesk.api.http_util import (
    assert_not_sensitive_path,
    assert_resolved_not_sensitive,
    ensure_llm_allowed,
    is_synthetic_uri_root,
    resolve_workspace_path,
    row_dict,
    validate_rel_path,
)
from openscidesk.api.routes.artifacts import persist_project_artifact
from openscidesk.api.security import ApiHttpError
from openscidesk.control.events import ApprovalAnswer, Code, CodeResult
from openscidesk.control.ledger import (
    append_item,
    canonical_json,
    code_sha256,
    finish_run,
    now_ms,
    record_reported_value,
    record_run_start,
    sha256_bytes,
)
from openscidesk.control.turns import Budget, TurnBudget
from openscidesk.runtime.ports import CellEvent, SandboxSpec

ENV_LOCK_TIMEOUT_S = 5.0
MAX_CELL_OUTPUT_BYTES = 2_097_152  # 2 MiB cap (P2-21)

_ACTIVE_CELL_CTX: contextvars.ContextVar[tuple[str, str | None] | None] = (
    contextvars.ContextVar("osd_active_cell", default=None)
)


class _BoundedOutputBuffer:
    """Caps captured stdout/stderr at ``max_bytes`` with an explicit truncation notice."""

    def __init__(self, max_bytes: int = MAX_CELL_OUTPUT_BYTES) -> None:
        self.max_bytes = max(1, int(max_bytes))
        self._chunks: list[str] = []
        self._kept_bytes = 0
        self.omitted_bytes = 0

    def append(self, text: str) -> None:
        if not text:
            return
        raw = text.encode("utf-8", errors="replace")
        if self._kept_bytes >= self.max_bytes:
            self.omitted_bytes += len(raw)
            return
        avail = self.max_bytes - self._kept_bytes
        if len(raw) <= avail:
            self._chunks.append(text)
            self._kept_bytes += len(raw)
            return
        kept_str = raw[:avail].decode("utf-8", errors="ignore")
        kept_len = len(kept_str.encode("utf-8"))
        if kept_str:
            self._chunks.append(kept_str)
        self._kept_bytes = self.max_bytes
        self.omitted_bytes += len(raw) - kept_len

    def render(self) -> str:
        body = "".join(self._chunks)
        if self.omitted_bytes > 0:
            return f"{body}\n...[output truncated: {self.omitted_bytes} bytes omitted]\n"
        return body

    def __bool__(self) -> bool:
        return bool(self._chunks) or self.omitted_bytes > 0


def _table_meta(raw: bytes, rel_path: str) -> dict[str, Any]:
    if not rel_path.lower().endswith((".csv", ".tsv")):
        return {}
    delim = "\t" if rel_path.lower().endswith(".tsv") else ","
    try:
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8", "replace")), delimiter=delim))
    except Exception:
        return {}
    if not rows:
        return {"rows": 0, "cols": 0, "nulls": {}}
    hdr, body = rows[0], rows[1:]
    nulls = {c: sum(1 for r in body if i >= len(r) or r[i].strip() == "") for i, c in enumerate(hdr)}
    return {"rows": len(body), "cols": len(hdr), "nulls": nulls}


class _RunCellHost:
    """Implements all 12 CellHostBridge methods (O16 §4.2) for kernel workers."""

    def __init__(
        self,
        ctx: ApiContext,
        *,
        project_id: str,
        project_root: str,
        session_id: str,
        turn_id: str | None = None,
        budget: Budget | None = None,
        kernel_id: str | None = None,
        turn_model: str | None = None,
    ) -> None:
        self._ctx = ctx
        self._store = ctx.store
        self._project_id = project_id
        self._project_root = project_root
        self._session_id = session_id
        self._turn_id = turn_id
        self._budget = budget
        self._kernel_id = kernel_id
        self._turn_model = turn_model
        self.reported_names: list[str] = []
        self.inputs: list[dict[str, Any]] = []
        self.artifact_ids: list[str] = []
        self._pending_approval_ids: set[str] = set()
        self._human_wait_count = 0
        self.wait_started = asyncio.Event()
        self.wait_ended = asyncio.Event()
        self.wait_ended.set()

    @property
    def is_waiting_human(self) -> bool:
        return self._human_wait_count > 0

    def _begin_human_wait(self) -> None:
        self._human_wait_count += 1
        self.wait_ended.clear()
        self.wait_started.set()

    def _end_human_wait(self) -> None:
        self._human_wait_count = max(0, self._human_wait_count - 1)
        if self._human_wait_count == 0:
            self.wait_started.clear()
            self.wait_ended.set()

    def _expire_approval(self, approval_id: str) -> None:
        stamp = now_ms()
        changed = False
        with contextlib.suppress(Exception):
            with self._store.tx() as db:
                cur = db.execute(
                    "UPDATE approval SET status = 'expired', decided_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (stamp, approval_id),
                )
                if cur.rowcount > 0:
                    changed = True
                    with contextlib.suppress(Exception):
                        append_item(
                            db,
                            self._session_id,
                            "system",
                            ApprovalAnswer(
                                approval_id=approval_id,
                                decision="expired",
                                scope="once",
                            ),
                            turn_id=self._turn_id,
                            ts=stamp,
                        )
        self._ctx.resolve_approval_waiter(approval_id, ("expired", None))
        if changed:
            self._ctx.ws_hub.notify(self._session_id)

    def expire_pending_approvals(self) -> None:
        for aid in list(self._pending_approval_ids):
            self._pending_approval_ids.discard(aid)
            self._expire_approval(aid)

    def _save_file_artifact(
        self,
        run_id: str,
        rel_path: str,
        kind: Literal["figure", "table", "document", "code", "data", "other"],
        *,
        title: str = "",
        meta: dict[str, Any] | None = None,
    ) -> str:
        safe_rel = validate_rel_path(rel_path)
        assert_not_sensitive_path(safe_rel)
        target = resolve_workspace_path(self._project_root, safe_rel)
        assert_resolved_not_sensitive(self._project_root, target, safe_rel)
        if not target.is_file():
            raise FileNotFoundError(f"Workspace file not found: {safe_rel}")
        raw = target.read_bytes()
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        full_meta = dict(meta or {})
        if kind == "table":
            full_meta.update(_table_meta(raw, safe_rel))
        art = persist_project_artifact(
            self._ctx,
            project_id=self._project_id,
            rel_path=safe_rel,
            raw=raw,
            kind=kind,
            title=title or target.name,
            mime=mime,
            run_id=run_id,
            session_id=self._session_id,
            meta=full_meta,
        )
        self.artifact_ids.append(str(art["id"]))
        return str(art["version"]["id"])

    async def call(self, run_id: str, method: str, args: dict[str, Any]) -> Any:
        if method == "report":
            name = str(args["name"])
            ci_raw = args.get("ci")
            ci = (
                (float(ci_raw[0]), float(ci_raw[1]))
                if isinstance(ci_raw, (list, tuple)) and len(ci_raw) == 2
                else None
            )
            with self._store._lock:
                vid = record_reported_value(
                    self._store.conn,
                    run_id=run_id,
                    name=name,
                    value=args.get("value"),
                    unit=args.get("unit"),
                    n=args.get("n"),
                    ci=ci,
                    ci_level=args.get("ci_level"),
                    p=args.get("p"),
                    method=args.get("method"),
                )
            self.reported_names.append(name)
            return {"value_id": vid, "name": name}

        if method == "save":
            return self._save_file_artifact(
                run_id,
                str(args["path"]),
                "other",
                title=str(args.get("title") or args.get("caption") or ""),
                meta={"caption": str(args.get("caption", ""))},
            )
        if method == "figure":
            return self._save_file_artifact(
                run_id,
                str(args["path"]),
                "figure",
                title=str(args.get("caption") or ""),
                meta={"caption": str(args.get("caption", "")), "dpi": int(args.get("dpi", 200))},
            )
        if method == "table":
            return self._save_file_artifact(
                run_id,
                str(args["path"]),
                "table",
                title=str(args.get("caption") or ""),
                meta={"caption": str(args.get("caption", "")), "index": bool(args.get("index", False))},
            )
        if method == "load":
            ref = str(args["ref"])
            row = self._store.fetchone(
                """SELECT a.path, av.sha256 FROM artifact a
                   JOIN artifact_version av ON av.artifact_id = a.id
                   WHERE a.project_id = ? AND a.deleted_at IS NULL
                     AND (av.id = ? OR a.id = ? OR a.path = ?)
                   ORDER BY av.version_no DESC LIMIT 1""",
                (self._project_id, ref, ref, ref),
            )
            if row is None:
                raise FileNotFoundError(f"Artifact reference not found: {ref}")
            rel_path = validate_rel_path(str(row["path"]))
            assert_not_sensitive_path(rel_path)
            dest = resolve_workspace_path(self._project_root, rel_path)
            assert_resolved_not_sensitive(self._project_root, dest, rel_path)
            if dest.is_symlink():
                raise PermissionError(f"Refusing to overwrite symlink: {rel_path}")
            if not dest.is_file():
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(self._store.get_blob(str(row["sha256"]), verify=True))
            return str(dest)

        if method == "input":
            safe_rel = validate_rel_path(str(args["path"]))
            assert_not_sensitive_path(safe_rel)
            target = resolve_workspace_path(self._project_root, safe_rel)
            assert_resolved_not_sensitive(self._project_root, target, safe_rel)
            if not target.is_file():
                raise FileNotFoundError(f"Input file not found: {safe_rel}")
            raw = target.read_bytes()
            self.inputs.append({"path": safe_rel, "sha256": sha256_bytes(raw), "size": len(raw)})
            return str(target)

        if method == "progress":
            done = float(args.get("done", 0.0))
            note = str(args.get("note", ""))
            self._ctx.ws_hub.push_live(
                self._session_id, f"run:{run_id}", json.dumps({"done": done, "note": note}) + "\n"
            )
            return None

        if method == "ask":
            q = str(args.get("question", ""))
            opts = list(args.get("options", ()))
            with self._store._lock:
                aid, _ = self._ctx.approvals.request(
                    project_id=self._project_id,
                    session_id=self._session_id,
                    turn_id=self._turn_id,
                    trigger="question",
                    rule="question:cell_ask",
                    summary=q,
                    action={"question": q, "options": opts},
                )
            self._ctx.ws_hub.notify(self._session_id)
            self._pending_approval_ids.add(aid)
            self._begin_human_wait()
            try:
                decision, answer = await self._ctx.wait_for_approval(aid)
            except asyncio.CancelledError:
                self._pending_approval_ids.discard(aid)
                self._expire_approval(aid)
                raise
            finally:
                self._pending_approval_ids.discard(aid)
                self._end_human_wait()
            if decision != "approved":
                raise PermissionError(f"ask {decision}")
            return answer if answer is not None else ""

        if method == "tool":
            tool_name = str(args.get("name", ""))
            if tool_name in ("run_python", "run_r"):
                target_lang = "python" if tool_name == "run_python" else "r"
                target_kid = f"k_{self._session_id}_{target_lang}"
                if (
                    self._kernel_id is not None
                    or target_kid in self._ctx.active_kernels
                    or self._session_id in self._ctx.active_cell_sessions
                ):
                    raise RuntimeError(
                        f"Re-entrant {tool_name!r} call is not allowed from inside a running cell."
                    )
            eff_budget = self._budget if self._budget is not None else TurnBudget()
            self._begin_human_wait()
            try:
                return await self._ctx.turn_loop.cell_host_call(
                    session_id=self._session_id,
                    project_id=self._project_id,
                    turn_id=self._turn_id,
                    budget=eff_budget,
                    method="tool",
                    args=args,
                )
            finally:
                self._end_human_wait()

        if method == "llm":
            eff_model = args.get("model") or self._turn_model
            try:
                ensure_llm_allowed(
                    self._ctx,
                    project_id=self._project_id,
                    model=eff_model,
                )
            except ApiHttpError as exc:
                raise PermissionError(f"{exc.code}: {exc.message}") from exc
            eff_budget = self._budget if self._budget is not None else TurnBudget()
            return await self._ctx.turn_loop.cell_host_call(
                session_id=self._session_id,
                project_id=self._project_id,
                turn_id=self._turn_id,
                budget=eff_budget,
                method="llm",
                args=args,
                default_model_override=self._turn_model,
            )

        if method == "submit":
            if self._ctx.compute is None:
                raise RuntimeError("ComputePort is not configured.")
            res = args.get("resources") or {}
            submit_args = {
                "host": str(args["host"]),
                "script": str(args["script"]),
                "workdir": str(res.get("workdir", self._project_root)),
                "inputs": list(args.get("inputs", ())),
                "cpus": int(res.get("cpus", 1)),
                "mem_mb": int(res.get("mem_mb", 4096)),
                "gpus": int(res.get("gpus", 0)),
                "wall_min": int(res.get("wall_min", 60)),
            }
            eff_budget = self._budget if self._budget is not None else TurnBudget()
            self._begin_human_wait()
            try:
                raw_preview = await self._ctx.turn_loop.cell_host_call(
                    session_id=self._session_id,
                    project_id=self._project_id,
                    turn_id=self._turn_id,
                    budget=eff_budget,
                    method="submit",
                    args=submit_args,
                )
            finally:
                self._end_human_wait()
            try:
                parsed = json.loads(str(raw_preview))
                if isinstance(parsed, dict) and "job_ref" in parsed:
                    return str(parsed["job_ref"])
            except ValueError:
                pass
            return str(raw_preview)

        if method == "job":
            if self._ctx.compute is None:
                raise RuntimeError("ComputePort is not configured.")
            jid = str(args["job_id"])
            host_alias = str(args.get("host", "default"))
            states = await self._ctx.compute.poll(host_alias, [jid])
            if not states:
                return {"ref": jid, "state": "unknown"}
            st = states[0]
            return {
                "ref": st.ref,
                "state": st.state,
                "exit_code": st.exit_code,
                "core_hours": st.core_hours,
            }

        raise ValueError(f"Unsupported cell host method: {method!r}")


def _finalize_cell_run(
    ctx: ApiContext,
    *,
    run_id: str,
    session_id: str,
    turn_id: str | None,
    call_id: str | None,
    host_bridge: _RunCellHost,
    out_buf: _BoundedOutputBuffer,
    final_status: Literal["ok", "error", "interrupted"],
    err_msg: str | None,
    env_lock_override: dict[str, Any] | None,
    elapsed_ms: int,
) -> dict[str, Any]:
    out_text = out_buf.render()
    out_bytes = out_text.encode("utf-8")
    with ctx.store._lock:
        if host_bridge.inputs:
            with ctx.store.tx() as db:
                db.execute(
                    "UPDATE run SET inputs = ? WHERE id = ? AND status IN ('queued','running')",
                    (canonical_json(host_bridge.inputs).decode("utf-8"), run_id),
                )
        digest = finish_run(
            ctx.store.conn,
            run_id=run_id,
            status=final_status,
            output_bytes=out_bytes,
            env_lock=env_lock_override,
            error_name="RunError" if final_status == "error" else None,
            blob_dir=ctx.store.blobs_dir,
        )
        run_row = ctx.store.conn.execute("SELECT * FROM run WHERE id = ?", (run_id,)).fetchone()
        rv_rows = ctx.store.conn.execute(
            "SELECT * FROM reported_value WHERE run_id = ? ORDER BY id ASC", (run_id,)
        ).fetchall()
        append_item(
            ctx.store.conn,
            session_id,
            "system",
            CodeResult(
                status=final_status,
                ms=elapsed_ms,
                call_id=call_id,
                env_sha256=run_row["env_sha256"],
                result_digest=digest,
                error=err_msg,
                reported=host_bridge.reported_names,
            ),
            turn_id=turn_id,
            text=out_text if out_text else None,
            run_id=run_id,
            blob_sha256=run_row["output_sha256"],
        )

    ctx.ws_hub.notify(session_id)
    result = row_dict(run_row)
    result["reported_values"] = [row_dict(r) for r in rv_rows]
    result["output"] = out_text
    result["error"] = err_msg
    return result


async def execute_cell_run(
    ctx: ApiContext,
    *,
    session_id: str,
    project_id: str,
    project_root: str,
    lang: Literal["python", "r", "bash"],
    code: str,
    title: str = "Cell",
    turn_id: str | None = None,
    call_id: str | None = None,
    timeout_s: float = 60.0,
    budget: Budget | None = None,
    cwd: str = "",
    turn_model: str | None = None,
) -> dict[str, Any]:
    """Execute a python/r/bash cell, record ledger rows/items, and return serialized run."""
    if lang not in ("python", "r", "bash"):
        raise ApiHttpError(422, "unsupported_language", f"Unsupported language: {lang!r}")

    kernel_id = f"k_{session_id}_{lang}" if lang in ("python", "r") else None
    active_cell = _ACTIVE_CELL_CTX.get()
    if (
        kernel_id is not None
        and active_cell is not None
        and active_cell[0] == session_id
    ):
        raise RuntimeError(
            f"Re-entrant {lang!r} cell execution is not allowed from inside a running cell."
        )

    run_id = f"r_{uuid.uuid4().hex[:12]}"
    t0 = time.monotonic()
    synthetic_root = is_synthetic_uri_root(project_root)
    cwd_abs = project_root if synthetic_root else str(Path(project_root).resolve())

    if kernel_id is not None and ctx.kernel is not None:
        cfg_fn = getattr(ctx.kernel, "configure_kernel", None)
        if callable(cfg_fn) and not synthetic_root:
            cfg_fn(kernel_id, lang=lang, cwd=cwd_abs)
        supports_fn = getattr(ctx.kernel, "supports_lang", None)
        if callable(supports_fn) and not supports_fn(lang):
            raise ApiHttpError(
                422,
                "unsupported_language",
                f"Language {lang!r} is not supported by this kernel.",
            )

    epoch = ctx.kernel_epoch(kernel_id) if kernel_id is not None else 0
    default_env: dict[str, Any] = {"v": 1, "lang": lang, "packages": []}
    with ctx.store._lock:
        record_run_start(
            ctx.store.conn,
            run_id=run_id,
            project_id=project_id,
            session_id=session_id,
            turn_id=turn_id,
            title=title,
            lang=lang,
            code=code,
            kernel_id=kernel_id,
            kernel_epoch=epoch,
            env_lock=default_env,
            status="running",
            blob_dir=ctx.store.blobs_dir,
        )
        append_item(
            ctx.store.conn,
            session_id,
            "user" if call_id is None else "assistant",
            Code(lang=lang, code_sha256=code_sha256(code), call_id=call_id),
            turn_id=turn_id,
            text=code,
            run_id=run_id,
        )

    host_bridge = _RunCellHost(
        ctx,
        project_id=project_id,
        project_root=cwd_abs,
        session_id=session_id,
        turn_id=turn_id,
        budget=budget,
        kernel_id=kernel_id,
        turn_model=turn_model,
    )
    out_buf = _BoundedOutputBuffer(MAX_CELL_OUTPUT_BYTES)
    final_status: Literal["ok", "error", "interrupted"] = "ok"
    err_msg: str | None = None
    env_lock_override: dict[str, Any] | None = None
    finalized = False

    cur_task = asyncio.current_task()
    if cur_task is not None:
        ctx.active_cell_tasks.setdefault(session_id, set()).add(cur_task)
    ctx.active_cell_sessions.add(session_id)
    if kernel_id is not None:
        ctx.active_kernels.add(kernel_id)
    cell_tok = _ACTIVE_CELL_CTX.set((session_id, kernel_id))

    try:
        if synthetic_root:
            final_status = "error"
            err_msg = (
                f"project_root_unset: Project workspace root {project_root!r} "
                "is not an existing local directory."
            )
        elif lang == "bash":
            try:
                host_port = ctx.get_host_for_root(cwd_abs)
            except Exception as exc:
                host_port = None
                final_status = "error"
                err_msg = f"{type(exc).__name__}: {exc}"
            if err_msg is None and host_port is None:
                final_status = "error"
                err_msg = "HostPort is not configured for bash execution."
            elif err_msg is None and host_port is not None:
                bash_cwd = ""
                if cwd and cwd.strip() not in ("", "."):
                    try:
                        safe_cwd = validate_rel_path(cwd)
                        assert_not_sensitive_path(safe_cwd)
                        resolved_cwd = resolve_workspace_path(cwd_abs, safe_cwd)
                        assert_resolved_not_sensitive(cwd_abs, resolved_cwd, safe_cwd)
                        if not resolved_cwd.is_dir():
                            raise FileNotFoundError(f"Directory not found: {safe_cwd}")
                        bash_cwd = safe_cwd
                    except Exception as exc:
                        final_status = "error"
                        err_msg = f"{type(exc).__name__}: {exc}"
                if err_msg is None:
                    try:
                        spec = SandboxSpec(rw=(cwd_abs,), network="none")
                        async for pev in host_port.bash(code, bash_cwd, timeout_s, spec):
                            if pev.kind in ("stdout", "stderr") and pev.text:
                                out_buf.append(pev.text)
                            elif pev.kind == "exit" and pev.code not in (None, 0):
                                final_status = "error"
                                err_msg = f"bash exited with code {pev.code}"
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        final_status = "error"
                        err_msg = f"{type(exc).__name__}: {exc}"
        elif ctx.kernel is not None and kernel_id is not None:
            inner_timeout_s = max(float(timeout_s), 86400.0)
            aiter = ctx.kernel.execute(
                kernel_id, run_id, code, inner_timeout_s, host_bridge
            ).__aiter__()
            remaining_s = max(0.05, float(timeout_s))
            next_task: asyncio.Task[CellEvent] | None = None
            timed_out = False
            grace_deadline = 0.0
            try:
                while True:
                    if next_task is None:
                        next_task = asyncio.create_task(aiter.__anext__())
                    if host_bridge.is_waiting_human and not timed_out:
                        end_wait = asyncio.create_task(host_bridge.wait_ended.wait())
                        try:
                            done, _ = await asyncio.wait(
                                {next_task, end_wait},
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                        finally:
                            if not end_wait.done():
                                end_wait.cancel()
                                with contextlib.suppress(asyncio.CancelledError, BaseException):
                                    await end_wait
                        if next_task in done:
                            try:
                                ev = next_task.result()
                            except StopAsyncIteration:
                                break
                            finally:
                                next_task = None
                            if ev.kind in ("stdout", "stderr", "display") and ev.text:
                                out_buf.append(ev.text)
                            elif ev.kind == "done":
                                if ev.status in ("ok", "error", "interrupted"):
                                    final_status = ev.status
                                if ev.error:
                                    err_msg = ev.error
                                break
                        continue

                    wait_limit = (
                        (grace_deadline - time.monotonic()) if timed_out else remaining_s
                    )
                    if wait_limit <= 0:
                        if not timed_out:
                            timed_out = True
                            grace_deadline = time.monotonic() + 1.5
                            with contextlib.suppress(Exception):
                                await ctx.kernel.interrupt(kernel_id)
                            continue
                        final_status = "error"
                        err_msg = f"cell execution timed out after {timeout_s}s"
                        break

                    start_wait = asyncio.create_task(host_bridge.wait_started.wait())
                    slice_t0 = time.monotonic()
                    try:
                        done, _ = await asyncio.wait(
                            {next_task, start_wait},
                            timeout=wait_limit,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        if not start_wait.done():
                            start_wait.cancel()
                            with contextlib.suppress(asyncio.CancelledError, BaseException):
                                await start_wait
                    if not timed_out:
                        remaining_s = max(0.0, remaining_s - (time.monotonic() - slice_t0))

                    if next_task in done:
                        try:
                            ev = next_task.result()
                        except StopAsyncIteration:
                            break
                        finally:
                            next_task = None
                        if ev.kind in ("stdout", "stderr", "display") and ev.text:
                            out_buf.append(ev.text)
                        elif ev.kind == "done":
                            if ev.status in ("ok", "error", "interrupted"):
                                final_status = ev.status
                            if ev.error:
                                err_msg = ev.error
                            break
                    elif host_bridge.is_waiting_human:
                        continue
                    else:
                        if not timed_out:
                            timed_out = True
                            grace_deadline = time.monotonic() + 1.5
                            with contextlib.suppress(Exception):
                                await ctx.kernel.interrupt(kernel_id)
                            continue
                        final_status = "error"
                        err_msg = f"cell execution timed out after {timeout_s}s"
                        break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                final_status = "error"
                err_msg = f"{type(exc).__name__}: {exc}"
            finally:
                if next_task is not None and not next_task.done():
                    next_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, BaseException):
                        await next_task
                aclose = getattr(aiter, "aclose", None)
                if callable(aclose):
                    with contextlib.suppress(asyncio.CancelledError, BaseException):
                        await aclose()

            # Isolate env_lock capture with bounded timeout; never flip an ok cell to error.
            try:
                lock_bytes = await asyncio.wait_for(
                    ctx.kernel.env_lock(kernel_id), timeout=ENV_LOCK_TIMEOUT_S
                )
                if lock_bytes:
                    parsed = json.loads(lock_bytes.decode("utf-8"))
                    if isinstance(parsed, dict):
                        env_lock_override = parsed
            except asyncio.CancelledError:
                raise
            except Exception:
                env_lock_override = {
                    "v": 1,
                    "lang": lang,
                    "packages": [],
                    "status": "lock unavailable",
                }
    except asyncio.CancelledError:
        host_bridge.expire_pending_approvals()
        elapsed_ms = max(1, int((time.monotonic() - t0) * 1000))
        _finalize_cell_run(
            ctx,
            run_id=run_id,
            session_id=session_id,
            turn_id=turn_id,
            call_id=call_id,
            host_bridge=host_bridge,
            out_buf=out_buf,
            final_status="interrupted",
            err_msg=err_msg or "interrupted",
            env_lock_override=env_lock_override,
            elapsed_ms=elapsed_ms,
        )
        finalized = True
        raise
    except Exception as exc:
        final_status = "error"
        err_msg = f"{type(exc).__name__}: {exc}"
    finally:
        _ACTIVE_CELL_CTX.reset(cell_tok)
        if kernel_id is not None:
            ctx.active_kernels.discard(kernel_id)
        if cur_task is not None:
            bucket = ctx.active_cell_tasks.get(session_id)
            if bucket is not None:
                bucket.discard(cur_task)
                if not bucket:
                    ctx.active_cell_tasks.pop(session_id, None)
                    ctx.active_cell_sessions.discard(session_id)
        else:
            ctx.active_cell_sessions.discard(session_id)

    assert not finalized
    elapsed_ms = max(1, int((time.monotonic() - t0) * 1000))
    return _finalize_cell_run(
        ctx,
        run_id=run_id,
        session_id=session_id,
        turn_id=turn_id,
        call_id=call_id,
        host_bridge=host_bridge,
        out_buf=out_buf,
        final_status=final_status,
        err_msg=err_msg,
        env_lock_override=env_lock_override,
        elapsed_ms=elapsed_ms,
    )
