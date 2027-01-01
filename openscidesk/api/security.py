"""openscidesk/api/security.py - local-daemon HTTP & WebSocket security guard (O16 §6.4-6.6).

Enforces:
- Strict Host & Origin allowlists with exact-port binding, ``tauri://localhost`` support,
  optional ``allow_non_loopback`` mode, and duplicate-header rejection.
- HttpOnly; SameSite=Strict HMAC-derived port-scoped session cookie (``osd_session_<port>``)
  and Bearer token auth using ``hmac.compare_digest`` (never placing the raw bearer token in a cookie).
- X-OSD: 1 required on all mutating HTTP requests (POST/PUT/PATCH/DELETE).
- Standardized error envelope ``{"error": {"code", "message", "detail"}}``.
- RFC 9110 strong If-Match checks supporting ``*`` and comma-separated ETag lists while
  rejecting weak ETags ``W/"..."`` (428 missing, 412 mismatch/weak).
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import msgspec
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from openscidesk.api.bodies import CONFLICT_CODES, ApiError

DEFAULT_ALLOWED_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
MUTATING_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})
DEFAULT_PUBLIC_PATHS: frozenset[str] = frozenset(
    {"/v2/health", "/v2/ready", "/v2/auth/session"}
)
SESSION_COOKIE_NAME = "osd_session"
X_OSD_HEADER = "x-osd"


class ApiHttpError(Exception):
    """Structured HTTP error serialized as {"error": {"code", "message", "detail"}}."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        detail: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.detail = dict(detail or {})
        self.headers = dict(headers or {})


def conflict_error(
    code: str,
    message: str,
    detail: dict[str, Any] | None = None,
) -> ApiHttpError:
    """Build a 409 Conflict error enforcing O16 §6.5 conflict codes."""
    if code not in CONFLICT_CODES:
        raise ValueError(f"Unsupported 409 conflict code: {code!r}")
    return ApiHttpError(409, code, message, detail=detail)


def json_bytes(obj: Any) -> bytes:
    """Encode an object or msgspec Struct as compact UTF-8 JSON bytes."""
    return msgspec.json.encode(obj)


def json_response(
    obj: Any,
    *,
    status_code: int = 200,
    headers: Mapping[str, str] | None = None,
) -> Response:
    """Return a JSON Starlette Response encoded via msgspec."""
    return Response(
        content=json_bytes(obj),
        status_code=status_code,
        media_type="application/json",
        headers=dict(headers or {}),
    )


def error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    detail: dict[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
) -> Response:
    """Return a standardized {"error": {"code", "message", "detail"}} JSON response."""
    err = ApiError(code=code, message=message, detail=dict(detail or {}))
    return json_response({"error": err}, status_code=status_code, headers=headers)


def _parse_ascii_port(port_str: str) -> int | None:
    if (
        not port_str
        or not port_str.isascii()
        or not port_str.isdigit()
        or (len(port_str) > 1 and port_str.startswith("0"))
    ):
        return None
    port = int(port_str)
    if not (1 <= port <= 65535):
        return None
    return port


def _is_valid_ascii_token_chars(text: str) -> bool:
    return bool(text) and all(0x21 <= ord(ch) < 0x7F for ch in text)


def parse_host_and_port(raw_host: str | None) -> tuple[str, int | None] | None:
    """Extract ``(lowercase_hostname, port_or_None)`` from an HTTP Host header."""
    if not raw_host:
        return None
    host = raw_host.strip(" \t")
    if not _is_valid_ascii_token_chars(host) or any(ch in host for ch in "/@\\"):
        return None
    port: int | None = None
    if host.startswith("["):
        end = host.find("]")
        if end < 2:
            return None
        hostname = host[1:end].lower()
        rest = host[end + 1 :]
        if rest:
            if not rest.startswith(":"):
                return None
            port = _parse_ascii_port(rest[1:])
            if port is None:
                return None
        return hostname, port
    if host.count(":") > 1:
        return None
    if ":" in host:
        hostname, port_str = host.rsplit(":", 1)
        port = _parse_ascii_port(port_str)
        if port is None:
            return None
    else:
        hostname = host
    hostname = hostname.lower()
    if not hostname or hostname.endswith("."):
        return None
    return hostname, port


def parse_host_header(raw_host: str | None) -> str | None:
    """Extract normalized lowercase hostname from an HTTP Host header, or None if invalid."""
    parsed = parse_host_and_port(raw_host)
    return parsed[0] if parsed is not None else None


def parse_origin_parts(raw_origin: str | None) -> tuple[str, str, int, str] | None:
    """Validate an Origin header and return ``(scheme, hostname, effective_port, norm_origin)``."""
    if not raw_origin:
        return None
    origin = raw_origin.strip(" \t")
    if (
        not _is_valid_ascii_token_chars(origin)
        or origin.lower() == "null"
        or "?" in origin
        or "#" in origin
    ):
        return None
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https", "tauri"):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.path != "" or parsed.query or parsed.fragment:
        return None
    if not parsed.netloc or parsed.netloc.endswith(":"):
        return None
    host_port = parse_host_and_port(parsed.netloc)
    if host_port is None:
        return None
    hostname, port = host_port
    if scheme == "tauri":
        if port is not None:
            return None
        return scheme, hostname, 0, f"tauri://{hostname}"
    default_port = 443 if scheme == "https" else 80
    effective_port = port if port is not None else default_port
    netloc = f"[{hostname}]" if ":" in hostname else hostname
    if effective_port != default_port:
        netloc = f"{netloc}:{effective_port}"
    return scheme, hostname, effective_port, f"{scheme}://{netloc}"


def parse_origin_header(raw_origin: str | None) -> tuple[str, str] | None:
    """Validate an Origin header and return ``(normalized_origin, lowercase_hostname)`` or None."""
    parts = parse_origin_parts(raw_origin)
    if parts is None:
        return None
    return parts[3], parts[1]


def constant_time_equals(a: str | None, b: str | None) -> bool:
    """Compare two optional secret strings in constant time."""
    if not a or not b:
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _get_header_values(headers: Mapping[str, str], name: str) -> list[str]:
    getlist = getattr(headers, "getlist", None)
    if callable(getlist):
        return [str(v) for v in getlist(name)]
    target = name.lower()
    return [str(v) for k, v in headers.items() if k.lower() == target]


@dataclass
class SecurityConfig:
    """Runtime security policy for the local OpenSciDesk v1.0 daemon."""

    auth_token: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    launch_token: str | None = field(
        default_factory=lambda: secrets.token_urlsafe(24), repr=False
    )
    allowed_hosts: frozenset[str] = DEFAULT_ALLOWED_HOSTS
    allowed_origins: frozenset[str] | None = None
    server_port: int | None = None
    cookie_name: str = SESSION_COOKIE_NAME
    public_paths: frozenset[str] = DEFAULT_PUBLIC_PATHS
    allow_non_loopback: bool = False
    _launch_used: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        self.allowed_hosts = frozenset(h.strip().lower().strip("[]") for h in self.allowed_hosts)
        if self.server_port is not None and self.cookie_name == SESSION_COOKIE_NAME:
            self.cookie_name = f"{SESSION_COOKIE_NAME}_{self.server_port}"
        if self.allowed_origins is not None:
            normed: set[str] = set()
            for orig in self.allowed_origins:
                parsed = parse_origin_header(orig)
                if parsed is not None:
                    normed.add(parsed[0])
            self.allowed_origins = frozenset(normed)

    def bind_server(
        self,
        *,
        host: str | None = None,
        port: int | None = None,
        allow_non_loopback: bool | None = None,
    ) -> None:
        """Bind server port/host settings after app creation (e.g. in run_server)."""
        if port is not None:
            was_default = (
                self.cookie_name == SESSION_COOKIE_NAME
                or (
                    self.server_port is not None
                    and self.cookie_name == f"{SESSION_COOKIE_NAME}_{self.server_port}"
                )
            )
            self.server_port = int(port)
            if was_default:
                self.cookie_name = f"{SESSION_COOKIE_NAME}_{self.server_port}"
        if allow_non_loopback is not None:
            self.allow_non_loopback = bool(allow_non_loopback)
        if host is not None:
            clean = host.strip().lower().strip("[]")
            if clean and clean not in ("0.0.0.0", "::"):
                self.allowed_hosts = self.allowed_hosts | frozenset({clean})

    def effective_cookie_name(self, port: int | None = None) -> str:
        """Return the port-scoped session cookie name."""
        if self.cookie_name != SESSION_COOKIE_NAME:
            return self.cookie_name
        eff_port = self.server_port if self.server_port is not None else port
        if eff_port is not None:
            return f"{SESSION_COOKIE_NAME}_{eff_port}"
        return self.cookie_name

    def session_cookie_value(self, *, port: int | None = None) -> str:
        """Derive an HMAC-SHA256 session cookie bound to the cookie name (never raw auth_token)."""
        cname = self.effective_cookie_name(port)
        return hmac.new(
            self.auth_token.encode("utf-8"),
            f"osd-session-v1:{cname}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def is_host_allowed(self, raw_host: str | None) -> bool:
        hostname = parse_host_header(raw_host)
        if hostname is None:
            return False
        if hostname in self.allowed_hosts:
            return True
        if self.allow_non_loopback:
            try:
                ipaddress.ip_address(hostname)
                return True
            except ValueError:
                return False
        return False

    def is_public_asset(self, method: str, path: str) -> bool:
        if method.upper() not in ("GET", "HEAD"):
            return False
        if path.startswith(("/v2/", "/osd/")) or path in ("/v2", "/osd"):
            return False
        if ".." in path.split("/"):
            return False
        return path in ("/", "/index.html", "/favicon.ico", "/ketcher") or path.startswith(
            ("/assets/", "/projects/", "/static/")
        )

    def _matches_own_origin(
        self,
        orig_scheme: str,
        orig_host: str,
        orig_port: int,
        *,
        request_host: str | None,
        request_scheme: str | None,
    ) -> bool:
        if orig_scheme not in ("http", "https"):
            return False
        if not self.is_host_allowed(orig_host):
            return False
        if request_host is not None:
            req_parsed = parse_host_and_port(request_host)
            if req_parsed is None:
                return False
            req_host, req_port = req_parsed
            if not self.is_host_allowed(req_host) or orig_host != req_host:
                return False
            scheme_norm = (request_scheme or "").lower()
            if scheme_norm in ("https", "wss"):
                expected_scheme = "https"
                expected_port = req_port if req_port is not None else 443
            elif scheme_norm in ("http", "ws"):
                expected_scheme = "http"
                expected_port = req_port if req_port is not None else 80
            else:
                expected_scheme = orig_scheme
                expected_port = (
                    req_port if req_port is not None else (443 if orig_scheme == "https" else 80)
                )
            return orig_scheme == expected_scheme and orig_port == expected_port
        if self.server_port is not None:
            return orig_port == self.server_port
        return self.allowed_origins is None

    def is_origin_allowed(
        self,
        raw_origin: str | None,
        *,
        required: bool = False,
        request_host: str | None = None,
        request_scheme: str | None = None,
    ) -> bool:
        if raw_origin is None:
            return not required
        parts = parse_origin_parts(raw_origin)
        if parts is None:
            return False
        orig_scheme, orig_host, orig_port, norm_origin = parts
        if self.allowed_origins is not None and norm_origin in self.allowed_origins:
            return True
        return self._matches_own_origin(
            orig_scheme,
            orig_host,
            orig_port,
            request_host=request_host,
            request_scheme=request_scheme,
        )

    def verify_token(self, token: str | None) -> bool:
        return constant_time_equals(token, self.auth_token)

    def verify_session_cookie(
        self, value: str | None, *, port: int | None = None
    ) -> bool:
        if not value:
            return False
        return constant_time_equals(value, self.session_cookie_value(port=port))

    def has_valid_bearer(self, headers: Mapping[str, str]) -> bool:
        auth_vals = _get_header_values(headers, "authorization")
        if len(auth_vals) == 1 and auth_vals[0]:
            parts = auth_vals[0].strip().split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                return self.verify_token(parts[1].strip())
        return False

    def is_authenticated(
        self,
        *,
        cookies: Mapping[str, str],
        headers: Mapping[str, str],
        port: int | None = None,
    ) -> bool:
        eff_name = self.effective_cookie_name(port)
        cookie_val = cookies.get(eff_name)
        if cookie_val is not None and self.verify_session_cookie(cookie_val, port=port):
            return True
        if eff_name != self.cookie_name:
            base_val = cookies.get(self.cookie_name)
            if base_val is not None and self.verify_session_cookie(base_val, port=None):
                return True
        return self.has_valid_bearer(headers)

    def mint_launch_token(self) -> str:
        """Generate a fresh one-time launch token and reset single-use state."""
        tok = secrets.token_urlsafe(24)
        self.launch_token = tok
        self._launch_used = False
        return tok

    def exchange_launch_token(self, candidate: str | None) -> bool:
        """Consume the one-time launch token in constant time."""
        if self._launch_used or not self.launch_token:
            return False
        if not constant_time_equals(candidate, self.launch_token):
            return False
        self._launch_used = True
        return True

    def attach_session_cookie(
        self,
        response: Response,
        *,
        secure: bool = False,
        port: int | None = None,
    ) -> None:
        """Set the HttpOnly; SameSite=Strict port-scoped HMAC session cookie."""
        cname = self.effective_cookie_name(port)
        response.set_cookie(
            key=cname,
            value=self.session_cookie_value(port=port),
            httponly=True,
            samesite="strict",
            secure=secure,
            path="/",
        )


def _split_etag_list(raw: str) -> list[str]:
    """Split an RFC 9110 comma-separated entity-tag list respecting quoted strings."""
    items: list[str] = []
    buf: list[str] = []
    in_quotes = False
    escaped = False
    for ch in raw:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if in_quotes:
            if ch == "\\":
                buf.append(ch)
                escaped = True
            elif ch == '"':
                buf.append(ch)
                in_quotes = False
            else:
                buf.append(ch)
        else:
            if ch == '"':
                buf.append(ch)
                in_quotes = True
            elif ch == ",":
                token = "".join(buf).strip()
                if token:
                    items.append(token)
                buf.clear()
            else:
                buf.append(ch)
    if in_quotes:
        return []
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _normalize_strong_etag(raw: str) -> str | None:
    """Parse one strong ETag for If-Match (RFC 9110 §13.1.1); rejects weak ETags W/\"...\"."""
    s = raw.strip()
    if not s:
        return None
    if s.startswith(("W/", "w/")):
        return None
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1].strip()
    return s or None


def _matches_if_match_value(raw_header: str, current_sha256: str | None) -> str | None:
    """Evaluate RFC 9110 strong If-Match against ``current_sha256`` (None if missing)."""
    stripped = raw_header.strip()
    if not stripped:
        return None
    if stripped == "*":
        if current_sha256 is None:
            return None
        return current_sha256.lower()
    if current_sha256 is None:
        return None
    target = current_sha256.lower()
    for tag in _split_etag_list(stripped):
        strong = _normalize_strong_etag(tag)
        if strong is not None and constant_time_equals(strong.lower(), target):
            return target
    return None


def require_if_match(
    headers: Mapping[str, str],
    current_sha256: str,
) -> str:
    """Enforce strong If-Match precondition (428 missing, 412 mismatch/weak)."""
    vals = _get_header_values(headers, "if-match")
    if not vals or (len(vals) == 1 and not vals[0].strip()):
        raise ApiHttpError(
            428,
            "precondition_required",
            "Missing required If-Match header.",
            detail={"header": "If-Match"},
        )
    if len(vals) > 1:
        raise ApiHttpError(
            412,
            "precondition_failed",
            "Duplicate If-Match headers are not allowed.",
            detail={"current_sha256": current_sha256},
        )
    matched = _matches_if_match_value(vals[0], current_sha256)
    if matched is None:
        raise ApiHttpError(
            412,
            "precondition_failed",
            "Resource changed; If-Match digest does not match.",
            detail={"current_sha256": current_sha256},
        )
    return matched


def check_optional_if_match(
    headers: Mapping[str, str],
    current_sha256: str | None,
) -> None:
    """Validate strong If-Match when supplied (412 on mismatch, weak ETag, or missing target)."""
    vals = _get_header_values(headers, "if-match")
    if not vals:
        return
    if len(vals) > 1:
        raise ApiHttpError(
            412,
            "precondition_failed",
            "Duplicate If-Match headers are not allowed.",
            detail={"current_sha256": current_sha256},
        )
    matched = _matches_if_match_value(vals[0], current_sha256)
    if matched is None:
        raise ApiHttpError(
            412,
            "precondition_failed",
            "Resource changed; If-Match digest does not match.",
            detail={"current_sha256": current_sha256},
        )


def _apply_security_headers(response: Response, path: str) -> None:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Frame-Options", "DENY")
    if not path.startswith("/v2/blobs/"):
        response.headers.setdefault("Cache-Control", "no-store")


class SecurityMiddleware(BaseHTTPMiddleware):
    """Strict local-daemon HTTP security middleware."""

    def __init__(
        self,
        app: Any,
        *,
        config: SecurityConfig,
        extra_public_paths: Iterable[str] = (),
    ) -> None:
        super().__init__(app)
        self.config = config
        self.public_paths = config.public_paths | frozenset(extra_public_paths)

    async def dispatch(
        self,
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        # 1. Host allowlist (anti-DNS-rebinding); reject duplicate or malformed Host headers.
        host_values = request.headers.getlist("host")
        if len(host_values) != 1 or not self.config.is_host_allowed(host_values[0]):
            resp = error_response(
                403,
                "forbidden_host",
                "Host header is not in the local allowlist.",
            )
            _apply_security_headers(resp, request.url.path)
            return resp

        # 2. Origin allowlist whenever Origin is present; reject duplicate or cross-port Origins.
        origin_values = request.headers.getlist("origin")
        if len(origin_values) > 1 or (
            len(origin_values) == 1
            and not self.config.is_origin_allowed(
                origin_values[0],
                required=True,
                request_host=host_values[0],
                request_scheme=request.url.scheme,
            )
        ):
            resp = error_response(
                403,
                "forbidden_origin",
                "Origin header is not in the local allowlist.",
            )
            _apply_security_headers(resp, request.url.path)
            return resp

        # 3. Require X-OSD: 1 on every mutating HTTP request.
        if request.method.upper() in MUTATING_METHODS:
            if request.headers.get(X_OSD_HEADER) != "1":
                resp = error_response(
                    403,
                    "missing_osd_header",
                    "Mutating requests require header 'X-OSD: 1'.",
                )
                _apply_security_headers(resp, request.url.path)
                return resp

        # 4. Authenticate all non-public routes via HMAC cookie or Bearer token.
        path = request.url.path
        if path not in self.public_paths and not self.config.is_public_asset(
            request.method, path
        ):
            if not self.config.is_authenticated(
                cookies=request.cookies,
                headers=request.headers,
                port=request.url.port,
            ):
                resp = error_response(
                    401,
                    "unauthorized",
                    "Valid session cookie or bearer token required.",
                )
                _apply_security_headers(resp, request.url.path)
                return resp

        response = await call_next(request)
        _apply_security_headers(response, path)
        return response
