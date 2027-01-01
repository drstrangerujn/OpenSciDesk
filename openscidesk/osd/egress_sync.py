"""Synchronous SSRF-safe HTTP fetch wrapper over ``openscidesk.runtime.egress.EgressClient``.

Replaces ``openai4s.egress`` and ``openai4s.webtools`` for `/osd` routes with
``max_redirects=0``, strict SSRF/DNS-rebinding guards, and explicit byte caps.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import html as _html
import json
import re
from collections.abc import Collection, Coroutine, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar

from openscidesk.runtime.egress import (
    EgressBlockedError,
    EgressClient,
    EgressError,
    EgressTooLargeError,
)

T = TypeVar("T")

DEFAULT_MAX_BYTES = 8 * 1024 * 1024
MAX_ALLOWED_BYTES = 20 * 1024 * 1024


class EgressBlocked(EgressBlockedError):
    """Compatibility alias raised when a URL violates SSRF or egress policy."""


@dataclass(frozen=True)
class _ErrorResponse:
    status_code: int
    headers: Mapping[str, str]
    content: bytes


class HttpStatusError(EgressError):
    """HTTP >= 400 error exposing ``.code``, ``.headers``, and ``.response.status_code``."""

    def __init__(
        self,
        status: int,
        body: bytes,
        headers: Mapping[str, str],
        url: str,
    ) -> None:
        self.code = int(status)
        self.status = int(status)
        self.body = bytes(body)
        self.headers = {str(k): str(v) for k, v in headers.items()}
        self.url = str(url)
        self.response = _ErrorResponse(
            status_code=self.code,
            headers=self.headers,
            content=self.body,
        )
        snippet = self.body[:256].decode("utf-8", errors="replace").strip()
        msg = f"HTTP {self.code} from {self.url}"
        if snippet:
            msg = f"{msg}: {snippet}"
        super().__init__(msg)


def _run_sync(coro: Coroutine[Any, Any, T]) -> T:
    """Run an async coroutine synchronously, safe from both worker threads and event loops."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _strip_tags(raw: str) -> str:
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = _html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return text.strip()


def check_url(
    url: str,
    *,
    method: str = "GET",
    allowed_loopback_origins: Collection[str] = (),
    egress: EgressClient | None = None,
) -> None:
    """Validate *url* against v1 SSRF/egress rules synchronously, raising ``EgressBlocked``."""
    raw_url = str(url or "").strip()
    if not raw_url:
        raise EgressBlocked("empty URL")

    async def _check() -> None:
        if egress is not None:
            await egress._validate_and_resolve(raw_url, method, "")
            return
        async with EgressClient(
            allowed_loopback_origins=allowed_loopback_origins,
            max_redirects=0,
        ) as client:
            await client._validate_and_resolve(raw_url, method, "")

    try:
        _run_sync(_check())
    except EgressBlocked:
        raise
    except EgressBlockedError as exc:
        raise EgressBlocked(str(exc)) from None


def fetch(
    url: str,
    fmt: str = "text",
    timeout: float = 30.0,
    max_chars: int = 5_000_000,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    body: bytes = b"",
    max_bytes: int | None = None,
    user_agent: str | None = None,
    allowed_loopback_origins: Collection[str] = (),
    egress: EgressClient | None = None,
) -> dict[str, Any]:
    """Fetch *url* synchronously via ``EgressClient`` with ``max_redirects=0`` and byte cap.

    Returns ``{url, content_type, truncated, content, raw_sha256, raw_bytes}``
    (matching the O21 §2.3 contract). Raises ``HttpStatusError`` on HTTP >= 400
    (exposing ``.code`` and ``.response.status_code``), ``EgressBlocked`` on
    SSRF/policy blocks, and ``EgressTooLargeError`` on oversized responses.
    """
    target_url = str(url or "").strip()
    if not re.match(r"^https?://", target_url, re.IGNORECASE):
        target_url = "https://" + target_url

    req_headers = dict(headers or {})
    if user_agent and not any(k.lower() == "user-agent" for k in req_headers):
        req_headers["User-Agent"] = user_agent

    eff_max_bytes = (
        int(max_bytes)
        if max_bytes is not None
        else min(MAX_ALLOWED_BYTES, max(DEFAULT_MAX_BYTES, int(max_chars) * 2))
    )
    eff_method = str(method or "GET").strip().upper()
    eff_timeout = max(0.5, float(timeout))

    async def _do_fetch():
        if egress is not None:
            return await egress.fetch(
                eff_method,
                target_url,
                purpose="osd_sync_fetch",
                headers=req_headers,
                body=body,
                max_bytes=eff_max_bytes,
                timeout_s=eff_timeout,
            )
        async with EgressClient(
            allowed_loopback_origins=allowed_loopback_origins,
            max_redirects=0,
        ) as client:
            return await client.fetch(
                eff_method,
                target_url,
                purpose="osd_sync_fetch",
                headers=req_headers,
                body=body,
                max_bytes=eff_max_bytes,
                timeout_s=eff_timeout,
            )

    try:
        reply = _run_sync(_do_fetch())
    except EgressBlocked:
        raise
    except EgressBlockedError as exc:
        raise EgressBlocked(str(exc)) from None

    if reply.status >= 400:
        raise HttpStatusError(reply.status, reply.body, reply.headers, reply.url)

    ctype = ""
    for k, v in reply.headers.items():
        if k.lower() == "content-type":
            ctype = str(v)
            break

    raw_bytes = len(reply.body)
    raw_sha256 = hashlib.sha256(reply.body).hexdigest()

    if eff_method == "HEAD":
        return {
            "url": reply.url,
            "status": reply.status,
            "content_type": ctype,
            "method": "HEAD",
            "raw_sha256": raw_sha256,
            "raw_bytes": raw_bytes,
        }

    decoded = reply.body.decode("utf-8", errors="replace")
    fmt_low = str(fmt or "text").strip().lower()
    is_html = ("html" in ctype.lower()) or bool(re.search(r"(?i)<html", decoded[:2000]))
    if fmt_low == "html":
        content = decoded
    elif fmt_low == "json" or "json" in ctype.lower():
        try:
            content = json.dumps(json.loads(decoded), ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            content = decoded
    elif is_html:
        content = _strip_tags(decoded)
    else:
        content = decoded

    truncated = len(content) > max_chars
    return {
        "url": reply.url,
        "status": reply.status,
        "content_type": ctype,
        "truncated": truncated,
        "content": content[:max_chars],
        "raw_sha256": raw_sha256,
        "raw_bytes": raw_bytes,
    }


def web_fetch(
    url: str,
    fmt: str = "markdown",
    timeout: float = 30.0,
    max_chars: int = 20_000,
    *,
    method: str = "GET",
    user_agent: str | None = None,
) -> dict[str, Any]:
    """Drop-in replacement for ``openai4s.webtools.web_fetch``."""
    return fetch(
        url,
        fmt=fmt,
        timeout=timeout,
        max_chars=max_chars,
        method=method,
        user_agent=user_agent,
    )


def web_probe(
    url: str,
    *,
    timeout: float = 15.0,
    user_agent: str | None = None,
) -> dict[str, Any]:
    """Drop-in HEAD probe replacement for ``openai4s.webtools.web_probe``."""
    return fetch(
        url,
        fmt="text",
        timeout=timeout,
        max_chars=0,
        method="HEAD",
        user_agent=user_agent,
    )


__all__ = [
    "DEFAULT_MAX_BYTES",
    "EgressBlocked",
    "EgressError",
    "EgressTooLargeError",
    "HttpStatusError",
    "check_url",
    "fetch",
    "web_fetch",
    "web_probe",
]
