"""HTTP and workbench error types for OpenSciDesk v1.0 `/osd` routes."""

from __future__ import annotations

ERROR_CODES: dict[int, str] = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "payload_too_large",
    422: "unprocessable",
    423: "locked",
    429: "rate_limited",
    500: "internal_error",
    503: "unavailable",
}


def error_code_for(status: int) -> str:
    return ERROR_CODES.get(int(status), "error" if int(status) < 500 else "internal_error")


class OsdError(Exception):
    """HTTP failure with status code, message, and optional stable machine code."""

    def __init__(self, code: int, message: str, error_code: str | None = None) -> None:
        super().__init__(message)
        self.code = int(code)
        self.message = str(message)
        self.error_code = error_code


#: Drop-in compatibility alias for `/osd` route handlers.
GatewayError = OsdError


class WorkbenchError(Exception):
    """Artifact workbench inspection failure with HTTP status and machine code."""

    def __init__(
        self, status: int, message: str, code: str = "workbench_error"
    ) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)
        self.code = str(code)


def gateway_error_payload(error: OsdError) -> dict[str, str]:
    payload: dict[str, str] = {"error": error.message}
    if error.error_code:
        payload["code"] = error.error_code
    return payload


__all__ = [
    "ERROR_CODES",
    "GatewayError",
    "OsdError",
    "WorkbenchError",
    "error_code_for",
    "gateway_error_payload",
]
