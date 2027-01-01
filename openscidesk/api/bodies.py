"""openscidesk/api/bodies.py - strict request and error bodies of /v2.

Unknown fields are rejected (422), never silently ignored.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from msgspec import Meta, Struct

from openscidesk.runtime.ports import EffortLevel, SpeedTier

INT64_MAX = (1 << 63) - 1

Pos = Annotated[int, Meta(ge=1, le=INT64_MAX)]
Steps = Annotated[int, Meta(ge=1, le=100)]
Minutes = Annotated[int, Meta(ge=1, le=1440)]
Usd = Annotated[float, Meta(gt=0, le=1000)]
Sha = Annotated[str, Meta(pattern="^[0-9a-f]{64}$")]

CONFLICT_CODES = frozenset(
    {
        "turn_active",
        "read_only_chat",
        "budget_exhausted",
        "action_changed",
        "preflight_stale",
        "fix_limit",
        "export_blocked",
        "approval_already_decided",
        "idempotency_conflict",
        "auto_cancelled",
        "session_deleted",
    }
)


class _B(Struct, forbid_unknown_fields=True):
    pass


class AuthSessionBody(_B):
    token: str


class CredentialPutBody(_B):
    value: Annotated[str, Meta(min_length=1, max_length=16_384)] | None = None
    secret: Annotated[str, Meta(min_length=1, max_length=16_384)] | None = None


class ChatGptPlanLoginStartBody(_B):
    mode: Literal["loopback", "manual"] = "loopback"
    reconsent: bool = False
    add: bool = False
    account: str | None = None
    timeout: Annotated[float, Meta(ge=5.0, le=900.0)] = 300.0


class ChatGptPlanLoginCompleteBody(_B):
    attempt_id: Annotated[str, Meta(min_length=1, max_length=256)]
    callback_url: Annotated[str, Meta(min_length=1, max_length=8192)]


class ChatGptPlanDisconnectBody(_B):
    account: str | None = None


class ProviderProbeBody(_B):
    kind: Literal[
        "anthropic", "openai_responses", "openai_chat", "gemini", "chatgpt_plan"
    ] | None = None
    base_url: str | None = None
    credential_name: str | None = None
    api_key: str | None = None
    provider: str | None = None


class ProjectCreate(_B):
    name: str
    root_path: str
    data_class: Literal["normal", "restricted"] = "normal"


class ProjectPatch(_B):
    name: str | None = None
    root_path: str | None = None
    data_class: Literal["normal", "restricted"] | None = None
    archived: bool | None = None


class SessionCreate(_B):
    title: str = ""
    kind: Literal["chat", "subagent"] = "chat"
    readonly: bool = False


class SessionPatch(_B):
    title: str | None = None
    trash: bool | None = None
    restore: bool | None = None
    readonly: bool | None = None


class TurnCreate(_B):
    text: Annotated[str, Meta(min_length=1, max_length=200_000)]
    attachments: Annotated[list[str], Meta(max_length=20)] = []
    model: str | None = None
    effort: EffortLevel | None = None
    thinking: bool | None = None
    speed: SpeedTier | None = None


class SteerBody(_B):
    text: str


class RedactBody(_B):
    seqs: list[int]
    text: str
    replacement: str = "[REDACTED]"


class Caps(_B, frozen=True):
    max_steps: Steps = 20
    max_tokens: Pos = 1_500_000
    max_active_min: Minutes = 120
    max_spend_usd: Usd | None = 5.0
    max_unverified: Annotated[int, Meta(ge=0, le=50)] = 3


class CapsPatch(_B):
    max_steps: Steps | None = None
    max_tokens: Pos | None = None
    max_active_min: Minutes | None = None
    max_spend_usd: Usd | None = None


class AutoStart(_B):
    goal: Annotated[str, Meta(min_length=1, max_length=8000)]
    done_when: Annotated[str, Meta(min_length=1, max_length=2000)]
    caps: Caps = Caps()
    accept_no_sandbox: bool = False
    model: str | None = None
    effort: EffortLevel | None = None
    thinking: bool | None = None
    speed: SpeedTier | None = None


class AutoPauseBody(_B):
    interrupt_cell: bool = False


class AutoSet(_B):
    to: Literal["running", "paused", "cancelled"]
    caps: CapsPatch | None = None
    interrupt_cell: bool = False


class ApprovalCreateBody(_B):
    session_id: str
    trigger: str
    rule: str
    summary: str
    action: dict[str, Any]
    turn_id: str | None = None


class Decide(_B):
    decision: Literal["approved", "denied"]
    action_sha256: Sha
    scope: Literal["once", "session", "project"] = "once"
    answer: Annotated[str, Meta(max_length=4000)] | None = None


class Fork(_B):
    through_seq: Pos
    plain_text: bool = False


class CellRun(_B):
    lang: Literal["python", "r", "bash"]
    code: Annotated[str, Meta(min_length=1, max_length=1_000_000)]
    title: str = "Cell"


class KernelRestartBody(_B):
    lang: Literal["python", "r"] = "python"


class ArtifactCreateBody(_B):
    path: str
    kind: Literal["figure", "table", "document", "code", "data", "other"] = "other"
    title: str = ""
    mime: str = "application/octet-stream"
    content_b64: str | None = None
    content_text: str | None = None
    run_id: str | None = None
    session_id: str | None = None
    meta: dict[str, Any] = {}


class ArtifactPatchBody(_B):
    title: str | None = None
    pinned: bool | None = None
    trash: bool | None = None
    restore: bool | None = None


class ArtifactRestoreBody(_B):
    version_no: Pos


class ReviewStart(_B):
    turn_id: str | None = None
    artifact_version_id: str | None = None


class FindingPatchBody(_B):
    status: Literal["dismissed", "open"]


class MemoryCreateBody(_B):
    text: str
    source: Literal["user", "assistant", "v063"] = "user"


class MemoryPatchBody(_B):
    text: Annotated[str, Meta(min_length=1, max_length=4000)] | None = None
    source: Literal["user", "assistant", "v063"] | None = None


class ReproExportBody(_B):
    format: Literal["py", "r", "ipynb", "qmd"] | None = None
    through_seq: Pos | None = None
    leave_out: list[str] = []
    preflight_sha256: Sha | None = None
    keep: list[tuple[str, int]] = []


class HtmlExportBody(_B):
    through_seq: Pos | None = None
    leave_out: list[str] = []
    preflight_sha256: Sha | None = None
    keep: list[tuple[str, int]] = []


class BundleExportBody(_B):
    through_seq: Pos | None = None
    leave_out: list[str] = []
    include_inputs: bool = False
    preflight_sha256: Sha | None = None
    keep: list[tuple[str, int]] = []
    license: str | None = None
    formats: list[Literal["py", "r", "ipynb", "qmd"]] | None = None


class ExportSpec(_B):
    formats: Annotated[
        list[Literal["html", "zip", "py", "r", "ipynb", "qmd"]], Meta(min_length=1)
    ]
    session_id: str | None = None
    run_ids: list[str] = []
    through_seq: Pos | None = None
    leave_out: list[str] = []
    include_inputs: bool = False


class ExportCreate(_B):
    spec: ExportSpec
    preflight_sha256: Sha
    keep: list[tuple[str, int]] = []
    license: str | None = None


class ApiError(Struct):
    code: str
    message: str
    detail: dict[str, Any] = {}
