"""Local, owner-authorized ChatGPT plan credentials for OpenSciDesk."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import threading
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
_AUTHORIZE = ISSUER + "/api/accounts/authorize"
_TOKEN = ISSUER + "/api/accounts/oauth/token"
_DISCOVERY = ISSUER + "/.well-known/openid-configuration"
_JWKS = ISSUER + "/.well-known/jwks.json"
_REVOKE = ISSUER + "/api/accounts/oauth/revoke"
_DIRECT_SCOPE = "chatgpt.tokens.use.direct"
_SCOPES = (
    "openid",
    "profile",
    "email",
    "offline_access",
    "resource.invoke",
    _DIRECT_SCOPE,
)
_DIRECTORY = "chatgpt-plan"
_DYNAMIC_CLIENT = "dynamic_agent_client"
_CALLBACK = "/auth/callback"
_CLIENT_ID = re.compile(r"oaiapp_[A-Za-z0-9_-]{1,128}")
_ACCOUNT_ID = re.compile(r"account-[a-f0-9]{12}")
_REFRESH_ERRORS = {
    "invalid_grant",
    "invalid_refresh_token",
    "token_expired",
    "refresh_token_expired",
    "refresh_token_invalidated",
    "refresh_token_reused",
    "invalid_client",
}
_MAX_JSON = 256 * 1024
_REFRESH_WINDOW = 90
_REFRESH_LIFETIME = 30 * 24 * 3600


class PlanAuthError(RuntimeError):
    """A credential-free error appropriate for display to the owner."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "authentication_failed",
        temporary: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.temporary = temporary


def _jwt():
    try:
        import jwt
        from jwt.algorithms import has_crypto

        if has_crypto and tuple(map(int, jwt.__version__.split("."))) >= (2, 15, 1):
            return jwt
    except (ImportError, AttributeError, ValueError):
        pass
    raise PlanAuthError(
        "Install the chatgpt-plan extra in the OpenSciDesk environment.",
        code="dependency_missing",
    )


def _require_owner_installation() -> None:
    host = os.environ.get("OPENSCIDESK_HOST", "127.0.0.1").strip().strip("[]").lower()
    team_mode = os.environ.get("OPENSCIDESK_TEAM_MODE", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    if (
        os.name != "posix"
        or team_mode
        or host not in ("127.0.0.1", "::1", "localhost")
    ):
        raise PlanAuthError(
            "ChatGPT plan authorization requires a single-owner Unix installation "
            "with a loopback OpenSciDesk listener.",
            code="unsupported_installation",
        )


def _check_dir(directory: Path, *, private: bool) -> None:
    info = directory.lstat()
    forbidden = 0o077 if private else 0o022
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & forbidden
    ):
        raise PlanAuthError(
            "The ChatGPT credential directory must be owner-controlled."
        )


def _private_fd(path: Path, flags: int) -> int:
    for _ in range(32):
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        info = os.fstat(fd)
        if info.st_nlink:
            break
        # `_write` replaced the file between the two calls: open the new one.
        os.close(fd)
    else:
        raise PlanAuthError("The ChatGPT credential record keeps changing.")
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        os.close(fd)
        raise PlanAuthError(
            "ChatGPT credential files must be regular owner-only files."
        )
    return fd


def _read(path: Path) -> dict:
    with os.fdopen(_private_fd(path, os.O_RDONLY), "rb") as handle:
        raw = handle.read(_MAX_JSON + 1)
    if len(raw) > _MAX_JSON:
        raise PlanAuthError("The ChatGPT credential record is invalid.")
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("version") != 1:
        raise PlanAuthError("The ChatGPT credential record is invalid.")
    return data


def _write(path: Path, data: dict) -> None:
    fd, name = tempfile.mkstemp(prefix=".write-", suffix=".key", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, separators=(",", ":"), allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def _locked(
    data_dir: Path, *, create: bool = False, wait: bool = True
) -> Iterator[Path]:
    """Hold the credential directory for a change.

    A refresh keeps the lock during its requests to OpenAI, because a refresh
    token works only once. ``wait=False`` runs the same ownership checks
    without waiting for that; use it only to read.
    """
    # Lazy import preserves the stdlib package's ability to import on Windows.
    import fcntl

    data_dir = Path(data_dir).expanduser()
    root = data_dir / _DIRECTORY
    if create:
        data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    _check_dir(data_dir, private=False)
    if create:
        root.mkdir(exist_ok=True, mode=0o700)
    _check_dir(root, private=True)
    flags = os.O_RDWR | (os.O_CREAT if create else 0)
    with os.fdopen(_private_fd(root / "credentials.lock", flags), "r+b") as lock:
        if wait:
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield root


def _host(root: Path, *, create: bool = False) -> dict:
    path = root / "host.json"
    try:
        host = _read(path)
    except FileNotFoundError:
        if not create:
            raise
        host = {
            "version": 1,
            "host_id": uuid.uuid4().urn,
            "generation": 0,
            "active": "",
        }
        _write(path, host)
    host_id = host.get("host_id", "")
    try:
        valid_id = uuid.UUID(host_id).urn == host_id
    except (ValueError, AttributeError, TypeError):
        valid_id = False
    if not valid_id or type(host.get("generation")) is not int:
        raise PlanAuthError("The ChatGPT installation identity is invalid.")
    return host


def _record_path(root: Path, account: str) -> Path:
    if not isinstance(account, str) or not _ACCOUNT_ID.fullmatch(account):
        raise PlanAuthError(
            "Choose a saved ChatGPT account ID from chatgpt-plan status."
        )
    # The .key suffix also keeps these files behind the Host workspace secret gate.
    return root / f"{account}.key"


def _record(root: Path, host: dict, account: str) -> dict:
    record = _read(_record_path(root, account))
    client_id = record.get("client_id")
    if (
        record.get("host_id") != host["host_id"]
        or record.get("issuer") != ISSUER
        or not isinstance(client_id, str)
        or not _CLIENT_ID.fullmatch(client_id)
        or not isinstance(record.get("subject"), str)
        or not record["subject"]
    ):
        raise PlanAuthError(
            "The ChatGPT registration does not belong to this installation."
        )
    return record


def _identity_record(record: dict) -> dict:
    return {
        key: record[key]
        for key in ("version", "host_id", "issuer", "client_id", "subject", "email")
    }


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _request(url: str, fields: dict | None = None) -> dict:
    data = urlencode(fields).encode("ascii") if fields is not None else None
    request = Request(url, data=data, headers={"Accept": "application/json"})
    try:
        with build_opener(_NoRedirect()).open(request, timeout=10) as response:
            if response.status != 200:
                raise PlanAuthError(
                    "OpenAI returned an unexpected authorization response."
                )
            raw = response.read(_MAX_JSON + 1)
            if not raw.strip() and url == _REVOKE:
                return {}
        payload = json.loads(raw) if len(raw) <= _MAX_JSON else None
    except HTTPError as exc:
        code = ""
        try:
            if exc.code in (400, 401, 403):
                error = json.loads(exc.read(8192))
                if isinstance(error, dict):
                    code = error.get("error")
        except (ValueError, OSError):
            pass
        finally:
            exc.close()
        if isinstance(code, str) and code in _REFRESH_ERRORS:
            message = (
                "OpenAI rejected the ChatGPT registration."
                if code == "invalid_client"
                else "OpenAI rejected the ChatGPT grant. Sign in again."
            )
            raise PlanAuthError(message, code=code) from None
        raise PlanAuthError(
            f"OpenAI authorization returned HTTP {exc.code}.",
            temporary=exc.code >= 500 or exc.code in (408, 429),
        ) from None
    except (OSError, ValueError, HTTPException):
        raise PlanAuthError(
            "The OpenAI authorization service could not be reached or verified.",
            temporary=True,
        ) from None
    if not isinstance(payload, dict):
        raise PlanAuthError("OpenAI returned an invalid authorization response.")
    return payload


class _Verifier:
    """Use only RSA signing keys fetched from the fixed OpenAI JWKS endpoint."""

    def __init__(self) -> None:
        self.jwt = _jwt()
        self.keys = self._fetch()

    @staticmethod
    def _fetch() -> list:
        keys = _request(_JWKS).get("keys")
        if not isinstance(keys, list) or not keys:
            raise PlanAuthError("OpenAI signing keys are unavailable.", temporary=True)
        return keys

    def _matching_keys(self, kid: str) -> list[dict]:
        return [
            key
            for key in self.keys
            if isinstance(key, dict)
            and key.get("kid") == kid
            and key.get("kty") == "RSA"
            and key.get("alg", "RS256") == "RS256"
            and key.get("use", "sig") == "sig"
        ]

    def claims(self, token: str, audience: str, *, access: bool = False) -> dict:
        required = ["iss", "aud", "exp", "iat", "sub"]
        if access:
            required += ["nbf", "client_id", "scope"]
        try:
            header = self.jwt.get_unverified_header(token)
            kid = header.get("kid")
            if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid:
                raise ValueError("JWT header")
            keys = self._matching_keys(kid)
            if not keys:
                self.keys = self._fetch()
                keys = self._matching_keys(kid)
            if not keys:
                raise PlanAuthError(
                    "OpenAI signing key is not yet available.", temporary=True
                )
            if len(keys) != 1:
                raise ValueError("ambiguous signing key")
            key = self.jwt.PyJWK.from_dict(keys[0], algorithm="RS256").key
            if key.key_size < 2048:
                raise ValueError("RSA key length")
            claims = self.jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                issuer=ISSUER,
                audience=audience,
                leeway=60,
                options={"require": required, "strict_aud": access},
            )
        except self.jwt.ImmatureSignatureError:
            raise PlanAuthError(
                "OpenAI returned a token that is not yet valid.",
                code="token_not_yet_valid",
                temporary=True,
            ) from None
        except self.jwt.ExpiredSignatureError:
            raise PlanAuthError(
                "OpenAI returned an expired token.",
                code="token_expired",
            ) from None
        except (self.jwt.PyJWTError, ValueError, TypeError, OverflowError):
            raise PlanAuthError(
                "OpenAI returned a token that could not be verified."
            ) from None
        if (
            not isinstance(claims["sub"], str)
            or not claims["sub"]
            or type(claims["exp"]) is not int
            or type(claims["iat"]) is not int
            or ("nbf" in claims and type(claims["nbf"]) is not int)
        ):
            raise PlanAuthError("OpenAI returned invalid signed claims.")
        return claims


def _token_text(data: dict, field: str, *, optional: bool = False) -> str:
    value = data.get(field, "") if optional else data.get(field)
    if (
        not isinstance(value, str)
        or (not value and not optional)
        or len(value) > 65536
        or (
            value
            and (not value.isascii() or any(not ("!" <= ch <= "~") for ch in value))
        )
    ):
        raise PlanAuthError("OpenAI returned incomplete credentials.")
    return value


def _earliest_refresh(value: Any) -> float:
    if type(value) in (int, float) and 0 <= value < 10_000_000_000:
        return float(value)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed.timestamp()
        except (ValueError, OverflowError):
            pass
    return 0.0


def _scope_set(value: Any) -> set[str]:
    if not isinstance(value, str):
        raise PlanAuthError("OpenAI did not confirm the granted ChatGPT permissions.")
    return set(value.split())


def _authorization_record(
    payload: dict,
    previous: dict,
    verifier: _Verifier,
    received_at: float,
    *,
    nonce: str | None = None,
) -> dict:
    client_id = previous["client_id"]
    refreshing = nonce is None
    granted = _scope_set(
        payload.get("scope", " ".join(previous.get("scopes", [])))
        if refreshing
        else payload.get("scope")
    )
    if payload.get("resource", RESOURCE) != RESOURCE:
        raise PlanAuthError("OpenAI returned credentials for another resource.")
    id_token = _token_text(payload, "id_token", optional=refreshing)
    identity = verifier.claims(id_token, client_id) if id_token else {}
    if identity:
        azp = identity.get("azp")
        multiple_audiences = (
            isinstance(identity["aud"], list) and len(identity["aud"]) > 1
        )
        if (azp is not None or multiple_audiences) and azp != client_id:
            raise PlanAuthError("OpenAI returned an invalid authorized party.")
        if nonce is not None:
            returned_nonce = identity.get("nonce")
            if not isinstance(returned_nonce, str) or not _matches(
                returned_nonce, nonce
            ):
                raise PlanAuthError("The ChatGPT sign-in nonce did not match.")
        if previous.get("subject") and identity["sub"] != previous["subject"]:
            raise PlanAuthError(
                "Sign in with the saved ChatGPT account or add a new account."
            )
    subject = identity.get("sub") or previous["subject"]
    email = identity.get("email", previous.get("email", ""))
    access_token = _token_text(
        payload,
        "access_token",
        optional=not refreshing and _DIRECT_SCOPE not in granted,
    )
    refresh_token = _token_text(
        payload,
        "refresh_token",
        optional=refreshing or "offline_access" not in granted,
    )
    refresh_expires_at = received_at + _REFRESH_LIFETIME if refresh_token else 0
    if refreshing and not refresh_token:
        refresh_token = previous.get("refresh_token", "")
        refresh_expires_at = previous.get("refresh_expires_at", 0) if refresh_token else 0
    expires_at = 0.0
    direct = _DIRECT_SCOPE in granted
    if access_token:
        seconds = payload.get("expires_in")
        kind = payload.get("token_type")
        if (
            type(seconds) is not int
            or seconds <= 0
            or not isinstance(kind, str)
            or kind.lower() != "bearer"
        ):
            raise PlanAuthError(
                "OpenAI returned invalid ChatGPT token lifetime or type."
            )
        access_claims = verifier.claims(access_token, RESOURCE, access=True)
        signed_scopes = _scope_set(access_claims["scope"])
        if access_claims["client_id"] != client_id or (
            direct and _DIRECT_SCOPE not in signed_scopes
        ):
            raise PlanAuthError(
                "OpenAI did not verify ChatGPT plan access for this registration."
            )
        access_hash = identity.get("at_hash")
        if access_hash is not None:
            # OIDC at_hash uses the left 128 bits of SHA-256 before base64url encoding.
            expected = _b64url(
                hashlib.sha256(access_token.encode("ascii")).digest()[:16]
            )
            if not isinstance(access_hash, str) or not _matches(access_hash, expected):
                raise PlanAuthError(
                    "OpenAI returned mismatched ChatGPT identity and access tokens."
                )
        expires_at = min(received_at + seconds, access_claims["exp"])
        if expires_at <= time.time():
            raise PlanAuthError(
                "OpenAI returned an expired ChatGPT access token.",
                code="token_expired",
            )
    return {
        "version": 1,
        "host_id": previous["host_id"],
        "issuer": ISSUER,
        "client_id": client_id,
        "subject": subject,
        "email": email if isinstance(email, str) else "",
        "id_token": id_token or previous.get("id_token", ""),
        "access_token": access_token if direct else "",
        "refresh_token": refresh_token,
        "scopes": sorted(granted),
        "expires_at": expires_at,
        "refresh_after": _earliest_refresh(payload.get("earliest_refresh_at")),
        "refresh_expires_at": refresh_expires_at,
    }


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _digest(value: str) -> str:
    return _b64url(hashlib.sha256(value.encode("ascii")).digest())


def _matches(received: str, expected: str) -> bool:
    return received.isascii() and hmac.compare_digest(received, expected)


def _parse_callback_query(raw_query: str, expected_state: str) -> dict[str, str]:
    query = parse_qs(raw_query, keep_blank_values=True, max_num_fields=16)
    state = query.get("state", [])
    if len(state) != 1 or not _matches(state[0], expected_state):
        raise ValueError("state")
    if any(len(values) != 1 for values in query.values()):
        raise ValueError("duplicate")
    if "iss" in query and query["iss"] != [ISSUER]:
        raise ValueError("issuer")
    return {key: value[0] for key, value in query.items()}


def _extract_callback_code(callback: dict[str, str]) -> tuple[str, str | None]:
    if "error" in callback:
        raise PlanAuthError(
            "ChatGPT authorization did not complete. No code was exchanged."
        )
    code = callback.get("code")
    if not code or len(code) > 4096:
        raise PlanAuthError("ChatGPT did not return an authorization code.")
    return code, callback.get("client_id")


def parse_manual_callback(
    callback_url: str, *, expected_origin: str, expected_state: str
) -> tuple[str, str | None]:
    """Validate a pasted localhost callback URL from an external browser."""
    raw = str(callback_url or "").strip()
    if not raw:
        raise PlanAuthError(
            "Paste the full localhost callback URL from your browser."
        )
    target = urlsplit(raw)
    if (
        target.scheme != "http"
        or f"{target.scheme}://{target.netloc}" != expected_origin
        or target.path != _CALLBACK
    ):
        raise PlanAuthError(
            "That URL is not the localhost callback URL from this sign-in session."
        )
    try:
        parsed = _parse_callback_query(target.query, expected_state)
    except ValueError:
        raise PlanAuthError(
            "The ChatGPT callback URL is invalid or from another sign-in attempt."
        ) from None
    return _extract_callback_code(parsed)


class _AuthAttempt:
    def __init__(
        self, port: int, host_id: str, previous: dict, *, reconsent: bool
    ) -> None:
        self.state = secrets.token_urlsafe(32)
        self.nonce = secrets.token_urlsafe(32)
        self.verifier = secrets.token_urlsafe(48)
        self.start_path = "/start/" + secrets.token_urlsafe(32)
        self.origin = f"http://127.0.0.1:{port}"
        self.redirect_uri = self.origin + _CALLBACK
        params = {
            "client_id": previous.get("client_id", _DYNAMIC_CLIENT),
            "ext_agent_host_id": host_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "scope": " ".join(_SCOPES),
            "resource": RESOURCE,
            "state": self.state,
            "nonce": self.nonce,
            "code_challenge_method": "S256",
            "code_challenge": _digest(self.verifier),
        }
        if previous:
            if previous.get("id_token"):
                params["id_token_hint"] = previous["id_token"]
            if previous.get("email"):
                params["login_hint"] = previous["email"]
        else:
            params["agent_name_hint"] = "OpenSciDesk"
        if reconsent:
            params["prompt"] = "consent"
        self.authorization_url = _AUTHORIZE + "?" + urlencode(params)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args) -> None:
        # The URL may contain a short-lived code. BaseHTTPRequestHandler logs it.
        pass

    def setup(self) -> None:
        self.request.settimeout(2)
        super().setup()

    def do_GET(self) -> None:
        server = self.server
        target = urlsplit(self.path)
        status, location = 404, ""
        content_type = "text/plain; charset=utf-8"
        message = "Start sign-in from OpenSciDesk."
        if (
            self.headers.get_all("Host") == [f"127.0.0.1:{server.server_port}"]
            and not target.scheme
            and not target.netloc
        ):
            if target.path == server.start_path and not target.query:
                status, location = 302, server.authorization_url
            elif target.path == _CALLBACK:
                content_type = "text/html; charset=utf-8"
                try:
                    server.callback = _parse_callback_query(
                        target.query, server.state
                    )
                    status = 200
                    message = _CALLBACK_SUCCESS_HTML
                except ValueError:
                    status = 400
                    message = _CALLBACK_ERROR_HTML
        body = message.encode("utf-8")
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if location:
            self.send_header("Location", location)
        self.end_headers()
        self.wfile.write(body)


_CALLBACK_SUCCESS_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>OpenSciDesk · ChatGPT Authorization</title>
<style>
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"PingFang SC","Microsoft YaHei",sans-serif;background:#f7f6f2;color:#1f2328;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:24px}
.card{max-width:440px;background:#fff;border:1px solid #e2dfd7;border-radius:14px;padding:28px;box-shadow:0 8px 28px rgba(0,0,0,.06)}
h1{font-size:18px;margin:0 0 10px}
p{font-size:14px;line-height:1.6;margin:6px 0;color:#4a5058}
</style>
</head>
<body>
<div class="card">
<h1>OpenSciDesk 授权完成</h1>
<p>已成功接收 ChatGPT 订阅授权，请关闭此标签页并返回 OpenSciDesk。</p>
<p>Sign-in response received. Return to OpenSciDesk.</p>
</div>
</body>
</html>
"""

_CALLBACK_ERROR_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>OpenSciDesk · Invalid Callback</title>
<style>
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"PingFang SC","Microsoft YaHei",sans-serif;background:#f7f6f2;color:#1f2328;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:24px}
.card{max-width:440px;background:#fff;border:1px solid #e7c9c9;border-radius:14px;padding:28px}
h1{font-size:18px;margin:0 0 10px;color:#9b1c1c}
p{font-size:14px;line-height:1.6;margin:6px 0;color:#4a5058}
</style>
</head>
<body>
<div class="card">
<h1>授权链接无效</h1>
<p>此回调链接已过期或与当前登录会话不匹配，请回到 OpenSciDesk 重新发起登录。</p>
<p>This ChatGPT callback is invalid.</p>
</div>
</body>
</html>
"""


class _AttemptCancelled(RuntimeError):
    """Raised internally when a pending loopback listener is stopped early."""


class _Listener(HTTPServer):
    # Reuse a fixed SSH forward's port after its previous connection closes.
    allow_reuse_address = True

    def __init__(self, port: int, host_id: str, previous: dict, *, reconsent: bool):
        self.callback: dict[str, str] | None = None
        super().__init__(("127.0.0.1", port), _Handler)
        attempt = _AuthAttempt(
            self.server_port, host_id, previous, reconsent=reconsent
        )
        self.state = attempt.state
        self.nonce = attempt.nonce
        self.verifier = attempt.verifier
        self.start_path = attempt.start_path
        self.origin = attempt.origin
        self.redirect_uri = attempt.redirect_uri
        self.authorization_url = attempt.authorization_url

    def handle_error(self, _request, _client_address) -> None:
        # Suppress traceback and connection details from local HTTP failures.
        pass

    def wait(
        self, timeout: float, *, cancel_event: threading.Event | None = None
    ) -> tuple[str, str | None]:
        deadline = time.monotonic() + timeout
        while self.callback is None:
            if cancel_event is not None and cancel_event.is_set():
                raise _AttemptCancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.timeout = min(remaining, 0.2)
            self.handle_request()
        if cancel_event is not None and cancel_event.is_set():
            raise _AttemptCancelled()
        if self.callback is None:
            raise PlanAuthError("The ChatGPT sign-in callback timed out.")
        return _extract_callback_code(self.callback)


def _prepare_login_context(
    data_dir: Path, *, account: str | None = None, add: bool = False
) -> tuple[dict, str, dict]:
    _require_owner_installation()
    _jwt()
    if account is not None and add:
        raise PlanAuthError("Choose an existing account or add another account.")
    with _locked(data_dir, create=True) as root:
        host = _host(root, create=True)
        selected = "" if add else (account or host["active"])
        previous = _record(root, host, selected) if selected else {}
    return host, selected, previous


def _resolve_client_id(previous: dict, received_id: str | None) -> str:
    client_id = previous.get("client_id")
    if client_id and received_id is not None and received_id != client_id:
        raise PlanAuthError("ChatGPT returned a different registration.")
    client_id = client_id or received_id
    if not client_id or not _CLIENT_ID.fullmatch(client_id):
        raise PlanAuthError("ChatGPT did not return an issued registration ID.")
    return client_id


def _exchange_and_save_attempt(
    data_dir: Path,
    *,
    host: dict,
    selected: str,
    previous: dict,
    client_id: str,
    code: str,
    verifier_secret: str,
    redirect_uri: str,
    nonce: str,
    should_abort: Callable[[], bool] | None = None,
) -> tuple[str, dict]:
    with _locked(data_dir) as root:
        if _host(root) != host:
            raise PlanAuthError(
                "The active ChatGPT account changed. Start sign-in again."
            )
        for path in root.glob("account-*.key"):
            if (
                path.stem != selected
                and _record(root, host, path.stem)["client_id"] == client_id
            ):
                raise PlanAuthError(
                    "Select the saved account for this ChatGPT registration."
                )
        verifier = _Verifier()
        payload = _request(
            _TOKEN,
            {
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "code_verifier": verifier_secret,
                "redirect_uri": redirect_uri,
                "resource": RESOURCE,
            },
        )
        record = _authorization_record(
            payload,
            {**previous, "client_id": client_id, "host_id": host["host_id"]},
            verifier,
            time.time(),
            nonce=nonce,
        )
        if should_abort is not None and should_abort():
            raise _AttemptCancelled()
        selected = selected or f"account-{uuid.uuid4().hex[:12]}"
        _write(_record_path(root, selected), record)
        _write(
            root / "host.json",
            {**host, "active": selected, "generation": host["generation"] + 1},
        )
    return selected, record


def login_plan(
    data_dir: Path,
    open_url: Callable[[str], None],
    *,
    account: str | None = None,
    add: bool = False,
    port: int = 0,
    timeout: float = 300,
    reconsent: bool = False,
    manual_callback: Callable[[str], str] | None = None,
) -> dict:
    """Explicit browser sign-in. The opener only sees a capability URL on loopback."""
    host, selected, previous = _prepare_login_context(
        data_dir, account=account, add=add
    )

    pending = previous
    for attempt in range(2):
        if manual_callback is not None:
            session = _AuthAttempt(
                port or 1455, host["host_id"], pending, reconsent=reconsent
            )
            pasted = manual_callback(session.authorization_url)
            code, received_id = parse_manual_callback(
                pasted, expected_origin=session.origin, expected_state=session.state
            )
            verifier_secret = session.verifier
            redirect_uri = session.redirect_uri
            nonce = session.nonce
        else:
            with _Listener(
                port, host["host_id"], pending, reconsent=reconsent
            ) as listener:
                open_url(listener.origin + listener.start_path)
                code, received_id = listener.wait(timeout)
                verifier_secret = listener.verifier
                redirect_uri = listener.redirect_uri
                nonce = listener.nonce

        client_id = _resolve_client_id(pending, received_id)
        try:
            _exchange_and_save_attempt(
                data_dir,
                host=host,
                selected=selected,
                previous=pending,
                client_id=client_id,
                code=code,
                verifier_secret=verifier_secret,
                redirect_uri=redirect_uri,
                nonce=nonce,
            )
            break
        except PlanAuthError as exc:
            if exc.code != "invalid_grant" or attempt:
                raise
            # A fresh browser round-trip retains the already issued client ID.
            pending = {**previous, "client_id": client_id}
            continue
    return plan_status(data_dir)


@dataclass
class _WebLoginAttempt:
    attempt_id: str
    mode: str
    data_dir: Path
    data_dir_key: str
    host: dict
    selected: str
    previous: dict
    origin: str
    oauth_state: str
    nonce: str
    verifier: str
    redirect_uri: str
    authorization_url: str
    start_url: str
    deadline: float
    state: str = "pending"
    error: str | None = None
    account_id: str | None = None
    activation_checked: bool = False
    listener: _Listener | None = None
    stop_event: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None


class WebLoginManager:
    """In-process owner-only web UI coordinator for ChatGPT plan OAuth."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._lifecycle_lock = threading.Lock()
        self._current: _WebLoginAttempt | None = None

    @staticmethod
    def _close_listener(listener: _Listener | None) -> None:
        if listener is not None:
            try:
                listener.server_close()
            except OSError:
                pass

    @staticmethod
    def _dir_key(data_dir: Path) -> str:
        return str(Path(data_dir).expanduser().resolve())

    def _expire_if_needed(self, attempt: _WebLoginAttempt) -> None:
        if attempt.state == "pending" and time.monotonic() >= attempt.deadline:
            attempt.state = "expired"
            attempt.error = "The ChatGPT sign-in callback timed out."
            attempt.stop_event.set()
            listener = attempt.listener
            attempt.listener = None
            self._close_listener(listener)

    def start(
        self,
        data_dir: Path,
        *,
        mode: str = "loopback",
        reconsent: bool = False,
        add: bool = False,
        account: str | None = None,
        timeout: float = 300.0,
    ) -> dict[str, Any]:
        if mode not in {"loopback", "manual"}:
            raise PlanAuthError(
                "Sign-in mode must be loopback or manual.", code="invalid_request"
            )
        host, selected, previous = _prepare_login_context(
            data_dir, account=account, add=add
        )
        with self._lifecycle_lock:
            self._cancel_unlocked()

            listener: _Listener | None = None
            if mode == "loopback":
                listener = _Listener(
                    0, host["host_id"], previous, reconsent=reconsent
                )
                origin = listener.origin
                oauth_state = listener.state
                nonce = listener.nonce
                verifier = listener.verifier
                redirect_uri = listener.redirect_uri
                authorization_url = listener.authorization_url
                start_url = listener.origin + listener.start_path
            else:
                session = _AuthAttempt(
                    1455, host["host_id"], previous, reconsent=reconsent
                )
                origin = session.origin
                oauth_state = session.state
                nonce = session.nonce
                verifier = session.verifier
                redirect_uri = session.redirect_uri
                authorization_url = session.authorization_url
                start_url = ""

            attempt = _WebLoginAttempt(
                attempt_id=secrets.token_urlsafe(24),
                mode=mode,
                data_dir=Path(data_dir).expanduser(),
                data_dir_key=self._dir_key(data_dir),
                host=host,
                selected=selected,
                previous=previous,
                origin=origin,
                oauth_state=oauth_state,
                nonce=nonce,
                verifier=verifier,
                redirect_uri=redirect_uri,
                authorization_url=authorization_url,
                start_url=start_url,
                deadline=time.monotonic() + max(5.0, float(timeout)),
                listener=listener,
            )
            with self._lock:
                self._current = attempt
                if mode == "loopback":
                    thread = threading.Thread(
                        target=self._run_loopback,
                        args=(attempt, max(5.0, float(timeout))),
                        daemon=True,
                    )
                    attempt.thread = thread
                    thread.start()
        return {
            "attempt_id": attempt.attempt_id,
            "mode": attempt.mode,
            "state": "pending",
            "start_url": attempt.start_url,
            "authorization_url": attempt.authorization_url,
            "redirect_uri": attempt.redirect_uri,
            "expires_in": int(max(5.0, float(timeout))),
        }

    def _run_loopback(self, attempt: _WebLoginAttempt, timeout: float) -> None:
        listener = attempt.listener
        if listener is None:
            return
        try:
            code, received_id = listener.wait(
                timeout, cancel_event=attempt.stop_event
            )
        except _AttemptCancelled:
            self._close_listener(listener)
            return
        except PlanAuthError as exc:
            if attempt.stop_event.is_set():
                self._close_listener(listener)
                return
            with self._lock:
                if self._current is attempt and attempt.state == "pending":
                    attempt.state = (
                        "expired" if "timed out" in str(exc).lower() else "failed"
                    )
                    attempt.error = str(exc)
                    attempt.listener = None
            self._close_listener(listener)
            return
        except Exception:  # noqa: BLE001
            if attempt.stop_event.is_set():
                self._close_listener(listener)
                return
            with self._lock:
                if self._current is attempt and attempt.state == "pending":
                    attempt.state = "failed"
                    attempt.error = "The ChatGPT sign-in listener stopped unexpectedly."
                    attempt.listener = None
            self._close_listener(listener)
            return

        with self._lock:
            if (
                self._current is not attempt
                or attempt.state != "pending"
                or attempt.stop_event.is_set()
            ):
                attempt.listener = None
                self._close_listener(listener)
                return
            attempt.state = "completing"
            attempt.listener = None
        self._close_listener(listener)

        def _should_abort() -> bool:
            with self._lock:
                return self._current is not attempt or attempt.state == "cancelled"

        try:
            client_id = _resolve_client_id(attempt.previous, received_id)
            account_id, _ = _exchange_and_save_attempt(
                attempt.data_dir,
                host=attempt.host,
                selected=attempt.selected,
                previous=attempt.previous,
                client_id=client_id,
                code=code,
                verifier_secret=attempt.verifier,
                redirect_uri=attempt.redirect_uri,
                nonce=attempt.nonce,
                should_abort=_should_abort,
            )
        except _AttemptCancelled:
            return
        except PlanAuthError as exc:
            with self._lock:
                if self._current is attempt:
                    attempt.state = "failed"
                    attempt.error = str(exc)
            return
        except Exception:  # noqa: BLE001
            with self._lock:
                if self._current is attempt:
                    attempt.state = "failed"
                    attempt.error = "OpenAI rejected or interrupted ChatGPT token exchange."
            return
        with self._lock:
            if self._current is attempt:
                attempt.state = "completed"
                attempt.account_id = account_id
                attempt.error = None

    def complete(
        self, data_dir: Path, *, attempt_id: str, callback_url: str
    ) -> dict[str, Any]:
        key = self._dir_key(data_dir)
        with self._lock:
            attempt = self._current
            if (
                attempt is None
                or attempt.data_dir_key != key
                or not isinstance(attempt_id, str)
                or not attempt_id
                or not hmac.compare_digest(attempt.attempt_id, attempt_id)
            ):
                raise PlanAuthError(
                    "No matching ChatGPT sign-in attempt is active. Start sign-in again.",
                    code="invalid_attempt",
                )
            self._expire_if_needed(attempt)
            if attempt.state != "pending":
                raise PlanAuthError(
                    attempt.error
                    or "This ChatGPT sign-in attempt is no longer pending. Start again.",
                    code="invalid_attempt",
                )
            code, received_id = parse_manual_callback(
                callback_url,
                expected_origin=attempt.origin,
                expected_state=attempt.oauth_state,
            )
            attempt.state = "completing"
            attempt.stop_event.set()
            listener = attempt.listener
            attempt.listener = None
            thread = attempt.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.35)
        self._close_listener(listener)

        def _should_abort() -> bool:
            with self._lock:
                return self._current is not attempt or attempt.state == "cancelled"

        try:
            client_id = _resolve_client_id(attempt.previous, received_id)
            account_id, _ = _exchange_and_save_attempt(
                attempt.data_dir,
                host=attempt.host,
                selected=attempt.selected,
                previous=attempt.previous,
                client_id=client_id,
                code=code,
                verifier_secret=attempt.verifier,
                redirect_uri=attempt.redirect_uri,
                nonce=attempt.nonce,
                should_abort=_should_abort,
            )
        except _AttemptCancelled:
            raise PlanAuthError(
                "The ChatGPT sign-in attempt was cancelled.", code="cancelled"
            ) from None
        except PlanAuthError as exc:
            with self._lock:
                if self._current is attempt:
                    attempt.state = "failed"
                    attempt.error = str(exc)
            raise
        except Exception:
            with self._lock:
                if self._current is attempt:
                    attempt.state = "failed"
                    attempt.error = "OpenAI rejected or interrupted ChatGPT token exchange."
            raise PlanAuthError(
                "OpenAI rejected or interrupted ChatGPT token exchange."
            ) from None
        with self._lock:
            if self._current is attempt:
                attempt.state = "completed"
                attempt.account_id = account_id
                attempt.error = None
                attempt.activation_checked = True
        return plan_status(attempt.data_dir)

    def status(self, data_dir: Path) -> dict[str, Any]:
        key = self._dir_key(data_dir)
        with self._lock:
            attempt = self._current
            if attempt is None or attempt.data_dir_key != key:
                return {
                    "active": False,
                    "attempt_id": None,
                    "mode": None,
                    "state": "idle",
                    "error": None,
                    "account_id": None,
                }
            self._expire_if_needed(attempt)
            return {
                "active": attempt.state in ("pending", "completing"),
                "attempt_id": attempt.attempt_id,
                "mode": attempt.mode,
                "state": attempt.state,
                "error": attempt.error,
                "account_id": attempt.account_id,
            }

    def claim_activation_check(self, data_dir: Path) -> bool:
        """Return True once per completed web-login attempt so callers may auto-activate."""
        key = self._dir_key(data_dir)
        with self._lock:
            attempt = self._current
            if (
                attempt is None
                or attempt.data_dir_key != key
                or attempt.state != "completed"
                or attempt.activation_checked
            ):
                return False
            attempt.activation_checked = True
            return True

    def _cancel_unlocked(self) -> dict[str, Any]:
        with self._lock:
            attempt = self._current
            if attempt is None:
                return {
                    "active": False,
                    "attempt_id": None,
                    "mode": None,
                    "state": "idle",
                    "error": None,
                    "account_id": None,
                }
            listener = attempt.listener
            attempt.listener = None
            thread = attempt.thread
            attempt.stop_event.set()
            if attempt.state in ("pending", "completing"):
                attempt.state = "cancelled"
                attempt.error = None
            state_payload = {
                "active": False,
                "attempt_id": attempt.attempt_id,
                "mode": attempt.mode,
                "state": attempt.state,
                "error": attempt.error,
                "account_id": attempt.account_id,
            }
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.35)
        self._close_listener(listener)
        return state_payload

    def cancel(self) -> dict[str, Any]:
        with self._lifecycle_lock:
            return self._cancel_unlocked()


_WEB_LOGIN_MANAGER = WebLoginManager()


def start_web_login(
    data_dir: Path,
    *,
    mode: str = "loopback",
    reconsent: bool = False,
    add: bool = False,
    account: str | None = None,
    timeout: float = 300.0,
) -> dict[str, Any]:
    return _WEB_LOGIN_MANAGER.start(
        data_dir,
        mode=mode,
        reconsent=reconsent,
        add=add,
        account=account,
        timeout=timeout,
    )


def web_login_status(data_dir: Path) -> dict[str, Any]:
    return _WEB_LOGIN_MANAGER.status(data_dir)


def claim_web_login_activation(data_dir: Path) -> bool:
    return _WEB_LOGIN_MANAGER.claim_activation_check(data_dir)


def complete_web_login(
    data_dir: Path, *, attempt_id: str, callback_url: str
) -> dict[str, Any]:
    return _WEB_LOGIN_MANAGER.complete(
        data_dir, attempt_id=attempt_id, callback_url=callback_url
    )


def cancel_web_login() -> dict[str, Any]:
    return _WEB_LOGIN_MANAGER.cancel()


def _can_refresh(record: dict, now: float) -> bool:
    return bool(
        record.get("refresh_token") and now < record.get("refresh_expires_at", 0)
    )


def _active_token(record: dict, now: float) -> str:
    if not record.get("pending") and now < record.get("expires_at", 0):
        return record.get("access_token", "")
    return ""


def _state(record: dict, now: float) -> str:
    if _DIRECT_SCOPE not in record.get("scopes", []):
        return (
            "plan_permission_required"
            if record.get("id_token")
            else "authorization_required"
        )
    if _active_token(record, now) or record.get("pending") or _can_refresh(record, now):
        return "connected"
    return "authorization_required"


def _public_status(state: str, account: str = "", accounts: list | None = None) -> dict:
    return {
        "available": state == "connected",
        "requires_authorization": state
        in ("authorization_required", "plan_permission_required", "dependency_missing"),
        "status": state,
        "account_id": account or None,
        "accounts": accounts if accounts is not None else [],
    }


def plan_status(data_dir: Path) -> dict:
    """Read plan status locally without modifying the store or refreshing."""
    try:
        _require_owner_installation()
        _jwt()
        # Every file is replaced as a whole and an account's record is written
        # before `host.json` names it, so reading needs no lock. The settings
        # page asks for this while a refresh may be waiting for the network.
        with _locked(data_dir, wait=False) as root:
            host = _host(root)
            active = host["active"]
            now = time.time()
            accounts = []
            state = "authorization_required"
            for path in sorted(root.glob("account-*.key")):
                account_state = _state(_record(root, host, path.stem), now)
                accounts.append({"id": path.stem, "status": account_state})
                if path.stem == active:
                    state = account_state
        return _public_status(state, active, accounts)
    except FileNotFoundError:
        return _public_status("authorization_required")
    except PlanAuthError as exc:
        return _public_status(
            exc.code
            if exc.code in ("dependency_missing", "unsupported_installation")
            else "unavailable"
        )
    except (OSError, TypeError, ValueError, KeyError):
        return _public_status("unavailable")


def _refresh(root: Path, account: str, record: dict) -> dict:
    pending = record.get("pending")
    verifier = _Verifier()
    if pending is None:
        payload = _request(
            _TOKEN,
            {
                "grant_type": "refresh_token",
                "client_id": record["client_id"],
                "refresh_token": record["refresh_token"],
                "resource": RESOURCE,
            },
        )
        # Refresh may consume the old token before verification finishes.
        # Checkpoint the unverified replacement without exposing it to transport.
        pending = {"response": payload, "received_at": time.time()}
        _write(_record_path(root, account), {**record, "pending": pending})
    try:
        updated = _authorization_record(
            pending["response"], record, verifier, pending["received_at"]
        )
    except PlanAuthError as exc:
        if exc.code != "token_expired":
            raise
        pending_rt = _token_text(
            pending.get("response", {}), "refresh_token", optional=True
        )
        refresh_token = pending_rt or record.get("refresh_token", "")
        if not refresh_token:
            raise
        payload = _request(
            _TOKEN,
            {
                "grant_type": "refresh_token",
                "client_id": record["client_id"],
                "refresh_token": refresh_token,
                "resource": RESOURCE,
            },
        )
        pending = {"response": payload, "received_at": time.time()}
        _write(_record_path(root, account), {**record, "pending": pending})
        updated = _authorization_record(
            pending["response"],
            {**record, "refresh_token": refresh_token},
            verifier,
            pending["received_at"],
        )
    _write(_record_path(root, account), updated)
    return updated


def plan_access_token(data_dir: Path) -> str:
    """Return a valid access token for the selected registration, or an empty string."""
    try:
        _require_owner_installation()
        _jwt()
        with _locked(data_dir) as root:
            host = _host(root)
            account = host["active"]
            if not account:
                return ""
            record = _record(root, host, account)
            now = time.time()
            if _DIRECT_SCOPE not in record.get("scopes", []):
                return ""
            current = _active_token(record, now)
            if not record.get("pending") and (
                not _can_refresh(record, now)
                or now < record.get("refresh_after", 0)
                or record.get("expires_at", 0) - now > _REFRESH_WINDOW
            ):
                return current
            try:
                updated = _refresh(root, account, record)
            except PlanAuthError as exc:
                # No old token may escape once an unverified replacement was written.
                latest = _record(root, host, account)
                if exc.temporary:
                    return _active_token(latest, time.time())
                if exc.code in _REFRESH_ERRORS:
                    _write(_record_path(root, account), _identity_record(record))
                elif latest.get("pending"):
                    # Retain the replacement until explicit disconnect can revoke it,
                    # but stop retrying claims known to be invalid.
                    latest["scopes"] = []
                    latest["id_token"] = ""
                    latest["access_token"] = ""
                    _write(_record_path(root, account), latest)
                return ""
            return _active_token(updated, time.time())
    except (PlanAuthError, OSError, TypeError, ValueError, KeyError):
        return ""


def _revoke(client_id: str, refresh_token: str) -> bool:
    for attempt in range(3):
        try:
            configuration = _request(_DISCOVERY)
            if (
                configuration.get("issuer") != ISSUER
                or configuration.get("revocation_endpoint") != _REVOKE
            ):
                return False
            _request(
                configuration["revocation_endpoint"],
                {
                    "client_id": client_id,
                    "token": refresh_token,
                    "token_type_hint": "refresh_token",
                },
            )
            return True
        except PlanAuthError as exc:
            if not exc.temporary:
                return False
            if attempt < 2:
                time.sleep(0.25 * 2**attempt)
    return False


def disconnect_plan(data_dir: Path, *, account: str | None = None) -> dict:
    """Clear a saved session and report whether remote revocation succeeded."""
    _require_owner_installation()
    cancel_web_login()
    confirmed = None
    try:
        with _locked(data_dir) as root:
            host = _host(root)
            selected = account or host["active"]
            record = _record(root, host, selected) if selected else None
            _write(
                root / "host.json",
                {**host, "generation": host["generation"] + 1},
            )
            if record is not None:
                path = _record_path(root, selected)
                try:
                    pending = record.get("pending", {}).get("response", {})
                    renewable = _token_text(
                        pending, "refresh_token", optional=True
                    ) or record.get("refresh_token", "")
                    if renewable:
                        confirmed = _revoke(record["client_id"], renewable)
                    elif _active_token(record, time.time()):
                        confirmed = False
                except PlanAuthError:
                    confirmed = False
                finally:
                    _write(path, _identity_record(record))
    except FileNotFoundError:
        if account:
            raise PlanAuthError("That ChatGPT account is not saved.") from None
    return {**plan_status(data_dir), "revocation_confirmed": confirmed}
