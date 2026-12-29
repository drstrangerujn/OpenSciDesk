"""The daemon's own access token: minted once, owner-readable, reused.

The gateway used to mint `secrets.token_hex(16)` into a closure local and print
it. Nothing persisted it, so the token changed on every restart and every
cookie issued before the restart became invalid — which is tolerable for a
gate that is off by default and intolerable for one that is on.

It also lives here rather than in `gateway.py` because the CLI needs to read
the same value: with the gate required, every `openai4s` subcommand that talks
to the daemon has to present a credential, and the two must agree on where it
is kept without the CLI importing the web server.

Pure stdlib, and deliberately a file rather than a Store row: the CLI can read
it before any database exists, and `openai4s doctor` has to work when the
database is the thing that is broken.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from openai4s.security.permissions import (
    FILE_MODE,
    fsync_dir,
    harden_dir,
    harden_file,
    publish_once,
    read_published,
)

#: Filename under the data dir. Not in the database: see the module docstring.
TOKEN_FILENAME = "access-token"

#: Optional operator-set password hash for single-user browser sign-in.
PASSWORD_FILENAME = "local-password.json"
_PBKDF2_ITERATIONS = 200_000
_PASSWORD_ENV = "OPENSCIDESK_PASSWORD"

#: The header a non-browser client presents. Named here so the gateway and the
#: CLI cannot disagree about it -- two string literals is one typo away from a
#: client that authenticates against nothing.
TOKEN_HEADER = "X-OpenAI4S-Token"

#: 32 bytes of urlsafe randomness. Long enough that guessing is not the attack,
#: short enough to paste.
_TOKEN_BYTES = 32

#: Lifetime of the browser's `os_token` cookie. Without one it was a session
#: cookie: the token persists across daemon restarts, but every browser restart
#: dropped the cookie and sent the user back to `openai4s url` -- the macOS app
#: has no `openai4s` on PATH to run it with. The token stays the gate: when it
#: is rotated or the data directory is replaced, the old cookie simply stops
#: matching.
COOKIE_MAX_AGE_S = 30 * 24 * 3600


def token_path(data_dir: Path | str) -> Path:
    return Path(data_dir).expanduser() / TOKEN_FILENAME


def read_token(data_dir: Path | str) -> str | None:
    """Return the stored token, or None when there is not one to read."""
    path = token_path(data_dir)
    try:
        value = path.read_text("utf-8").strip()
    except (OSError, ValueError):
        return None
    return value or None


#: The shared implementation. Kept under the private name because this
#: module's callers use it, and moved because `orchestration/bootstrap.py`
#: publishes its signing secret with the same protocol and could not
#: reach a module-private helper -- so it went without the step.
_fsync_dir = fsync_dir


def load_or_mint(data_dir: Path | str) -> str:
    """Return the daemon's token, creating it on first use.

    Concurrent minters settle on exactly one token. The candidate is written
    into a temporary in the same directory, fsynced, and published with
    `os.link` onto the final name: the link is the one operation that can only
    succeed once, so a single process creates the token and everybody else
    gets EEXIST and reads what that winner wrote.

    This used to be a read, then a mint, then an *unconditional* `os.replace`,
    which meant every racer won. Each overwrote the file, and each re-read
    outside any exclusion, so N daemons starting together held N different
    tokens with only the last write on disk -- a daemon authorising cookies
    against a value the CLI could no longer read. `os.replace` cannot pick the
    winner here precisely because it never fails on a name already taken; only
    an exclusive create can.

    Publishing through a link is also what makes "the loser re-reads" true
    rather than hopeful: the content is complete *before* the final name
    exists, so a loser's read cannot land on an empty or half-written file --
    which an `O_EXCL` create on the final path itself would leave open for as
    long as the winner takes to write and fsync.
    """
    directory = Path(data_dir).expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    harden_dir(directory)

    path = token_path(directory)
    existing = read_token(directory)
    if existing:
        return existing

    candidate = secrets.token_urlsafe(_TOKEN_BYTES)
    temporary = path.with_name(f".{path.name}.tmp-{secrets.token_hex(8)}")
    try:
        # 0o600 in the open() itself rather than a chmod afterwards: the mode
        # is on the inode before a single byte of the secret exists, so there
        # is no instant at which another local account could read it.
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(candidate)
            handle.flush()
            os.fsync(handle.fileno())
        # A umask only ever clears bits, so this is about an unusual umask
        # having taken owner-read away -- not about exposure.
        harden_file(temporary)
        published = publish_once(temporary, path)
    finally:
        # Removing the temporary does not touch the published inode: after the
        # link both names refer to it, and the mode travels with it, so the
        # final path is owner-only from the instant it appears.
        try:
            os.unlink(temporary)
        except OSError:
            pass

    _fsync_dir(directory)
    if published:
        return candidate

    # Lost the race. Returning `candidate` here is the whole defect: it is not
    # what is on disk, and a daemon authorising against it accepts a token no
    # other process can present.
    settled = read_published(lambda: read_token(directory))
    if settled:
        return settled
    raise RuntimeError(
        f"access token file {path} exists but is empty; minting cannot claim a "
        f"name that is already taken, so remove it and start again"
    )


def cli_name() -> str:
    """User-facing CLI command name for auth hints."""
    raw = (os.environ.get("OPENSCIDESK_CLI_NAME") or "").strip()
    return raw or "openai4s"


def product_name() -> str:
    """User-facing product name for auth pages."""
    raw = (os.environ.get("OPENSCIDESK_PRODUCT_NAME") or "").strip()
    if raw:
        return raw
    return "OpenSciDesk" if cli_name() == "openscidesk" else "OpenAI4S"


def password_path(data_dir: Path | str) -> Path:
    return Path(data_dir).expanduser() / PASSWORD_FILENAME


def _env_password() -> str | None:
    raw = os.environ.get(_PASSWORD_ENV)
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped or None


def has_local_password(data_dir: Path | str) -> bool:
    """Whether an operator-configured single-user password is active."""
    if _env_password() is not None:
        return True
    path = password_path(data_dir)
    try:
        payload = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    return bool(
        isinstance(payload, dict)
        and payload.get("salt")
        and payload.get("digest")
    )


def set_local_password(data_dir: Path | str, password: str) -> None:
    """Store a PBKDF2-HMAC-SHA256 hash for single-user browser login."""
    clean = str(password or "").strip()
    if len(clean) < 4:
        raise ValueError("password must be at least 4 characters")
    directory = Path(data_dir).expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    harden_dir(directory)
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", clean.encode("utf-8"), bytes.fromhex(salt), _PBKDF2_ITERATIONS
    ).hex()
    payload = json.dumps(
        {
            "scheme": "pbkdf2_sha256",
            "iterations": _PBKDF2_ITERATIONS,
            "salt": salt,
            "digest": digest,
        },
        sort_keys=True,
    )
    path = password_path(directory)
    temporary = path.with_name(f".{path.name}.tmp-{secrets.token_hex(8)}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        harden_file(temporary)
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass
    _fsync_dir(directory)


def clear_local_password(data_dir: Path | str) -> bool:
    """Remove any stored local password hash."""
    path = password_path(data_dir)
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def verify_local_password(data_dir: Path | str, supplied: str | None) -> bool:
    """Constant-time verification against OPENSCIDESK_PASSWORD or stored hash."""
    candidate = str(supplied or "").strip()
    if not candidate:
        return False
    env_pw = _env_password()
    if env_pw is not None and hmac.compare_digest(
        candidate.encode("utf-8"), env_pw.encode("utf-8")
    ):
        return True
    path = password_path(data_dir)
    try:
        payload = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    if not isinstance(payload, dict) or payload.get("scheme") != "pbkdf2_sha256":
        return False
    try:
        iterations = int(payload.get("iterations") or 0)
        salt = bytes.fromhex(str(payload.get("salt") or ""))
        expected = str(payload.get("digest") or "")
    except (ValueError, TypeError):
        return False
    if iterations < 10_000 or not salt or not expected:
        return False
    actual = hashlib.pbkdf2_hmac(
        "sha256", candidate.encode("utf-8"), salt, iterations
    ).hex()
    return hmac.compare_digest(actual, expected)


def extract_credential(raw: str | None) -> str:
    """Normalize a pasted token, password, or full `/?token=...` sign-in URL."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if "token=" in text and (
        text.startswith(("http://", "https://", "/?", "?"))
    ):
        query = text[1:] if text.startswith("?") else urlsplit(text).query
        tok = parse_qs(query).get("token", [None])[0]
        if tok:
            return str(tok).strip()
    return text


def startup_auth_banner(host: str, port: int, *, team_mode: bool) -> str:
    """The startup notice for how to sign in. It never includes the access token.

    Single-user mode names ``<cli> url``. Team mode names ``/login``,
    because a ``?token=`` link is not a browser login there and would only
    land in history. Host rendering matches ``openai4s.cli.main._url``: a
    wildcard bind is ``localhost``, and an IPv6 address is bracketed. Kept
    here so the gateway and the benchmark probe share one sentence.
    """
    cli = cli_name()
    reachable = "localhost" if host in ("0.0.0.0", "::", "") else host
    authority = f"[{reachable}]" if ":" in reachable else reachable
    if team_mode:
        return f"[{cli}] team mode: sign in at http://{authority}:{port}/login"
    return (
        f"[{cli}] access token required.\n"
        f"  sign in: run `{cli} url` on this host to print a sign-in link"
    )


def matches(supplied: str | None, expected: str | None) -> bool:
    """Constant-time comparison that tolerates absent values.

    `==` on a secret leaks its prefix through timing. That is a weak channel
    over loopback and a real one over a tunnel, and the fix costs nothing.
    """
    if not supplied or not expected:
        return False
    return hmac.compare_digest(
        str(supplied).encode("utf-8"), str(expected).encode("utf-8")
    )


__all__ = [
    "PASSWORD_FILENAME",
    "TOKEN_FILENAME",
    "TOKEN_HEADER",
    "clear_local_password",
    "cli_name",
    "extract_credential",
    "has_local_password",
    "load_or_mint",
    "matches",
    "password_path",
    "product_name",
    "read_token",
    "set_local_password",
    "startup_auth_banner",
    "token_path",
    "verify_local_password",
]
