"""Shared JSON budget for preview services and HTTP responses."""

from __future__ import annotations

import json
import re

MAX_JSON_BYTES = 2 * 1024 * 1024
_URL = re.compile(r"""(?:\b[a-z][a-z0-9+.-]{0,31}:)?//[^\s/][^\s"'<>]*""", re.I)


class PreviewBudgetExceeded(ValueError):
    """The JSON projection exceeds the response limit."""


def _clean(value):
    if isinstance(value, str) and "//" in value:
        return _URL.sub("[external link]", value)
    if isinstance(value, dict):
        return {_clean(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_clean(item) for item in value]
    return value


def bounded_payload(payload: dict) -> dict:
    """Measure using the gateway's wire encoding, including JSON whitespace."""
    payload = _clean(payload)
    if (
        len(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode())
        > MAX_JSON_BYTES
    ):
        raise PreviewBudgetExceeded(
            "preview exceeds the 2 MiB JSON budget; reduce the sample or page size"
        )
    return payload
