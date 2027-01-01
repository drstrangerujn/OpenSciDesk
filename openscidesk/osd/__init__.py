"""OpenSciDesk v1.0 `/osd` compatibility mount, adapter, and zero-openai4s engines."""

from __future__ import annotations

from openscidesk.osd.errors import (
    ERROR_CODES,
    GatewayError,
    OsdError,
    WorkbenchError,
    error_code_for,
    gateway_error_payload,
)

__all__ = [
    "ERROR_CODES",
    "GatewayError",
    "OsdError",
    "WorkbenchError",
    "error_code_for",
    "gateway_error_payload",
]
