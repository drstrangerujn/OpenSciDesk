"""Provider declarations and canonical results for structured Cell execution."""

from __future__ import annotations

from typing import Any, Iterable

from openai4s.tools import ToolSpec, finalize_tool_batch

from .actions import EXECUTE_CELL_NAME, CodeCell, ExecuteCellAction
from .finalize import _tool_spec_name
from .models import ExecutionOutcome

EXECUTE_CELL_BATCH_ERROR = (
    f"[Tool error] {EXECUTE_CELL_NAME}: must be the sole tool call in its turn"
)


def execute_cell_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "language": {"type": "string", "enum": ["python", "r"]},
            "code": {"type": "string", "minLength": 1},
        },
        "required": ["language", "code"],
        "additionalProperties": False,
    }


def execute_cell_tool_spec() -> ToolSpec:
    return ToolSpec(
        name=EXECUTE_CELL_NAME,
        description=(
            "Execute one Python or R cell in the persistent scientific kernel "
            "and return its stdout, stderr, and captured artifacts. "
            "Call this as the sole tool call in the assistant turn."
        ),
        input_schema=execute_cell_schema(),
        strict=True,
    )


def with_execute_cell(tools: Iterable[Any]) -> tuple[Any, ...]:
    values = tuple(tools)
    if any(_tool_spec_name(tool) == EXECUTE_CELL_NAME for tool in values):
        raise ValueError(
            "execute_cell is engine-owned and cannot be supplied by a tool registry"
        )
    return (*values, execute_cell_tool_spec())


def validate_execute_cell_arguments(arguments: Any) -> str | None:
    if not isinstance(arguments, dict):
        return "arguments are not a JSON object"
    if arguments.get("language") not in ("python", "r"):
        return "language must be 'python' or 'r'"
    code = arguments.get("code")
    if not isinstance(code, str) or not code:
        return "code must be a non-empty string"
    if arguments.keys() != {"language", "code"}:
        return "additional properties are not allowed"
    return None


def parse_execute_cell_action(action: ExecuteCellAction) -> CodeCell | str:
    call = action.call
    if call.parse_error is not None:
        return call.parse_error or "invalid tool arguments"
    args = call.arguments
    error = validate_execute_cell_arguments(args)
    if error is not None:
        return error
    assert args is not None
    return CodeCell(language=args["language"], code=args["code"])


def build_execute_cell_outcome(
    action: ExecuteCellAction,
    *,
    observation: str,
    completion: Any = None,
    is_error: bool = False,
    stop_reason: str | None = None,
) -> ExecutionOutcome:
    call = action.call
    result = {
        "role": "tool",
        "tool_call_id": call.id,
        "wire_id": call.wire_id,
        "name": EXECUTE_CELL_NAME,
        "content": observation,
        "is_error": is_error,
    }
    return ExecutionOutcome(
        (result,),
        observation=finalize_tool_batch([observation], 1, []),
        completion=completion,
        stop_reason=stop_reason,
    )


def refuse_execute_cell(
    action: ExecuteCellAction, reason: str, *, stop_reason: str | None = None
) -> ExecutionOutcome:
    return build_execute_cell_outcome(
        action,
        observation=f"[Tool error] {EXECUTE_CELL_NAME}: {reason}",
        is_error=True,
        stop_reason=stop_reason,
    )
