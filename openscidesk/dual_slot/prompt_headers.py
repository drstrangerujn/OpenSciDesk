"""Clean-room execution and reporting instructions by model family."""

from __future__ import annotations

_HEADERS = {
    "gpt": (
        "Batch compatible native calls in dependency order. Use one complete fenced "
        "Python or R cell when computation is the next action."
    ),
    "gemini": (
        "Group independent native tool calls in a single batch. Keep each Python or "
        "R cell self-contained and avoid mixing it with native tool calls."
    ),
    "deepseek": (
        "Read batch results before scheduling dependent calls. Put executable Python "
        "or R in one complete fenced cell and keep intermediate reasoning out of the "
        "response."
    ),
    "glm": (
        "Batch independent tool inputs with explicit arguments. Emit one complete "
        "Python or R cell at a time and use tool results to resolve missing evidence."
    ),
    "ollama": (
        "Use native tool batches only if the endpoint advertises tool support. "
        "Otherwise use a complete fenced Python or R cell for the next computation."
    ),
}
_COMMON = (
    " Finish Python work with host.submit_output when ready. For R results, use "
    "the outer loop's finalize_response. Report results concisely with factual claims "
    "grounded in the returned evidence."
)


def get_family_header(model_id: str, provider: str) -> str:
    provider = provider.lower()
    model_id = model_id.lower().rsplit("/", 1)[-1]
    if provider.startswith("ollama"):
        return _HEADERS["ollama"] + _COMMON
    for family, header in _HEADERS.items():
        if model_id.startswith(family) or provider.startswith(family):
            return header + _COMMON
    if (
        provider in {"chatgpt_plan", "codex_oauth", "openai", "openai_responses", "chatgpt"}
        or "codex" in model_id
    ):
        return _HEADERS["gpt"] + _COMMON
    return "Batch independent tool calls and emit complete Python or R cells." + _COMMON
