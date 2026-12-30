"""Generic Agent no-progress circuit.

The Action Ledger — its action groups plus the latest external user message —
is the only durable authority. ``RunState.metadata`` holds a process-local
cache of the reconstructed object and must never be treated as persistence.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Mapping, Protocol, Sequence

from .actions import (
    EXECUTE_CELL_NAME,
    Action,
    CodeCell,
    ExecuteCellAction,
    FinalizeAction,
    NativeToolBatch,
)
from .models import ExecutionOutcome, ModelReply, RunState

#: An Engine ``stop_reason`` (and the ``frame_update.code`` a failed turn
#: carries). Distinct from Auto Mode's ``loop_detected`` terminal, whose
#: ``no_progress_turn_limit`` is a budget *field*; the harness fixture's
#: ``loop_kind: no_progress`` mirrors that field name, not this reason.
NO_PROGRESS_STOP_REASON = "no_progress"
PROGRESS_REASON_SAME_ACTION = "same_action"
PROGRESS_REASON_MALFORMED = "consecutive_malformed"
PROGRESS_REASON_TOOL_ERROR = "similar_tool_error"
PROGRESS_REASON_LONG_TEXT = "long_text_repeat"
PROGRESS_REASON_EMPTY_REPLY = "empty_reply_repeat"
PROGRESS_REASONS = frozenset(
    {
        PROGRESS_REASON_SAME_ACTION,
        PROGRESS_REASON_MALFORMED,
        PROGRESS_REASON_TOOL_ERROR,
        PROGRESS_REASON_LONG_TEXT,
        PROGRESS_REASON_EMPTY_REPLY,
    }
)

SAME_ACTION_THRESHOLD = 3
#: Remote SSH/HPC jobs polled via ``compute_result`` legitimately report
#: ``status="running"`` across many consecutive polls before finishing. Keep a
#: bounded ceiling so truly stuck polls still stop, without killing active jobs
#: after 3 quick checks. The same goes for a background cell that prints only at
#: the end (``exec_peek``) and for children still at work (``collect_children``).
COMPUTE_POLL_SAME_ACTION_THRESHOLD = 15
_POLL_TOOLS = frozenset({"compute_result", "exec_peek", "collect_children"})
_ACTIVE_COMPUTE_STATUSES = frozenset({"running", "queued", "pending", "starting"})
MALFORMED_THRESHOLD = 2
SIMILAR_ERROR_THRESHOLD = 2
#: Same error class across distinct call fingerprints (e.g. editing two
#: different files that both miss `old_string`, or two 404s for different IDs)
#: gets a higher ceiling so ordinary exploration is not aborted at turn 2.
SIMILAR_ERROR_DISTINCT_CALL_THRESHOLD = 4
LONG_TEXT_THRESHOLD = 3
#: Consecutive replies with no text, no tool call and no cell. A reasoning
#: model that spends its whole completion budget thinking returns exactly that
#: (`finish_reason: length`, `content: null`); the nudge it gets back changes
#: nothing, so GLM 5.3 on the Ark Agent Plan looped, each turn costing a full
#: budget, until the turn limit.
EMPTY_REPLY_THRESHOLD = 2
LONG_TEXT_MIN_CHARS = 400
LONG_TEXT_NEAR_RATIO = 0.97
LONG_TEXT_COMPARE_CHARS = 8000
METADATA_KEY = "progress_circuit"

_USER_KIND = "user"
_NATIVE_KIND = "native_tools"
_FINALIZE_KIND = "finalize"
_CODE_KIND = "code"
_NO_ACTION_KIND = "no_action"
_TERMINAL_KIND = "terminal"

_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_HEX_RE = re.compile(r"\b[0-9a-f]{16,}\b", re.IGNORECASE)
_NUMBER_RE = re.compile(r"\b\d+\b")
_HTTP_STATUS_CODE_RE = re.compile(
    r"(?i)"
    r"(?P<prefix>\b(?:http(?:/\d(?:\.\d)?)?\s+|status(?:\s+code)?[\s:=]+|code[\s:=]+))"
    r"(?P<status>[1-5]\d{2})\b"
    r"|\b(?P<reason_status>[45]\d{2})"
    r"(?=\s+(?:bad request|unauthorized|forbidden|not found|method not allowed|"
    r"conflict|gone|unprocessable|too many requests|internal server error|"
    r"bad gateway|service unavailable|gateway timeout))",
)
_USAGE_FOOTER_RE = re.compile(
    r"\s*\[usage\s+wall=[^\]]*cpu=[^\]]*rss=[^\]]*\]\s*$",
    re.IGNORECASE,
)
_CELL_ID_LINE_RE = re.compile(r"(?m)^\[cell id:\s*[^\]]+\]\s*\n?")
_WS_RE = re.compile(r"\s+")
_TOOL_ERROR_PREFIX_RE = re.compile(r"^\[tool error\]\s*", re.IGNORECASE)

# Provider-transport failures are not business no-progress. Tool-level
# application errors still count; these patterns match LLM/API transients.
_PROVIDER_TRANSIENT_MARKERS = (
    "rate limit",
    "rate_limit",
    "too many requests",
    "overloaded",
    "service unavailable",
    "temporarily unavailable",
    "provider error",
    "econnreset",
    "connection reset",
    # The LLM transport's own connection failures (``llm/transport.py``) name
    # neither a status nor the socket error, and a delegated child that died
    # on one reaches the parent only through this message.
    "llm connection error",
    "llm connection or response headers failed",
)


class _CallLike(Protocol):
    name: str
    arguments: Mapping[str, Any] | None
    parse_error: str | None


def canonical_arguments(value: Any) -> Any:
    """Stable JSON-like form: sorted object keys, no call identities."""

    if isinstance(value, Mapping):
        return {
            str(key): canonical_arguments(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return [canonical_arguments(item) for item in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return value
    if isinstance(value, str):
        return value
    return str(value)


def fingerprint_native_calls(calls: Sequence[_CallLike]) -> str:
    """Hash tool name + canonical args; call ids are excluded."""

    payload = [
        {
            "name": str(call.name or ""),
            "arguments": canonical_arguments(call.arguments),
        }
        for call in calls
        if not _call_is_malformed(call)
    ]
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _strip_volatile_cell_markers(text: str) -> str:
    text = _CELL_ID_LINE_RE.sub("", text)
    return _USAGE_FOOTER_RE.sub("", text)


def _collapse_numbers_preserving_http_status(text: str) -> str:
    saved: list[str] = []

    def stash(match: re.Match[str]) -> str:
        prefix = match.group("prefix") or ""
        code = match.group("status") or match.group("reason_status") or ""
        token = f"\x00http{len(saved)}\x00"
        saved.append(code)
        return f"{prefix}{token}"

    protected = _HTTP_STATUS_CODE_RE.sub(stash, text)
    collapsed = _NUMBER_RE.sub("<n>", protected)
    for index, code in enumerate(saved):
        collapsed = collapsed.replace(f"\x00http{index}\x00", code)
    return collapsed


def fingerprint_native_results(results: Sequence[Mapping[str, Any]]) -> str:
    """Hash the ordered tool results: name, error flag, normalized content.

    Call ids are excluded, as in `fingerprint_native_calls`. Numbers are
    deliberately *not* collapsed the way `normalize_tool_error` collapses
    them: "10%" then "55%" is the delta a poll exists to observe.
    Volatile cell markers (``[cell id: ...]`` and trailing ``[usage wall=...]``)
    are stripped so identical cell outputs/failures match across executions.
    """

    payload = [
        {
            "name": str(message.get("name") or ""),
            "is_error": bool(message.get("is_error")),
            "content": _normalize_whitespace(
                _strip_volatile_cell_markers(_result_text(message.get("content")))
            ),
        }
        for message in results
        if isinstance(message, Mapping)
    ]
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def normalize_tool_error(value: Any) -> str:
    """Collapse ids/numbers (preserving HTTP status codes) so error classes compare equal."""

    text = _strip_volatile_cell_markers(_result_text(value)).strip().lower()
    text = _TOOL_ERROR_PREFIX_RE.sub("", text)
    text = _UUID_RE.sub("<id>", text)
    text = _HEX_RE.sub("<id>", text)
    text = _collapse_numbers_preserving_http_status(text)
    return _WS_RE.sub(" ", text).strip()


def is_provider_transient_error(value: Any) -> bool:
    text = normalize_tool_error(value)
    return any(marker in text for marker in _PROVIDER_TRANSIENT_MARKERS)


def attach_progress_circuit(state: RunState, circuit: ProgressCircuit) -> None:
    """Cache the circuit on this process's RunState. Not durable authority."""

    state.metadata[METADATA_KEY] = circuit


def circuit_from_state(state: RunState) -> ProgressCircuit | None:
    value = state.metadata.get(METADATA_KEY)
    return value if isinstance(value, ProgressCircuit) else None


def reconstruct_progress_circuit(
    groups: Sequence[Mapping[str, Any]],
) -> ProgressCircuit:
    """Rebuild the circuit from Action Ledger groups.

    Only groups after the latest ``kind=user`` row are considered. Missing a
    provable external user message yields an empty epoch rather than guessing
    from compacted history or a checkpoint.
    """

    circuit = ProgressCircuit()
    for group in _epoch_groups(groups):
        circuit.observe_group(group)
    return circuit


@dataclass
class ProgressCircuit:
    same_action_fingerprint: str | None = None
    #: The result the last counted call came back with. A poll is the same
    #: call every time -- `collect_children(timeout=...)`, `exec_peek`,
    #: `compute_result` are designed to be repeated with identical
    #: arguments -- and it is progress exactly when the answer moves.
    same_result_digest: str | None = None
    same_action_streak: int = 0
    _active_compute_poll: bool = False
    malformed_streak: int = 0
    error_fingerprint: str | None = None
    error_call_fingerprint: str | None = None
    error_streak: int = 0
    long_text_normalized: str | None = None
    long_text_streak: int = 0
    empty_reply_streak: int = 0
    trip_reason: str | None = None

    @property
    def tripped(self) -> bool:
        return self.trip_reason in PROGRESS_REASONS

    def observe_routed_action(self, action: Action | None, reply: ModelReply) -> None:
        """Observe prose here and defer executable actions until their outcome.

        Every trip is enforced at the next turn boundary (the Engine checks
        ``tripped`` before calling the model again), so the current group's
        Action Ledger row is always written first. There is deliberately no
        pre-dispatch refusal: a threshold is reached only inside an
        ``observe_*`` call, which trips immediately, so such a refusal could
        never fire.
        """

        if isinstance(
            action, (NativeToolBatch, CodeCell, FinalizeAction, ExecuteCellAction)
        ):
            return
        self.observe_assistant_text(reply.content)

    def observe_execution(
        self, action: Action | None, outcome: ExecutionOutcome
    ) -> None:
        if isinstance(action, NativeToolBatch):
            self.observe_native_batch(action.calls, outcome.history_messages)
            return
        if isinstance(action, FinalizeAction):
            self.observe_finalize(action.call, outcome.history_messages)
            return
        if isinstance(action, ExecuteCellAction):
            self.observe_execute_cell(action.call, outcome.history_messages)
            return
        if isinstance(action, CodeCell):
            if outcome.is_error:
                call = _ProposedCall(
                    name=EXECUTE_CELL_NAME,
                    arguments={"language": action.language, "code": action.code},
                )
                self.observe_native_batch(
                    (call,),
                    (
                        {
                            "name": EXECUTE_CELL_NAME,
                            "is_error": True,
                            "content": _result_text(outcome.observation),
                        },
                    ),
                )
            else:
                self.observe_code_progress()

    def observe_finalize(
        self,
        call: _CallLike,
        results: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        """Count a refused ``finalize_response`` exactly as a one-call batch.

        A refused finalization is answered with a tool error, and the model
        that keeps resending it is looping like any other failing call: a
        Web session that answered every turn with the same schema-invalid
        finalization ran the whole turn budget out, because this circuit only
        ever saw native batches. An accepted one is not observed at all. It
        ends the run, and leaving the circuit untouched is what makes a valid
        completion unable to trip it, live or rebuilt from the ledger. Both
        paths decide acceptance from the recorded tool result, never from the
        live-only completion record.
        """

        if _finalize_accepted(results):
            return
        self.observe_native_batch((call,), results)

    def observe_execute_cell(
        self, call: _CallLike, results: Sequence[Mapping[str, Any]]
    ) -> None:
        if results and not any(result.get("is_error") for result in results):
            self.observe_code_progress()
        else:
            self.observe_native_batch((call,), results)

    def observe_native_batch(
        self,
        calls: Sequence[_CallLike],
        results: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        if not calls:
            return
        # A call, even a malformed one, is not an empty reply.
        self.empty_reply_streak = 0
        if all(_call_is_malformed(call) for call in calls):
            self.malformed_streak += 1
            self._maybe_trip()
            return
        self.malformed_streak = 0
        fingerprint = fingerprint_native_calls(calls)
        # A group without result rows (an interrupted batch) keeps counting on
        # the call alone; with results, the same call counts only when the
        # answer did not move either. The ledger persists result content, so
        # the reconstruct path applies the identical rule; persisted content
        # is redacted, so across a restart a secret-bearing answer reads as
        # "moved" -- the side that does not count.
        digest = fingerprint_native_results(results) if results else None
        self._active_compute_poll = _is_active_compute_poll(calls, results)
        if fingerprint == self.same_action_fingerprint and (
            digest is None or digest == self.same_result_digest
        ):
            self.same_action_streak += 1
        else:
            self.same_action_fingerprint = fingerprint
            self.same_result_digest = digest
            self.same_action_streak = 1
        self._observe_tool_results(results or (), call_fingerprint=fingerprint)
        self._maybe_trip()

    def observe_assistant_text(self, content: str) -> None:
        # Anything shorter than the long-text floor is not observed as text:
        # it neither counts as a repeat nor resets a streak. A reply with no
        # text at all is the exception -- it is counted as an empty reply.
        normalized = _normalize_whitespace(content if isinstance(content, str) else "")
        if not normalized:
            self.empty_reply_streak += 1
            self._maybe_trip()
            return
        self.empty_reply_streak = 0
        if len(normalized) < LONG_TEXT_MIN_CHARS:
            return
        previous = self.long_text_normalized
        if previous is not None and _near_duplicate(normalized, previous):
            self.long_text_streak += 1
        else:
            self.long_text_normalized = normalized
            self.long_text_streak = 1
            if previous is not None:
                self._reset_same_action()
                self.malformed_streak = 0
                self._reset_error()
        self._maybe_trip()

    def observe_code_progress(self) -> None:
        self._reset_same_action()
        self.malformed_streak = 0
        self._reset_error()
        self.long_text_normalized = None
        self.long_text_streak = 0

    def observe_group(self, group: Mapping[str, Any]) -> None:
        kind = str(group.get("kind") or "")
        if kind == _NATIVE_KIND:
            calls, results = _group_calls_and_results(group)
            if len(calls) == 1 and calls[0].name == EXECUTE_CELL_NAME:
                self.observe_execute_cell(calls[0], results)
            else:
                self.observe_native_batch(calls, results)
            return
        if kind == _FINALIZE_KIND:
            # The ledger writes a finalize group exactly like a one-call
            # native group -- one proposed event, one result event -- so the
            # rebuild reads the same call and result the live run observed.
            calls, results = _group_calls_and_results(group)
            if calls:
                self.observe_finalize(calls[0], results)
            return
        if kind == _CODE_KIND:
            code_call, code_obs, code_is_error = _group_code_outcome(group)
            if code_is_error and code_call is not None:
                self.observe_native_batch(
                    (code_call,),
                    (
                        {
                            "name": EXECUTE_CELL_NAME,
                            "is_error": True,
                            "content": code_obs,
                        },
                    ),
                )
            else:
                self.observe_code_progress()
            return
        if kind == _NO_ACTION_KIND:
            self.observe_assistant_text(_group_assistant_text(group))

    def _observe_tool_results(
        self,
        results: Sequence[Mapping[str, Any]],
        *,
        call_fingerprint: str | None = None,
    ) -> None:
        error_messages = [
            message
            for message in results
            if isinstance(message, Mapping) and message.get("is_error")
        ]
        success = [
            message
            for message in results
            if isinstance(message, Mapping) and not message.get("is_error")
        ]
        if success:
            self._reset_error()
            return
        if not error_messages:
            return
        fingerprints = [
            normalize_tool_error(message.get("content")) for message in error_messages
        ]
        fingerprints = [item for item in fingerprints if item]
        if not fingerprints:
            return
        if any(is_provider_transient_error(item) for item in fingerprints):
            return
        if len(set(fingerprints)) != 1:
            self._reset_error()
            return
        fingerprint = fingerprints[0]
        if fingerprint == self.error_fingerprint:
            self.error_streak += 1
            if call_fingerprint != self.error_call_fingerprint:
                self.error_call_fingerprint = None
        else:
            self.error_fingerprint = fingerprint
            self.error_call_fingerprint = call_fingerprint
            self.error_streak = 1

    def _reset_same_action(self) -> None:
        self.same_action_fingerprint = None
        self.same_result_digest = None
        self.same_action_streak = 0
        self._active_compute_poll = False
        self.empty_reply_streak = 0

    def _reset_error(self) -> None:
        self.error_fingerprint = None
        self.error_call_fingerprint = None
        self.error_streak = 0

    def _maybe_trip(self) -> None:
        if self.trip_reason is not None:
            return
        same_action_limit = (
            COMPUTE_POLL_SAME_ACTION_THRESHOLD
            if self._active_compute_poll
            else SAME_ACTION_THRESHOLD
        )
        if self.same_action_streak >= same_action_limit:
            self.trip_reason = PROGRESS_REASON_SAME_ACTION
            return
        if self.malformed_streak >= MALFORMED_THRESHOLD:
            self.trip_reason = PROGRESS_REASON_MALFORMED
            return
        error_threshold = (
            SIMILAR_ERROR_THRESHOLD
            if self.error_call_fingerprint is not None
            else SIMILAR_ERROR_DISTINCT_CALL_THRESHOLD
        )
        if self.error_streak >= error_threshold:
            self.trip_reason = PROGRESS_REASON_TOOL_ERROR
            return
        if self.long_text_streak >= LONG_TEXT_THRESHOLD:
            self.trip_reason = PROGRESS_REASON_LONG_TEXT
            return
        if self.empty_reply_streak >= EMPTY_REPLY_THRESHOLD:
            self.trip_reason = PROGRESS_REASON_EMPTY_REPLY


@dataclass(frozen=True)
class _ProposedCall:
    name: str
    arguments: Mapping[str, Any] | None
    parse_error: str | None = None


def _epoch_groups(
    groups: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    last_user = -1
    for index, group in enumerate(groups):
        if str(group.get("kind") or "") == _USER_KIND:
            last_user = index
    if last_user < 0:
        return []
    epoch: list[Mapping[str, Any]] = []
    for group in groups[last_user + 1 :]:
        kind = str(group.get("kind") or "")
        if kind == _TERMINAL_KIND:
            continue
        epoch.append(group)
    return epoch


def _call_is_malformed(call: _CallLike) -> bool:
    if call.parse_error:
        return True
    return call.arguments is None


def _is_active_compute_poll(
    calls: Sequence[_CallLike],
    results: Sequence[Mapping[str, Any]] | None,
) -> bool:
    """True when a batch only polls an active remote compute job."""
    if not calls or not results:
        return False
    if not all(str(getattr(c, "name", "") or "") in _POLL_TOOLS for c in calls):
        return False
    saw_active = False
    for msg in results:
        if not isinstance(msg, Mapping) or msg.get("is_error"):
            return False
        raw = str(msg.get("content") or "")
        brace = raw.find("{")
        if brace < 0:
            return False
        head = raw[:brace].rstrip()
        if head.endswith("["):
            brace = len(head) - 1  # a list of children
        try:
            # A job's status comes before its output, so text may follow.
            parsed, _ = json.JSONDecoder().raw_decode(raw[brace:])
        except (TypeError, ValueError):
            return False
        rows = parsed if isinstance(parsed, list) else [parsed]
        if not any(
            isinstance(row, Mapping)
            and str(row.get("status") or "").strip().lower() in _ACTIVE_COMPUTE_STATUSES
            for row in rows
        ):
            return False
        saw_active = True
    return saw_active


def _finalize_accepted(results: Sequence[Mapping[str, Any]] | None) -> bool:
    """Whether the Host accepted a finalization, read off its tool result.

    ``execute_finalize_action`` answers every declaration with exactly one
    result whose ``is_error`` is false only when the completion was accepted,
    and the ledger persists that flag. No result at all -- a group the daemon
    never closed -- is not an acceptance.
    """

    messages = [message for message in results or () if isinstance(message, Mapping)]
    return bool(messages) and not any(message.get("is_error") for message in messages)


def _group_code_outcome(
    group: Mapping[str, Any],
) -> tuple[_ProposedCall | None, str, bool]:
    events = [
        event for event in (group.get("events") or ()) if isinstance(event, Mapping)
    ]
    call: _ProposedCall | None = None
    observation = ""
    is_error = False
    for event in events:
        if event.get("type") == "proposed":
            canonical = event.get("canonical_arguments")
            if isinstance(canonical, Mapping) and isinstance(canonical.get("code"), str):
                call = _ProposedCall(
                    name=EXECUTE_CELL_NAME,
                    arguments={
                        "language": str(canonical.get("language") or "python"),
                        "code": str(canonical.get("code") or ""),
                    },
                )
        elif event.get("type") == "observation":
            result = _mapping(event.get("result"))
            if result is not None:
                is_error = bool(result.get("is_error"))
                raw_obs = result.get("observation")
                if isinstance(raw_obs, str):
                    observation = raw_obs
    return call, observation, is_error


def _group_calls_and_results(
    group: Mapping[str, Any],
) -> tuple[list[_ProposedCall], list[Mapping[str, Any]]]:
    events = [
        event for event in (group.get("events") or ()) if isinstance(event, Mapping)
    ]
    calls: list[_ProposedCall] = []
    results: list[Mapping[str, Any]] = []
    for event in events:
        if event.get("type") == "proposed":
            call = _call_from_proposed(event)
            if call is not None:
                calls.append(call)
        elif event.get("type") == "result":
            result = _mapping(event.get("result"))
            if result is not None:
                results.append(result)
    return calls, results


def _call_from_proposed(event: Mapping[str, Any]) -> _ProposedCall | None:
    canonical = event.get("canonical_arguments")
    if not isinstance(canonical, Mapping):
        return None
    arguments = canonical.get("arguments")
    parsed_arguments = arguments if isinstance(arguments, Mapping) else None
    parse_error = canonical.get("parse_error")
    return _ProposedCall(
        name=str(canonical.get("name") or ""),
        arguments=parsed_arguments,
        parse_error=str(parse_error) if parse_error else None,
    )


def _mapping(value: Any) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


def _group_assistant_text(group: Mapping[str, Any]) -> str:
    content = group.get("assistant_content")
    if isinstance(content, str) and content.strip():
        return content
    message = group.get("assistant_message")
    if isinstance(message, Mapping) and isinstance(message.get("content"), str):
        return str(message["content"])
    return ""


def _normalize_whitespace(text: str) -> str:
    return _WS_RE.sub(" ", text.strip())


def _near_duplicate(left: str, right: str) -> bool:
    if left == right:
        return True
    longer = max(len(left), len(right))
    shorter = min(len(left), len(right))
    if shorter < LONG_TEXT_MIN_CHARS:
        return False
    if longer - shorter > int(0.05 * longer):
        return False
    window = LONG_TEXT_COMPARE_CHARS
    sample_left = left[:window]
    sample_right = right[:window]
    if sample_left == sample_right:
        return True
    return SequenceMatcher(None, sample_left, sample_right).ratio() >= (
        LONG_TEXT_NEAR_RATIO
    )


def _result_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        try:
            return json.dumps(
                canonical_arguments(value),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        except (TypeError, ValueError):
            return str(value)
    if value is None:
        return ""
    return str(value)


__all__ = [
    "LONG_TEXT_MIN_CHARS",
    "LONG_TEXT_THRESHOLD",
    "MALFORMED_THRESHOLD",
    "METADATA_KEY",
    "NO_PROGRESS_STOP_REASON",
    "PROGRESS_REASONS",
    "PROGRESS_REASON_LONG_TEXT",
    "PROGRESS_REASON_MALFORMED",
    "PROGRESS_REASON_SAME_ACTION",
    "PROGRESS_REASON_TOOL_ERROR",
    "SAME_ACTION_THRESHOLD",
    "SIMILAR_ERROR_DISTINCT_CALL_THRESHOLD",
    "SIMILAR_ERROR_THRESHOLD",
    "ProgressCircuit",
    "attach_progress_circuit",
    "canonical_arguments",
    "circuit_from_state",
    "fingerprint_native_calls",
    "is_provider_transient_error",
    "normalize_tool_error",
    "reconstruct_progress_circuit",
]
