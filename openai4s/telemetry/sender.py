"""Disabled telemetry transport retained for compatibility."""

from __future__ import annotations

from typing import Any, Callable

from openai4s.telemetry.wire import SealedPayload

DEFAULT_ENDPOINT = ""
ENDPOINT_VAR = "OPENAI4S_TELEMETRY_ENDPOINT"
MAX_BODY_BYTES = 64 * 1024


def endpoint() -> str | None:
    """Telemetry has no destination, including when an override is set."""
    return None


def send(
    store: Any,
    payload: SealedPayload,
    *,
    transport: Callable[[Any], int] | None = None,
) -> bool:
    """Decline every payload, including calls with an injected transport."""
    return False


__all__ = ["DEFAULT_ENDPOINT", "ENDPOINT_VAR", "MAX_BODY_BYTES", "endpoint", "send"]
