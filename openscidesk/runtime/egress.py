"""Outbound HTTP egress gateway with SSRF/DNS-rebinding protection and streaming.

This is the sole module in ``openscidesk`` permitted to import ``httpx`` and
``truststore`` (enforced by ``tests/test_osd_v1_layers.py``).
"""

from __future__ import annotations

import asyncio
import codecs
import ipaddress
import socket
import ssl
import time
import urllib.parse
import zlib
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Mapping,
)
from typing import Any

import httpx
import truststore

from openscidesk.runtime.ports import HttpReply

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], Awaitable[list[str]]]

_ALLOWED_SCHEMES: frozenset[str] = frozenset({"http", "https"})
_DEFAULT_METHODS: frozenset[str] = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
)
_REDIRECT_STATUSES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
    }
)
_SENSITIVE_REDIRECT_HEADERS: frozenset[str] = frozenset(
    {
        "authorization",
        "cookie",
        "proxy-authorization",
        "x-api-key",
        "x-goog-api-key",
        "api-key",
        "x-auth-token",
        "x-access-token",
        "mcp-session-id",
        "host",
    }
)
_DROP_ON_GET_HEADERS: frozenset[str] = frozenset(
    {"content-length", "content-type", "transfer-encoding"}
)
_COMPRESSED_RAW_OVERHEAD = 65_536
_ERROR_BODY_LIMIT = 8_192
_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")


class EgressError(RuntimeError):
    """Base error raised by :class:`EgressClient`."""


class EgressBlockedError(EgressError):
    """Raised when a URL, host, IP, method, or redirect hop violates policy."""


class EgressTooLargeError(EgressError):
    """Raised when a response exceeds ``max_bytes``."""


class EgressRedirectError(EgressError):
    """Raised when redirect handling fails or exceeds ``max_redirects``."""


class EgressTimeoutError(EgressError, TimeoutError):
    """Raised when a request exceeds its total wall-clock deadline."""


class EgressHttpStatusError(EgressError):
    """Raised by streaming egress when an upstream server returns a non-2xx status."""

    def __init__(
        self,
        status: int,
        body: bytes,
        headers: Mapping[str, str],
        url: str,
    ) -> None:
        self.status = int(status)
        self.body = bytes(body)
        self.headers = {str(k).lower(): str(v) for k, v in headers.items()}
        self.url = str(url)
        self.retry_after = self.headers.get("retry-after")
        snippet = self.body[:256].decode("utf-8", errors="replace").strip()
        msg = f"HTTP {self.status} from {self.url}"
        if snippet:
            msg = f"{msg}: {snippet}"
        super().__init__(msg)


def _normalize_host(host: str) -> str:
    """Canonicalize and IDNA-normalize a host string, returning ``""`` on invalid input."""
    h = (host or "").strip()
    if not h:
        return ""
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if "%" in h:
        h = h.split("%", 1)[0]
    if not h:
        return ""
    if ":" not in h:
        # Apply IDNA canonicalization so Unicode dot separators (e.g. U+3002 '。')
        # normalize identically to httpx.URL before SSRF and allowlist checks.
        if any(ord(ch) >= 0x80 for ch in h):
            try:
                h = h.encode("idna").decode("ascii")
            except UnicodeError:
                return ""
    elif any(ord(ch) >= 0x80 for ch in h):
        return ""
    h = h.lower().rstrip(".")
    if not h or any(ord(ch) < 0x21 or ord(ch) >= 0x7F for ch in h):
        return ""
    return h


def _parse_ip_literal(host: str) -> IPAddress | None:
    candidate = _normalize_host(host)
    if not candidate:
        return None
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        pass
    # Catch obfuscated IPv4 literals (e.g. 127.1, 0x7f000001, 2130706433, 0177.0.0.1).
    try:
        packed = socket.inet_aton(candidate)
    except OSError:
        return None
    return ipaddress.IPv4Address(packed)


def is_blocked_ip(ip: IPAddress) -> bool:
    """Return True if *ip* is non-global, private, loopback, metadata, NAT64, or reserved."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in _NAT64_WELL_KNOWN or ip in _NAT64_LOCAL:
            return True
        if ip.ipv4_mapped is not None and is_blocked_ip(ip.ipv4_mapped):
            return True
        if ip.sixtofour is not None and is_blocked_ip(ip.sixtofour):
            return True
        if ip.teredo is not None:
            server, client = ip.teredo
            if is_blocked_ip(server) or is_blocked_ip(client):
                return True
    return (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def _is_blocked_hostname(host: str) -> bool:
    norm = _normalize_host(host)
    return (
        not norm
        or norm in _BLOCKED_HOSTNAMES
        or norm.endswith(".localhost")
        or norm.endswith(".internal")
    )


def _host_matches_domain(host: str, allowed: str) -> bool:
    h = _normalize_host(host)
    a = _normalize_host(allowed)
    if not h or not a:
        return False
    return h == a or h.endswith("." + a)


_LOOPBACK_ALLOWED_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def _origin(parts: urllib.parse.SplitResult) -> tuple[str, str, int]:
    scheme = parts.scheme.lower()
    host = _normalize_host(parts.hostname or "")
    port = parts.port or _default_port(scheme)
    return (scheme, host, port)


def parse_loopback_origin(url: str) -> tuple[str, str, int] | None:
    """Parse a strict loopback origin ``(scheme, host, port)`` or return ``None``."""
    if not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw or any(ch.isspace() or ord(ch) < 0x20 for ch in raw):
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
        port = parts.port
    except ValueError:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        return None
    host = _normalize_host(parts.hostname or "")
    if host not in _LOOPBACK_ALLOWED_HOSTS:
        return None
    return (scheme, host, port if port is not None else _default_port(scheme))


def format_origin(origin: tuple[str, str, int]) -> str:
    """Format canonical ``(scheme, host, port)`` as ``scheme://host:port``."""
    scheme, host, port = origin
    host_str = f"[{host}]" if ":" in host else host
    return f"{scheme}://{host_str}:{port}"


def _parse_allowed_loopback_origins(
    origins: Collection[str],
) -> frozenset[tuple[str, str, int]]:
    parsed: set[tuple[str, str, int]] = set()
    for raw in origins:
        orig = parse_loopback_origin(raw)
        if orig is None:
            raise ValueError(f"allowed_loopback_origins entry is not a loopback origin: {raw!r}")
        parsed.add(orig)
    return frozenset(parsed)


def _canonical_host_header(orig_host: str, scheme: str, port: int | None) -> str:
    host_only = f"[{orig_host}]" if ":" in orig_host else orig_host
    default_p = _default_port(scheme)
    if port is not None and port != default_p:
        return f"{host_only}:{port}"
    return host_only


def _validate_caller_host_header(
    headers: Mapping[str, str], orig_host: str, scheme: str, port: int | None
) -> None:
    """Reject any caller-supplied Host header that disagrees with the validated target."""
    default_p = _default_port(scheme)
    host_only = f"[{orig_host}]" if ":" in orig_host else orig_host
    canonical = _canonical_host_header(orig_host, scheme, port)
    accepted = {canonical}
    if port is None or port == default_p:
        accepted.add(host_only)
        accepted.add(f"{host_only}:{default_p}")
    for key, val in headers.items():
        if key.lower() == "host":
            supplied = val.strip().lower()
            if supplied not in accepted:
                raise EgressBlockedError(
                    f"caller-supplied Host header {val!r} does not match target host {canonical!r}"
                )


def _build_pinned_request_args(
    url: str,
    parts: urllib.parse.SplitResult,
    pinned_ip: str,
    headers: dict[str, str],
) -> tuple[str, dict[str, str], dict[str, Any]]:
    orig_host = _normalize_host(parts.hostname or "")
    scheme = parts.scheme.lower()
    _validate_caller_host_header(headers, orig_host, scheme, parts.port)
    ip_obj = ipaddress.ip_address(_normalize_host(pinned_ip))
    formatted_ip = f"[{ip_obj}]" if isinstance(ip_obj, ipaddress.IPv6Address) else str(ip_obj)
    netloc = f"{formatted_ip}:{parts.port}" if parts.port is not None else formatted_ip
    pinned_url = urllib.parse.urlunsplit(
        (scheme, netloc, parts.path, parts.query, parts.fragment)
    )
    # Never let a caller-supplied Host header override the validated target host.
    out_headers = {k: v for k, v in headers.items() if k.lower() != "host"}
    out_headers["Host"] = _canonical_host_header(orig_host, scheme, parts.port)
    extensions: dict[str, Any] = {}
    if scheme == "https":
        extensions["sni_hostname"] = orig_host
    return pinned_url, out_headers, extensions


async def _system_resolve(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(
        host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    seen: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = _normalize_host(str(sockaddr[0]))
        if ip_str and ip_str not in seen:
            seen.append(ip_str)
    return seen


def _build_ssl_context() -> ssl.SSLContext:
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


def _response_encodings(response: httpx.Response) -> list[str]:
    raw = response.headers.get("content-encoding", "")
    return [part.strip().lower() for part in raw.split(",") if part.strip()]


async def _read_error_body(
    response: httpx.Response, *, limit: int = _ERROR_BODY_LIMIT, deadline: float | None = None
) -> bytes:
    """Read up to ``limit`` bytes of an error body without raising on truncation."""
    if response.is_stream_consumed:
        return response.content[:limit]
    chunks: list[bytes] = []
    total = 0
    try:
        it = response.aiter_bytes().__aiter__()
        while total < limit:
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                try:
                    chunk = await asyncio.wait_for(it.__anext__(), timeout=rem)
                except (StopAsyncIteration, asyncio.TimeoutError):
                    break
            else:
                try:
                    chunk = await it.__anext__()
                except StopAsyncIteration:
                    break
            if not chunk:
                continue
            need = limit - total
            chunks.append(chunk[:need])
            total += min(len(chunk), need)
    except Exception:
        pass
    return b"".join(chunks)


async def _iter_bounded_body(
    response: httpx.Response, max_bytes: int, *, deadline: float | None = None
) -> AsyncIterator[bytes]:
    """Stream response bytes via ``aiter_raw()`` with strict bounded decompression."""
    async def _next_raw(it: AsyncIterator[bytes]) -> bytes | None:
        if deadline is None:
            try:
                return await it.__anext__()
            except StopAsyncIteration:
                return None
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise EgressTimeoutError("egress request exceeded total deadline")
        try:
            return await asyncio.wait_for(it.__anext__(), timeout=rem)
        except StopAsyncIteration:
            return None
        except asyncio.TimeoutError:
            raise EgressTimeoutError("egress request exceeded total deadline") from None

    if response.is_stream_consumed:
        # In-memory MockTransport responses (text=/json=/content=) arrive pre-materialized.
        data = response.content
        if len(data) > max_bytes:
            raise EgressTooLargeError(
                f"response body exceeded max_bytes ({max_bytes})"
            )
        if data:
            yield data
        return

    encodings = _response_encodings(response)
    raw_it = response.aiter_raw().__aiter__()
    if not encodings or encodings == ["identity"]:
        total = 0
        while (chunk := await _next_raw(raw_it)) is not None:
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise EgressTooLargeError(
                    f"response body exceeded max_bytes ({max_bytes})"
                )
            yield chunk
        return

    if len(encodings) == 1 and encodings[0] in ("gzip", "x-gzip", "deflate"):
        enc = encodings[0]
        is_deflate = enc == "deflate"
        decompressor = zlib.decompressobj(
            zlib.MAX_WBITS if is_deflate else (16 + zlib.MAX_WBITS)
        )
        tried_raw_deflate = False
        raw_limit = max_bytes + _COMPRESSED_RAW_OVERHEAD
        raw_total = 0
        decoded_total = 0

        while (raw_chunk := await _next_raw(raw_it)) is not None:
            if not raw_chunk:
                continue
            raw_total += len(raw_chunk)
            if raw_total > raw_limit:
                raise EgressTooLargeError(
                    f"compressed response body exceeded size limit for max_bytes ({max_bytes})"
                )
            pending = raw_chunk
            while pending:
                remaining = max_bytes - decoded_total
                try:
                    out = decompressor.decompress(pending, max_length=remaining + 1)
                except zlib.error as exc:
                    if is_deflate and not tried_raw_deflate and decoded_total == 0:
                        tried_raw_deflate = True
                        decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                        try:
                            out = decompressor.decompress(pending, max_length=remaining + 1)
                        except zlib.error as raw_exc:
                            raise EgressError(
                                f"failed to decompress {enc} response"
                            ) from raw_exc
                    else:
                        raise EgressError(
                            f"failed to decompress {enc} response"
                        ) from exc
                if out:
                    decoded_total += len(out)
                    if decoded_total > max_bytes:
                        raise EgressTooLargeError(
                            f"decompressed response body exceeded max_bytes ({max_bytes})"
                        )
                    yield out
                pending = decompressor.unconsumed_tail
                if pending and decoded_total >= max_bytes:
                    raise EgressTooLargeError(
                        f"decompressed response body exceeded max_bytes ({max_bytes})"
                    )

        tail_limit = (max_bytes - decoded_total) + 1
        try:
            tail = decompressor.flush(tail_limit)
        except zlib.error as exc:
            raise EgressError(f"failed to flush {enc} response") from exc
        if tail:
            decoded_total += len(tail)
            if decoded_total > max_bytes:
                raise EgressTooLargeError(
                    f"decompressed response body exceeded max_bytes ({max_bytes})"
                )
            yield tail
        return

    raise EgressBlockedError(
        f"unsupported Content-Encoding for bounded egress: {', '.join(encodings)!r}"
    )


class EgressClient:
    """Async HTTP egress client enforcing SSRF checks, domain policy, and size caps."""

    def __init__(
        self,
        *,
        allowed_domains: Collection[str] | None = None,
        project_policies: Mapping[str, Collection[str]] | None = None,
        allowed_methods: Collection[str] = _DEFAULT_METHODS,
        allow_private: bool = False,
        allowed_loopback_origins: Collection[str] = frozenset(),
        max_redirects: int = 5,
        proxy_base_url: str = "",
        resolver: Resolver | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        pin_resolved_ip: bool | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._allowed_domains = (
            frozenset(_normalize_host(d) for d in allowed_domains if _normalize_host(d))
            if allowed_domains is not None
            else None
        )
        self._project_policies: dict[str, frozenset[str]] = {
            proj: frozenset(_normalize_host(d) for d in doms if _normalize_host(d))
            for proj, doms in (project_policies or {}).items()
        }
        self._allowed_methods = frozenset(m.upper() for m in allowed_methods)
        self._allow_private = allow_private
        self._allowed_loopback_origins: frozenset[tuple[str, str, int]] = (
            _parse_allowed_loopback_origins(allowed_loopback_origins)
        )
        self._max_redirects = max(0, max_redirects)
        self._proxy_base_url = proxy_base_url.rstrip("/")
        self._resolver = resolver or _system_resolve
        self._transport = transport
        # Pin validated IP onto real sockets to prevent DNS-rebinding TOCTOU;
        # leave URLs untouched by default when running against custom transports.
        self._pin_resolved_ip = (
            (transport is None and client is None)
            if pin_resolved_ip is None
            else pin_resolved_ip
        )
        self._client = client
        self._owns_client = client is None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            ctx = _build_ssl_context()
            self._client = httpx.AsyncClient(
                verify=ctx,
                transport=self._transport,
                follow_redirects=False,
                trust_env=False,
            )
        return self._client

    async def aclose(self) -> None:
        """Close the underlying ``httpx.AsyncClient`` if owned by this instance."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> EgressClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    @property
    def allowed_loopback_origins(self) -> frozenset[str]:
        """Exact ``scheme://host:port`` loopback origins permitted by this client."""
        return frozenset(format_origin(o) for o in self._allowed_loopback_origins)

    def set_allowed_loopback_origins(self, origins: Collection[str]) -> None:
        """Replace the exact-origin loopback allowlist (used on live provider reload)."""
        self._allowed_loopback_origins = _parse_allowed_loopback_origins(origins)

    def allowed(self, project_id: str, host: str, method: str) -> bool:
        """Check whether *method* to *host* is allowed for *project_id*."""
        norm_method = (method or "").strip().upper()
        if norm_method not in self._allowed_methods:
            return False
        norm_host = _normalize_host(host)
        if not norm_host:
            return False
        if not self._allow_private:
            if _is_blocked_hostname(norm_host):
                return False
            ip = _parse_ip_literal(norm_host)
            if ip is not None and is_blocked_ip(ip):
                return False
        policy = self._project_policies.get(project_id)
        if policy is None:
            policy = self._allowed_domains
        if policy is None:
            return True
        return any(_host_matches_domain(norm_host, dom) for dom in policy)

    def proxy_url(self, sandbox_id: str) -> str:
        """Return the egress proxy URL assigned to *sandbox_id*."""
        if not self._proxy_base_url:
            return ""
        safe_id = urllib.parse.quote(sandbox_id, safe="")
        return f"{self._proxy_base_url}/{safe_id}"

    async def _validate_and_resolve(
        self, url: str, method: str, project_id: str
    ) -> tuple[urllib.parse.SplitResult, str | None]:
        if not url or any(ch.isspace() or ord(ch) < 0x20 for ch in url):
            raise EgressBlockedError("invalid URL")
        try:
            parts = urllib.parse.urlsplit(url)
            port = parts.port
        except ValueError as exc:
            raise EgressBlockedError(f"invalid URL: {exc}") from None
        if parts.username is not None or parts.password is not None:
            raise EgressBlockedError("URL userinfo is forbidden")
        scheme = parts.scheme.lower()
        if scheme not in _ALLOWED_SCHEMES:
            raise EgressBlockedError(f"disallowed URL scheme: {scheme!r}")
        raw_host = parts.hostname or ""
        host = _normalize_host(raw_host)
        if not host:
            raise EgressBlockedError("URL is missing a hostname")
        # Cross-check against httpx.URL to eliminate parser differentials (e.g. UTS #46).
        try:
            parsed_httpx = httpx.URL(url)
        except httpx.InvalidURL as exc:
            raise EgressBlockedError(f"invalid URL: {exc}") from None
        if parsed_httpx.userinfo:
            raise EgressBlockedError("URL userinfo is forbidden")
        httpx_host = _normalize_host(parsed_httpx.host)
        if not httpx_host or httpx_host != host:
            raise EgressBlockedError("URL hostname canonicalization mismatch")
        norm_method = (method or "").strip().upper()
        if norm_method not in self._allowed_methods:
            raise EgressBlockedError(
                f"outbound {norm_method} to {host!r} is blocked by egress policy"
            )
        req_origin = _origin(parts)
        if req_origin in self._allowed_loopback_origins:
            literal_ip = _parse_ip_literal(host)
            if literal_ip is not None:
                if not literal_ip.is_loopback:
                    raise EgressBlockedError(
                        f"outbound request to non-loopback IP {literal_ip} is blocked"
                    )
                return parts, str(literal_ip)
            target_port = port if port is not None else _default_port(scheme)
            try:
                resolved = await self._resolver(host, target_port)
            except OSError as exc:
                raise EgressBlockedError(f"DNS resolution failed for {host!r}") from exc
            if not resolved:
                raise EgressBlockedError(f"DNS resolution returned no addresses for {host!r}")
            validated_loopback: list[IPAddress] = []
            for raw_ip in resolved:
                ip = _parse_ip_literal(raw_ip)
                if ip is None or not ip.is_loopback:
                    raise EgressBlockedError(
                        f"loopback host {host!r} resolved to non-loopback address {raw_ip!r}"
                    )
                validated_loopback.append(ip)
            return parts, str(validated_loopback[0])
        if not self.allowed(project_id, host, method):
            raise EgressBlockedError(
                f"outbound {method.upper()} to {host!r} is blocked by egress policy"
            )
        literal_ip = _parse_ip_literal(host)
        if literal_ip is not None:
            if not self._allow_private and is_blocked_ip(literal_ip):
                raise EgressBlockedError(
                    f"outbound request to non-global IP {literal_ip} is blocked"
                )
            return parts, str(literal_ip)
        if self._allow_private:
            return parts, None
        target_port = port if port is not None else _default_port(scheme)
        try:
            resolved = await self._resolver(host, target_port)
        except OSError as exc:
            raise EgressBlockedError(f"DNS resolution failed for {host!r}") from exc
        if not resolved:
            raise EgressBlockedError(f"DNS resolution returned no addresses for {host!r}")
        validated_ips: list[IPAddress] = []
        for raw_ip in resolved:
            ip = _parse_ip_literal(raw_ip)
            if ip is None or is_blocked_ip(ip):
                raise EgressBlockedError(
                    f"outbound request to {host!r} resolved to blocked address {raw_ip!r}"
                )
            validated_ips.append(ip)
        return parts, str(validated_ips[0])

    async def _open_stream(
        self,
        method: str,
        url: str,
        *,
        purpose: str,
        headers: Mapping[str, str],
        body: bytes,
        max_bytes: int,
        timeout_s: float,
        project_id: str,
        deadline: float | None = None,
    ) -> AsyncGenerator[httpx.Response, None]:
        if max_bytes < 0:
            raise ValueError("max_bytes must be non-negative")
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        _ = purpose  # reserved for future audit hooks without logging secrets
        cur_method = method.strip().upper()
        cur_url = url
        cur_headers = dict(headers)
        cur_body = body
        client = self._get_client()
        eff_deadline = deadline if deadline is not None else (time.monotonic() + float(timeout_s))

        for hop in range(self._max_redirects + 1):
            rem = eff_deadline - time.monotonic()
            if rem <= 0:
                raise EgressTimeoutError(
                    f"egress request exceeded total deadline ({timeout_s}s)"
                )
            try:
                parts, pinned_ip = await asyncio.wait_for(
                    self._validate_and_resolve(cur_url, cur_method, project_id),
                    timeout=rem,
                )
            except asyncio.TimeoutError:
                raise EgressTimeoutError(
                    f"egress request exceeded total deadline ({timeout_s}s)"
                ) from None
            orig_host = _normalize_host(parts.hostname or "")
            scheme = parts.scheme.lower()
            _validate_caller_host_header(cur_headers, orig_host, scheme, parts.port)

            req_url = cur_url
            req_headers = dict(cur_headers)
            extensions: dict[str, Any] = {}
            if (
                self._pin_resolved_ip
                and pinned_ip is not None
                and _parse_ip_literal(parts.hostname or "") is None
            ):
                req_url, req_headers, extensions = _build_pinned_request_args(
                    cur_url, parts, pinned_ip, req_headers
                )
            if not any(k.lower() == "accept-encoding" for k in req_headers):
                req_headers["Accept-Encoding"] = "gzip, deflate"

            rem = eff_deadline - time.monotonic()
            if rem <= 0:
                raise EgressTimeoutError(
                    f"egress request exceeded total deadline ({timeout_s}s)"
                )
            request = client.build_request(
                cur_method,
                req_url,
                headers=req_headers,
                content=cur_body if cur_body else None,
                timeout=httpx.Timeout(rem),
                extensions=extensions,
            )
            try:
                response = await asyncio.wait_for(
                    client.send(request, stream=True, follow_redirects=False),
                    timeout=rem,
                )
            except (asyncio.TimeoutError, httpx.TimeoutException):
                raise EgressTimeoutError(
                    f"egress request exceeded total deadline ({timeout_s}s)"
                ) from None
            location = response.headers.get("location")
            if response.status_code in _REDIRECT_STATUSES and location:
                status_code = response.status_code
                await response.aclose()
                if hop >= self._max_redirects:
                    raise EgressRedirectError(
                        f"exceeded max redirects ({self._max_redirects})"
                    )
                next_url = urllib.parse.urljoin(cur_url, location.strip())
                try:
                    next_parts = urllib.parse.urlsplit(next_url)
                except ValueError as exc:
                    raise EgressRedirectError(f"invalid redirect URL: {exc}") from None
                # Refuse redirects away from an allowed loopback origin to any other origin.
                if (
                    _origin(parts) in self._allowed_loopback_origins
                    and _origin(next_parts) != _origin(parts)
                ):
                    raise EgressBlockedError(
                        "refusing redirect away from configured loopback origin"
                    )
                # Refuse https -> http scheme downgrade on any redirect.
                if parts.scheme.lower() == "https" and next_parts.scheme.lower() != "https":
                    raise EgressBlockedError(
                        "refusing redirect scheme downgrade from https to "
                        f"{next_parts.scheme.lower()!r}"
                    )
                if _origin(next_parts) != _origin(parts):
                    cur_headers = {
                        k: v
                        for k, v in cur_headers.items()
                        if k.lower() not in _SENSITIVE_REDIRECT_HEADERS
                    }
                if status_code == 303 and cur_method != "HEAD":
                    cur_method = "GET"
                    cur_body = b""
                    cur_headers = {
                        k: v
                        for k, v in cur_headers.items()
                        if k.lower() not in _DROP_ON_GET_HEADERS
                    }
                elif status_code in (301, 302) and cur_method == "POST":
                    cur_method = "GET"
                    cur_body = b""
                    cur_headers = {
                        k: v
                        for k, v in cur_headers.items()
                        if k.lower() not in _DROP_ON_GET_HEADERS
                    }
                cur_url = next_url
                continue

            # Expose canonical URL (not pinned IP) on the response.
            response.extensions["osd_canonical_url"] = cur_url
            yield response
            return

        raise EgressRedirectError(f"exceeded max redirects ({self._max_redirects})")

    @staticmethod
    def _check_content_length(response: httpx.Response, max_bytes: int) -> None:
        raw_cl = response.headers.get("content-length")
        if raw_cl is None:
            return
        try:
            length = int(raw_cl.strip())
        except ValueError:
            return
        encodings = _response_encodings(response)
        is_compressed = bool(encodings and encodings != ["identity"])
        limit = (max_bytes + _COMPRESSED_RAW_OVERHEAD) if is_compressed else max_bytes
        if length > limit:
            raise EgressTooLargeError(
                f"response Content-Length {length} exceeds max_bytes {max_bytes}"
            )

    async def stream_bytes(
        self,
        method: str,
        url: str,
        *,
        purpose: str,
        headers: Mapping[str, str] = {},
        body: bytes = b"",
        max_bytes: int = 20_000_000,
        timeout_s: float = 30,
        project_id: str = "",
    ) -> AsyncIterator[bytes]:
        """Stream response bytes while enforcing SSRF rules, HTTP 2xx, deadline, and ``max_bytes``."""
        deadline = time.monotonic() + max(0.0, float(timeout_s)) if timeout_s > 0 else 0.0
        gen = self._open_stream(
            method,
            url,
            purpose=purpose,
            headers=headers,
            body=body,
            max_bytes=max_bytes,
            timeout_s=timeout_s,
            project_id=project_id,
            deadline=deadline,
        )
        response: httpx.Response | None = None
        try:
            response = await gen.__anext__()
            if response.status_code < 200 or response.status_code >= 300:
                canonical_url = str(
                    response.extensions.get("osd_canonical_url") or response.url
                )
                err_body = await _read_error_body(
                    response, limit=_ERROR_BODY_LIMIT, deadline=deadline
                )
                raise EgressHttpStatusError(
                    response.status_code, err_body, dict(response.headers), canonical_url
                )
            self._check_content_length(response, max_bytes)
            async for chunk in _iter_bounded_body(response, max_bytes, deadline=deadline):
                yield chunk
        finally:
            if response is not None:
                await response.aclose()
            await gen.aclose()

    async def stream_lines(
        self,
        method: str,
        url: str,
        *,
        purpose: str,
        headers: Mapping[str, str] = {},
        body: bytes = b"",
        max_bytes: int = 20_000_000,
        timeout_s: float = 30,
        project_id: str = "",
    ) -> AsyncIterator[str]:
        """Stream UTF-8 lines (SSE-friendly) while enforcing SSRF rules and ``max_bytes``."""
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        buf = ""
        pending_cr = False
        async for chunk in self.stream_bytes(
            method,
            url,
            purpose=purpose,
            headers=headers,
            body=body,
            max_bytes=max_bytes,
            timeout_s=timeout_s,
            project_id=project_id,
        ):
            text = decoder.decode(chunk, final=False)
            if not text:
                continue
            if pending_cr:
                pending_cr = False
                if text.startswith("\n"):
                    text = text[1:]
            buf += text
            while True:
                lf = buf.find("\n")
                cr = buf.find("\r")
                if lf == -1 and cr == -1:
                    break
                if cr != -1 and (lf == -1 or cr < lf):
                    yield buf[:cr]
                    if cr + 1 < len(buf):
                        step = 2 if buf[cr + 1] == "\n" else 1
                        buf = buf[cr + step :]
                    else:
                        buf = ""
                        pending_cr = True
                else:
                    yield buf[:lf]
                    buf = buf[lf + 1 :]
        tail = decoder.decode(b"", final=True)
        if tail:
            if pending_cr and tail.startswith("\n"):
                tail = tail[1:]
            buf += tail
        if buf:
            yield buf

    async def fetch(
        self,
        method: str,
        url: str,
        *,
        purpose: str,
        headers: Mapping[str, str] = {},
        body: bytes = b"",
        max_bytes: int = 20_000_000,
        timeout_s: float = 30,
        project_id: str = "",
    ) -> HttpReply:
        """Perform an HTTP request and return a bounded :class:`HttpReply`."""
        deadline = time.monotonic() + max(0.0, float(timeout_s)) if timeout_s > 0 else 0.0
        gen = self._open_stream(
            method,
            url,
            purpose=purpose,
            headers=headers,
            body=body,
            max_bytes=max_bytes,
            timeout_s=timeout_s,
            project_id=project_id,
            deadline=deadline,
        )
        response: httpx.Response | None = None
        try:
            response = await gen.__anext__()
            self._check_content_length(response, max_bytes)
            chunks: list[bytes] = []
            async for chunk in _iter_bounded_body(response, max_bytes, deadline=deadline):
                chunks.append(chunk)
            canonical_url = str(response.extensions.get("osd_canonical_url") or response.url)
            return HttpReply(
                status=response.status_code,
                headers=dict(response.headers),
                body=b"".join(chunks),
                url=canonical_url,
            )
        finally:
            if response is not None:
                await response.aclose()
            await gen.aclose()
