"""In-turn, tool-enabled, converging multi-round review-repair loop.

Replaces the disconnected pair of passive read-only ``Reviewer`` cards and
tool-less text rewrites when OpenSciDesk model slots are configured:

1. Round 1 (baseline): audits the candidate with L0 deterministic gates
   (excluding internal artifacts) and L2 independent Reviewer armed with a
   bounded, high-signal evidence bundle (executed code + stdout/stderr,
   tool inputs + outputs, recent session conversation context, and readable
   artifact excerpts).
2. When actionable high/medium findings exist and ``review_mode == "auto_fix"``,
   feeds findings back to the full-tool Author loop (SSH, Python/R, file
   readers, document editors) with targeted-edit and evidence-backed pushback
   guidance so valid defects are actually fixed while sound sections stay intact.
3. Rounds 2..N (diff-scoped follow-up): avoids resending the entire draft and
   historical evidence — sends ``prior_open_findings``, the line-level
   ``candidate_diff`` (plus numbered excerpts around flagged anchors if
   unchanged), and only the new ``delta_evidence`` produced in that repair
   round, locking the reviewer to verifying prior issues and new edits only.
4. Uses :class:`ConvergenceTracker` to enforce strict progress on every round
   up to ``max_repair_rounds`` (default 5): if a round fails to fix prior
   findings, oscillates, diverges, makes no material change, or only needs
   user input, the loop stops immediately instead of spinning.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from io import TextIOWrapper
from pathlib import Path
from typing import Any

from openscidesk.dual_slot.profiles import (
    SLOTS_SETTING,
    ModelProfile,
    ModelSlotConfig,
    effective_max_repair_rounds,
    resolve_reviewer_selection,
)
from openscidesk.dual_slot.routes import default_author, load_profiles

from .async_review import get_async_review_config, partition_review_findings
from .convergence import ConvergenceTracker
from .deterministic_gates import (
    GateReceipt,
    blocks_review,
    is_internal_plumbing_artifact,
    run_deterministic_gates,
)
from .fast_auditor import run_fast_audit
from .prompt_config import load_review_prompt_config
from .readonly_probes import open_workspace_file
from .tier_policy import classify_review_tier

logger = logging.getLogger(__name__)

_DOCUMENT_EXTS = frozenset({".md", ".markdown", ".tex", ".txt", ".rst"})
_CODE_EXTS = frozenset({".py", ".r"})
_EXCERPT_EXTS = _CODE_EXTS | {".csv", ".tsv", ".json"}
_DOCUMENT_CHAR_LIMIT = 16_000
_ALL_DOCUMENTS_CHAR_LIMIT = 24_000
_ARTIFACT_EXCERPT_BUDGET = 4_000
_SENSITIVE_KEY_TOKENS = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "credential",
    "private_key",
)
_HIGH_SIGNAL_INPUT_KEYS = (
    "command",
    "cmd",
    "script",
    "code",
    "language",
    "path",
    "rel_path",
    "file_path",
    "filename",
    "query",
    "url",
    "alias",
    "host",
    "job_id",
    "sql",
    "expression",
    "pattern",
    "target",
    "outputs",
)
_CODE_LIKE_INPUT_KEYS = frozenset({"command", "cmd", "script", "code", "sql"})
_SHORT_CANDIDATE_REWRITE_THRESHOLD = 1400
_HIGH_CHANGE_RATIO_THRESHOLD = 0.70


def _safe_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()


def _clip(text: Any, limit: int) -> str:
    raw = str(text or "").strip()
    if limit <= 0:
        return ""
    if len(raw) <= limit:
        return raw
    if limit <= 3:
        return raw[:limit]
    return raw[: limit - 3] + "..."


def _clip_code(text: Any, limit: int) -> str:
    """Clip source code / commands keeping both head (setup) and tail (outputs)."""
    raw = str(text or "").strip()
    if limit <= 0:
        return ""
    if len(raw) <= limit:
        return raw
    marker = "\n... [truncated] ...\n"
    if limit <= len(marker) + 20:
        return _clip(raw, limit)
    body_budget = limit - len(marker)
    head_len = int(body_budget * 0.65)
    tail_len = body_budget - head_len
    return raw[:head_len].rstrip() + marker + raw[-tail_len:].lstrip()


def _is_sensitive_key(key: str) -> bool:
    low = str(key or "").lower()
    return any(tok in low for tok in _SENSITIVE_KEY_TOKENS)


def _compact_tool_input(inp: Any, *, in_limit: int = 500) -> Any:
    if inp in (None, "", {}, []):
        return None
    if isinstance(inp, Mapping):
        compact: dict[str, Any] = {}
        remaining = in_limit
        # Prioritize high-signal fields first, then remaining safe scalar keys.
        ordered_keys = [k for k in _HIGH_SIGNAL_INPUT_KEYS if k in inp] + [
            k for k in inp.keys() if k not in _HIGH_SIGNAL_INPUT_KEYS
        ]
        for key in ordered_keys:
            if remaining <= 24:
                break
            key_str = str(key)
            if _is_sensitive_key(key_str):
                compact[key_str] = "[redacted]"
                continue
            val = inp.get(key)
            if val in (None, "", [], {}):
                continue
            if isinstance(val, str):
                per_cap = min(remaining, 360 if key_str in _CODE_LIKE_INPUT_KEYS else 200)
                clipped = (
                    _clip_code(val, per_cap)
                    if key_str in _CODE_LIKE_INPUT_KEYS
                    else _clip(val, per_cap)
                )
                compact[key_str] = clipped
                remaining -= len(clipped)
            elif isinstance(val, (int, float, bool)):
                compact[key_str] = val
                remaining -= 12
            elif isinstance(val, Sequence):
                preview = [
                    _clip(item, 80)
                    for item in list(val)[:6]
                    if item not in (None, "")
                ]
                if preview:
                    compact[key_str] = preview
                    remaining -= sum(len(x) for x in preview)
            else:
                text = _clip(json.dumps(val, ensure_ascii=False, default=str), min(remaining, 180))
                compact[key_str] = text
                remaining -= len(text)
        return compact or None
    return _clip_code(inp, in_limit)


def _compact_step_record(
    step: Mapping[str, Any],
    *,
    in_limit: int = 450,
    out_limit: int = 500,
) -> dict[str, Any]:
    out = step.get("output")
    if isinstance(out, Mapping):
        compact_out: Any = {}
        for key in ("content", "summary", "error", "exit_code", "status", "count", "matches"):
            if key in out and out[key] not in (None, "", []):
                val = out[key]
                compact_out[key] = _clip(val, out_limit) if isinstance(val, str) else val
        if not compact_out:
            compact_out = _clip(json.dumps(out, ensure_ascii=False, default=str), out_limit)
    else:
        compact_out = _clip(out, out_limit)
    compact_in = _compact_tool_input(step.get("input"), in_limit=in_limit)
    rec: dict[str, Any] = {
        "kind": step.get("kind"),
        "title": _clip(step.get("title"), 120),
        "status": step.get("status"),
        "summary": _clip(step.get("summary"), 240),
        "output": compact_out,
    }
    if compact_in is not None:
        rec["input"] = compact_in
    return rec


def _is_internal_review_message(msg: Mapping[str, Any]) -> bool:
    if msg.get("_osd_internal_review"):
        return True
    meta = msg.get("metadata")
    if isinstance(meta, str) and meta.strip():
        try:
            meta = json.loads(meta)
        except ValueError:
            meta = None
    if isinstance(meta, Mapping) and meta.get("_osd_internal_review"):
        return True
    return False


def build_conversation_context(
    *,
    store: Any,
    root_frame_id: str,
    branch_id: str | None = None,
    current_user_request: str = "",
    max_messages: int = 6,
    char_budget: int = 2200,
) -> tuple[list[dict[str, str]], list[str]]:
    """Build bounded recent conversation context and compact prior user constraints.

    Returns ``(conversation_context, session_user_constraints)`` where:
    - ``conversation_context`` carries up to ``max_messages`` prior user/assistant
      turns (excluding the current turn's duplicate user prompt) for Round 1.
    - ``session_user_constraints`` carries compact prior user instructions
      (<= 800 chars total) for Round 2+ diff follow-ups so the reviewer respects
      agreements established earlier in the session without resending old prose.
    """
    if store is None or not callable(getattr(store, "list_messages", None)):
        return [], []
    raw_messages: list[Mapping[str, Any]] = []
    try:
        try:
            raw_messages = list(
                store.list_messages(
                    root_frame_id, branch_id=branch_id, limit=30, newest_first=True
                )
                or ()
            )
            raw_messages.reverse()
        except TypeError:
            try:
                raw_messages = list(
                    store.list_messages(root_frame_id, branch_id=branch_id, limit=30) or ()
                )
            except TypeError:
                raw_messages = list(store.list_messages(root_frame_id) or ())
    except Exception:  # noqa: BLE001
        return [], []

    filtered: list[dict[str, str]] = []
    for msg in raw_messages:
        if not isinstance(msg, Mapping) or _is_internal_review_message(msg):
            continue
        role = str(msg.get("role") or "").strip().lower()
        if role not in {"user", "assistant"}:
            continue
        content = str(msg.get("content") or "").strip()
        if not content:
            continue
        filtered.append({"role": role, "content": content})

    # Drop the trailing user message if it duplicates the current turn's request.
    cur_req = str(current_user_request or "").strip()
    if filtered and filtered[-1]["role"] == "user" and cur_req:
        if filtered[-1]["content"] == cur_req:
            filtered = filtered[:-1]

    if not filtered:
        return [], []

    # Recent exchanges (newest-priority budget allocation, returned chronologically).
    tail = filtered[-max_messages:]
    selected_rev: list[dict[str, str]] = []
    remaining = char_budget
    for entry in reversed(tail):
        if remaining <= 60:
            break
        per_cap = min(remaining, 480 if entry["role"] == "user" else 380)
        snippet = _clip(entry["content"], per_cap)
        if snippet:
            selected_rev.append({"role": entry["role"], "content": snippet})
            remaining -= len(snippet)
    context = list(reversed(selected_rev))

    # Compact prior user constraints (for diff follow-up rounds).
    user_entries = [e["content"] for e in filtered if e["role"] == "user"][-4:]
    constraints_rev: list[str] = []
    c_budget = 800
    for text in reversed(user_entries):
        if c_budget <= 40:
            break
        snippet = _clip(text, min(c_budget, 220))
        if snippet:
            constraints_rev.append(snippet)
            c_budget -= len(snippet)
    constraints = list(reversed(constraints_rev))
    return context, constraints


def build_turn_evidence_bundle(
    *,
    store: Any,
    root_frame_id: str,
    workspace: Path | None,
    cell_count_before: int,
    step_count_before: int,
    produced_artifacts: Sequence[Mapping[str, Any] | str] = (),
    delta_only: bool = False,
    branch_id: str | None = None,
    user_request: str = "",
    include_session_artifacts: bool = True,
) -> dict[str, Any]:
    """Assemble bounded evidence for the Reviewer (full baseline or per-round delta).

    - Includes executed cell ``code`` + ``language`` alongside stdout/stderr/errors.
    - Includes compact tool ``input`` (commands/paths/queries, secrets redacted)
      alongside tool outputs.
    - In baseline mode (``delta_only=False``), includes recent session
      ``conversation_context`` and ``prior_session_verified_steps`` so the
      reviewer does not misread previously verified checks or agreed premises.
    - In delta mode (``delta_only=True``), includes ONLY cells, tool calls, and
      modified workspace artifacts produced after ``cell_count_before`` /
      ``step_count_before`` to save tokens on follow-up diff reviews.
    """
    bundle: dict[str, Any] = {}

    # 0. Session conversation context (baseline only).
    if not delta_only:
        conv_ctx, _ = build_conversation_context(
            store=store,
            root_frame_id=root_frame_id,
            branch_id=branch_id,
            current_user_request=user_request,
        )
        if conv_ctx:
            bundle["conversation_context"] = conv_ctx

    # 1. Executed cells (with bounded code + outputs, newest cells prioritized for code budget).
    try:
        tail_fn = getattr(store, "list_cells_tail", None)
        if callable(tail_fn):
            cur_cells = tail_fn(
                root_frame_id, after_count=max(0, int(cell_count_before)), limit=12
            ) or []
        else:
            all_cells = store.list_cells(root_frame_id) or []
            cur_cells = all_cells[max(0, int(cell_count_before)) :][-12:]
        if cur_cells:
            code_budget = 3200 if delta_only else 4800
            clipped_codes: list[str] = [""] * len(cur_cells)
            for idx in range(len(cur_cells) - 1, -1, -1):
                raw_code = str(cur_cells[idx].get("code") or "").strip()
                if raw_code and code_budget > 60:
                    take = min(1200, code_budget)
                    snippet = _clip_code(raw_code, take)
                    clipped_codes[idx] = snippet
                    code_budget -= len(snippet)
            cell_records: list[dict[str, Any]] = []
            for idx, cell in enumerate(cur_cells):
                rec: dict[str, Any] = {
                    "cell_index": cell.get("cell_index"),
                    "language": cell.get("language") or "python",
                    "status": cell.get("status"),
                    "stdout": _clip(cell.get("stdout"), 800),
                    "stderr": _clip(cell.get("stderr"), 400),
                    "error": _clip(cell.get("error"), 400),
                    "files_written": list(cell.get("files_written") or [])[:12],
                }
                if clipped_codes[idx]:
                    rec["code"] = clipped_codes[idx]
                cell_records.append(rec)
            bundle["new_cells" if delta_only else "current_turn_cells"] = cell_records
    except Exception:  # noqa: BLE001
        pass

    # 2. Tool steps (with compact input + output).
    try:
        total_steps = int(store.step_count(root_frame_id) or 0)
        window_start = max(0, total_steps - 60)
        steps = store.list_steps(root_frame_id, start=window_start, limit=60) or []
        cur_tools: list[dict[str, Any]] = []
        prior_tools: list[dict[str, Any]] = []
        for idx, step in enumerate(steps):
            if step.get("kind") == "review":
                continue
            abs_idx = window_start + idx
            if abs_idx >= step_count_before:
                cur_tools.append(_compact_step_record(step, in_limit=450, out_limit=600))
            elif (
                not delta_only
                and step.get("status") == "done"
                and step.get("kind")
                in {
                    "read",
                    "files",
                    "search",
                    "tool",
                    "code",
                    "artifact",
                }
            ):
                prior_tools.append(_compact_step_record(step, in_limit=220, out_limit=350))
        if cur_tools:
            bundle["new_tools" if delta_only else "current_turn_tools"] = cur_tools[-16:]
        if prior_tools:
            bundle["prior_session_verified_steps"] = prior_tools[-10:]
    except Exception:  # noqa: BLE001
        pass

    if workspace is None or not workspace.is_dir():
        return bundle

    current_paths = _artifact_names_from(produced_artifacts)
    recent_paths: list[str] = []
    if store is not None and not delta_only and include_session_artifacts:
        try:
            rows = store.list_artifacts({"root_frame_id": root_frame_id}) or []
            public_rows = [
                row
                for row in rows
                if (row.get("priority") or 0) >= 0 and not row.get("is_user_upload")
            ]
            public_rows.sort(
                key=lambda row: row.get("version_created_at") or row.get("created_at") or 0,
                reverse=True,
            )
            recent_paths = _artifact_names_from(public_rows)
        except Exception:  # noqa: BLE001
            pass

    if not delta_only:
        documents = []
        budget = _ALL_DOCUMENTS_CHAR_LIMIT
        for paths in (current_paths, recent_paths):
            for path in paths:
                if Path(path).suffix.lower() not in _DOCUMENT_EXTS:
                    continue
                document = _read_delivered_document(workspace, path)
                if not document or len(document["content"]) > budget:
                    continue
                documents.append(document)
                budget -= len(document["content"])
                # The fallback is only the most recent readable session document.
                if paths is recent_paths or not budget:
                    break
            if documents:
                bundle["delivered_documents"] = documents
                break

    excerpts: list[dict[str, str]] = []
    budget = _ARTIFACT_EXCERPT_BUDGET
    for path in dict.fromkeys([*current_paths, *recent_paths[:12]]):
        if not budget:
            break
        if Path(path).suffix.lower() not in _EXCERPT_EXTS:
            continue
        take = min(1200, budget)
        try:
            with open_workspace_file(workspace, path) as stream:
                raw = stream.read(take * 4).decode("utf-8", errors="replace")
        except (OSError, RuntimeError, ValueError):
            continue
        snippet = _clip(raw, take)
        if snippet:
            excerpts.append({"path": path, "excerpt": snippet})
            budget -= len(snippet)
    if excerpts:
        bundle[
            "changed_artifact_excerpts" if delta_only else "workspace_artifact_excerpts"
        ] = excerpts
    return bundle


def _read_delivered_document(workspace: Path, path: str) -> dict[str, Any] | None:
    """Count the full document while retaining only enough text for head/tail clipping."""
    total = 0
    head = ""
    tail = ""
    try:
        with open_workspace_file(workspace, path) as stream:
            with TextIOWrapper(
                stream, encoding="utf-8", errors="replace", newline=""
            ) as text:
                while chunk := text.read(_DOCUMENT_CHAR_LIMIT):
                    total += len(chunk)
                    head += chunk[: _DOCUMENT_CHAR_LIMIT - len(head)]
                    tail = (tail + chunk)[-_DOCUMENT_CHAR_LIMIT:]
    except (OSError, RuntimeError, ValueError):
        return None
    if not total:
        return None
    truncated = total > _DOCUMENT_CHAR_LIMIT
    content = _clip_code(head + tail, _DOCUMENT_CHAR_LIMIT) if truncated else head
    return {
        "path": path, "content": content, "total_chars": total, "truncated": truncated
    }


def _snapshot_review_documents(
    workspace: Path | None, paths: Sequence[str]
) -> dict[str, str]:
    documents: dict[str, str] = {}
    if workspace is None:
        return documents
    for path in paths:
        if Path(path).suffix.lower() not in _DOCUMENT_EXTS | _CODE_EXTS:
            continue
        try:
            with open_workspace_file(workspace, path) as stream:
                documents[path] = stream.read().decode("utf-8", errors="replace")
        except (OSError, RuntimeError, ValueError):
            continue
    return documents


def _document_diffs(previous: Mapping[str, str], current: Mapping[str, str]) -> list[dict]:
    diffs = []
    for path in dict.fromkeys([*previous, *current]):
        if previous.get(path) == current.get(path):
            continue
        info = build_candidate_diff(
            previous.get(path, ""), current.get(path, ""), path=path
        )
        diffs.append(
            {
                "path": path,
                "diff": info["candidate_diff"],
                "truncated": bool(info["stats"]["truncated"]),
                "stats": info["stats"],
            }
        )
    return diffs


def collect_reviewed_artifacts(
    gate: GateReceipt, bundle: Mapping[str, Any] | None = None
) -> list[str]:
    """List files opened by L0 or included as readable review evidence."""
    evidence = bundle or {}
    entries = [
        *evidence.get("delivered_documents", ()),
        *evidence.get("workspace_artifact_excerpts", ()),
        *evidence.get("changed_artifact_excerpts", ()),
        *gate.get("artifacts", ()),
    ]
    return list(
        dict.fromkeys(
            entry["path"]
            for entry in entries
            if not is_internal_plumbing_artifact(entry["path"])
        )
    )


def build_candidate_diff(
    previous_text: str,
    current_text: str,
    *,
    context_lines: int = 3,
    max_chars: int = 4000,
    path: str | None = None,
) -> dict[str, Any]:
    """Compute a line-level unified diff and decide unified_diff vs full_rewrite mode."""
    prev_lines = str(previous_text or "").splitlines()
    curr_lines = str(current_text or "").splitlines()
    raw_diff_lines = list(
        difflib.unified_diff(
            prev_lines,
            curr_lines,
            fromfile=f"a/{path}" if path else "previous_candidate",
            tofile=f"b/{path}" if path else "revised_candidate",
            n=context_lines,
            lineterm="",
        )
    )
    added = sum(
        1 for line in raw_diff_lines if line.startswith("+") and not line.startswith("+++")
    )
    removed = sum(
        1 for line in raw_diff_lines if line.startswith("-") and not line.startswith("---")
    )
    denom = max(len(prev_lines) + len(curr_lines), 1)
    changed_ratio = round((added + removed) / denom, 3)
    full_diff = "\n".join(raw_diff_lines).strip()
    truncated = len(full_diff) > max_chars
    clipped_diff = _clip(full_diff, max_chars) if full_diff else ""

    if (
        not clipped_diff
        or truncated
        or len(str(current_text or "")) <= _SHORT_CANDIDATE_REWRITE_THRESHOLD
        or changed_ratio > _HIGH_CHANGE_RATIO_THRESHOLD
    ):
        mode = "full_rewrite"
    else:
        mode = "unified_diff"

    return {
        "mode": mode,
        "candidate_diff": clipped_diff,
        "stats": {
            "added_lines": added,
            "removed_lines": removed,
            "changed_ratio": changed_ratio,
            "truncated": truncated,
            "prev_chars": len(str(previous_text or "")),
            "curr_chars": len(str(current_text or "")),
            "diff_chars": len(clipped_diff),
        },
    }


def extract_flagged_anchor_excerpts(
    current_text: str,
    prior_findings: Sequence[Mapping[str, Any]],
    diff_text: str,
    *,
    window: int = 2,
    max_items: int = 3,
    per_item_limit: int = 450,
) -> list[dict[str, Any]]:
    """Provide numbered line windows around previously flagged candidate anchors.

    Ensures the follow-up diff reviewer can directly inspect whether a flagged
    line was modified or left unchanged without resending the whole document.
    """
    lines = str(current_text or "").splitlines()
    if not lines or not prior_findings:
        return []
    excerpts: list[dict[str, Any]] = []
    seen_ranges: set[tuple[int, int]] = set()
    for finding in prior_findings:
        if len(excerpts) >= max_items:
            break
        if not isinstance(finding, Mapping):
            continue
        anchor = finding.get("anchor")
        if not isinstance(anchor, Mapping):
            continue
        if anchor.get("kind") != "markdown_line" or anchor.get("target") != "candidate":
            continue
        raw_idx = anchor.get("index")
        if not isinstance(raw_idx, int) or raw_idx < 1:
            continue
        start = max(1, raw_idx - window)
        end = min(len(lines), raw_idx + window)
        if (start, end) in seen_ranges:
            continue
        seen_ranges.add((start, end))
        target_line = lines[min(raw_idx, len(lines)) - 1].strip()
        if target_line and diff_text and target_line in diff_text:
            # Already shown directly inside the unified diff hunk.
            continue
        numbered = "\n".join(f"{ln}: {lines[ln - 1]}" for ln in range(start, end + 1))
        excerpts.append(
            {
                "claim_ref": str(finding.get("claim_ref") or ""),
                "lines": f"{start}-{end}",
                "excerpt": _clip(numbered, per_item_limit),
            }
        )
    return excerpts


def build_tool_repair_prompt(
    *,
    round_index: int,
    max_rounds: int,
    actionable: Sequence[Mapping[str, Any]],
    needs_user_input: Sequence[Mapping[str, Any]] = (),
    language: str = "zh",
    enable_pushback_protocol: bool = True,
) -> str:
    """Build the internal continuation instruction for a full-tool repair round."""
    findings_json = json.dumps(list(actionable), ensure_ascii=False, indent=2)
    user_items_json = (
        json.dumps(list(needs_user_input), ensure_ascii=False, indent=2)
        if needs_user_input
        else ""
    )
    if str(language or "").lower().startswith("en"):
        lines = [
            f"[Internal Independent Review · Repair Round {round_index}/{max_rounds}]",
            "The independent reviewer found actionable issues in your previous answer:",
            findings_json,
            "",
            "Instructions:",
            "1. You have full access to all session tools (remote SSH compute, Python/R cells, file readers, search, document editors).",
            "2. Make targeted, minimal fixes to the flagged code, files, or paragraphs — keep already-correct sections, numbers, and verified structure intact instead of rewriting from scratch.",
            "3. Fix every genuine issue directly using tools or updated files/calculations — do NOT merely weaken conclusions or apologize without verifying.",
        ]
        if enable_pushback_protocol:
            lines.append(
                "4. Evidence-backed pushback: treat the reviewer as a skeptical colleague, not an infallible judge. "
                "If a finding is a false positive or misreads earlier verified work, do NOT retract valid facts — "
                "explicitly cite the exact file path, code/line, job ID, command output, or prior user agreement proving why the claim holds."
            )
        else:
            lines.append(
                "4. If a finding claims evidence is missing for something already checked earlier in this session, "
                "re-read and explicitly cite the exact file path, job ID, command output, or checksum rather than retracting verified facts."
            )
        lines.extend(
            [
                "5. Never invent user-supplied facts; if an item genuinely requires missing user input, state explicitly what the user needs to provide.",
                "6. Deliver the updated final answer via finalize_response (preserving untouched valid sections verbatim so the follow-up diff stays focused).",
            ]
        )
        if user_items_json:
            lines.extend(
                [
                    "",
                    "Items requiring user input (do NOT fabricate; note clearly for the user):",
                    user_items_json,
                ]
            )
        return "\n".join(lines)

    lines = [
        f"【内部独立审阅 · 第 {round_index}/{max_rounds} 轮自动修正】",
        "独立审阅器在上一轮结果中发现了以下可自动处理的问题：",
        findings_json,
        "",
        "请按以下要求继续执行并完成本轮修正：",
        "1. 你拥有全部会话工具权限（含远程 SSH、Python/R 计算、文件读取、检索与文档/图表重新生成）。",
        "2. 精准局部修改：只修改出问题的代码、文件或对应段落，保留原本已核实且无误的章节、数据与结构，不要推倒重写全文。",
        "3. 对每条确有依据的问题，直接调用工具核查、修正代码/数据或重新生成正确产物，不要只做口头降级或空洞道歉。",
    ]
    if enable_pushback_protocol:
        lines.append(
            "4. 有据反驳（勿盲从误判）：把审阅器视为持怀疑态度的同行而非绝对裁判。如果某条意见系误读、漏看前序已核实步骤或套错统计标准，不要盲目推翻正确结论——请在对应位置直接亮出确切的文件路径、代码逻辑、作业 ID、原始命令输出或前序用户口径来举证说明，以便复审直接采信通过。"
        )
    else:
        lines.append(
            "4. 如果审阅意见质疑本会话前序回合已核实过的内容，请直接读取并明确引用对应的文件路径、作业 ID、命令输出或校验结果来举证，不要盲目推翻已验证事实。"
        )
    lines.extend(
        [
            "5. 严禁编造缺失的用户输入信息；确需用户补充的事项请在回答中明确列出。",
            "6. 修正完成后，调用 finalize_response 提交更新版最终答复（未涉及问题的正确段落保持原样，以便复审精准聚焦改动 diff）。",
        ]
    )
    if user_items_json:
        lines.extend(
            [
                "",
                "以下事项需要用户补充（请勿代填，在最终答复中清晰提示用户）：",
                user_items_json,
            ]
        )
    return "\n".join(lines)


def _normalize_step_issues(findings: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for item in findings or ():
        if not isinstance(item, Mapping):
            continue
        title = str(
            item.get("title")
            or item.get("claim_ref")
            or item.get("category")
            or "审阅发现"
        ).strip()
        issues.append(
            {
                "severity": str(item.get("severity") or "medium").strip().lower(),
                "title": title,
                "category": str(item.get("category") or "").strip(),
                "detail": str(item.get("detail") or item.get("evidence") or "").strip(),
                "evidence": str(item.get("evidence") or "").strip(),
                "suggested_fix": str(item.get("suggested_fix") or "").strip(),
                **({"anchor": item["anchor"]} if item.get("anchor") else {}),
            }
        )
    return issues


def _artifact_names_from(artifacts: Sequence[Mapping[str, Any] | str]) -> list[str]:
    names: list[str] = []
    for item in artifacts or ():
        name = (
            str(item.get("filename") or item.get("name") or item.get("rel_path") or "")
            if isinstance(item, Mapping)
            else str(item or "")
        ).strip()
        if name and not is_internal_plumbing_artifact(name):
            names.append(name)
    return list(dict.fromkeys(names))


def _artifact_signature(
    artifacts: Sequence[Mapping[str, Any] | str],
) -> tuple[tuple[str, str], ...]:
    pairs: list[tuple[str, str]] = []
    for item in artifacts or ():
        if not _artifact_names_from([item]):
            continue
        if isinstance(item, Mapping):
            key = str(
                item.get("artifact_id") or item.get("id") or item.get("filename") or ""
            )
            ver = str(item.get("version_id") or item.get("latest_version_id") or "")
            pairs.append((key, ver))
        else:
            pairs.append((str(item or ""), ""))
    return tuple(sorted(set(pairs)))


def _artifact_version_map(
    artifacts: Sequence[Mapping[str, Any] | str],
    workspace: Path | None,
) -> dict[str, str]:
    sig_map: dict[str, str] = {}
    for item in artifacts or ():
        if isinstance(item, Mapping):
            name = str(item.get("filename") or item.get("name") or item.get("rel_path") or "").strip()
            ver = str(item.get("version_id") or item.get("latest_version_id") or "")
        else:
            name = str(item or "").strip()
            ver = ""
        if not name or is_internal_plumbing_artifact(name):
            continue
        if not ver and workspace is not None:
            target = (workspace / name).resolve()
            try:
                if target.is_relative_to(workspace.resolve()) and target.is_file():
                    st = target.stat()
                    ver = f"{st.st_size}:{st.st_mtime_ns}"
            except OSError:
                ver = ""
        sig_map[name] = ver
    return sig_map


def _changed_artifacts_since(
    previous_map: Mapping[str, str],
    current_artifacts: Sequence[Mapping[str, Any] | str],
    workspace: Path | None,
) -> list[dict[str, Any]]:
    current_map = _artifact_version_map(current_artifacts, workspace)
    changed_names = {
        name for name, ver in current_map.items() if previous_map.get(name) != ver
    }
    changed: list[dict[str, Any]] = []
    for item in current_artifacts or ():
        if isinstance(item, Mapping):
            name = str(item.get("filename") or item.get("name") or item.get("rel_path") or "").strip()
            if name in changed_names:
                changed.append(dict(item))
        else:
            name = str(item or "").strip()
            if name in changed_names:
                changed.append({"filename": name})
    return changed


def run_converging_turn_review(
    *,
    cfg: Any,
    store: Any,
    root_frame_id: str,
    turn_id: str,
    user_request: str,
    language: str,
    workspace: Path | None,
    get_candidate: Callable[[], tuple[str, list[dict[str, Any]], int]],
    run_repair_round: Callable[[int, int, str, list[dict[str, Any]]], dict[str, Any]],
    emit: Callable[[dict[str, Any]], None],
    cancel_check: Callable[[], bool],
    author_tokens_fn: Callable[[], int],
    cell_count_before: int = 0,
    step_count_before: int = 0,
    branch_id: str | None = None,
    reviewer_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run L0+L2 review and converging tool-enabled repair inside an active turn."""
    slots = ModelSlotConfig.load(store, getattr(cfg, "data_dir", None))
    async_cfg = get_async_review_config(store)
    if slots.review_mode == "off" or not async_cfg["enabled"]:
        return {
            "handled": True,
            "skipped": True,
            "status": "skipped",
            "tier": "T0",
            "version": "v1",
            "revision_round": 0,
            "findings": [],
            "actionable": [],
            "needs_user_input": [],
            "stop_reason": "review_disabled",
            "revision_notice": "",
            "reviewed_candidate_sha256": None,
        }

    is_en = str(language or "").lower().startswith("en")
    candidate_text, produced_artifacts, executed_cells = get_candidate()
    work_steps = max(0, int(store.step_count(root_frame_id) or 0) - int(step_count_before))
    tier = classify_review_tier(
        user_request,
        candidate_text,
        artifacts=_artifact_names_from(produced_artifacts),
        executed_cells=executed_cells + (1 if work_steps > 0 else 0),
    )

    if tier.tier == "T0":
        gate = run_deterministic_gates(
            candidate_text,
            workspace,
            _artifact_names_from(produced_artifacts),
            domain_pack="general_science",
        )
        if gate.get("passed", True):
            return {
                "handled": True,
                "skipped": False,
                "status": "l0_only",
                "tier": "T0",
                "version": "v1",
                "revision_round": 0,
                "findings": [dict(f) for f in gate.get("findings") or ()],
                "actionable": [],
                "needs_user_input": [],
                "stop_reason": "t0_l0_passed",
                "gate_receipt": gate,
                "audit_verdict": "skipped",
                "reviewed_artifacts": collect_reviewed_artifacts(gate),
                "revision_notice": "",
                "reviewed_candidate_sha256": _safe_sha256(candidate_text),
            }

    prompt_cfg = load_review_prompt_config(store)
    data_dir = getattr(cfg, "data_dir", None)
    profiles = load_profiles(store, cfg) if data_dir is not None else {}
    author = default_author(slots, profiles, store, cfg)
    resolved = resolve_reviewer_selection(slots, profiles, author_profile=author)
    reviewer = resolved["profile"]
    if resolved["selection"] in {"off", "missing", "unavailable"}:
        reviewer = None

    if reviewer_fn is not None and (author is None or reviewer is None):
        author = author or ModelProfile(
            id="converge-author",
            provider="openai",
            base_url="http://127.0.0.1:0",
            model="author-model",
            api_key="test",
        )
        reviewer = reviewer or ModelProfile(
            id="converge-reviewer",
            provider="openai",
            base_url="http://127.0.0.1:0",
            model="fast-reviewer",
            is_fast_tier=True,
            api_key="test",
        )

    explicit_slots = bool(store is not None and store.get_setting(SLOTS_SETTING) is not None)
    configured_rounds = effective_max_repair_rounds(
        slots, profiles, explicit_slots=explicit_slots
    )
    max_rounds = configured_rounds if slots.review_mode == "auto_fix" else 0
    tracker = ConvergenceTracker(max_rounds=max_rounds)
    repair_round = 0
    reviewer_model_name = getattr(reviewer, "model", None)
    _, session_user_constraints = build_conversation_context(
        store=store,
        root_frame_id=root_frame_id,
        branch_id=branch_id,
        current_user_request=user_request,
    )

    prev_candidate_text: str | None = None
    prev_actionable: list[dict[str, Any]] = []
    prev_artifact_map: dict[str, str] = {}
    prev_document_texts: dict[str, str] = {}
    baseline_document_paths: list[str] = []
    reviewed_artifacts: list[str] = []
    baseline_l2_done = False
    round_cell_cursor = int(cell_count_before)
    round_step_cursor = int(step_count_before)
    active_step_id: str | None = None

    try:
        while True:
            if cancel_check():
                return {
                    "handled": True,
                    "cancelled": True,
                    "status": "cancelled",
                    "tier": tier.tier,
                    "version": "v2" if repair_round > 0 else "v1",
                    "revision_round": repair_round,
                    "reviewed_artifacts": reviewed_artifacts,
                    "findings": [],
                    "actionable": [],
                    "needs_user_input": [],
                    "stop_reason": "cancelled",
                    "revision_notice": "",
                    "reviewed_candidate_sha256": None,
                }

            is_diff_round = (
                baseline_l2_done and repair_round > 0 and prev_candidate_text is not None
            )
            step_id = f"review-{uuid.uuid4().hex[:12]}"
            active_step_id = step_id
            if is_diff_round:
                step_title = (
                    f"Reviewer · Round {repair_round + 1} (Diff)"
                    if is_en
                    else f"审阅 · 第 {repair_round + 1} 轮（增量核验）"
                )
            else:
                step_title = (
                    f"Reviewer · Round {repair_round + 1}"
                    if is_en
                    else f"审阅 · 第 {repair_round + 1} 轮"
                )
            step_input = {
                "mode": slots.review_mode,
                "scope": "diff" if is_diff_round else "baseline",
                "round": repair_round + 1,
                "max_rounds": max_rounds,
                "model": reviewer_model_name,
            }
            try:
                store.add_step(
                    step_id=step_id,
                    frame_id=root_frame_id,
                    kind="review",
                    title=step_title,
                    input=step_input,
                    status="running",
                )
                emit(
                    {
                        "type": "step",
                        "frame_id": root_frame_id,
                        "step_id": step_id,
                        "kind": "review",
                        "title": step_title,
                        "input": step_input,
                        "status": "running",
                    }
                )
            except Exception:  # noqa: BLE001
                logger.debug("failed to emit review step start", exc_info=True)

            artifact_names = _artifact_names_from(produced_artifacts)
            from .bridge import _resolve_active_pack

            active_pack = _resolve_active_pack(
                {"session_id": root_frame_id, "frame_id": root_frame_id},
                store=store,
                data_dir=data_dir,
            )
            active_pack_id = str((active_pack or {}).get("id") or "general_science")
            domain_checklist = (active_pack or {}).get("review_checklist", ())
            domain_rules = (active_pack or {}).get("system_rules", ())
            gate = run_deterministic_gates(
                candidate_text,
                workspace,
                artifact_names,
                domain_pack=active_pack_id,
            )
            l0_passed = bool(gate.get("passed", True))
            findings = [dict(f) for f in gate.get("findings") or ()]
            verdict = "pass"
            audit_usage: dict[str, Any] = {}
            diff_info: dict[str, Any] | None = None
            evidence_bundle: dict[str, Any] = {}
            current_document_texts: dict[str, str] | None = None
            truncated_doc_paths: list[str] = []

            if blocks_review(gate):
                verdict = "fail"
            elif author is None or reviewer is None:
                verdict = "unavailable"
            else:
                review_delta: dict[str, Any] | None = None
                if is_diff_round and prev_candidate_text is not None:
                    changed_arts = _changed_artifacts_since(
                        prev_artifact_map, produced_artifacts, workspace
                    )
                    evidence_bundle = build_turn_evidence_bundle(
                        store=store,
                        root_frame_id=root_frame_id,
                        workspace=workspace,
                        cell_count_before=round_cell_cursor,
                        step_count_before=round_step_cursor,
                        produced_artifacts=changed_arts,
                        delta_only=True,
                        branch_id=branch_id,
                        user_request=user_request,
                    )
                    current_document_texts = _snapshot_review_documents(
                        workspace, list(dict.fromkeys([*artifact_names, *baseline_document_paths]))
                    )
                    document_diffs = _document_diffs(prev_document_texts, current_document_texts)
                    truncated_doc_paths = [
                        item["path"] for item in document_diffs if item.get("truncated")
                    ]
                    diff_info = build_candidate_diff(prev_candidate_text, candidate_text)
                    diff_truncated = bool(
                        diff_info["stats"]["truncated"] or truncated_doc_paths
                    )
                    if (
                        not diff_truncated
                        and document_diffs
                        and prev_candidate_text == candidate_text
                    ):
                        diff_info["mode"] = "unified_diff"
                    elif diff_truncated:
                        diff_info["mode"] = "full_rewrite"
                    anchor_excerpts = extract_flagged_anchor_excerpts(
                        candidate_text, prev_actionable, diff_info["candidate_diff"]
                    )
                    review_delta = {
                        "round": repair_round + 1,
                        "mode": diff_info["mode"],
                        "diff_truncated": diff_truncated,
                        "prior_open_findings": prev_actionable,
                        "candidate_diff": diff_info["candidate_diff"],
                        "flagged_anchor_excerpts": anchor_excerpts,
                        "changed_artifacts": list(dict.fromkeys([
                            *_artifact_names_from(changed_arts),
                            *(item["path"] for item in document_diffs),
                        ])),
                        "document_diffs": document_diffs,
                        "session_user_constraints": session_user_constraints,
                    }
                else:
                    evidence_bundle = build_turn_evidence_bundle(
                        store=store,
                        root_frame_id=root_frame_id,
                        workspace=workspace,
                        cell_count_before=cell_count_before,
                        step_count_before=step_count_before,
                        produced_artifacts=produced_artifacts,
                        delta_only=False,
                        branch_id=branch_id,
                        user_request=user_request,
                    )
                    baseline_document_paths = [
                        document["path"] for document in evidence_bundle.get("delivered_documents", ())
                    ]

                doc_chars = sum(
                    int(doc.get("total_chars") or len(doc.get("content") or ""))
                    for doc in evidence_bundle.get("delivered_documents", ())
                    if isinstance(doc, Mapping)
                )
                author_tokens = max(
                    2048, int(author_tokens_fn() or 0), (len(candidate_text) + doc_chars) // 2
                )
                audit = run_fast_audit(
                    user_request,
                    candidate_text,
                    author_profile=author,
                    reviewer_profile=reviewer,
                    author_tokens=author_tokens,
                    gate_receipt=gate,
                    reviewer_fn=reviewer_fn,
                    project_redlines=prompt_cfg.get("project_redlines", ""),
                    workspace_dir=workspace,
                    artifacts=artifact_names or None,
                    review_mode="review_only",
                    reviewer_token_ratio_cap=slots.reviewer_token_ratio_cap,
                    domain_checklist=domain_checklist,
                    domain_rules=domain_rules,
                    rigor_profile=prompt_cfg.get("rigor_profile", "brutal_peer_review"),
                    custom_reviewer_prompt=prompt_cfg.get("custom_reviewer_prompt", ""),
                    short_turn_min_tokens=slots.short_turn_min_tokens,
                    evidence_bundle=evidence_bundle or None,
                    review_delta=review_delta,
                )
                merged = [dict(f) for f in audit.get("findings") or ()]
                for item in findings:
                    if item not in merged:
                        merged.append(item)
                findings = merged
                verdict = str(audit.get("verdict") or "unavailable")
                if verdict in {"pass", "fail"}:
                    baseline_l2_done = True
                audit_usage = {
                    "reviewer_calls": audit.get("reviewer_calls", 0),
                    "probe_calls": audit.get("probe_calls", 0),
                    "reviewer_tokens_reserved": audit.get("reviewer_tokens_reserved", 0),
                    "review_scope": "diff" if review_delta else "baseline",
                    **({"diff_mode": diff_info["mode"], "diff_stats": diff_info["stats"]} if diff_info else {}),
                }

            lost_reviewer_with_open_findings = (
                verdict == "unavailable" and repair_round > 0 and bool(prev_actionable)
            )
            if lost_reviewer_with_open_findings:
                for prior in prev_actionable:
                    if prior not in findings:
                        findings.append(dict(prior))

            reviewed_artifacts = list(
                dict.fromkeys([*reviewed_artifacts, *collect_reviewed_artifacts(gate, evidence_bundle)])
            )
            actionable, needs_user_input = partition_review_findings(findings)
            artifact_signature = _artifact_signature(produced_artifacts)
            if actionable and max_rounds:
                if current_document_texts is None:
                    current_document_texts = _snapshot_review_documents(
                        workspace, list(dict.fromkeys([*artifact_names, *baseline_document_paths]))
                    )
                document_signature = tuple(
                    sorted(
                        (f"document:{path}", _safe_sha256(text))
                        for path, text in current_document_texts.items()
                    )
                )
                artifact_signature += document_signature
            answer_sha = _safe_sha256(candidate_text)
            activity_cursor = (
                int(store.step_count(root_frame_id) or 0),
                int(store.cell_count(root_frame_id) or 0),
            )
            if lost_reviewer_with_open_findings:
                from .convergence import ConvergenceDecision

                decision = ConvergenceDecision(
                    should_continue=False,
                    stop_reason="reviewer_unavailable",
                    remaining_count=len(actionable),
                    detail_zh="独立审阅模型本轮不可用，已保留上一轮待修问题。",
                    detail_en="Reviewer model unavailable mid-loop; retaining prior open findings.",
                )
            else:
                decision = tracker.evaluate(
                    round_index=repair_round,
                    verdict=verdict,
                    actionable=actionable,
                    needs_user_input=needs_user_input,
                    answer_sha256=answer_sha,
                    artifact_signature=artifact_signature,
                    activity_cursor=activity_cursor,
                    l0_passed=l0_passed,
                )
            if decision.stop_reason == "verified" and truncated_doc_paths:
                from .convergence import ConvergenceDecision

                decision = ConvergenceDecision(
                    should_continue=False,
                    stop_reason="diff_truncated",
                    remaining_count=0,
                    detail_zh="文档增量 diff 被截断，未完成全量复核，暂不标记为已验证。",
                    detail_en="Document diff was truncated before full review; cannot mark verified.",
                )

            step_summary = decision.detail_en if is_en else decision.detail_zh
            if decision.stop_reason == "verified" and repair_round > 0:
                step_summary = (
                    f"Verified after {repair_round} repair round(s)."
                    if is_en
                    else f"经第 {repair_round} 轮自动修正后审阅通过。"
                )
            if decision.stop_reason == "verified" and reviewed_artifacts:
                first = reviewed_artifacts[0]
                count = len(reviewed_artifacts)
                label = "deliverable" if count == 1 else "deliverables"
                step_summary = (
                    f"{step_summary.rstrip('.')} (checked {count} {label}, including {first})."
                    if is_en
                    else f"{step_summary.rstrip('。')}（已核查 {first} 等 {count} 份成果）。"
                )
            step_verdict = (
                "pass"
                if decision.stop_reason == "verified"
                else ("unavailable" if decision.stop_reason == "reviewer_unavailable" else "issues")
            )
            step_status = "error" if step_verdict == "unavailable" else "done"
            step_output = {
                "verdict": step_verdict,
                "summary": step_summary,
                "issues": _normalize_step_issues(findings),
                "findings": findings,
                "reviewed_artifacts": reviewed_artifacts,
                "round": repair_round + 1,
                "max_rounds": max_rounds,
                "scope": "diff" if is_diff_round else "baseline",
                "stop_reason": decision.stop_reason,
                "resolved_count": decision.resolved_count,
                "remaining_count": decision.remaining_count,
                "model": reviewer_model_name,
                **({"usage": audit_usage} if audit_usage else {}),
            }
            try:
                store.update_step(
                    step_id,
                    status=step_status,
                    output=step_output,
                    summary=step_summary,
                )
                emit(
                    {
                        "type": "step_update",
                        "frame_id": root_frame_id,
                        "step_id": step_id,
                        "status": step_status,
                        "output": step_output,
                        "summary": step_summary,
                    }
                )
            except Exception:  # noqa: BLE001
                logger.debug("failed to emit review step update", exc_info=True)
            active_step_id = None

            if not decision.should_continue:
                final_status = (
                    "verified"
                    if decision.stop_reason == "verified"
                    else (
                        "l0_only"
                        if decision.stop_reason == "reviewer_unavailable"
                        and not lost_reviewer_with_open_findings
                        else "completed_with_issues"
                    )
                )
                if repair_round > 0 and final_status == "verified":
                    notice = (
                        f"Verified automatically after {repair_round} converging repair round(s)."
                        if is_en
                        else f"经 {repair_round} 轮自动审阅与工具修正后已通过验证。"
                    )
                elif repair_round > 0:
                    notice = (
                        f"Completed {repair_round} repair round(s); stopped: {decision.detail_en}"
                        if is_en
                        else f"已完成 {repair_round} 轮自动修正，随后停止：{decision.detail_zh}"
                    )
                elif final_status == "completed_with_issues":
                    notice = decision.detail_en if is_en else decision.detail_zh
                else:
                    notice = ""

                return {
                    "handled": True,
                    "skipped": False,
                    "status": final_status,
                    "tier": tier.tier,
                    "version": "v2" if repair_round > 0 else "v1",
                    "revision_round": repair_round,
                    "gate_receipt": gate,
                    "audit_verdict": verdict,
                    "reviewed_artifacts": reviewed_artifacts,
                    "findings": findings,
                    "actionable": actionable,
                    "needs_user_input": needs_user_input,
                    "stop_reason": decision.stop_reason,
                    "revision_notice": notice,
                    "reviewed_candidate_sha256": (
                        answer_sha if final_status in {"verified", "l0_only"} else None
                    ),
                    "at": int(time.time() * 1000),
                }

            # Converging repair justified: snapshot baseline for next round's diff & delta evidence.
            prev_candidate_text = candidate_text
            prev_actionable = [dict(f) for f in actionable]
            prev_artifact_map = _artifact_version_map(produced_artifacts, workspace)
            prev_document_texts = current_document_texts or {}
            round_cell_cursor = int(store.cell_count(root_frame_id) or 0)
            round_step_cursor = int(store.step_count(root_frame_id) or 0)

            next_round = repair_round + 1
            try:
                emit(
                    {
                        "type": "review_status",
                        "frame_id": root_frame_id,
                        "root_frame_id": root_frame_id,
                        "turn_id": turn_id,
                        "version": "v1" if repair_round == 0 else "v2",
                        "tier": tier.tier,
                        "status": "revising",
                        "findings": findings,
                        "actionable": actionable,
                        "needs_user_input": needs_user_input,
                        "revision_round": next_round,
                        "stop_reason": "continue",
                        "gates_completion": False,
                        "at": int(time.time() * 1000),
                    }
                )
            except Exception:  # noqa: BLE001
                pass

            repair_prompt = build_tool_repair_prompt(
                round_index=next_round,
                max_rounds=max_rounds,
                actionable=actionable,
                needs_user_input=needs_user_input,
                language=language,
                enable_pushback_protocol=bool(
                    prompt_cfg.get("enable_pushback_protocol", True)
                ),
            )
            repair_outcome = run_repair_round(next_round, max_rounds, repair_prompt, actionable)
            if repair_outcome.get("cancelled") or cancel_check():
                return {
                    "handled": True,
                    "cancelled": True,
                    "status": "cancelled",
                    "tier": tier.tier,
                    "version": "v2" if repair_round > 0 else "v1",
                    "revision_round": repair_round,
                    "reviewed_artifacts": reviewed_artifacts,
                    "findings": findings,
                    "actionable": actionable,
                    "needs_user_input": needs_user_input,
                    "stop_reason": "cancelled",
                    "revision_notice": "",
                    "reviewed_candidate_sha256": None,
                }
            if repair_outcome.get("blocked"):
                return {
                    "handled": True,
                    "blocked": True,
                    "status": "blocked_by_guardian",
                    "tier": tier.tier,
                    "version": "v2" if repair_round > 0 else "v1",
                    "revision_round": repair_round,
                    "reviewed_artifacts": reviewed_artifacts,
                    "findings": findings,
                    "actionable": actionable,
                    "needs_user_input": needs_user_input,
                    "stop_reason": "blocked_by_guardian",
                    "revision_notice": "",
                    "reviewed_candidate_sha256": None,
                }
            if not repair_outcome.get("ok"):
                stop = str(repair_outcome.get("stop_reason") or "repair_failed")
                return {
                    "handled": True,
                    "skipped": False,
                    "status": "completed_with_issues",
                    "tier": tier.tier,
                    "version": "v2" if repair_round > 0 else "v1",
                    "revision_round": repair_round,
                    "gate_receipt": gate,
                    "audit_verdict": verdict,
                    "reviewed_artifacts": reviewed_artifacts,
                    "findings": findings,
                    "actionable": actionable,
                    "needs_user_input": needs_user_input,
                    "stop_reason": stop,
                    "revision_notice": (
                        f"Repair round {next_round} did not complete ({stop}); preserving previous candidate."
                        if is_en
                        else f"第 {next_round} 轮修正未能完成（{stop}），已保留上一轮结果。"
                    ),
                    "reviewed_candidate_sha256": None,
                }

            repair_round = next_round
            candidate_text, produced_artifacts, executed_cells = get_candidate()
    except Exception:  # noqa: BLE001 - never turn a finished answer into a failed turn
        logger.exception("converging turn review failed unexpectedly")
        summary = (
            "Review encountered an internal error; preserving the current answer."
            if is_en
            else "独立审阅发生内部异常，已保留当前答复。"
        )
        if active_step_id is not None:
            error_output = {
                "verdict": "unavailable",
                "summary": summary,
                "stop_reason": "review_error",
                "findings": [],
                "issues": [],
                "reviewed_artifacts": reviewed_artifacts,
            }
            try:
                store.update_step(
                    active_step_id,
                    status="error",
                    output=error_output,
                    summary=summary,
                )
                emit(
                    {
                        "type": "step_update",
                        "frame_id": root_frame_id,
                        "step_id": active_step_id,
                        "status": "error",
                        "output": error_output,
                        "summary": summary,
                    }
                )
            except Exception:  # noqa: BLE001
                logger.debug("failed to close errored review step", exc_info=True)
        return {
            "handled": True,
            "skipped": False,
            "status": "completed_with_issues",
            "tier": tier.tier,
            "version": "v2" if repair_round > 0 else "v1",
            "revision_round": repair_round,
            "audit_verdict": "unavailable",
            "reviewed_artifacts": reviewed_artifacts,
            "findings": [],
            "actionable": [],
            "needs_user_input": [],
            "stop_reason": "review_error",
            "revision_notice": summary,
            "reviewed_candidate_sha256": None,
            "at": int(time.time() * 1000),
        }
