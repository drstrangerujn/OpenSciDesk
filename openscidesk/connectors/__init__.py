"""Scientific and literature connectors for OpenSciDesk.

Every adapter in this package speaks over a small injectable transport so the
suite can exercise real parsing logic without network access.  A transport is
any callable accepting ``(url, *, method, headers, body, timeout)`` and
returning an :class:`HTTPResponse`, a plain string, a JSON mapping/list, or a
``(status, text)`` pair.  Normalising those shapes here keeps each adapter
concerned with its upstream schema rather than with HTTP plumbing.
"""

from __future__ import annotations

import gzip
import io
import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping
from urllib.parse import urljoin

__all__ = [
    "ConnectorError",
    "ConnectorHTTPError",
    "HTTPResponse",
    "Transport",
    "default_transport",
    "request",
    "request_json",
    "request_text",
]

#: Nothing upstream may hand back more than this in one response.  A connector
#: that would need more is a download, not a search result.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
USER_AGENT = "OpenSciDesk/1.0 (+https://github.com/openscidesk)"


class ConnectorError(RuntimeError):
    """A connector could not produce a trustworthy normalized answer."""


class ConnectorHTTPError(ConnectorError):
    """An upstream answered with a non-success HTTP status."""

    def __init__(self, status: int, message: str = "") -> None:
        self.status = int(status)
        self.message = str(message or "")
        super().__init__(f"upstream returned HTTP {self.status}" + (f": {self.message}" if self.message else ""))


@dataclass(slots=True)
class HTTPResponse:
    status: int
    text: str = ""
    headers: Mapping[str, str] = field(default_factory=dict)
    url: str = ""

    def json(self) -> Any:
        try:
            return json.loads(self.text)
        except (TypeError, ValueError) as exc:
            raise ConnectorError("upstream returned invalid JSON") from exc


Transport = Callable[..., Any]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def default_transport(
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    body: bytes | str | None = None,
    timeout: float = 30.0,
) -> HTTPResponse:
    """Perform one bounded stdlib HTTP request."""

    from openai4s import egress, webtools

    data = body.encode("utf-8") if isinstance(body, str) else body
    merged = {"User-Agent": USER_AGENT, "Accept": "*/*", **(headers or {})}
    can_redirect = (
        method in {"GET", "HEAD"}
        and data is None
        and all(name.lower() in {"user-agent", "accept"} for name in merged)
    )
    if not webtools.network_allowed():
        raise ConnectorError("network is disabled")
    opener = urllib.request.build_opener(_NoRedirect)
    for _ in range(6):
        try:
            egress.check_url(url)
            webtools.guard_url(url)
        except (egress.EgressBlocked, webtools.SSRFBlocked, ValueError) as error:
            raise ConnectorError(str(error)) from error
        request_obj = urllib.request.Request(
            url, data=data, headers=merged, method=method
        )
        try:
            response = opener.open(request_obj, timeout=timeout)
        except urllib.error.HTTPError as error:
            response = error
        except OSError as error:
            raise ConnectorError(
                f"upstream connection failed ({type(error).__name__})"
            ) from error
        with response:
            status = int(response.code)
            location = response.headers.get("Location")
            if can_redirect and status in {301, 302, 303, 307, 308} and location:
                url = urljoin(url, location)
                continue
            if 300 <= status < 400:
                raise ConnectorError("upstream redirect could not be followed")
            try:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            except OSError as error:
                raise ConnectorError("upstream response could not be read") from error
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ConnectorError(
                    "upstream response exceeded the connector byte budget"
                )
            # Some public data APIs return a gzip file even without negotiation.
            if raw.startswith(b"\x1f\x8b"):
                try:
                    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as archive:
                        raw = archive.read(MAX_RESPONSE_BYTES + 1)
                except (OSError, EOFError) as error:
                    raise ConnectorError("upstream returned invalid gzip") from error
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise ConnectorError(
                        "upstream response exceeded the connector byte budget"
                    )
            return HTTPResponse(
                status,
                raw.decode("utf-8", errors="replace"),
                dict(response.headers),
                url,
            )
    raise ConnectorError("upstream returned too many redirects")


def _coerce(value: Any, url: str = "") -> HTTPResponse:
    if isinstance(value, HTTPResponse):
        return value
    if isinstance(value, str):
        return HTTPResponse(200, value, {}, url)
    if (
        isinstance(value, (tuple, list))
        and len(value) == 2
        and isinstance(value[0], int)
    ):
        return HTTPResponse(int(value[0]), str(value[1]), {}, url)
    if isinstance(value, list):
        return HTTPResponse(200, json.dumps(value), {}, url)
    if isinstance(value, Mapping):
        if isinstance(value.get("status"), int):
            return HTTPResponse(
                int(value.get("status") or 200),
                str(value.get("text") or value.get("content") or value.get("body") or ""),
                dict(value.get("headers") or {}),
                url,
            )
        return HTTPResponse(200, json.dumps(value), {}, url)
    status = getattr(value, "status", getattr(value, "code", None))
    if status is not None:
        text = getattr(value, "text", None)
        if text is None:
            text = getattr(value, "content", b"")
            if isinstance(text, bytes):
                text = text.decode("utf-8", errors="replace")
        return HTTPResponse(int(status), str(text or ""), dict(getattr(value, "headers", {}) or {}), url)
    raise ConnectorError(f"transport returned an unsupported response type: {type(value).__name__}")


def request(
    url: str,
    *,
    transport: Transport | None = None,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    body: bytes | str | None = None,
    timeout: float = 30.0,
    accept_statuses: tuple[int, ...] = (),
) -> HTTPResponse:
    """Fetch one URL and reject non-success statuses except those accepted."""

    try:
        received = (transport or default_transport)(
            url, method=method, headers=dict(headers or {}), body=body, timeout=timeout
        )
    except OSError as error:
        raise ConnectorError(
            f"upstream request failed ({type(error).__name__})"
        ) from error
    response = _coerce(received, url)
    if response.status >= 400 and response.status not in accept_statuses:
        raise ConnectorHTTPError(response.status)
    return response


def request_json(
    url: str,
    *,
    transport: Transport | None = None,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    body: bytes | str | None = None,
    timeout: float = 30.0,
    accept_statuses: tuple[int, ...] = (),
) -> Any:
    response = request(
        url,
        transport=transport,
        method=method,
        headers=headers,
        body=body,
        timeout=timeout,
        accept_statuses=accept_statuses,
    )
    return response.json()


def request_text(url: str, **options: Any) -> str:
    """Fetch a bounded textual response using the connector transport."""
    return request(url, **options).text
