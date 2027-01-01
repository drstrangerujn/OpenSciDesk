"""openscidesk/control/events.py - every durable event. item.data = msgspec.json.encode(payload)."""

from typing import Any, Literal

import msgspec
from msgspec import Struct


class _P(Struct, frozen=True, omit_defaults=True, tag_field="kind"):
    # required fields first
    pass


class FileRef(Struct, frozen=True, omit_defaults=True):
    path: str
    sha256: str
    size: int
    artifact_version_id: str | None = None


class Binding(Struct, frozen=True):
    # a filled {{name:.2f}} token
    start: int
    end: int
    name: str
    value_id: int
    shown: str


class UserMsg(_P, tag="user_msg"):
    # Item.text = the prompt
    attachments: list[FileRef] = []


class AssistantMsg(_P, tag="assistant_msg"):
    # Item.text = the rendered answer
    bindings: list[Binding] = []
    partial: bool = False
    fixes_item: int | None = None  # set on a review fix; the original item stays


class LlmCall(_P, tag="llm_call"):
    # Item.blob_sha256 = raw provider message, replayed unchanged
    provider: str
    model: str
    purpose: Literal["chat", "auto", "subagent", "review", "compaction", "title"]
    prompt_sha256: str
    ms: int
    stop: str
    tokens_in: int
    tokens_out: int
    tokens_cache: int = 0
    cost_uusd: int | None = None  # None = price unknown


class ToolCall(_P, tag="tool_call"):
    call_id: str
    name: str
    args: dict[str, Any]


class ToolResult(_P, tag="tool_result"):
    # large bodies in Item.blob_sha256
    call_id: str
    status: Literal["ok", "error", "denied", "interrupted"]
    preview: str = ""
    sources: list[str] = []  # doi:, pmid: or https: keys


class Code(_P, tag="code"):
    # Item.run_id is set, Item.text = the full code
    lang: Literal["python", "r", "bash"]
    code_sha256: str
    call_id: str | None = None
    target: str = "local"  # call_id None = the user ran the cell


class CodeResult(_P, tag="code_result"):
    status: Literal["ok", "error", "interrupted", "lost"]
    ms: int
    call_id: str | None = None
    env_sha256: str | None = None
    result_digest: str | None = None
    error: str | None = None
    reported: list[str] = []
    outputs: list[FileRef] = []


class ArtifactSaved(_P, tag="artifact"):
    artifact_version_id: str
    path: str
    sha256: str
    version_no: int


class ApprovalAsk(_P, tag="approval_ask"):
    approval_id: str
    trigger: str
    action_sha256: str


class ApprovalAnswer(_P, tag="approval_answer"):
    approval_id: str
    decision: Literal["approved", "denied", "expired"]
    scope: str = "once"


class ReviewDone(_P, tag="review"):
    review_id: str
    subject_sha256: str
    badge: Literal["checks_passed", "needs_attention", "not_checked"]
    open_findings: int = 0


class AutoState(_P, tag="auto_state"):
    auto_run_id: str
    old: str | None
    new: str
    reason: str | None = None
    step: int = 0
    spent_uusd: int = 0


class Compaction(_P, tag="compaction"):
    # Item.text = summary
    through_seq: int
    keep_run_ids: list[str] = []


class TurnEnd(_P, tag="turn_end"):
    status: Literal["done", "failed", "cancelled", "interrupted"]
    stop_reason: str | None = None


class Note(_P, tag="note"):
    # kernel restart, fork, import, redaction
    code: str
    args: dict[str, Any] = {}


Payload = (
    UserMsg
    | AssistantMsg
    | LlmCall
    | ToolCall
    | ToolResult
    | Code
    | CodeResult
    | ArtifactSaved
    | ApprovalAsk
    | ApprovalAnswer
    | ReviewDone
    | AutoState
    | Compaction
    | TurnEnd
    | Note
)


class Item(Struct, frozen=True, omit_defaults=True):
    id: int
    session_id: str
    seq: int
    ts: int
    actor: Literal["user", "assistant", "system", "reviewer"]
    data: Payload
    turn_id: str | None = None
    text: str | None = None
    run_id: str | None = None
    blob_sha256: str | None = None


PAYLOAD = msgspec.json.Decoder(Payload)
