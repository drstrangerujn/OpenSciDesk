"""Non-blocking background T0-T3 review and bounded v1 -> v2 revision coordinator."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from openscidesk.dual_slot.profiles import ModelSlotConfig, complete_profile, resolve_reviewer_selection
from openscidesk.dual_slot.routes import default_author, load_profiles

from .deterministic_gates import (
    GateReceipt,
    blocks_review,
    is_internal_plumbing_artifact,
    run_deterministic_gates,
)
from .fast_auditor import build_repair_instructions, run_fast_audit
from .prompt_config import load_review_prompt_config
from .tier_policy import ReviewTierDecision, classify_review_tier

logger = logging.getLogger(__name__)

ASYNC_REVIEW_SETTING_KEY = "osd.review.auto_async"
MAX_REVISION_ROUNDS = 1

_ARTIFACT_EXTENSIONS = frozenset(
    {
        ".pptx",
        ".xlsx",
        ".xls",
        ".docx",
        ".md",
        ".markdown",
        ".tex",
        ".txt",
        ".rst",
        ".pdf",
        ".csv",
        ".tsv",
        ".py",
        ".r",
        ".ipynb",
        ".json",
        ".png",
        ".svg",
        ".jpg",
        ".jpeg",
    }
)
_USER_INPUT_CATEGORY_HINTS = frozenset(
    {
        "needs_user_input",
        "missing_user_input",
        "user_input_required",
        "missing_source_data",
        "ambiguous_requirement",
        "placeholder_user_input",
        # The author model cannot repair a lookup that failed; asked to, it may
        # drop a genuine reference. The user can check it.
        "citation_unverified",
    }
)
_USER_INPUT_TEXT_RE = re.compile(
    r"(?:needs?\s+user\s+input|awaiting\s+user|user[- ]supplied|"
    r"provided\s+by\s+(?:the\s+)?user|requires?\s+user|"
    r"需(?:要)?用户(?:提供|补充|确认)|请(?:用户)?提供|待补充)",
    re.IGNORECASE,
)


def get_async_review_config(store: Any) -> dict[str, Any]:
    """Load persisted async background review toggle settings (default ON)."""
    default = {"enabled": True, "reviewer_model": None}
    if store is None or not callable(getattr(store, "get_setting", None)):
        return default
    raw = store.get_setting(ASYNC_REVIEW_SETTING_KEY)
    if not raw:
        return default
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return default
    if not isinstance(parsed, Mapping):
        return default
    enabled = parsed.get("enabled")
    reviewer_model = parsed.get("reviewer_model")
    return {
        "enabled": bool(True if enabled is None else enabled),
        "reviewer_model": (
            str(reviewer_model).strip()
            if isinstance(reviewer_model, str) and reviewer_model.strip()
            else None
        ),
    }


def set_async_review_config(
    store: Any,
    *,
    enabled: bool | None = None,
    reviewer_model: str | None = None,
    clear_reviewer_model: bool = False,
) -> dict[str, Any]:
    """Validate and persist async background review configuration."""
    if store is None or not callable(getattr(store, "set_setting", None)):
        raise ValueError("store settings persistence is unavailable")
    current = get_async_review_config(store)
    next_enabled = current["enabled"] if enabled is None else enabled
    if not isinstance(next_enabled, bool):
        raise ValueError("enabled must be a boolean")
    next_model = current["reviewer_model"]
    if clear_reviewer_model:
        next_model = None
    elif reviewer_model is not None:
        if not isinstance(reviewer_model, str) or not reviewer_model.strip():
            raise ValueError("reviewer_model must be a non-empty string")
        next_model = reviewer_model.strip()
    updated = {"enabled": next_enabled, "reviewer_model": next_model}
    store.set_setting(
        ASYNC_REVIEW_SETTING_KEY,
        json.dumps(updated, ensure_ascii=False, separators=(",", ":")),
    )
    return updated


def _finding_needs_user_input(finding: Mapping[str, Any]) -> bool:
    if finding.get("needs_user_input") is True:
        return True
    if str(finding.get("resolution") or "").strip().lower() == "needs_user_input":
        return True
    if str(finding.get("repairability") or "").strip().lower() == "needs_user_input":
        return True
    category = str(finding.get("category") or "").strip().lower()
    if category in _USER_INPUT_CATEGORY_HINTS:
        return True
    combined = " ".join(
        str(finding.get(k) or "") for k in ("evidence", "suggested_fix", "claim_ref")
    )
    return bool(_USER_INPUT_TEXT_RE.search(combined))


def partition_review_findings(
    findings: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split material findings into model-actionable vs user-input-required items.

    Low-severity informational notes are kept in the full ``findings`` list but
    do not trigger automatic revision or ask the user to supply missing inputs.
    """
    actionable: list[dict[str, Any]] = []
    needs_user_input: list[dict[str, Any]] = []
    for raw in findings or ():
        if not isinstance(raw, Mapping):
            continue
        item = dict(raw)
        severity = str(item.get("severity") or "medium").strip().lower()
        is_user_input = _finding_needs_user_input(item)
        if is_user_input and severity in {"high", "medium", "low"}:
            needs_user_input.append(item)
        elif severity in {"high", "medium"} or item.get("actionable") is True:
            actionable.append(item)
    return actionable, needs_user_input


def _summarize_findings(items: Sequence[Mapping[str, Any]], *, limit: int = 3) -> str:
    snippets: list[str] = []
    for item in items[:limit]:
        text = str(
            item.get("evidence")
            or item.get("message")
            or item.get("suggested_fix")
            or item.get("category")
            or ""
        ).strip()
        if text:
            snippets.append(text[:120])
    if len(items) > limit:
        snippets.append(f"etc. (+{len(items) - limit})")
    return "; ".join(snippets)


def build_revision_notice(
    actionable: Sequence[Mapping[str, Any]],
    needs_user_input: Sequence[Mapping[str, Any]] = (),
    *,
    language: str = "zh",
) -> str:
    """Create a concise revision statement explaining why v1 was updated to v2."""
    fixed_summary = _summarize_findings(actionable)
    user_summary = _summarize_findings(needs_user_input)
    if str(language or "").lower().startswith("en"):
        parts = [
            f"Updated to v2 after background review. Fixed: {fixed_summary or 'review findings'}."
        ]
        if user_summary:
            parts.append(f"Still needs your input (not fabricated): {user_summary}.")
        return " ".join(parts)
    parts = [
        f"后台审阅发现问题并已自动更新为新版（v2）：{fixed_summary or '已完成核查修订'}。"
    ]
    if user_summary:
        parts.append(f"以下信息仍需你补充（未代填）：{user_summary}。")
    return " ".join(parts)


def _artifact_name(artifact: Mapping[str, Any] | str) -> str:
    if isinstance(artifact, Mapping):
        return str(
            artifact.get("filename") or artifact.get("name") or artifact.get("rel_path") or ""
        ).strip()
    return str(artifact or "").strip()


def _needs_artifact_revision(
    findings: Sequence[Mapping[str, Any]],
    artifacts: Sequence[dict[str, Any] | str],
) -> bool:
    substantive_artifacts = [
        name for artifact in artifacts
        if (name := _artifact_name(artifact)) and not is_internal_plumbing_artifact(name)
    ]
    if substantive_artifacts:
        for finding in findings:
            anchor = finding.get("anchor")
            target = (
                str(anchor.get("target") or "").strip()
                if isinstance(anchor, Mapping)
                else ""
            )
            if target and target not in {"candidate", "response", "answer"}:
                return True
            if Path(target).suffix.lower() in _ARTIFACT_EXTENSIONS:
                return True
            evidence = str(finding.get("evidence") or "") + " " + str(finding.get("suggested_fix") or "")
            if any(ext in evidence.lower() for ext in _ARTIFACT_EXTENSIONS):
                return True
        # When files were produced and L0 or L2 found issues on the deliverable
        # itself, text-only prose rewriting cannot regenerate files/charts.
        for finding in findings:
            cat = str(finding.get("category") or "").lower()
            if any(
                key in cat
                for key in ("artifact", "placeholder", "empty_file", "corrupt", "table", "slide", "chart", "code")
            ):
                return True
    return False


def _safe_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()


def _message_belongs_to_session(
    store: Any,
    message_id: str,
    root_frame_id: str,
    *,
    branch_id: str | None = None,
    expected_text: str | None = None,
) -> bool:
    """Verify ``message_id`` belongs to ``root_frame_id`` (and branch/text if given)."""
    if store is None or not message_id:
        return False
    rows: list[Any] | None = None
    list_branch = getattr(store, "list_branch_message_boundaries", None)
    list_plain = getattr(store, "list_message_boundaries", None)
    try:
        if branch_id is not None and callable(list_branch):
            rows = list(
                list_branch(root_frame_id, branch_id=branch_id, limit=None) or ()
            )
        elif callable(list_plain):
            rows = list(
                list_plain(root_frame_id, branch_id=branch_id, limit=None) or ()
            )
        elif callable(list_branch):
            rows = list(
                list_branch(root_frame_id, branch_id=branch_id, limit=None) or ()
            )
    except TypeError:
        try:
            if callable(list_plain):
                rows = list(list_plain(root_frame_id) or ())
        except Exception:  # noqa: BLE001
            return False
    except Exception:  # noqa: BLE001
        return False
    if rows is None:
        # Lightweight mock stores without boundary listing methods.
        return True
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if (row.get("message_id") or row.get("id")) != message_id:
            continue
        if expected_text is not None:
            return str(row.get("content") or "").strip() == str(expected_text).strip()
        return True
    return False


def _format_v2_message(notice: str, revised_text: str) -> str:
    clean_notice = str(notice or "").strip()
    clean_body = str(revised_text or "").strip()
    if not clean_notice:
        return clean_body
    if not clean_body:
        return clean_notice
    return f"> {clean_notice}\n\n{clean_body}"


class AsyncReviewCoordinator:
    """Manage background T0-T3 review and at most one bounded v1 -> v2 revision."""

    def __init__(
        self,
        *,
        cfg: Any,
        store: Any,
        emit_for: Callable[[str], Callable[[dict[str, Any]], None]],
        workspace_for: Callable[[str], Path | str | None],
        reviewer_fn: Callable[..., Any] | None = None,
        prose_reviser: Callable[..., Any] | None = None,
        artifact_reviser: Callable[..., Any] | None = None,
        max_workers: int = 2,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.emit_for = emit_for
        self.workspace_for = workspace_for
        self.reviewer_fn = reviewer_fn
        self.prose_reviser = prose_reviser
        self.artifact_reviser = artifact_reviser
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, int(max_workers)),
            thread_name_prefix="osd-async-review",
        )
        self._lock = threading.Lock()
        self._receipt_lock = threading.Lock()
        self._active_futures: set[Future[Any]] = set()
        self._closed = False

    def close(self, *, wait: bool = False) -> None:
        with self._lock:
            self._closed = True
        self._executor.shutdown(wait=wait, cancel_futures=True)

    def _emit_and_record(
        self,
        *,
        root_frame_id: str,
        turn_id: str,
        message_id: str | None,
        version: str,
        tier: ReviewTierDecision,
        status: str,
        findings: list[dict[str, Any]],
        actionable: list[dict[str, Any]],
        needs_user_input: list[dict[str, Any]],
        revision_round: int = 0,
        revision_notice: str = "",
        stop_reason: str = "",
        updated_message_id: str | None = None,
        updated_text: str | None = None,
        artifacts: Sequence[dict[str, Any] | str] = (),
        v1_message_id: str | None = None,
        reviewed_text: str | None = None,
        gate_receipt: GateReceipt | None = None,
        reviewed_artifacts: list[str] | None = None,
        audit_verdict: str = "skipped",
        expected_generation: int | None = None,
        generation_fn: Callable[[], int] | None = None,
        branch_id: str | None = None,
        branch_fn: Callable[[], str | None] | None = None,
    ) -> dict[str, Any]:
        reviewed_sha256 = (
            _safe_sha256(updated_text)
            if isinstance(updated_text, str)
            else (
                _safe_sha256(reviewed_text)
                if isinstance(reviewed_text, str)
                else None
            )
        )
        evidence = {
            "gate_receipt": gate_receipt,
            "reviewed_artifacts": reviewed_artifacts or [],
            "audit_verdict": audit_verdict,
        }
        payload: dict[str, Any] = {
            "type": "review_status",
            **evidence,
            "frame_id": root_frame_id,
            "root_frame_id": root_frame_id,
            "turn_id": turn_id,
            "message_id": message_id,
            "version": version,
            "tier": tier.tier,
            "tier_reason": tier.reason,
            "check_scope": list(tier.check_scope),
            "status": status,
            "findings": findings,
            "actionable": actionable,
            "needs_user_input": needs_user_input,
            "revision_round": revision_round,
            "revision_notice": revision_notice,
            "stop_reason": stop_reason,
            "at": int(time.time() * 1000),
            "gates_completion": False,
        }
        if v1_message_id:
            payload["v1_message_id"] = v1_message_id
        if updated_message_id:
            payload["updated_message_id"] = updated_message_id
        if updated_text is not None:
            payload["updated_text"] = updated_text
        if artifacts:
            payload["artifacts"] = [dict(a) if isinstance(a, Mapping) else {"filename": str(a)} for a in artifacts]

        if self.store is not None:
            receipt = {
                "session_id": root_frame_id,
                **evidence,
                "turn_id": turn_id,
                "message_id": updated_message_id or message_id,
                "v1_message_id": v1_message_id or message_id,
                "version": version,
                "tier": tier.tier,
                "status": status,
                "stop_reason": stop_reason,
                "findings": findings,
                "issues": findings,
                "actionable": actionable,
                "needs_user_input": needs_user_input,
                "revision_round": revision_round,
                "revision_notice": revision_notice,
                "gates_completion": False,
                "reviewed_candidate_sha256": reviewed_sha256,
                **(
                    {"generation": int(expected_generation)}
                    if expected_generation is not None
                    else {}
                ),
            }
            is_stale = (status == "cancelled_superseded") or self._is_superseded(
                expected_generation, generation_fn, branch_id, branch_fn
            )
            receipt_key = f"osd.review.latest:{root_frame_id}"
            with self._receipt_lock:
                should_write_latest = True
                try:
                    raw_existing = (
                        self.store.get_setting(receipt_key)
                        if callable(getattr(self.store, "get_setting", None))
                        else None
                    )
                    existing = (
                        json.loads(raw_existing)
                        if isinstance(raw_existing, str) and raw_existing.strip()
                        else (raw_existing if isinstance(raw_existing, Mapping) else None)
                    )
                except (TypeError, ValueError):
                    existing = None
                if isinstance(existing, Mapping):
                    existing_gen = existing.get("generation")
                    if (
                        type(existing_gen) is int
                        and expected_generation is not None
                        and int(expected_generation) < existing_gen
                    ):
                        should_write_latest = False
                    elif is_stale and (
                        (existing.get("turn_id") and existing.get("turn_id") != turn_id)
                        or (
                            type(existing_gen) is int
                            and (
                                expected_generation is None
                                or existing_gen > int(expected_generation)
                            )
                        )
                    ):
                        should_write_latest = False
                if should_write_latest:
                    try:
                        self.store.set_setting(
                            receipt_key,
                            json.dumps(receipt, ensure_ascii=False),
                        )
                    except Exception:  # noqa: BLE001 - best-effort async projection
                        logger.debug("failed to persist async review receipt", exc_info=True)
            target_msg = updated_message_id or message_id
            meta_expected_text = updated_text if updated_message_id else reviewed_text
            if (
                target_msg
                and callable(getattr(self.store, "update_message_metadata", None))
                and _message_belongs_to_session(
                    self.store,
                    target_msg,
                    root_frame_id,
                    branch_id=branch_id,
                    expected_text=meta_expected_text,
                )
            ):
                try:
                    self.store.update_message_metadata(
                        target_msg,
                        {
                            "review_status": status,
                            "review_tier": tier.tier,
                            "review_version": version,
                            "revision_round": revision_round,
                            **(
                                {"reviewed_candidate_sha256": reviewed_sha256}
                                if reviewed_sha256
                                else {}
                            ),
                            **(
                                {"revision_notice": revision_notice}
                                if revision_notice
                                else {}
                            ),
                            **({"v1_message_id": v1_message_id} if v1_message_id else {}),
                            "review_findings": list(findings),
                            "reviewed_artifacts": list(reviewed_artifacts or []),
                        },
                    )
                except Exception:  # noqa: BLE001
                    logger.debug("failed to update message review metadata", exc_info=True)

        try:
            emitter = self.emit_for(root_frame_id)
            emitter(payload)
        except Exception:  # noqa: BLE001
            logger.debug("failed to emit review_status event", exc_info=True)
        return payload

    def schedule(
        self,
        *,
        root_frame_id: str,
        project_id: str,
        branch_id: str | None,
        turn_id: str,
        message_id: str | None,
        user_request: str,
        candidate_answer: str,
        artifacts: Sequence[dict[str, Any] | str] = (),
        executed_cells: int = 0,
        language: str = "zh",
        expected_generation: int | None = None,
        generation_fn: Callable[[], int] | None = None,
        branch_fn: Callable[[], str | None] | None = None,
        commit_v2_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
        author_tokens: int = 0,
        reviewer_fn: Callable[..., Any] | None = None,
        prose_reviser: Callable[..., Any] | None = None,
        artifact_reviser: Callable[..., Any] | None = None,
        force_tier: str | None = None,
        bypass_enabled_check: bool = False,
    ) -> Future[dict[str, Any]]:
        """Schedule asynchronous review in the background and return its Future immediately."""
        with self._lock:
            if self._closed:
                done: Future[dict[str, Any]] = Future()
                done.set_result({"status": "skipped", "stop_reason": "coordinator_closed"})
                return done

            kwargs = dict(
                root_frame_id=root_frame_id,
                project_id=project_id,
                branch_id=branch_id,
                turn_id=turn_id,
                message_id=message_id,
                user_request=user_request,
                candidate_answer=candidate_answer,
                artifacts=list(artifacts or ()),
                executed_cells=int(executed_cells or 0),
                language=language,
                expected_generation=expected_generation,
                generation_fn=generation_fn,
                branch_fn=branch_fn,
                commit_v2_fn=commit_v2_fn,
                author_tokens=int(author_tokens or 0),
                reviewer_fn=reviewer_fn,
                prose_reviser=prose_reviser,
                artifact_reviser=artifact_reviser,
                force_tier=force_tier,
                bypass_enabled_check=bypass_enabled_check,
            )
            tier = classify_review_tier(
                user_request,
                candidate_answer,
                artifacts=kwargs["artifacts"],
                executed_cells=kwargs["executed_cells"],
                force_tier=force_tier,
            )
            config = get_async_review_config(self.store)
            if not bypass_enabled_check and not config["enabled"]:
                done = Future()
                res = self._emit_and_record(
                    root_frame_id=root_frame_id,
                    turn_id=turn_id,
                    message_id=message_id,
                    version="v1",
                    tier=tier,
                    status="skipped",
                    findings=[],
                    actionable=[],
                    needs_user_input=[],
                    stop_reason="async_review_disabled",
                )
                done.set_result(res)
                return done

            self._emit_and_record(
                root_frame_id=root_frame_id,
                turn_id=turn_id,
                message_id=message_id,
                version="v1",
                tier=tier,
                status="pending",
                findings=[],
                actionable=[],
                needs_user_input=[],
                expected_generation=expected_generation,
                generation_fn=generation_fn,
                branch_id=branch_id,
                branch_fn=branch_fn,
            )
            future = self._executor.submit(self._run_worker, **kwargs)
            self._active_futures.add(future)
            future.add_done_callback(self._discard_future)
            return future

    def _discard_future(self, future: Future[Any]) -> None:
        with self._lock:
            self._active_futures.discard(future)

    def run_on_demand(
        self,
        *,
        root_frame_id: str,
        project_id: str,
        user_request: str,
        candidate_answer: str,
        turn_id: str = "",
        message_id: str | None = None,
        branch_id: str | None = None,
        artifacts: Sequence[dict[str, Any] | str] = (),
        executed_cells: int = 0,
        language: str = "zh",
        expected_generation: int | None = None,
        generation_fn: Callable[[], int] | None = None,
        branch_fn: Callable[[], str | None] | None = None,
        commit_v2_fn: Callable[[Mapping[str, Any]], dict[str, Any] | None] | None = None,
        reviewer_fn: Callable[..., Any] | None = None,
        prose_reviser: Callable[..., Any] | None = None,
        artifact_reviser: Callable[..., Any] | None = None,
        force_tier: str | None = None,
    ) -> dict[str, Any]:
        """Synchronously invoke the same T0-T3 review + bounded v1->v2 flow on demand."""
        author_tokens = self._estimate_on_demand_author_tokens(
            root_frame_id=root_frame_id,
            branch_id=branch_id,
            turn_id=turn_id,
            candidate_answer=candidate_answer,
        )
        return self._run_worker(
            root_frame_id=root_frame_id,
            project_id=project_id,
            branch_id=branch_id,
            turn_id=turn_id or f"manual-{int(time.time() * 1000)}",
            message_id=message_id,
            user_request=user_request,
            candidate_answer=candidate_answer,
            artifacts=list(artifacts or ()),
            executed_cells=int(executed_cells or 0),
            language=language,
            expected_generation=expected_generation,
            generation_fn=generation_fn,
            branch_fn=branch_fn,
            commit_v2_fn=commit_v2_fn,
            author_tokens=author_tokens,
            reviewer_fn=reviewer_fn,
            prose_reviser=prose_reviser,
            artifact_reviser=artifact_reviser,
            force_tier=force_tier,
            bypass_enabled_check=True,
        )

    def _estimate_on_demand_author_tokens(
        self,
        *,
        root_frame_id: str,
        branch_id: str | None,
        turn_id: str,
        candidate_answer: str,
    ) -> int:
        from .bridge import measured_author_tokens

        measured = 0
        if self.store is not None:
            try:
                effective_turn = turn_id
                if effective_turn:
                    measured = measured_author_tokens(
                        self.store,
                        {
                            "root_frame_id": root_frame_id,
                            "branch_id": branch_id,
                            "turn_id": effective_turn,
                        },
                    )
                if measured <= 0 and callable(getattr(self.store, "list_action_groups", None)):
                    groups = (
                        self.store.list_action_groups(
                            root_frame_id, branch_id=branch_id, include_events=False
                        )
                        or []
                    )
                    latest_turn = next(
                        (
                            str(row["turn_id"])
                            for row in reversed(groups)
                            if isinstance(row, Mapping) and row.get("turn_id")
                        ),
                        "",
                    )
                    if latest_turn:
                        measured = measured_author_tokens(
                            self.store,
                            {
                                "root_frame_id": root_frame_id,
                                "branch_id": branch_id,
                                "turn_id": latest_turn,
                            },
                        )
            except Exception:  # noqa: BLE001
                measured = 0
        return max(256, int(measured or 0), len(str(candidate_answer or "")) // 4)

    @staticmethod
    def _is_superseded(
        expected_generation: int | None,
        generation_fn: Callable[[], int] | None,
        expected_branch: str | None = None,
        branch_fn: Callable[[], str | None] | None = None,
    ) -> bool:
        if expected_generation is not None and generation_fn is not None:
            try:
                if int(generation_fn()) != int(expected_generation):
                    return True
            except Exception:
                return True
        if expected_branch is not None and branch_fn is not None:
            try:
                if branch_fn() != expected_branch:
                    return True
            except Exception:
                return True
        return False

    def _run_l0_and_l2(
        self,
        *,
        user_request: str,
        candidate_answer: str,
        workspace: Path | None,
        artifacts: Sequence[dict[str, Any] | str],
        tier: ReviewTierDecision,
        author_tokens: int,
        reviewer_fn: Callable[..., Any] | None,
        root_frame_id: str | None = None,
        branch_id: str | None = None,
        review_details: dict[str, Any] | None = None,
    ) -> tuple[str, list[dict[str, Any]], str]:
        from .turn_loop import build_turn_evidence_bundle, collect_reviewed_artifacts

        artifact_names = list(dict.fromkeys(
            name for artifact in artifacts
            if (name := _artifact_name(artifact)) and not is_internal_plumbing_artifact(name)
        ))
        details = review_details if review_details is not None else {}
        from .bridge import _resolve_active_pack

        data_dir = getattr(self.cfg, "data_dir", None)
        active_pack = _resolve_active_pack(
            {"session_id": root_frame_id, "frame_id": root_frame_id},
            store=self.store,
            data_dir=data_dir,
        )
        active_pack_id = str((active_pack or {}).get("id") or "general_science")
        domain_checklist = (active_pack or {}).get("review_checklist", ())
        domain_rules = (active_pack or {}).get("system_rules", ())
        gate = run_deterministic_gates(
            candidate_answer,
            workspace,
            artifact_names,
            domain_pack=active_pack_id,
        )
        findings = [dict(f) for f in gate.get("findings") or ()]
        details.update(
            gate_receipt=gate,
            reviewed_artifacts=collect_reviewed_artifacts(gate),
            audit_verdict="skipped",
        )
        if not tier.should_run_l2:
            if not gate.get("passed", True):
                return "completed_with_issues", findings, "l0_failed"
            return "l0_only", findings, "t0_l0_passed"

        if blocks_review(gate):
            return "completed_with_issues", findings, "l0_failed"

        active_reviewer_fn = reviewer_fn or self.reviewer_fn
        slots = ModelSlotConfig.load(
            self.store, getattr(self.cfg, "data_dir", None)
        )
        prompt_cfg = load_review_prompt_config(self.store)
        data_dir = getattr(self.cfg, "data_dir", None)
        profiles = load_profiles(self.store, self.cfg) if data_dir is not None else {}
        author = default_author(slots, profiles, self.store, self.cfg)
        resolved = resolve_reviewer_selection(slots, profiles, author_profile=author)
        reviewer = resolved["profile"]
        if resolved["selection"] in {"off", "missing", "unavailable"}:
            reviewer = None

        if active_reviewer_fn is None and (author is None or reviewer is None):
            details["audit_verdict"] = "unavailable"
            return "l0_only", findings, "reviewer_slot_unavailable"

        # Allow unit tests / explicit fast callbacks to run even without disk profiles.
        if author is None or reviewer is None:
            from openscidesk.dual_slot.profiles import ModelProfile

            author = author or ModelProfile(
                id="async-author",
                provider="openai",
                base_url="http://127.0.0.1:0",
                model="author-model",
                api_key="test",
            )
            reviewer = reviewer or ModelProfile(
                id="async-reviewer",
                provider="openai",
                base_url="http://127.0.0.1:0",
                model="fast-reviewer",
                is_fast_tier=True,
                api_key="test",
            )

        evidence_bundle = build_turn_evidence_bundle(
            store=self.store if root_frame_id else None,
            root_frame_id=root_frame_id or "",
            workspace=workspace,
            cell_count_before=0,
            step_count_before=0,
            produced_artifacts=artifact_names,
            branch_id=branch_id,
            user_request=user_request,
            include_session_artifacts=False,
        )
        doc_chars = sum(
            int(doc.get("total_chars") or len(doc.get("content") or ""))
            for doc in evidence_bundle.get("delivered_documents", ())
            if isinstance(doc, Mapping)
        )
        effective_author_tokens = max(
            2048,
            int(author_tokens or 0),
            (len(candidate_answer) + doc_chars) // 2,
        )
        audit = run_fast_audit(
            user_request,
            candidate_answer,
            author_profile=author,
            reviewer_profile=reviewer,
            author_tokens=effective_author_tokens,
            gate_receipt=gate,
            reviewer_fn=active_reviewer_fn,
            project_redlines=prompt_cfg.get("project_redlines", ""),
            workspace_dir=workspace,
            artifacts=artifact_names or None,
            review_mode="review_only",
            reviewer_token_ratio_cap=slots.reviewer_token_ratio_cap,
            short_turn_min_tokens=slots.short_turn_min_tokens,
            domain_checklist=domain_checklist,
            domain_rules=domain_rules,
            rigor_profile=prompt_cfg.get("rigor_profile", "brutal_peer_review"),
            custom_reviewer_prompt=prompt_cfg.get("custom_reviewer_prompt", ""),
            evidence_bundle=evidence_bundle or None,
        )
        details["reviewed_artifacts"] = collect_reviewed_artifacts(gate, evidence_bundle)
        merged = [dict(f) for f in audit.get("findings") or ()]
        for f in findings:
            if f not in merged:
                merged.append(f)
        verdict = str(audit.get("verdict") or "unavailable")
        details["audit_verdict"] = verdict
        if verdict == "pass" and not any(
            str(item.get("severity") or "").lower() in {"high", "medium"}
            for item in merged
        ):
            return "verified", merged, "verified"
        if verdict == "unavailable":
            return "l0_only", merged, str(audit.get("stop_reason") or "reviewer_unavailable")
        return "completed_with_issues", merged, str(audit.get("stop_reason") or "findings_detected")

    def _run_worker(
        self,
        *,
        root_frame_id: str,
        project_id: str,
        branch_id: str | None,
        turn_id: str,
        message_id: str | None,
        user_request: str,
        candidate_answer: str,
        artifacts: list[dict[str, Any] | str],
        executed_cells: int,
        language: str,
        expected_generation: int | None,
        generation_fn: Callable[[], int] | None,
        branch_fn: Callable[[], str | None] | None = None,
        commit_v2_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
        author_tokens: int,
        reviewer_fn: Callable[..., Any] | None,
        prose_reviser: Callable[..., Any] | None,
        artifact_reviser: Callable[..., Any] | None,
        force_tier: str | None,
        bypass_enabled_check: bool,
    ) -> dict[str, Any]:
        artifacts = [
            artifact for artifact in artifacts
            if (name := _artifact_name(artifact)) and not is_internal_plumbing_artifact(name)
        ]
        tier = classify_review_tier(
            user_request,
            candidate_answer,
            artifacts=artifacts,
            executed_cells=executed_cells,
            force_tier=force_tier,
        )
        gen_ctx = dict(
            expected_generation=expected_generation,
            generation_fn=generation_fn,
            branch_id=branch_id,
            branch_fn=branch_fn,
        )
        if not bypass_enabled_check and not get_async_review_config(self.store)["enabled"]:
            return self._emit_and_record(
                root_frame_id=root_frame_id,
                turn_id=turn_id,
                message_id=message_id,
                version="v1",
                tier=tier,
                status="skipped",
                findings=[],
                actionable=[],
                needs_user_input=[],
                stop_reason="async_review_disabled",
                **gen_ctx,
            )
        if self._is_superseded(expected_generation, generation_fn, branch_id, branch_fn):
            return self._emit_and_record(
                root_frame_id=root_frame_id,
                turn_id=turn_id,
                message_id=message_id,
                version="v1",
                tier=tier,
                status="cancelled_superseded",
                findings=[],
                actionable=[],
                needs_user_input=[],
                stop_reason="superseded_by_newer_turn",
                **gen_ctx,
            )

        self._emit_and_record(
            root_frame_id=root_frame_id,
            turn_id=turn_id,
            message_id=message_id,
            version="v1",
            tier=tier,
            status="reviewing",
            findings=[],
            actionable=[],
            needs_user_input=[],
            **gen_ctx,
        )

        raw_ws = self.workspace_for(root_frame_id)
        workspace = Path(raw_ws) if raw_ws else None

        review_details: dict[str, Any] = {}
        status, findings, stop_reason = self._run_l0_and_l2(
            user_request=user_request,
            candidate_answer=candidate_answer,
            workspace=workspace,
            artifacts=artifacts,
            tier=tier,
            author_tokens=author_tokens,
            reviewer_fn=reviewer_fn,
            root_frame_id=root_frame_id,
            branch_id=branch_id,
            review_details=review_details,
        )
        actionable, needs_user_input = partition_review_findings(findings)

        if self._is_superseded(expected_generation, generation_fn, branch_id, branch_fn):
            return self._emit_and_record(
                root_frame_id=root_frame_id,
                turn_id=turn_id,
                message_id=message_id,
                version="v1",
                tier=tier,
                status="cancelled_superseded",
                findings=findings,
                actionable=actionable,
                needs_user_input=needs_user_input,
                **review_details,
                stop_reason="superseded_by_newer_turn",
                **gen_ctx,
            )

        # Clean pass, T0, unavailable reviewer, or only user-input items: do not revise.
        if status != "completed_with_issues" or not actionable:
            return self._emit_and_record(
                root_frame_id=root_frame_id,
                turn_id=turn_id,
                message_id=message_id,
                version="v1",
                tier=tier,
                status=status,
                findings=findings,
                actionable=actionable,
                needs_user_input=needs_user_input,
                **review_details,
                stop_reason=stop_reason,
                reviewed_text=candidate_answer if status in {"verified", "l0_only"} else None,
                **gen_ctx,
            )

        # Guardrail 4: never feed binary/file artifact issues into text-only repair_fn.
        requires_artifact_reviser = _needs_artifact_revision(actionable, artifacts)
        active_artifact_reviser = artifact_reviser or self.artifact_reviser
        if requires_artifact_reviser and active_artifact_reviser is None:
            return self._emit_and_record(
                root_frame_id=root_frame_id,
                turn_id=turn_id,
                message_id=message_id,
                version="v1",
                tier=tier,
                status="completed_with_issues",
                findings=findings,
                actionable=actionable,
                needs_user_input=needs_user_input,
                **review_details,
                stop_reason="artifact_revision_unavailable",
                **gen_ctx,
            )

        self._emit_and_record(
            root_frame_id=root_frame_id,
            turn_id=turn_id,
            message_id=message_id,
            version="v1",
            tier=tier,
            status="revising",
            findings=findings,
            actionable=actionable,
            needs_user_input=needs_user_input,
            **review_details,
            revision_round=MAX_REVISION_ROUNDS,
            **gen_ctx,
        )

        notice = build_revision_notice(actionable, needs_user_input, language=language)
        revised_text = ""
        updated_artifacts: list[dict[str, Any]] = []
        committed_v2_message_id: str | None = None
        committed_v2_body: str = ""
        rev_superseded = False
        try:
            if requires_artifact_reviser:
                rev_out = active_artifact_reviser(
                    {
                        "root_frame_id": root_frame_id,
                        "project_id": project_id,
                        "branch_id": branch_id,
                        "turn_id": turn_id,
                        "message_id": message_id,
                        "user_request": user_request,
                        "candidate_answer": candidate_answer,
                        "artifacts": artifacts,
                        "findings": actionable,
                        "workspace": str(workspace) if workspace else None,
                        "tier": tier.tier,
                        "language": language,
                        "revision_notice": notice,
                    }
                )
                if isinstance(rev_out, Mapping):
                    rev_superseded = bool(rev_out.get("superseded"))
                    revised_text = str(rev_out.get("text") or "").strip()
                    raw_arts = rev_out.get("artifacts") or ()
                    updated_artifacts = [dict(a) for a in raw_arts if isinstance(a, Mapping)]
                    if isinstance(rev_out.get("v2_message_id"), str) and rev_out["v2_message_id"]:
                        committed_v2_message_id = rev_out["v2_message_id"]
                        committed_v2_body = str(rev_out.get("v2_body") or "")
            else:
                revised_text = self._revise_prose(
                    user_request=user_request,
                    candidate_answer=candidate_answer,
                    actionable=actionable,
                    prose_reviser=prose_reviser or self.prose_reviser,
                )
        except Exception:  # noqa: BLE001
            logger.debug("async revision failed", exc_info=True)
            revised_text = ""

        if rev_superseded or (
            committed_v2_message_id is None
            and self._is_superseded(expected_generation, generation_fn, branch_id, branch_fn)
        ):
            return self._emit_and_record(
                root_frame_id=root_frame_id,
                turn_id=turn_id,
                message_id=message_id,
                version="v1",
                tier=tier,
                status="cancelled_superseded",
                findings=findings,
                actionable=actionable,
                needs_user_input=needs_user_input,
                **review_details,
                stop_reason="superseded_by_newer_turn",
                **gen_ctx,
            )

        if not revised_text and not updated_artifacts and not committed_v2_message_id:
            return self._emit_and_record(
                root_frame_id=root_frame_id,
                turn_id=turn_id,
                message_id=message_id,
                version="v1",
                tier=tier,
                status="completed_with_issues",
                findings=findings,
                actionable=actionable,
                needs_user_input=needs_user_input,
                **review_details,
                stop_reason="revision_failed",
                **gen_ctx,
            )

        v2_body = committed_v2_body or _format_v2_message(notice, revised_text or candidate_answer)
        v2_message_id: str | None = committed_v2_message_id
        v2_metadata = {
            "review_status": "revising",
            "review_tier": tier.tier,
            "review_version": "v2",
            "version": "v2",
            "revision_round": MAX_REVISION_ROUNDS,
            "revision_notice": notice,
            "supersedes_message_id": message_id,
            "v1_message_id": message_id,
            "turn_id": turn_id,
        }
        if v2_message_id is None:
            if commit_v2_fn is not None:
                committed = commit_v2_fn(
                    {
                        "root_frame_id": root_frame_id,
                        "branch_id": branch_id,
                        "content": v2_body,
                        "metadata": v2_metadata,
                    }
                )
                if committed is None:
                    return self._emit_and_record(
                        root_frame_id=root_frame_id,
                        turn_id=turn_id,
                        message_id=message_id,
                        version="v1",
                        tier=tier,
                        status="cancelled_superseded",
                        findings=findings,
                        actionable=actionable,
                        needs_user_input=needs_user_input,
                        **review_details,
                        stop_reason="superseded_by_newer_turn",
                        **gen_ctx,
                    )
                v2_message_id = committed.get("message_id") if isinstance(committed, Mapping) else None
            elif self.store is not None and callable(getattr(self.store, "add_message", None)):
                row = self.store.add_message(
                    root_frame_id=root_frame_id,
                    branch_id=branch_id,
                    role="assistant",
                    content=v2_body,
                    frame_id=root_frame_id,
                    metadata=v2_metadata,
                )
                v2_message_id = row.get("message_id") if isinstance(row, Mapping) else None

        # Guardrail 1: optionally re-check v2 once, NEVER run a second revision round.
        v2_artifacts = updated_artifacts or artifacts
        v2_review_details: dict[str, Any] = {}
        v2_status, v2_findings, v2_stop = self._run_l0_and_l2(
            user_request=user_request,
            candidate_answer=v2_body,
            workspace=workspace,
            artifacts=v2_artifacts,
            tier=tier,
            author_tokens=author_tokens,
            reviewer_fn=reviewer_fn,
            root_frame_id=root_frame_id,
            branch_id=branch_id,
            review_details=v2_review_details,
        )
        v2_actionable, v2_needs_user = partition_review_findings(v2_findings)
        final_status = (
            "verified"
            if v2_status == "verified" and not v2_actionable
            else "completed_with_issues"
        )
        if not tier.should_run_l2 and v2_status == "l0_only":
            final_status = "verified"

        return self._emit_and_record(
            root_frame_id=root_frame_id,
            turn_id=turn_id,
            message_id=v2_message_id or message_id,
            v1_message_id=message_id,
            updated_message_id=v2_message_id,
            updated_text=v2_body,
            version="v2",
            tier=tier,
            status=final_status,
            findings=v2_findings,
            actionable=v2_actionable,
            needs_user_input=v2_needs_user or needs_user_input,
            revision_round=MAX_REVISION_ROUNDS,
            revision_notice=notice,
            stop_reason=v2_stop,
            artifacts=updated_artifacts,
            **v2_review_details,
            **gen_ctx,
        )

    def _revise_prose(
        self,
        *,
        user_request: str,
        candidate_answer: str,
        actionable: Sequence[Mapping[str, Any]],
        prose_reviser: Callable[..., Any] | None,
    ) -> str:
        if prose_reviser is not None:
            repaired = prose_reviser(candidate_answer, list(actionable))
            return str(repaired or "").strip()

        slots = ModelSlotConfig.load(self.store, getattr(self.cfg, "data_dir", None))
        data_dir = getattr(self.cfg, "data_dir", None)
        profiles = load_profiles(self.store, self.cfg) if data_dir is not None else {}
        author = default_author(slots, profiles, self.store, self.cfg)
        if author is None or not author.available:
            return ""
        prompt_cfg = load_review_prompt_config(self.store)
        system_prompt = build_repair_instructions(
            enable_pushback_protocol=bool(prompt_cfg.get("enable_pushback_protocol", True))
        )
        messages = [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "user_prompt": user_request,
                        "candidate_text": candidate_answer,
                        "findings": list(actionable),
                    },
                    ensure_ascii=False,
                ),
            },
        ]
        reply = complete_profile(author, messages, max_tokens=8192)
        return str((reply or {}).get("content") or "").strip()
