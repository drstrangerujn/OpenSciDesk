"""Standalone, zero-import OpenSciDesk v0.6.3 -> v1.0 migrator (O16 §1.3).

Strictly Python standard library ONLY:
- Zero `openai4s` imports.
- Zero `openscidesk` imports (not even `openscidesk.store.db`).
- Copies `.db` + `-wal` / `-journal` sidecars into staging BEFORE
  opening only the copy so the v0.6.3 source folder is never mutated.
- Writes `v1.partial` preserving old IDs, quarantines invalid rows to
  0600 `quarantine.jsonl` (never silently drops), verifies invariants I1-I11
  (plus `verify_idempotence` for I12), and atomically promotes `v1.partial`
  -> `openscidesk.db` and `<target>.staging` -> `<target>`.

Exit codes:
  0  = migration succeeded cleanly (0 quarantined rows)
  10 = migration succeeded with quarantined rows (inspect quarantine.jsonl)
  20 = refused / failed (source untouched, target not created)
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import dataclasses
import hashlib
import json
import math
import os
import pathlib
import re
import shutil
import sqlite3
import sys
import tempfile
import tomllib
from collections.abc import Callable
from typing import Any

EXIT_OK = 0
EXIT_QUARANTINED = 10
EXIT_REFUSED = 20

INLINE_BLOB_LIMIT = 65536
MAX_BLOB_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB safety cap
BATCH_SIZE = 500
SIDECAR_SUFFIXES: tuple[str, ...] = ("", "-wal", "-journal")
TARGET_DB_FILENAMES: tuple[str, ...] = (
    "openscidesk.db",
    "openscidesk.sqlite",
    "v1.partial",
)
DEFAULT_SECRET_KEY_REGEX = (
    r"(?i:(?:^|[^a-z0-9])(?:key|keys|apikey|token|tokens|secret|secrets|"
    r"password|passwords|passwd|passphrase|credential|credentials|auth|"
    r"authorization|oauth|cookie|cookies|bearer|private|privatekey|jwt)"
    r"(?:$|[^a-z0-9]))"
    r"|(?<=[a-z])(?:Key|Keys|Token|Tokens|Secret|Secrets|Password|Passwords|"
    r"Passwd|Passphrase|Credential|Credentials|Auth|Cookie|Cookies|Bearer|"
    r"Private)(?=$|[^a-z])"
)
_DEFAULT_SECRET_RE = re.compile(DEFAULT_SECRET_KEY_REGEX)
_URL_CRED_RE = re.compile(
    r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]*:)([^@\s/]+)(@)"
)
_URL_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:api[_-]?key|token|access[_-]?token|secret|password|passwd|auth|key)=)([^&\s#]+)"
)
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)([A-Za-z0-9._~+/=-]{4,})")
_KNOWN_TOKEN_RE = re.compile(
    r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9_]{8,}|AKIA[0-9A-Z]{16})\b"
)
_SHELL_ASSIGN_RE = re.compile(
    r"""(?P<prefix>(?:^|[\s;&|])(?:export\s+)?)(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?P<eq>\s*=\s*)(?P<val>"[^"]*"|'[^']*'|[^\s;&|#]+)"""
)
_CLI_FLAG_ASSIGN_RE = re.compile(
    r"""(?P<flag>--?[A-Za-z0-9][A-Za-z0-9_-]*)(?P<sep>=|\s+)(?P<val>"[^"]*"|'[^']*'|[^\s;&|#]+)"""
)
QUARANTINE_REASONS: frozenset[str] = frozenset(
    {
        "bad_json",
        "bad_time",
        "bad_type",
        "orphan",
        "duplicate",
        "blob_missing",
        "blob_mismatch",
        "too_large",
        "constraint",
    }
)

DEFAULT_DDL_PATH = pathlib.Path(__file__).with_name("schema.sql")
DEFAULT_PLAN_PATH = pathlib.Path(__file__).with_name("v063_plan.toml")
DEFAULT_TARGET_DB_NAME = "openscidesk.db"


class Refuse(Exception):
    """Raised when pre-flight checks or invariants refuse migration (exit 20)."""


@dataclasses.dataclass(frozen=True)
class MigrationResult:
    exit_code: int
    target_dir: pathlib.Path | None
    db_path: pathlib.Path | None
    quarantine_path: pathlib.Path | None
    receipt_path: pathlib.Path | None
    receipt: dict[str, Any]


# ----------------------------------------------------------------- Low-level IO
def sha_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _fsync_path(path: pathlib.Path) -> None:
    flags = os.O_RDONLY
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _snapshot_folder(folder: pathlib.Path) -> list[tuple[str, int, int]]:
    """Deterministic manifest of (relative_posix_path, size, mtime_ns)."""
    entries: list[tuple[str, int, int]] = []
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames.sort()
        filenames.sort()
        for fname in filenames:
            full = pathlib.Path(dirpath) / fname
            st = os.lstat(full)
            rel = full.relative_to(folder).as_posix()
            entries.append((rel, st.st_size, st.st_mtime_ns))
    entries.sort()
    return entries


def _folder_total_bytes(folder: pathlib.Path) -> int:
    total = 0
    for dirpath, _, filenames in os.walk(folder):
        for fname in filenames:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(dirpath, fname)).st_size
    return total


def _check_not_running(source_dir: pathlib.Path) -> None:
    """Refuse if a live v0.6.3 PID file is present in source_dir."""
    for name in ("openscidesk.pid", "openai4s.pid", "server.pid"):
        pid_file = source_dir / name
        if not pid_file.is_file():
            continue
        try:
            raw = pid_file.read_text("utf-8").strip()
            pid = int(raw.splitlines()[0].strip())
        except (OSError, ValueError, IndexError):
            continue
        if pid <= 0:
            continue
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        except PermissionError:
            raise Refuse(f"v0.6.3 appears to be running (pid {pid} from {name})")
        raise Refuse(f"v0.6.3 is running (pid {pid} from {name}): stop it first")


def _chmod_private(path: pathlib.Path, mode: int) -> None:
    if os.name != "posix":
        return
    with contextlib.suppress(OSError):
        os.chmod(path, mode)


def _has_lone_surrogate(text: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def _sanitize_surrogates(text: str) -> str:
    if not _has_lone_surrogate(text):
        return text
    return text.encode("utf-8", "replace").decode("utf-8")


def _sanitize_json_values(obj: Any) -> Any:
    """Recursively replace non-finite floats with strings and sanitize surrogates."""
    if isinstance(obj, float):
        if not math.isfinite(obj):
            if math.isnan(obj):
                return "NaN"
            return "Infinity" if obj > 0 else "-Infinity"
        return obj
    if isinstance(obj, str):
        return _sanitize_surrogates(obj)
    if isinstance(obj, dict):
        return {
            _sanitize_surrogates(str(k)): _sanitize_json_values(v)
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_values(v) for v in obj]
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return {"$b64": base64.b64encode(bytes(obj)).decode("ascii")}
    return obj


def _dumps_strict_json(obj: Any, *, sort_keys: bool = False, indent: int | None = None) -> str:
    kwargs: dict[str, Any] = {
        "ensure_ascii": False,
        "allow_nan": False,
        "sort_keys": sort_keys,
    }
    if indent is None:
        kwargs["separators"] = (",", ":")
    else:
        kwargs["indent"] = indent
    return json.dumps(_sanitize_json_values(obj), **kwargs)


def _scrub_url_credentials(text: str) -> tuple[str, bool]:
    changed = False

    def _repl_cred(m: re.Match[str]) -> str:
        nonlocal changed
        changed = True
        return f"{m.group(1)}[REDACTED]{m.group(3)}"

    def _repl_q(m: re.Match[str]) -> str:
        nonlocal changed
        changed = True
        return f"{m.group(1)}[REDACTED]"

    out = _URL_CRED_RE.sub(_repl_cred, text)
    out = _URL_QUERY_SECRET_RE.sub(_repl_q, out)
    return out, changed


def _scrub_text_secrets(text: str, secret_re: re.Pattern[str]) -> tuple[str, bool]:
    out, changed = _scrub_url_credentials(text)

    def _repl_bearer(m: re.Match[str]) -> str:
        nonlocal changed
        changed = True
        return f"{m.group(1)}[REDACTED]"

    def _repl_tok(m: re.Match[str]) -> str:
        nonlocal changed
        changed = True
        return "[REDACTED]"

    out = _BEARER_RE.sub(_repl_bearer, out)
    out = _KNOWN_TOKEN_RE.sub(_repl_tok, out)

    def _repl_env(m: re.Match[str]) -> str:
        nonlocal changed
        name = m.group("name")
        if secret_re.search(name):
            changed = True
            return f"{m.group('prefix')}{name}{m.group('eq')}[REDACTED]"
        return m.group(0)

    def _repl_flag(m: re.Match[str]) -> str:
        nonlocal changed
        flag = m.group("flag")
        if secret_re.search(flag):
            changed = True
            return f"{flag}{m.group('sep')}[REDACTED]"
        return m.group(0)

    out = _SHELL_ASSIGN_RE.sub(_repl_env, out)
    out = _CLI_FLAG_ASSIGN_RE.sub(_repl_flag, out)
    return out, changed


def _scrub_args(
    args: Any,
    secret_re: re.Pattern[str],
    prefix: str,
    omitted: list[str],
) -> Any:
    """Scrub secret flags/values, KEY=VAL pairs, URL passwords, and tokens from args."""
    if isinstance(args, str):
        cleaned, changed = _scrub_text_secrets(args, secret_re)
        if changed:
            omitted.append(f"{prefix}:arg_secret")
        return cleaned
    if isinstance(args, dict):
        return _strip_secrets_recursive(args, secret_re, prefix, omitted)
    if not isinstance(args, list):
        return args

    out: list[Any] = []
    redact_next_flag: str | None = None
    for elem in args:
        if redact_next_flag is not None:
            omitted.append(f"{prefix}:arg:{redact_next_flag}")
            out.append("[REDACTED]")
            redact_next_flag = None
            continue
        if not isinstance(elem, str):
            out.append(_scrub_args(elem, secret_re, prefix, omitted))
            continue

        # Flag=Value or KEY=VAL form (only when lhs is a flag or identifier, never a URL)
        if "=" in elem and "://" not in elem:
            lhs, rhs = elem.split("=", 1)
            is_flag_or_ident = lhs.startswith("-") or bool(
                re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", lhs)
            )
            if is_flag_or_ident and secret_re.search(lhs):
                omitted.append(f"{prefix}:arg:{lhs}")
                out.append(f"{lhs}=[REDACTED]")
                continue
            cleaned_rhs, ch_rhs = _scrub_text_secrets(rhs, secret_re)
            if ch_rhs:
                omitted.append(f"{prefix}:arg:{lhs}")
            out.append(f"{lhs}={cleaned_rhs}")
            continue

        # Standalone flag whose next argument is a secret value (e.g. --api-key SECRET)
        if elem.startswith("-") and secret_re.search(elem):
            out.append(elem)
            redact_next_flag = elem
            continue

        cleaned, changed = _scrub_text_secrets(elem, secret_re)
        if changed:
            omitted.append(f"{prefix}:arg_secret")
        out.append(cleaned)
    return out


def _scrub_script(
    script: Any,
    secret_re: re.Pattern[str],
    prefix: str,
    omitted: list[str],
) -> Any:
    if not isinstance(script, str) or not script:
        return script
    cleaned, changed = _scrub_text_secrets(script, secret_re)
    if changed:
        omitted.append(prefix)
    return cleaned


def _mask_secrets_in_value(val: Any, secret_re: re.Pattern[str]) -> Any:
    if isinstance(val, dict):
        masked: dict[str, Any] = {}
        for k, v in val.items():
            ks = _sanitize_surrogates(str(k))
            if secret_re.search(ks):
                masked[ks] = "[REDACTED]"
            else:
                masked[ks] = _mask_secrets_in_value(v, secret_re)
        return masked
    if isinstance(val, list):
        return [_mask_secrets_in_value(elem, secret_re) for elem in val]
    if isinstance(val, str):
        s = _sanitize_surrogates(val)
        # If string is JSON containing secret keys, mask inside JSON too
        stripped = s.strip()
        if (stripped.startswith("{") and stripped.endswith("}")) or (
            stripped.startswith("[") and stripped.endswith("]")
        ):
            with contextlib.suppress(json.JSONDecodeError, ValueError):
                parsed = json.loads(s)
                masked_obj = _mask_secrets_in_value(parsed, secret_re)
                return _dumps_strict_json(masked_obj)
        scrubbed, _ = _scrub_text_secrets(s, secret_re)
        return scrubbed
    return val


def _mask_quarantine_row(
    table: str,
    row: dict[str, Any],
    secret_re: re.Pattern[str],
) -> dict[str, Any]:
    """Mask any secret values in a row before writing to quarantine.jsonl."""
    out: dict[str, Any] = {}
    is_secret_setting = (
        table == "settings"
        and isinstance(row.get("key"), str)
        and bool(secret_re.search(row["key"]))
    )
    for k, v in row.items():
        ks = _sanitize_surrogates(str(k))
        if v is None:
            out[ks] = None
            continue
        if is_secret_setting and ks == "value":
            out[ks] = "[REDACTED]"
            continue
        if table == "connectors" and ks == "env":
            out[ks] = "[REDACTED]"
            continue
        if table == "connectors" and ks == "args":
            if isinstance(v, str):
                try:
                    parsed_a = json.loads(v)
                    out[ks] = _dumps_strict_json(
                        _scrub_args(parsed_a, secret_re, "quarantine", [])
                    )
                except (json.JSONDecodeError, ValueError):
                    out[ks] = _scrub_text_secrets(_sanitize_surrogates(v), secret_re)[0]
            else:
                out[ks] = _scrub_args(v, secret_re, "quarantine", [])
            continue
        if table == "managed_endpoints" and ks in ("credential", "url", "start_script", "stop_script"):
            if ks == "credential":
                out[ks] = "[REDACTED]"
            elif isinstance(v, str):
                out[ks] = _scrub_text_secrets(_sanitize_surrogates(v), secret_re)[0]
            else:
                out[ks] = _mask_secrets_in_value(v, secret_re)
            continue
        if secret_re.search(ks):
            out[ks] = "[REDACTED]"
            continue
        out[ks] = _mask_secrets_in_value(v, secret_re)
    return out


def _validate_target_dir(
    src_dir: pathlib.Path,
    final_dir: pathlib.Path,
    staging_dir: pathlib.Path,
) -> None:
    """Reject target-inside-source and non-empty/DB-containing target directories."""
    if final_dir == src_dir or final_dir.is_relative_to(src_dir):
        raise Refuse(
            f"target directory cannot be inside source directory: {final_dir} (source: {src_dir})"
        )
    if staging_dir == src_dir or staging_dir.is_relative_to(src_dir):
        raise Refuse(
            f"staging directory cannot be inside source directory: {staging_dir} (source: {src_dir})"
        )
    if final_dir.exists():
        if not final_dir.is_dir():
            raise Refuse(f"target path already exists and is not a directory: {final_dir}")
        for db_name in TARGET_DB_FILENAMES:
            if (final_dir / db_name).exists():
                raise Refuse(
                    f"target directory already exists and contains {db_name}: {final_dir}"
                )
        existing_entries = list(final_dir.iterdir())
        if existing_entries:
            raise Refuse(
                f"target directory already exists and is not empty: {final_dir}"
            )


def copy_db(src: pathlib.Path, dst: pathlib.Path) -> dict[str, str]:
    """Byte-copy `.db` and `-wal`/`-journal` sidecars before SQLite touches anything.

    Verifies SHA-256(before) == SHA-256(copy) == SHA-256(after) (I2).
    SQLite must NEVER open the original source database.
    """
    if not src.is_file():
        raise Refuse(f"source database not found: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    hashes: dict[str, str] = {}
    for suffix in SIDECAR_SUFFIXES:
        src_part = src.with_name(src.name + suffix)
        if not src_part.exists():
            continue
        dst_part = dst.with_name(dst.name + suffix)
        before = sha_file(src_part)
        shutil.copyfile(src_part, dst_part)
        copied = sha_file(dst_part)
        after = sha_file(src_part)
        if not (before == copied == after):
            raise Refuse(
                f"source changed while copying ({src_part.name}): close v0.6.3"
            )
        hashes[src_part.name] = before
    return hashes


def open_copy(copy_path: pathlib.Path) -> sqlite3.Connection:
    """Open ONLY the staged copy, replay WAL / roll back hot journal, check integrity (I3)."""
    db = sqlite3.connect(copy_path, isolation_level=None)
    db.text_factory = lambda b: b.decode("utf-8", "replace") if isinstance(b, bytes) else str(b)
    db.row_factory = sqlite3.Row
    try:
        # First access replays a WAL or rolls back a hot rollback journal.
        with contextlib.suppress(sqlite3.OperationalError):
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        result = db.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise Refuse(f"v0.6.3 database is damaged: {result}")
    except BaseException:
        db.close()
        raise
    return db


def promote(
    staging: pathlib.Path,
    final: pathlib.Path,
    receipt: dict[str, Any],
    *,
    partial_name: str = "v1.partial",
    final_db_name: str = DEFAULT_TARGET_DB_NAME,
) -> None:
    """Atomically promote `v1.partial` -> `openscidesk.db` and `staging` -> `final`."""
    if final.exists():
        if not final.is_dir():
            raise Refuse(f"{final} already exists and is not a directory")
        for db_name in TARGET_DB_FILENAMES:
            if (final / db_name).exists():
                raise Refuse(f"{final} already exists and contains {db_name}")
        if any(final.iterdir()):
            raise Refuse(f"{final} already exists and is not empty")

    partial_path = staging / partial_name
    final_db_in_staging = staging / final_db_name
    if partial_path.exists():
        # Remove SQLite sidecars of closed, checkpointed partial DB if empty/absent.
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = staging / (partial_name + suffix)
            if sidecar.exists():
                sidecar.unlink()
        os.replace(partial_path, final_db_in_staging)
        _chmod_private(final_db_in_staging, 0o600)

    receipt_path = staging / "migration.json"
    receipt_path.write_text(
        _dumps_strict_json(receipt, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    _chmod_private(receipt_path, 0o600)
    _chmod_private(staging, 0o700)

    for dirpath, _, filenames in os.walk(staging, topdown=False):
        for fname in filenames:
            _fsync_path(pathlib.Path(dirpath) / fname)
        _fsync_path(pathlib.Path(dirpath))

    os.rename(staging, final)
    _chmod_private(final, 0o700)
    _fsync_path(final.parent)


# --------------------------------------------------------------- Quarantine I/O
def _json_safe_row(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in row.items():
        ks = _sanitize_surrogates(str(k))
        if isinstance(v, (bytes, bytearray, memoryview)):
            out[ks] = {"$b64": base64.b64encode(bytes(v)).decode("ascii")}
        else:
            out[ks] = _sanitize_json_values(v)
    return out


class QuarantineWriter:
    """Appends rejected rows as 0600 JSONL records (never silently drops)."""

    def __init__(
        self,
        path: pathlib.Path,
        *,
        secret_re: re.Pattern[str] = _DEFAULT_SECRET_RE,
    ) -> None:
        self.path = path
        self.secret_re = secret_re
        self.count = 0
        self._fp: Any = None

    def write(
        self,
        *,
        table: str,
        pk: Any,
        reason: str,
        column: str | None,
        detail: str,
        row: dict[str, Any],
    ) -> None:
        if reason not in QUARANTINE_REASONS:
            raise ValueError(f"invalid quarantine reason: {reason!r}")
        safe_row = _mask_quarantine_row(table, _json_safe_row(row), self.secret_re)
        safe_detail, _ = _scrub_text_secrets(_sanitize_surrogates(str(detail)), self.secret_re)
        canon_row = _dumps_strict_json(safe_row, sort_keys=True).encode("utf-8")
        record = {
            "v": 1,
            "table": table,
            "pk": "" if pk is None else _sanitize_surrogates(str(pk)),
            "reason": reason,
            "column": column,
            "detail": safe_detail,
            "row_sha256": hashlib.sha256(canon_row).hexdigest(),
            "row": safe_row,
        }
        if self._fp is None:
            fd = os.open(
                str(self.path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
            )
            _chmod_private(self.path, 0o600)
            self._fp = os.fdopen(fd, "w", encoding="utf-8")
        self._fp.write(_dumps_strict_json(record) + "\n")
        self.count += 1

    def close(self) -> None:
        if self._fp is not None:
            self._fp.flush()
            os.fsync(self._fp.fileno())
            self._fp.close()
            self._fp = None


# --------------------------------------------------------------- Plan validation
def load_plan(plan_path: pathlib.Path = DEFAULT_PLAN_PATH) -> dict[str, Any]:
    with plan_path.open("rb") as f:
        return tomllib.load(f)


def compute_schema_sha256(src_db: sqlite3.Connection) -> str:
    objs = src_db.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()
    canon = "\n".join(f"{r[0]}|{r[1]}|{r[2]}|{r[3] or ''}" for r in objs)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def verify_plan_coverage(
    src_db: sqlite3.Connection, plan: dict[str, Any]
) -> dict[str, list[str]]:
    """Enforce I4: every table and every column in source DB is in plan exactly once."""
    plan_tables: dict[str, Any] = plan.get("tables") or {}
    actual_tables = [
        r[0]
        for r in src_db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
    ]
    missing_tables = sorted(set(actual_tables) - set(plan_tables))
    if missing_tables:
        raise Refuse(
            f"I4 plan incomplete: unknown source table(s): {', '.join(missing_tables)}"
        )

    table_columns: dict[str, list[str]] = {}
    for tbl in actual_tables:
        entry = plan_tables[tbl]
        status = entry.get("status")
        if status not in ("mapped", "rebuilt", "kept_in_v06"):
            raise Refuse(f"I4 invalid status for table {tbl!r}: {status!r}")
        cols = [
            c[1] for c in src_db.execute(f'PRAGMA table_info("{tbl}")').fetchall()
        ]
        table_columns[tbl] = cols
        actual_col_set = set(cols)

        if status == "mapped":
            mapped_cols = entry.get("columns") or {}
            dropped_cols = entry.get("dropped") or {}
            overlap = set(mapped_cols) & set(dropped_cols)
            if overlap:
                raise Refuse(
                    f"I4 table {tbl!r} has columns in both mapped and dropped: {sorted(overlap)}"
                )
            covered = set(mapped_cols) | set(dropped_cols)
        else:
            listed = entry.get("columns") or []
            if len(listed) != len(set(listed)):
                raise Refuse(f"I4 table {tbl!r} lists duplicate columns in plan")
            covered = set(listed)

        missing_cols = sorted(actual_col_set - covered)
        if missing_cols:
            raise Refuse(
                f"I4 plan incomplete for table {tbl!r}: unknown column(s): {', '.join(missing_cols)}"
            )
    return table_columns


# ----------------------------------------------------------------- Value helpers
def _parse_ts_ms(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        ts = val
    elif isinstance(val, float):
        if not math.isfinite(val):
            return None
        try:
            ts = int(val)
        except (ValueError, OverflowError):
            return None
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            ts = int(s)
        except ValueError:
            try:
                fval = float(s)
            except ValueError:
                return None
            if not math.isfinite(fval):
                return None
            try:
                ts = int(fval)
            except (ValueError, OverflowError):
                return None
    else:
        return None
    if ts < 0:
        return None
    # Convert 10-digit epoch seconds to milliseconds deterministically.
    if 1_000_000_000 <= ts < 10_000_000_000:
        ts *= 1000
    return ts


def _infer_artifact_kind(filename: str, content_type: str | None) -> str:
    ct = (content_type or "").lower()
    ext = pathlib.Path(filename).suffix.lower()
    if ct.startswith("image/") or ext in {
        ".png",
        ".jpg",
        ".jpeg",
        ".svg",
        ".webp",
        ".tif",
        ".tiff",
    }:
        return "figure"
    if ext in {".csv", ".tsv", ".xlsx", ".xls", ".parquet"} or "csv" in ct:
        return "table"
    if ext in {".pdf", ".docx", ".doc", ".md", ".txt", ".html", ".tex", ".pptx"} or ct == "application/pdf":
        return "document"
    if ext in {".py", ".r", ".sh", ".ipynb", ".qmd", ".js", ".ts", ".sql"}:
        return "code"
    if ext in {".json", ".h5ad", ".rds", ".npz", ".npy", ".vcf", ".bed", ".gz", ".zip"}:
        return "data"
    return "other"


def _normalize_rel_path(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/"):
        return None
    parts = cleaned.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    return "/".join(parts)


def _put_blob_v1(
    dst_db: sqlite3.Connection,
    blobs_dir: pathlib.Path,
    data: bytes,
    created_at: int,
) -> str:
    digest = hashlib.sha256(data).hexdigest()
    size = len(data)
    if size <= INLINE_BLOB_LIMIT:
        dst_db.execute(
            "INSERT OR IGNORE INTO blob(sha256, size, inline, created_at) "
            "VALUES (?, ?, ?, ?)",
            (digest, size, data, created_at),
        )
        return digest

    target = blobs_dir / digest[:2] / digest[2:4] / digest
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{digest}.", suffix=".tmp", dir=str(target.parent)
        )
        tmp_path = pathlib.Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, target)
            _fsync_path(target.parent)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise
    dst_db.execute(
        "INSERT OR IGNORE INTO blob(sha256, size, inline, created_at) "
        "VALUES (?, ?, NULL, ?)",
        (digest, size, created_at),
    )
    return digest


def _strip_secrets_recursive(obj: Any, secret_re: re.Pattern[str], path: str, omitted: list[str]) -> Any:
    if isinstance(obj, dict):
        clean: dict[str, Any] = {}
        for k, v in obj.items():
            k_str = str(k)
            if secret_re.search(k_str):
                omitted.append(f"{path}.{k_str}")
                continue
            clean[k_str] = _strip_secrets_recursive(v, secret_re, f"{path}.{k_str}", omitted)
        return clean
    if isinstance(obj, list):
        return [
            _strip_secrets_recursive(elem, secret_re, f"{path}[{idx}]", omitted)
            for idx, elem in enumerate(obj)
        ]
    return obj


def _deterministic_source_ts(src_db: sqlite3.Connection) -> int:
    """Compute a deterministic timestamp from source DB contents (for I12 repeatability)."""
    candidates: list[int] = []
    for tbl, col in (
        ("projects", "created_at"),
        ("frames", "updated_at"),
        ("messages", "created_at"),
        ("artifacts", "created_at"),
        ("memories", "created_at"),
        ("settings", "updated_at"),
    ):
        with contextlib.suppress(sqlite3.Error):
            row = src_db.execute(f'SELECT MAX("{col}") FROM "{tbl}"').fetchone()
            if row and row[0] is not None:
                parsed = _parse_ts_ms(row[0])
                if parsed is not None:
                    candidates.append(parsed)
    return max(candidates) if candidates else 1_700_000_000_000


# --------------------------------------------------------------- Main migrator
def _init_v1_partial(
    partial_path: pathlib.Path, ddl_path: pathlib.Path, *, rollback_journal: bool
) -> sqlite3.Connection:
    db = sqlite3.connect(partial_path, isolation_level=None)
    _chmod_private(partial_path, 0o600)
    db.row_factory = sqlite3.Row
    jm = "DELETE" if rollback_journal else "WAL"
    for pragma in (
        f"journal_mode={jm}",
        "synchronous=FULL",
        "foreign_keys=ON",
        "secure_delete=ON",
        "busy_timeout=5000",
    ):
        db.execute(f"PRAGMA {pragma}")
    ddl_sql = ddl_path.read_text("utf-8")
    db.executescript(f"BEGIN IMMEDIATE;\n{ddl_sql}\nCOMMIT;")
    return db


def _resolve_artifact_file(
    source_dir: pathlib.Path, snapshot_path: Any, path: Any
) -> pathlib.Path | None:
    for raw in (snapshot_path, path):
        if not isinstance(raw, str) or not raw.strip():
            continue
        p = pathlib.Path(raw)
        if not p.is_absolute():
            p = source_dir / p
        if p.is_file():
            return p
    return None


def _run_invariants(
    *,
    source_dir: pathlib.Path,
    source_db: pathlib.Path,
    before_manifest: list[tuple[str, int, int]],
    source_hashes_before: dict[str, str],
    copy_verified: bool,
    source_integrity_ok: bool,
    plan_verified: bool,
    table_counts: dict[str, dict[str, Any]],
    dst_db: sqlite3.Connection,
    blobs_dir: pathlib.Path,
    expected_msg_hashes: dict[str, str],
    secret_re: re.Pattern[str],
    synthesized_default_project: bool = False,
    quarantine_count: int = 0,
) -> dict[str, bool]:
    """Verify invariants I1 through I11; raises Refuse on any failure."""
    invariants: dict[str, bool] = {}

    # I1: old folder untouched (manifest + source db/sidecar hashes)
    after_manifest = _snapshot_folder(source_dir)
    if after_manifest != before_manifest:
        raise Refuse("I1 failed: source folder changed during migration")
    for fname, expected_sha in source_hashes_before.items():
        actual_sha = sha_file(source_db.with_name(fname))
        if actual_sha != expected_sha:
            raise Refuse(f"I1 failed: source file {fname} hash changed")
    invariants["I1"] = True

    # I2 & I3 & I4 verified earlier
    if not copy_verified:
        raise Refuse("I2 failed: source copy verification missing")
    invariants["I2"] = True
    if not source_integrity_ok:
        raise Refuse("I3 failed: source integrity check did not pass")
    invariants["I3"] = True
    if not plan_verified:
        raise Refuse("I4 failed: plan completeness check did not pass")
    invariants["I4"] = True

    # I5: row-count balance per table verified against ACTUAL target DB rows
    for tbl, c in table_counts.items():
        lhs = int(c["source"])
        rhs = int(c["migrated"]) + int(c["dropped"]) + int(c["quarantined"])
        if lhs != rhs:
            raise Refuse(
                f"I5 failed on table {tbl}: source={lhs} != "
                f"migrated({c['migrated']}) + dropped({c['dropped']}) + quarantined({c['quarantined']})"
            )

    def _setting_array_len(key: str) -> int:
        row = dst_db.execute(
            "SELECT json_array_length(value) FROM setting WHERE key = ?", (key,)
        ).fetchone()
        return int(row[0]) if row is not None and row[0] is not None else 0

    actual_target_counts: dict[str, int] = {
        "projects": int(dst_db.execute("SELECT COUNT(*) FROM project").fetchone()[0])
        - (1 if synthesized_default_project else 0),
        "frames": int(
            dst_db.execute(
                "SELECT COUNT(*) FROM session WHERE origin = 'v063'"
            ).fetchone()[0]
        ),
        "messages": int(
            dst_db.execute(
                "SELECT COUNT(*) FROM item WHERE json_extract(data, '$.source_table') = 'messages'"
            ).fetchone()[0]
        ),
        "execution_log": int(
            dst_db.execute(
                "SELECT COUNT(*) FROM item "
                "WHERE json_extract(data, '$.source_table') = 'execution_log' AND kind = 'code'"
            ).fetchone()[0]
        ),
        "frame_steps": int(
            dst_db.execute(
                "SELECT COUNT(*) FROM item WHERE json_extract(data, '$.source_table') = 'frame_steps'"
            ).fetchone()[0]
        ),
        "action_events": int(
            dst_db.execute(
                "SELECT COUNT(*) FROM item WHERE json_extract(data, '$.source_table') = 'action_events'"
            ).fetchone()[0]
        ),
        "compaction_archives": int(
            dst_db.execute(
                "SELECT COUNT(*) FROM item WHERE json_extract(data, '$.source_table') = 'compaction_archives'"
            ).fetchone()[0]
        ),
        "artifacts": int(dst_db.execute("SELECT COUNT(*) FROM artifact").fetchone()[0]),
        "artifact_versions": int(
            dst_db.execute("SELECT COUNT(*) FROM artifact_version").fetchone()[0]
        ),
        "settings": int(
            dst_db.execute(
                "SELECT COUNT(*) FROM setting WHERE key NOT IN ('mcp.servers', 'compute.endpoints')"
            ).fetchone()[0]
        ),
        "connectors": _setting_array_len("mcp.servers"),
        "managed_endpoints": _setting_array_len("compute.endpoints"),
    }
    for tbl, actual_migrated in actual_target_counts.items():
        if tbl not in table_counts:
            continue
        c = table_counts[tbl]
        if actual_migrated != int(c["migrated"]):
            raise Refuse(
                f"I5 failed on table {tbl}: actual target DB rows={actual_migrated} "
                f"!= recorded migrated={c['migrated']}"
            )
        lhs = int(c["source"])
        rhs = actual_migrated + int(c["dropped"]) + int(c["quarantined"])
        if lhs != rhs:
            raise Refuse(
                f"I5 failed on table {tbl}: source={lhs} != "
                f"actual_db({actual_migrated}) + dropped({c['dropped']}) + quarantined({c['quarantined']})"
            )

    actual_memories = int(
        dst_db.execute("SELECT COUNT(*) FROM memory WHERE source = 'v063'").fetchone()[0]
    )
    expected_memories = int(
        (table_counts.get("memories") or {}).get("migrated", 0)
    ) + int((table_counts.get("notes") or {}).get("migrated", 0))
    if actual_memories != expected_memories:
        raise Refuse(
            f"I5 failed on memories+notes: actual target DB rows={actual_memories} "
            f"!= recorded migrated={expected_memories}"
        )

    recorded_quarantined = sum(int(c["quarantined"]) for c in table_counts.values())
    if recorded_quarantined != quarantine_count:
        raise Refuse(
            f"I5 failed: sum(quarantined)={recorded_quarantined} != quarantine.jsonl count={quarantine_count}"
        )
    invariants["I5"] = True

    # I6: target DB sound (foreign_key_check, integrity_check, FTS5 integrity-check)
    fk_errors = dst_db.execute("PRAGMA foreign_key_check").fetchall()
    if fk_errors:
        raise Refuse(f"I6 failed: foreign_key_check returned {len(fk_errors)} violation(s)")
    ic = dst_db.execute("PRAGMA integrity_check").fetchone()[0]
    if ic != "ok":
        raise Refuse(f"I6 failed: target integrity_check returned {ic!r}")
    try:
        dst_db.execute("INSERT INTO search(search) VALUES('integrity-check')")
    except sqlite3.DatabaseError as exc:
        raise Refuse(f"I6 failed: FTS5 integrity-check failed: {exc}") from exc
    invariants["I6"] = True

    # I7: no gaps in item.seq; last_seq == COUNT(item) per session
    sessions = dst_db.execute("SELECT id, last_seq FROM session").fetchall()
    for s in sessions:
        sid = s["id"]
        last_seq = int(s["last_seq"])
        agg = dst_db.execute(
            "SELECT COUNT(*), MIN(seq), MAX(seq) FROM item WHERE session_id = ?",
            (sid,),
        ).fetchone()
        cnt = int(agg[0])
        min_s = agg[1]
        max_s = agg[2]
        if cnt != last_seq:
            raise Refuse(
                f"I7 failed for session {sid}: last_seq={last_seq} != item count {cnt}"
            )
        if cnt > 0 and (min_s != 1 or max_s != cnt):
            raise Refuse(
                f"I7 failed for session {sid}: seq range [{min_s}, {max_s}] != [1, {cnt}]"
            )
    invariants["I7"] = True

    # I8: same words, same order per session (ordered message text hash)
    all_sids = {s["id"] for s in sessions} | set(expected_msg_hashes)
    for sid in sorted(all_sids):
        expected_hash = expected_msg_hashes.get(sid)
        h = hashlib.sha256()
        rows = dst_db.execute(
            "SELECT text FROM item WHERE session_id = ? "
            "AND json_extract(data, '$.source_table') = 'messages' ORDER BY seq",
            (sid,),
        ).fetchall()
        for r in rows:
            txt = "" if r["text"] is None else str(r["text"])
            encoded = txt.encode("utf-8")
            h.update(f"{len(encoded)}:".encode("ascii"))
            h.update(encoded)
            h.update(b"\x00")
        actual_hash = h.hexdigest()
        empty_hash = hashlib.sha256(b"").hexdigest()
        if (expected_hash or empty_hash) != actual_hash:
            raise Refuse(
                f"I8 failed for session {sid}: message hash mismatch "
                f"(expected {expected_hash}, got {actual_hash})"
            )
    invariants["I8"] = True

    # I9: every artifact_version has a blob matching its sha256 and size (re-hashed)
    av_rows = dst_db.execute(
        "SELECT av.id, av.sha256, b.size, b.inline "
        "FROM artifact_version av LEFT JOIN blob b ON b.sha256 = av.sha256"
    ).fetchall()
    for av in av_rows:
        if av["size"] is None:
            raise Refuse(f"I9 failed: artifact_version {av['id']} missing blob {av['sha256']}")
        if av["inline"] is not None:
            raw = bytes(av["inline"])
        else:
            bpath = blobs_dir / av["sha256"][:2] / av["sha256"][2:4] / av["sha256"]
            if not bpath.is_file():
                raise Refuse(f"I9 failed: blob file missing on disk for {av['sha256']}")
            raw = bpath.read_bytes()
        if len(raw) != int(av["size"]) or hashlib.sha256(raw).hexdigest() != av["sha256"]:
            raise Refuse(f"I9 failed: blob hash/size mismatch for {av['sha256']}")
    invariants["I9"] = True

    # I10: approval, run, auto_run empty; no secret setting keys
    for empty_tbl in ("approval", "run", "auto_run"):
        cnt = dst_db.execute(f"SELECT COUNT(*) FROM {empty_tbl}").fetchone()[0]
        if cnt != 0:
            raise Refuse(f"I10 failed: table {empty_tbl} must be empty, has {cnt} row(s)")
    for (skey,) in dst_db.execute("SELECT key FROM setting").fetchall():
        if secret_re.search(skey):
            raise Refuse(f"I10 failed: secret-like setting key migrated: {skey!r}")
    invariants["I10"] = True

    # I11: all migrated v0.6.3 sessions are read-only
    rw_cnt = dst_db.execute(
        "SELECT COUNT(*) FROM session WHERE origin = 'v063' AND readonly = 0"
    ).fetchone()[0]
    if rw_cnt != 0:
        raise Refuse(f"I11 failed: {rw_cnt} migrated v063 session(s) have readonly=0")
    invariants["I11"] = True

    return invariants


def migrate_v063(
    source_db: str | os.PathLike[str],
    target_dir: str | os.PathLike[str],
    *,
    plan_path: pathlib.Path = DEFAULT_PLAN_PATH,
    ddl_path: pathlib.Path = DEFAULT_DDL_PATH,
    min_free_ratio: float = 2.2,
    rollback_journal: bool = False,
    allow_schema_mismatch: bool = False,
    batch_size: int = BATCH_SIZE,
    _after_stage_hook: Callable[[pathlib.Path], None] | None = None,
) -> MigrationResult:
    """Migrate a v0.6.3 OpenSciDesk database directory into a fresh v1.0 directory."""
    src_db_path = pathlib.Path(os.fspath(source_db)).resolve()
    src_dir = src_db_path.parent
    final_dir = pathlib.Path(os.fspath(target_dir)).resolve()
    staging_dir = final_dir.with_name(final_dir.name + ".staging")

    # Step 1: Pre-flight checks (before copying anything!)
    if not src_db_path.is_file():
        raise Refuse(f"source database does not exist: {src_db_path}")
    _validate_target_dir(src_dir, final_dir, staging_dir)
    _check_not_running(src_dir)

    final_dir.parent.mkdir(parents=True, exist_ok=True)
    source_bytes = _folder_total_bytes(src_dir)
    free_bytes = shutil.disk_usage(final_dir.parent).free
    required_bytes = int(source_bytes * min_free_ratio)
    if free_bytes < required_bytes:
        raise Refuse(
            f"insufficient disk space: need {required_bytes} bytes "
            f"({min_free_ratio}x source), only {free_bytes} available"
        )

    # Step 2: Snapshot source folder and clean any leftover staging
    before_manifest = _snapshot_folder(src_dir)
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=False)
    _chmod_private(staging_dir, 0o700)

    quarantine_path = staging_dir / "quarantine.jsonl"
    quarantine = QuarantineWriter(quarantine_path)
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    promoted = False

    try:
        # Step 3: Byte-copy source db + sidecars into staging, NEVER open original
        src_copy_dir = staging_dir / "_src_copy"
        src_copy_path = src_copy_dir / src_db_path.name
        source_hashes = copy_db(src_db_path, src_copy_path)
        src_conn = open_copy(src_copy_path)

        # Step 4: Load and verify plan completeness (I4) and frozen schema hash
        plan = load_plan(plan_path)
        table_columns = verify_plan_coverage(src_conn, plan)
        actual_schema_sha256 = compute_schema_sha256(src_conn)
        expected_schema_sha256 = str((plan.get("meta") or {}).get("source_schema_sha256") or "")
        if (
            not allow_schema_mismatch
            and expected_schema_sha256
            and actual_schema_sha256 != expected_schema_sha256
        ):
            raise Refuse(
                f"source schema sha256 mismatch: actual {actual_schema_sha256} "
                f"!= expected {expected_schema_sha256}"
            )
        source_user_version = src_conn.execute("PRAGMA user_version").fetchone()[0]

        allow_cfg = plan.get("settings_allowlist") or {}
        allow_exact = set(allow_cfg.get("exact") or [])
        allow_prefixes = tuple(allow_cfg.get("prefixes") or [])
        secret_re = re.compile(
            allow_cfg.get("secret_key_regex", DEFAULT_SECRET_KEY_REGEX)
        )
        quarantine.secret_re = secret_re

        det_ts = _deterministic_source_ts(src_conn)
        blobs_dir = staging_dir / "blobs"
        blobs_dir.mkdir(parents=True, exist_ok=True)
        _chmod_private(blobs_dir, 0o700)
        partial_path = staging_dir / "v1.partial"
        dst_conn = _init_v1_partial(
            partial_path, ddl_path, rollback_journal=rollback_journal
        )

        table_counts: dict[str, dict[str, Any]] = {}
        omitted_secret_keys: list[str] = []
        synthesized_default_project = False
        eff_batch_size = max(1, int(batch_size))

        def _init_count(tbl: str, total: int, status: str) -> dict[str, Any]:
            c = {
                "status": status,
                "source": total,
                "migrated": 0,
                "dropped": 0,
                "quarantined": 0,
            }
            table_counts[tbl] = c
            return c

        # Helper to run a single row inside a SAVEPOINT
        sp_counter = 0

        def _row_savepoint(
            tbl: str, pk: Any, row_dict: dict[str, Any], fn: Callable[[], None]
        ) -> bool:
            nonlocal sp_counter
            sp_counter += 1
            sp = f"row_{sp_counter}"
            assert dst_conn is not None
            dst_conn.execute(f"SAVEPOINT {sp}")
            try:
                fn()
                dst_conn.execute(f"RELEASE SAVEPOINT {sp}")
            except (sqlite3.Error, ValueError, OverflowError, TypeError) as exc:
                with contextlib.suppress(sqlite3.Error):
                    dst_conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                with contextlib.suppress(sqlite3.Error):
                    dst_conn.execute(f"RELEASE SAVEPOINT {sp}")
                reason = "constraint" if isinstance(exc, sqlite3.Error) else "bad_type"
                quarantine.write(
                    table=tbl,
                    pk=pk,
                    reason=reason,
                    column=None,
                    detail=str(exc),
                    row=row_dict,
                )
                return False
            return True

        def _run_batch_ops(
            ops: list[
                tuple[str, Any, dict[str, Any], Callable[[], None], Callable[[], None], Callable[[], None]]
            ],
        ) -> None:
            """Execute insert ops in batches of eff_batch_size with per-row savepoint fallback.

            Each op tuple is (table, pk, row_dict, insert_fn, on_ok, on_fail).
            """
            nonlocal sp_counter
            assert dst_conn is not None
            for start in range(0, len(ops), eff_batch_size):
                chunk = ops[start : start + eff_batch_size]
                sp_counter += 1
                bsp = f"batch_{sp_counter}"
                dst_conn.execute(f"SAVEPOINT {bsp}")
                try:
                    for _tbl, _pk, _rd, ins_fn, _ok, _fail in chunk:
                        ins_fn()
                    dst_conn.execute(f"RELEASE SAVEPOINT {bsp}")
                except (sqlite3.Error, ValueError, OverflowError, TypeError):
                    with contextlib.suppress(sqlite3.Error):
                        dst_conn.execute(f"ROLLBACK TO SAVEPOINT {bsp}")
                    with contextlib.suppress(sqlite3.Error):
                        dst_conn.execute(f"RELEASE SAVEPOINT {bsp}")
                    for tbl, pk, rd, ins_fn, on_ok, on_fail in chunk:
                        if _row_savepoint(tbl, pk, rd, ins_fn):
                            on_ok()
                        else:
                            on_fail()
                else:
                    for _tbl, _pk, _rd, _ins_fn, on_ok, _fail in chunk:
                        on_ok()

        # Begin outer transaction on v1.partial for speed & atomicity
        dst_conn.execute("BEGIN IMMEDIATE")

        # ----------------------------------------------------- 1. projects
        proj_rows = src_conn.execute(
            "SELECT * FROM projects ORDER BY created_at, project_id"
        ).fetchall()
        pc = _init_count("projects", len(proj_rows), "mapped")
        migrated_projects: set[str] = set()
        used_root_paths: set[str] = set()
        proj_ops: list[Any] = []

        for r in proj_rows:
            d = dict(r)
            pid = d.get("project_id")
            try:
                if not isinstance(pid, str) or not pid.strip() or _has_lone_surrogate(pid):
                    quarantine.write(
                        table="projects",
                        pk=pid,
                        reason="bad_type",
                        column="project_id",
                        detail="project_id must be a valid non-empty string",
                        row=d,
                    )
                    pc["quarantined"] += 1
                    continue
                created = _parse_ts_ms(d.get("created_at"))
                if created is None:
                    quarantine.write(
                        table="projects",
                        pk=pid,
                        reason="bad_time",
                        column="created_at",
                        detail=f"invalid timestamp: {d.get('created_at')!r}",
                        row=d,
                    )
                    pc["quarantined"] += 1
                    continue
                raw_name = d.get("name")
                if raw_name is not None and (
                    not isinstance(raw_name, str) or _has_lone_surrogate(raw_name)
                ):
                    quarantine.write(
                        table="projects",
                        pk=pid,
                        reason="bad_type",
                        column="name",
                        detail="project name must be valid UTF-8 text",
                        row=d,
                    )
                    pc["quarantined"] += 1
                    continue
                name = (raw_name or "").strip() or pid
                if len(name) > 200:
                    quarantine.write(
                        table="projects",
                        pk=pid,
                        reason="too_large",
                        column="name",
                        detail=f"project name length {len(name)} exceeds 200",
                        row=d,
                    )
                    pc["quarantined"] += 1
                    continue
                folder = d.get("folder_path")
                if folder is not None and (
                    not isinstance(folder, str) or _has_lone_surrogate(folder)
                ):
                    quarantine.write(
                        table="projects",
                        pk=pid,
                        reason="bad_type",
                        column="folder_path",
                        detail="folder_path must be valid UTF-8 text or NULL",
                        row=d,
                    )
                    pc["quarantined"] += 1
                    continue
                folder_clean = (folder or "").strip()
                if folder_clean:
                    root_path = folder_clean
                    archived_at = None if pathlib.Path(folder_clean).is_dir() else det_ts
                else:
                    root_path = f"v063://project/{pid}"
                    archived_at = det_ts
                # O17a P1 #31: duplicate folder_path -> synthetic root + archived_at
                if root_path in used_root_paths:
                    root_path = f"v063://project/{pid}"
                    archived_at = det_ts
                if root_path in used_root_paths:
                    quarantine.write(
                        table="projects",
                        pk=pid,
                        reason="duplicate",
                        column="folder_path",
                        detail=f"duplicate project root_path: {root_path}",
                        row=d,
                    )
                    pc["quarantined"] += 1
                    continue
                used_root_paths.add(root_path)

                def _make_proj_op(
                    _pid: str = pid,
                    _name: str = name,
                    _rp: str = root_path,
                    _cr: int = created,
                    _arch: int | None = archived_at,
                ) -> tuple[Callable[[], None], Callable[[], None], Callable[[], None]]:
                    def _ins() -> None:
                        assert dst_conn is not None
                        dst_conn.execute(
                            "INSERT INTO project (id, name, root_path, data_class, created_at, archived_at) "
                            "VALUES (?, ?, ?, 'normal', ?, ?)",
                            (_pid, _name, _rp, _cr, _arch),
                        )

                    def _ok() -> None:
                        migrated_projects.add(_pid)
                        pc["migrated"] += 1

                    def _fail() -> None:
                        pc["quarantined"] += 1

                    return _ins, _ok, _fail

                ins_fn, ok_fn, fail_fn = _make_proj_op()
                proj_ops.append(("projects", pid, d, ins_fn, ok_fn, fail_fn))
            except (sqlite3.Error, ValueError, OverflowError, TypeError) as exc:
                quarantine.write(
                    table="projects",
                    pk=pid,
                    reason="bad_type",
                    column=None,
                    detail=str(exc),
                    row=d,
                )
                pc["quarantined"] += 1

        _run_batch_ops(proj_ops)

        # Synthesize implicit 'default' project only if referenced by v0.6.3 rows
        if "default" not in migrated_projects:
            has_default_ref = False
            for ref_tbl in ("frames", "artifacts", "memories", "notes"):
                hit = src_conn.execute(
                    f'SELECT 1 FROM "{ref_tbl}" WHERE project_id = ? LIMIT 1',
                    ("default",),
                ).fetchone()
                if hit is not None:
                    has_default_ref = True
                    break
            if has_default_ref:
                dst_conn.execute(
                    "INSERT INTO project (id, name, root_path, data_class, created_at, archived_at) "
                    "VALUES ('default', 'Default Project', 'v063://project/default', 'normal', ?, ?)",
                    (det_ts, det_ts),
                )
                migrated_projects.add("default")
                used_root_paths.add("v063://project/default")
                synthesized_default_project = True

        # ----------------------------------------------------- 2. frames -> session
        frame_rows = src_conn.execute(
            "SELECT * FROM frames ORDER BY depth, created_at, frame_id"
        ).fetchall()
        fc = _init_count("frames", len(frame_rows), "mapped")
        migrated_sessions: set[str] = set()
        frame_to_session: dict[str, str] = {}

        # First pass: root sessions and delegate subagent sessions
        deferred_subframes: list[dict[str, Any]] = []
        for r in frame_rows:
            d = dict(r)
            fid = d.get("frame_id")
            try:
                if not isinstance(fid, str) or not fid.strip() or _has_lone_surrogate(fid):
                    quarantine.write(
                        table="frames",
                        pk=fid,
                        reason="bad_type",
                        column="frame_id",
                        detail="frame_id must be a valid non-empty string",
                        row=d,
                    )
                    fc["quarantined"] += 1
                    continue
                pid = d.get("project_id") or "default"
                if pid not in migrated_projects:
                    quarantine.write(
                        table="frames",
                        pk=fid,
                        reason="orphan",
                        column="project_id",
                        detail=f"missing project_id: {pid!r}",
                        row=d,
                    )
                    fc["quarantined"] += 1
                    continue
                created = _parse_ts_ms(d.get("created_at"))
                updated = _parse_ts_ms(d.get("updated_at")) or created
                if created is None or updated is None:
                    quarantine.write(
                        table="frames",
                        pk=fid,
                        reason="bad_time",
                        column="created_at",
                        detail="invalid frame timestamp",
                        row=d,
                    )
                    fc["quarantined"] += 1
                    continue

                parent_id = d.get("parent_id")
                root_fid = d.get("root_frame_id") or fid
                fkind = d.get("kind") or "turn"
                is_root = parent_id is None or root_fid == fid
                is_delegate = fkind == "delegate"

                if not is_root and not is_delegate:
                    deferred_subframes.append(d)
                    continue

                sess_kind = "subagent" if is_delegate and not is_root else "chat"
                sess_parent: str | None = None
                if sess_kind == "subagent":
                    cand_parent = parent_id if parent_id in migrated_sessions else (
                        root_fid if root_fid in migrated_sessions else None
                    )
                    sess_parent = cand_parent

                raw_title = d.get("name") or d.get("task_summary") or ""
                if not isinstance(raw_title, str) or _has_lone_surrogate(raw_title):
                    quarantine.write(
                        table="frames",
                        pk=fid,
                        reason="bad_type",
                        column="name",
                        detail="frame title must be valid UTF-8 text",
                        row=d,
                    )
                    fc["quarantined"] += 1
                    continue
                title = raw_title

                def _ins_sess() -> None:
                    assert dst_conn is not None
                    dst_conn.execute(
                        "INSERT INTO session "
                        "(id, project_id, parent_id, fork_seq, kind, origin, readonly, title, "
                        " last_seq, created_at, updated_at) "
                        "VALUES (?, ?, ?, NULL, ?, 'v063', 0, ?, 0, ?, ?)",
                        (fid, pid, sess_parent, sess_kind, title, created, updated),
                    )

                if _row_savepoint("frames", fid, d, _ins_sess):
                    migrated_sessions.add(fid)
                    frame_to_session[fid] = fid
                    fc["migrated"] += 1
                else:
                    fc["quarantined"] += 1
            except (sqlite3.Error, ValueError, OverflowError, TypeError) as exc:
                quarantine.write(
                    table="frames",
                    pk=fid,
                    reason="bad_type",
                    column=None,
                    detail=str(exc),
                    row=d,
                )
                fc["quarantined"] += 1

        # Second pass: internal turn/fork sub-frames attach to parent (e.g. delegate) or root session
        for d in deferred_subframes:
            fid = d["frame_id"]
            parent_fid = d.get("parent_id")
            root_fid = d.get("root_frame_id")
            if isinstance(parent_fid, str) and parent_fid in frame_to_session:
                frame_to_session[fid] = frame_to_session[parent_fid]
                fc["dropped"] += 1
            elif isinstance(root_fid, str) and root_fid in migrated_sessions:
                frame_to_session[fid] = root_fid
                fc["dropped"] += 1
            else:
                quarantine.write(
                    table="frames",
                    pk=fid,
                    reason="orphan",
                    column="root_frame_id",
                    detail=f"missing root_frame_id: {root_fid!r}",
                    row=d,
                )
                fc["quarantined"] += 1

        def _resolve_session_id(frame_id: Any, root_frame_id: Any) -> str | None:
            """O17a P1 #32: resolve frame_id BEFORE root_frame_id so delegates stay intact."""
            if isinstance(frame_id, str) and frame_id in frame_to_session:
                return frame_to_session[frame_id]
            if isinstance(root_frame_id, str):
                if root_frame_id in frame_to_session:
                    return frame_to_session[root_frame_id]
                if root_frame_id in migrated_sessions:
                    return root_frame_id
            return None

        # ----------------------------------------------------- 3. timeline items
        # Collect normalized item tuples per session so seq is 1..N gapless.
        # Entry format: (sort_key, source_table, source_pk, row_dict, items_spec)
        # items_spec: list of (actor, kind, text, data_dict, blob_bytes_or_None)
        pending_items: dict[str, list[tuple[Any, str, str, dict[str, Any], list[tuple[str, str, str | None, dict[str, Any], bytes | None]]]]] = {}

        # 3a. messages
        msg_rows = src_conn.execute(
            "SELECT * FROM messages ORDER BY created_at, seq, message_id"
        ).fetchall()
        mc = _init_count("messages", len(msg_rows), "mapped")
        for r in msg_rows:
            d = dict(r)
            mid = d.get("message_id")
            try:
                sid = _resolve_session_id(d.get("frame_id"), d.get("root_frame_id"))
                if sid is None:
                    quarantine.write(
                        table="messages",
                        pk=mid,
                        reason="orphan",
                        column="root_frame_id",
                        detail=f"unknown session: frame_id={d.get('frame_id')!r}, root_frame_id={d.get('root_frame_id')!r}",
                        row=d,
                    )
                    mc["quarantined"] += 1
                    continue
                ts = _parse_ts_ms(d.get("created_at"))
                if ts is None:
                    quarantine.write(
                        table="messages",
                        pk=mid,
                        reason="bad_time",
                        column="created_at",
                        detail=f"invalid timestamp: {d.get('created_at')!r}",
                        row=d,
                    )
                    mc["quarantined"] += 1
                    continue
                meta_raw = d.get("metadata")
                meta_obj: Any = None
                if meta_raw is not None and meta_raw != "":
                    if not isinstance(meta_raw, str):
                        quarantine.write(
                            table="messages",
                            pk=mid,
                            reason="bad_type",
                            column="metadata",
                            detail="metadata must be JSON string or NULL",
                            row=d,
                        )
                        mc["quarantined"] += 1
                        continue
                    try:
                        meta_obj = json.loads(meta_raw)
                    except json.JSONDecodeError as exc:
                        quarantine.write(
                            table="messages",
                            pk=mid,
                            reason="bad_json",
                            column="metadata",
                            detail=str(exc),
                            row=d,
                        )
                        mc["quarantined"] += 1
                        continue

                role = str(d.get("role") or "").lower()
                if role == "user":
                    actor, kind = "user", "user_msg"
                elif role == "assistant":
                    actor, kind = "assistant", "assistant_msg"
                elif role in ("system", "reviewer"):
                    actor, kind = role, "note"
                else:
                    quarantine.write(
                        table="messages",
                        pk=mid,
                        reason="bad_type",
                        column="role",
                        detail=f"unsupported message role: {role!r}",
                        row=d,
                    )
                    mc["quarantined"] += 1
                    continue

                content = d.get("content")
                if content is not None and (
                    not isinstance(content, str) or _has_lone_surrogate(content)
                ):
                    quarantine.write(
                        table="messages",
                        pk=mid,
                        reason="bad_type",
                        column="content",
                        detail="message content must be valid UTF-8 text or NULL",
                        row=d,
                    )
                    mc["quarantined"] += 1
                    continue
                text = "" if content is None else content
                payload: dict[str, Any] = {
                    "kind": kind,
                    "source_table": "messages",
                    "old_id": mid,
                }
                if kind == "note":
                    payload["code"] = "v063_message"
                    payload["args"] = {"role": role}
                if d.get("branch_id") is not None:
                    payload["branch_id"] = d["branch_id"]
                if d.get("frame_id") is not None:
                    payload["old_frame_id"] = d["frame_id"]
                if d.get("seq") is not None:
                    payload["old_seq"] = d["seq"]
                if meta_obj is not None:
                    payload["legacy_metadata"] = meta_obj

                seq_val = int(d["seq"]) if isinstance(d.get("seq"), int) and not isinstance(d.get("seq"), bool) else 0
                pending_items.setdefault(sid, []).append(
                    ((ts, 0, seq_val, str(mid)), "messages", str(mid), d, [(actor, kind, text, payload, None)])
                )
            except (sqlite3.Error, ValueError, OverflowError, TypeError) as exc:
                quarantine.write(
                    table="messages",
                    pk=mid,
                    reason="bad_type",
                    column=None,
                    detail=str(exc),
                    row=d,
                )
                mc["quarantined"] += 1

        # 3b. execution_log -> readable code (+ code_result) items, run_id NULL
        cell_rows = src_conn.execute(
            "SELECT * FROM execution_log ORDER BY created_at, cell_seq, producing_cell_id"
        ).fetchall()
        ec = _init_count("execution_log", len(cell_rows), "mapped")
        for r in cell_rows:
            d = dict(r)
            cid = d.get("producing_cell_id")
            try:
                sid = _resolve_session_id(d.get("frame_id"), d.get("root_frame_id"))
                if sid is None:
                    quarantine.write(
                        table="execution_log",
                        pk=cid,
                        reason="orphan",
                        column="root_frame_id",
                        detail=f"unknown session for cell: frame_id={d.get('frame_id')!r}, root_frame_id={d.get('root_frame_id')!r}",
                        row=d,
                    )
                    ec["quarantined"] += 1
                    continue
                ts = _parse_ts_ms(d.get("created_at"))
                if ts is None:
                    quarantine.write(
                        table="execution_log",
                        pk=cid,
                        reason="bad_time",
                        column="created_at",
                        detail="invalid cell timestamp",
                        row=d,
                    )
                    ec["quarantined"] += 1
                    continue
                code = d.get("code")
                if not isinstance(code, str) or _has_lone_surrogate(code):
                    quarantine.write(
                        table="execution_log",
                        pk=cid,
                        reason="bad_type",
                        column="code",
                        detail="cell code must be valid UTF-8 text",
                        row=d,
                    )
                    ec["quarantined"] += 1
                    continue

                # Validate stdout/stderr/error types (e.g., BLOB stdout or lone surrogates)
                bad_stream_col: str | None = None
                for scol in ("stdout", "stderr", "error"):
                    sval = d.get(scol)
                    if sval is not None and (
                        not isinstance(sval, str) or _has_lone_surrogate(sval)
                    ):
                        bad_stream_col = scol
                        break
                if bad_stream_col is not None:
                    quarantine.write(
                        table="execution_log",
                        pk=cid,
                        reason="bad_type",
                        column=bad_stream_col,
                        detail=f"{bad_stream_col} must be valid UTF-8 text or NULL",
                        row=d,
                    )
                    ec["quarantined"] += 1
                    continue

                # Validate wall_s is finite when provided
                raw_wall_s = d.get("wall_s")
                wall_s_val: float | None = None
                wall_ms = 0
                if raw_wall_s is not None:
                    if isinstance(raw_wall_s, bool) or not isinstance(raw_wall_s, (int, float)):
                        quarantine.write(
                            table="execution_log",
                            pk=cid,
                            reason="bad_type",
                            column="wall_s",
                            detail=f"wall_s must be finite number: {raw_wall_s!r}",
                            row=d,
                        )
                        ec["quarantined"] += 1
                        continue
                    fwall = float(raw_wall_s)
                    if not math.isfinite(fwall):
                        quarantine.write(
                            table="execution_log",
                            pk=cid,
                            reason="bad_type",
                            column="wall_s",
                            detail=f"non-finite wall_s: {raw_wall_s!r}",
                            row=d,
                        )
                        ec["quarantined"] += 1
                        continue
                    wall_s_val = fwall
                    wall_ms = max(0, int(fwall * 1000))

                raw_lang = str(d.get("language") or "python").lower()
                lang = raw_lang if raw_lang in ("python", "r", "bash") else "python"
                code_bytes = code.encode("utf-8")
                code_sha = hashlib.sha256(code_bytes).hexdigest()

                stdout = d.get("stdout") or ""
                stderr = d.get("stderr") or ""
                err = d.get("error") or ""
                raw_status = str(d.get("status") or "ok").lower()
                if d.get("interrupted"):
                    res_status = "interrupted"
                elif raw_status in ("ok", "done", "success"):
                    res_status = "ok"
                elif raw_status in ("error", "failed"):
                    res_status = "error"
                else:
                    res_status = "error" if err else "ok"

                # Write ALL columns declared mapped in v063_plan.toml
                code_payload: dict[str, Any] = {
                    "kind": "code",
                    "source_table": "execution_log",
                    "old_cell_id": cid,
                    "lang": lang,
                    "code_sha256": code_sha,
                    "status": res_status,
                    "interrupted": bool(d.get("interrupted")),
                }
                if d.get("frame_id") is not None:
                    code_payload["old_frame_id"] = d["frame_id"]
                if d.get("project_id") is not None:
                    code_payload["project_id"] = d["project_id"]
                if d.get("cell_seq") is not None:
                    code_payload["cell_seq"] = d["cell_seq"]
                if d.get("cell_index") is not None:
                    code_payload["cell_index"] = d["cell_index"]
                if d.get("code_hash") is not None:
                    code_payload["old_code_hash"] = d["code_hash"]
                if wall_s_val is not None:
                    code_payload["wall_s"] = wall_s_val
                if raw_lang != lang:
                    code_payload["legacy_lang"] = raw_lang
                item_specs: list[tuple[str, str, str | None, dict[str, Any], bytes | None]] = [
                    ("assistant", "code", code, code_payload, code_bytes)
                ]

                if stdout or stderr or err:
                    parts = [p for p in (stdout, stderr, err) if p]
                    res_text = "\n".join(parts)
                    res_payload: dict[str, Any] = {
                        "kind": "code_result",
                        "source_table": "execution_log",
                        "old_cell_id": cid,
                        "status": res_status,
                        "ms": wall_ms,
                        "stdout": stdout,
                        "stderr": stderr,
                        "interrupted": bool(d.get("interrupted")),
                    }
                    if wall_s_val is not None:
                        res_payload["wall_s"] = wall_s_val
                    if err:
                        res_payload["error"] = str(err)
                    item_specs.append(("assistant", "code_result", res_text, res_payload, None))

                cseq = int(d["cell_seq"]) if isinstance(d.get("cell_seq"), int) and not isinstance(d.get("cell_seq"), bool) else 0
                pending_items.setdefault(sid, []).append(
                    ((ts, 1, cseq, str(cid)), "execution_log", str(cid), d, item_specs)
                )
            except (sqlite3.Error, ValueError, OverflowError, TypeError) as exc:
                quarantine.write(
                    table="execution_log",
                    pk=cid,
                    reason="bad_type",
                    column=None,
                    detail=str(exc),
                    row=d,
                )
                ec["quarantined"] += 1

        # 3c. frame_steps -> readable note items
        step_rows = src_conn.execute(
            "SELECT * FROM frame_steps ORDER BY created_at, seq, step_id"
        ).fetchall()
        fsc = _init_count("frame_steps", len(step_rows), "mapped")
        for r in step_rows:
            d = dict(r)
            step_id = d.get("step_id")
            try:
                fid = d.get("frame_id")
                sid = frame_to_session.get(fid) if isinstance(fid, str) else None
                if sid is None:
                    quarantine.write(
                        table="frame_steps",
                        pk=step_id,
                        reason="orphan",
                        column="frame_id",
                        detail=f"unknown frame_id: {fid!r}",
                        row=d,
                    )
                    fsc["quarantined"] += 1
                    continue
                ts = _parse_ts_ms(d.get("created_at"))
                if ts is None:
                    quarantine.write(
                        table="frame_steps",
                        pk=step_id,
                        reason="bad_time",
                        column="created_at",
                        detail="invalid step timestamp",
                        row=d,
                    )
                    fsc["quarantined"] += 1
                    continue
                parsed_io: dict[str, Any] = {}
                bad_col: str | None = None
                bad_err = ""
                for col in ("input", "output"):
                    raw_v = d.get(col)
                    if raw_v is not None and raw_v != "":
                        if not isinstance(raw_v, str):
                            bad_col, bad_err = col, f"{col} must be JSON text"
                            break
                        try:
                            parsed_io[col] = json.loads(raw_v)
                        except json.JSONDecodeError as exc:
                            bad_col, bad_err = col, str(exc)
                            break
                if bad_col is not None:
                    quarantine.write(
                        table="frame_steps",
                        pk=step_id,
                        reason="bad_json",
                        column=bad_col,
                        detail=bad_err,
                        row=d,
                    )
                    fsc["quarantined"] += 1
                    continue
                raw_step_text = d.get("summary") or d.get("title") or d.get("kind") or ""
                if not isinstance(raw_step_text, str) or _has_lone_surrogate(raw_step_text):
                    quarantine.write(
                        table="frame_steps",
                        pk=step_id,
                        reason="bad_type",
                        column="summary",
                        detail="step summary must be valid UTF-8 text",
                        row=d,
                    )
                    fsc["quarantined"] += 1
                    continue
                step_payload: dict[str, Any] = {
                    "kind": "note",
                    "source_table": "frame_steps",
                    "code": "v063_step",
                    "old_step_id": step_id,
                    "old_seq": d.get("seq"),
                    "legacy_step_kind": d.get("kind"),
                    "title": d.get("title"),
                    "status": d.get("status"),
                    "args": {
                        "old_step_id": step_id,
                        "old_seq": d.get("seq"),
                        "step_kind": d.get("kind"),
                        "title": d.get("title"),
                        "status": d.get("status"),
                        **parsed_io,
                    },
                }
                if "input" in parsed_io:
                    step_payload["input"] = parsed_io["input"]
                if "output" in parsed_io:
                    step_payload["output"] = parsed_io["output"]
                step_text = raw_step_text
                sseq = int(d["seq"]) if isinstance(d.get("seq"), int) and not isinstance(d.get("seq"), bool) else 0
                pending_items.setdefault(sid, []).append(
                    ((ts, 2, sseq, str(step_id)), "frame_steps", str(step_id), d, [("assistant", "note", step_text, step_payload, None)])
                )
            except (sqlite3.Error, ValueError, OverflowError, TypeError) as exc:
                quarantine.write(
                    table="frame_steps",
                    pk=step_id,
                    reason="bad_type",
                    column=None,
                    detail=str(exc),
                    row=d,
                )
                fsc["quarantined"] += 1

        # 3d. action_events -> tool_call / tool_result items
        ag_map: dict[str, str] = {
            r["group_id"]: r["root_frame_id"]
            for r in src_conn.execute("SELECT group_id, root_frame_id FROM action_groups").fetchall()
        }
        ae_rows = src_conn.execute(
            "SELECT * FROM action_events ORDER BY created_at, sequence, event_id"
        ).fetchall()
        aec = _init_count("action_events", len(ae_rows), "mapped")
        for r in ae_rows:
            d = dict(r)
            eid = d.get("event_id")
            try:
                gid = d.get("group_id")
                rfid = ag_map.get(gid) if isinstance(gid, str) else None
                sid = _resolve_session_id(rfid, rfid)
                if sid is None:
                    quarantine.write(
                        table="action_events",
                        pk=eid,
                        reason="orphan",
                        column="group_id",
                        detail=f"unknown action_group or session: {gid!r}",
                        row=d,
                    )
                    aec["quarantined"] += 1
                    continue
                ts = _parse_ts_ms(d.get("created_at"))
                if ts is None:
                    quarantine.write(
                        table="action_events",
                        pk=eid,
                        reason="bad_time",
                        column="created_at",
                        detail="invalid action_event timestamp",
                        row=d,
                    )
                    aec["quarantined"] += 1
                    continue
                args_obj: dict[str, Any] = {}
                raw_args_canon = d.get("canonical_arguments")
                if raw_args_canon is not None and raw_args_canon != "":
                    try:
                        loaded = json.loads(raw_args_canon)
                        args_obj = loaded if isinstance(loaded, dict) else {"value": loaded}
                    except (TypeError, json.JSONDecodeError) as exc:
                        quarantine.write(
                            table="action_events",
                            pk=eid,
                            reason="bad_json",
                            column="canonical_arguments",
                            detail=str(exc),
                            row=d,
                        )
                        aec["quarantined"] += 1
                        continue
                call_id = str(d.get("tool_call_id") or d.get("action_id") or eid)
                ev_type = str(d.get("type") or "")
                ev_type_low = ev_type.lower()
                raw_result = d.get("result")
                if raw_result is not None and (
                    not isinstance(raw_result, str) or _has_lone_surrogate(raw_result)
                ):
                    quarantine.write(
                        table="action_events",
                        pk=eid,
                        reason="bad_type",
                        column="result",
                        detail="action_event result must be valid UTF-8 text or NULL",
                        row=d,
                    )
                    aec["quarantined"] += 1
                    continue

                is_failed_type = any(
                    tok in ev_type_low
                    for tok in ("fail", "error", "denied", "timeout", "cancel")
                )
                ev_text: str | None
                if raw_result is not None or is_failed_type:
                    kind = "tool_result"
                    ev_status = "error" if is_failed_type else "ok"
                    if ev_status == "ok" and raw_result:
                        with contextlib.suppress(json.JSONDecodeError, ValueError):
                            parsed_res = json.loads(raw_result)
                            if isinstance(parsed_res, dict) and (
                                parsed_res.get("ok") is False
                                or str(parsed_res.get("status") or "").lower() in ("error", "failed")
                                or bool(parsed_res.get("error"))
                            ):
                                ev_status = "error"
                    res_str = "" if raw_result is None else raw_result
                    payload = {
                        "kind": "tool_result",
                        "source_table": "action_events",
                        "old_event_id": eid,
                        "call_id": call_id,
                        "status": ev_status,
                        "preview": res_str[:500],
                        "result": res_str,
                        "legacy_event_type": ev_type,
                    }
                    if args_obj:
                        payload["args"] = args_obj
                    ev_text = res_str
                else:
                    kind = "tool_call"
                    payload = {
                        "kind": "tool_call",
                        "source_table": "action_events",
                        "old_event_id": eid,
                        "call_id": call_id,
                        "name": ev_type or "tool",
                        "legacy_event_type": ev_type,
                        "args": args_obj,
                    }
                    ev_text = None

                # Write ALL remaining mapped columns from v063_plan.toml
                if d.get("sequence") is not None:
                    payload["old_sequence"] = d["sequence"]
                if d.get("action_id") is not None:
                    payload["action_id"] = d["action_id"]
                if d.get("raw_arguments") is not None:
                    payload["raw_args"] = d["raw_arguments"]

                aseq = int(d["sequence"]) if isinstance(d.get("sequence"), int) and not isinstance(d.get("sequence"), bool) else 0
                pending_items.setdefault(sid, []).append(
                    ((ts, 3, aseq, str(eid)), "action_events", str(eid), d, [("assistant", kind, ev_text, payload, None)])
                )
            except (sqlite3.Error, ValueError, OverflowError, TypeError) as exc:
                quarantine.write(
                    table="action_events",
                    pk=eid,
                    reason="bad_type",
                    column=None,
                    detail=str(exc),
                    row=d,
                )
                aec["quarantined"] += 1

        # 3e. compaction_archives -> compaction items
        comp_rows = src_conn.execute(
            "SELECT * FROM compaction_archives ORDER BY created_at, archive_id"
        ).fetchall()
        cc = _init_count("compaction_archives", len(comp_rows), "mapped")
        for r in comp_rows:
            d = dict(r)
            aid = d.get("archive_id")
            try:
                fid = d.get("frame_id")
                sid = frame_to_session.get(fid) if isinstance(fid, str) else None
                if sid is None:
                    quarantine.write(
                        table="compaction_archives",
                        pk=aid,
                        reason="orphan",
                        column="frame_id",
                        detail=f"unknown frame_id: {fid!r}",
                        row=d,
                    )
                    cc["quarantined"] += 1
                    continue
                ts = _parse_ts_ms(d.get("created_at"))
                if ts is None:
                    quarantine.write(
                        table="compaction_archives",
                        pk=aid,
                        reason="bad_time",
                        column="created_at",
                        detail="invalid compaction timestamp",
                        row=d,
                    )
                    cc["quarantined"] += 1
                    continue
                raw_summary = d.get("summary")
                if raw_summary is not None and (
                    not isinstance(raw_summary, str) or _has_lone_surrogate(raw_summary)
                ):
                    quarantine.write(
                        table="compaction_archives",
                        pk=aid,
                        reason="bad_type",
                        column="summary",
                        detail="compaction summary must be valid UTF-8 text",
                        row=d,
                    )
                    cc["quarantined"] += 1
                    continue
                comp_payload: dict[str, Any] = {
                    "kind": "compaction",
                    "source_table": "compaction_archives",
                    "old_archive_id": aid,
                    "through_seq": 0,
                    "keep_run_ids": [],
                    "n_messages": d.get("n_messages") or 0,
                }
                pending_items.setdefault(sid, []).append(
                    ((ts, 4, 0, str(aid)), "compaction_archives", str(aid), d, [("system", "compaction", str(raw_summary or ""), comp_payload, None)])
                )
            except (sqlite3.Error, ValueError, OverflowError, TypeError) as exc:
                quarantine.write(
                    table="compaction_archives",
                    pk=aid,
                    reason="bad_type",
                    column=None,
                    detail=str(exc),
                    row=d,
                )
                cc["quarantined"] += 1

        # Flush all pending items per session in deterministic batches (~500 rows/savepoint)
        # with per-row savepoint fallback only on batch failure, recording I8 message hashes.
        expected_msg_hashes: dict[str, str] = {}
        table_count_ref = {
            "messages": mc,
            "execution_log": ec,
            "frame_steps": fsc,
            "action_events": aec,
            "compaction_archives": cc,
        }

        for sid in sorted(pending_items):
            entries = sorted(pending_items[sid], key=lambda x: x[0])
            msg_hasher = hashlib.sha256()
            seq = 0
            for start in range(0, len(entries), eff_batch_size):
                chunk = entries[start : start + eff_batch_size]
                sp_counter += 1
                bsp = f"item_batch_{sp_counter}"
                dst_conn.execute(f"SAVEPOINT {bsp}")
                try:
                    batch_seq = seq
                    for sort_key, _src_tbl, _src_pk, _row_dict, specs in chunk:
                        item_ts = int(sort_key[0])
                        for actor, kind, text, payload, blob_bytes in specs:
                            batch_seq += 1
                            blob_sha: str | None = None
                            if blob_bytes is not None:
                                blob_sha = _put_blob_v1(dst_conn, blobs_dir, blob_bytes, item_ts)
                            dst_conn.execute(
                                "INSERT INTO item "
                                "(session_id, seq, turn_id, ts, actor, kind, text, data, run_id, blob_sha256) "
                                "VALUES (?, ?, NULL, ?, ?, ?, ?, ?, NULL, ?)",
                                (
                                    sid,
                                    batch_seq,
                                    item_ts,
                                    actor,
                                    kind,
                                    text,
                                    _dumps_strict_json(payload),
                                    blob_sha,
                                ),
                            )
                    dst_conn.execute(f"RELEASE SAVEPOINT {bsp}")
                except (sqlite3.Error, ValueError, OverflowError, TypeError):
                    with contextlib.suppress(sqlite3.Error):
                        dst_conn.execute(f"ROLLBACK TO SAVEPOINT {bsp}")
                    with contextlib.suppress(sqlite3.Error):
                        dst_conn.execute(f"RELEASE SAVEPOINT {bsp}")
                    # Fallback: per-row savepoint so only bad row(s) are quarantined
                    for sort_key, src_tbl, src_pk, row_dict, specs in chunk:
                        item_ts = int(sort_key[0])

                        def _ins_items(
                            _specs: list[tuple[str, str, str | None, dict[str, Any], bytes | None]] = specs,
                            _ts: int = item_ts,
                        ) -> None:
                            assert dst_conn is not None
                            cur_seq = seq
                            for actor, kind, text, payload, blob_bytes in _specs:
                                cur_seq += 1
                                blob_sha: str | None = None
                                if blob_bytes is not None:
                                    blob_sha = _put_blob_v1(dst_conn, blobs_dir, blob_bytes, _ts)
                                dst_conn.execute(
                                    "INSERT INTO item "
                                    "(session_id, seq, turn_id, ts, actor, kind, text, data, run_id, blob_sha256) "
                                    "VALUES (?, ?, NULL, ?, ?, ?, ?, ?, NULL, ?)",
                                    (
                                        sid,
                                        cur_seq,
                                        _ts,
                                        actor,
                                        kind,
                                        text,
                                        _dumps_strict_json(payload),
                                        blob_sha,
                                    ),
                                )

                        if _row_savepoint(src_tbl, src_pk, row_dict, _ins_items):
                            seq += len(specs)
                            table_count_ref[src_tbl]["migrated"] += 1
                            if src_tbl == "messages":
                                txt = "" if specs[0][2] is None else str(specs[0][2])
                                encoded = txt.encode("utf-8")
                                msg_hasher.update(f"{len(encoded)}:".encode("ascii"))
                                msg_hasher.update(encoded)
                                msg_hasher.update(b"\x00")
                        else:
                            table_count_ref[src_tbl]["quarantined"] += 1
                else:
                    seq = batch_seq
                    for _sort_key, src_tbl, _src_pk, _row_dict, specs in chunk:
                        table_count_ref[src_tbl]["migrated"] += 1
                        if src_tbl == "messages":
                            txt = "" if specs[0][2] is None else str(specs[0][2])
                            encoded = txt.encode("utf-8")
                            msg_hasher.update(f"{len(encoded)}:".encode("ascii"))
                            msg_hasher.update(encoded)
                            msg_hasher.update(b"\x00")
            expected_msg_hashes[sid] = msg_hasher.hexdigest()

        # Freeze all migrated v0.6.3 sessions as read-only (I11)
        dst_conn.execute("UPDATE session SET readonly = 1 WHERE origin = 'v063'")

        # ----------------------------------------------------- 4. artifacts
        art_rows = src_conn.execute(
            "SELECT * FROM artifacts ORDER BY created_at, artifact_id"
        ).fetchall()
        ac = _init_count("artifacts", len(art_rows), "mapped")
        migrated_artifacts: set[str] = set()
        seen_art_paths: set[tuple[str, str]] = set()

        for r in art_rows:
            d = dict(r)
            aid = d.get("artifact_id")
            try:
                if not isinstance(aid, str) or not aid.strip() or _has_lone_surrogate(aid):
                    quarantine.write(
                        table="artifacts",
                        pk=aid,
                        reason="bad_type",
                        column="artifact_id",
                        detail="artifact_id must be a valid non-empty string",
                        row=d,
                    )
                    ac["quarantined"] += 1
                    continue
                pid = d.get("project_id") or "default"
                if pid not in migrated_projects:
                    quarantine.write(
                        table="artifacts",
                        pk=aid,
                        reason="orphan",
                        column="project_id",
                        detail=f"missing project_id: {pid!r}",
                        row=d,
                    )
                    ac["quarantined"] += 1
                    continue
                created = _parse_ts_ms(d.get("created_at"))
                if created is None:
                    quarantine.write(
                        table="artifacts",
                        pk=aid,
                        reason="bad_time",
                        column="created_at",
                        detail="invalid artifact timestamp",
                        row=d,
                    )
                    ac["quarantined"] += 1
                    continue
                rel_path = _normalize_rel_path(d.get("filename"))
                if rel_path is None or _has_lone_surrogate(rel_path):
                    quarantine.write(
                        table="artifacts",
                        pk=aid,
                        reason="constraint",
                        column="filename",
                        detail=f"unsafe or empty artifact path: {d.get('filename')!r}",
                        row=d,
                    )
                    ac["quarantined"] += 1
                    continue
                if (pid, rel_path) in seen_art_paths:
                    quarantine.write(
                        table="artifacts",
                        pk=aid,
                        reason="duplicate",
                        column="filename",
                        detail=f"duplicate artifact path ({pid}, {rel_path})",
                        row=d,
                    )
                    ac["quarantined"] += 1
                    continue
                kind = _infer_artifact_kind(rel_path, d.get("content_type"))
                prio = d.get("priority")
                pinned = 1 if (isinstance(prio, (int, float)) and not isinstance(prio, bool) and prio > 0) else 0

                def _ins_art() -> None:
                    assert dst_conn is not None
                    dst_conn.execute(
                        "INSERT INTO artifact (id, project_id, path, kind, title, pinned, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (aid, pid, rel_path, kind, rel_path, pinned, created),
                    )

                if _row_savepoint("artifacts", aid, d, _ins_art):
                    migrated_artifacts.add(aid)
                    seen_art_paths.add((pid, rel_path))
                    ac["migrated"] += 1
                else:
                    ac["quarantined"] += 1
            except (sqlite3.Error, ValueError, OverflowError, TypeError) as exc:
                quarantine.write(
                    table="artifacts",
                    pk=aid,
                    reason="bad_type",
                    column=None,
                    detail=str(exc),
                    row=d,
                )
                ac["quarantined"] += 1

        # ----------------------------------------------------- 5. artifact_versions
        av_rows = src_conn.execute(
            "SELECT * FROM artifact_versions ORDER BY artifact_id, created_at, version_id"
        ).fetchall()
        avc = _init_count("artifact_versions", len(av_rows), "mapped")
        next_ver_no: dict[str, int] = {}

        for r in av_rows:
            d = dict(r)
            vid = d.get("version_id")
            try:
                aid = d.get("artifact_id")
                if not isinstance(aid, str) or aid not in migrated_artifacts:
                    quarantine.write(
                        table="artifact_versions",
                        pk=vid,
                        reason="orphan",
                        column="artifact_id",
                        detail=f"missing artifact_id: {aid!r}",
                        row=d,
                    )
                    avc["quarantined"] += 1
                    continue
                created = _parse_ts_ms(d.get("created_at"))
                if created is None:
                    quarantine.write(
                        table="artifact_versions",
                        pk=vid,
                        reason="bad_time",
                        column="created_at",
                        detail="invalid artifact_version timestamp",
                        row=d,
                    )
                    avc["quarantined"] += 1
                    continue
                src_file = _resolve_artifact_file(
                    src_dir, d.get("snapshot_path"), d.get("path")
                )
                if src_file is None:
                    quarantine.write(
                        table="artifact_versions",
                        pk=vid,
                        reason="blob_missing",
                        column="path",
                        detail=f"artifact file not found (path={d.get('path')!r}, snapshot={d.get('snapshot_path')!r})",
                        row=d,
                    )
                    avc["quarantined"] += 1
                    continue
                fsize = src_file.stat().st_size
                if fsize > MAX_BLOB_BYTES:
                    quarantine.write(
                        table="artifact_versions",
                        pk=vid,
                        reason="too_large",
                        column="size_bytes",
                        detail=f"blob size {fsize} exceeds cap {MAX_BLOB_BYTES}",
                        row=d,
                    )
                    avc["quarantined"] += 1
                    continue
                raw_bytes = src_file.read_bytes()
                actual_sha = hashlib.sha256(raw_bytes).hexdigest()
                expected_ck = d.get("checksum")
                if isinstance(expected_ck, str) and expected_ck.strip():
                    norm_ck = expected_ck.strip().lower()
                    if norm_ck.startswith("sha256:"):
                        norm_ck = norm_ck[7:]
                    if norm_ck != actual_sha:
                        quarantine.write(
                            table="artifact_versions",
                            pk=vid,
                            reason="blob_mismatch",
                            column="checksum",
                            detail=f"expected sha256 {norm_ck}, actual {actual_sha}",
                            row=d,
                        )
                        avc["quarantined"] += 1
                        continue

                meta_dict: dict[str, Any] = {}
                if d.get("filename"):
                    meta_dict["filename"] = d["filename"]
                if d.get("source"):
                    try:
                        meta_dict["source"] = json.loads(d["source"])
                    except (TypeError, json.JSONDecodeError):
                        meta_dict["source_raw"] = str(d["source"])

                vno = next_ver_no.get(aid, 0) + 1
                mime = str(d.get("content_type") or "application/octet-stream")

                def _ins_av() -> None:
                    assert dst_conn is not None
                    assert created is not None
                    bsha = _put_blob_v1(dst_conn, blobs_dir, raw_bytes, created)
                    dst_conn.execute(
                        "INSERT INTO artifact_version "
                        "(id, artifact_id, version_no, sha256, mime, run_id, meta, created_at) "
                        "VALUES (?, ?, ?, ?, ?, NULL, ?, ?)",
                        (
                            vid,
                            aid,
                            vno,
                            bsha,
                            mime,
                            _dumps_strict_json(meta_dict),
                            created,
                        ),
                    )

                if _row_savepoint("artifact_versions", vid, d, _ins_av):
                    next_ver_no[aid] = vno
                    avc["migrated"] += 1
                else:
                    avc["quarantined"] += 1
            except (sqlite3.Error, ValueError, OverflowError, TypeError) as exc:
                quarantine.write(
                    table="artifact_versions",
                    pk=vid,
                    reason="bad_type",
                    column=None,
                    detail=str(exc),
                    row=d,
                )
                avc["quarantined"] += 1

        # ----------------------------------------------------- 6. memories & notes
        mem_rows = src_conn.execute(
            "SELECT * FROM memories ORDER BY created_at, memory_id"
        ).fetchall()
        memc = _init_count("memories", len(mem_rows), "mapped")
        migrated_memory_ids: set[str] = set()

        for r in mem_rows:
            d = dict(r)
            mid = d.get("memory_id")
            try:
                if not isinstance(mid, str) or not mid.strip() or _has_lone_surrogate(mid):
                    quarantine.write(
                        table="memories",
                        pk=mid,
                        reason="bad_type",
                        column="memory_id",
                        detail="memory_id must be a valid non-empty string",
                        row=d,
                    )
                    memc["quarantined"] += 1
                    continue
                pid = d.get("project_id") or "default"
                if pid not in migrated_projects:
                    quarantine.write(
                        table="memories",
                        pk=mid,
                        reason="orphan",
                        column="project_id",
                        detail=f"missing project_id: {pid!r}",
                        row=d,
                    )
                    memc["quarantined"] += 1
                    continue
                created = _parse_ts_ms(d.get("created_at"))
                updated = _parse_ts_ms(d.get("updated_at")) or created
                if created is None or updated is None:
                    quarantine.write(
                        table="memories",
                        pk=mid,
                        reason="bad_time",
                        column="created_at",
                        detail="invalid memory timestamp",
                        row=d,
                    )
                    memc["quarantined"] += 1
                    continue
                raw_content = d.get("content")
                if raw_content is not None and (
                    not isinstance(raw_content, str) or _has_lone_surrogate(raw_content)
                ):
                    quarantine.write(
                        table="memories",
                        pk=mid,
                        reason="bad_type",
                        column="content",
                        detail="memory content must be valid UTF-8 text",
                        row=d,
                    )
                    memc["quarantined"] += 1
                    continue
                content = str(raw_content or "").strip()
                block = str(d.get("block") or "").strip()
                text = f"[{block}] {content}" if (block and block != "general" and content) else content
                if not text:
                    quarantine.write(
                        table="memories",
                        pk=mid,
                        reason="constraint",
                        column="content",
                        detail="empty memory content",
                        row=d,
                    )
                    memc["quarantined"] += 1
                    continue
                if len(text) > 4000:
                    quarantine.write(
                        table="memories",
                        pk=mid,
                        reason="too_large",
                        column="content",
                        detail=f"memory length {len(text)} exceeds 4000",
                        row=d,
                    )
                    memc["quarantined"] += 1
                    continue

                def _ins_mem() -> None:
                    assert dst_conn is not None
                    dst_conn.execute(
                        "INSERT INTO memory (id, project_id, text, source, created_at, updated_at) "
                        "VALUES (?, ?, ?, 'v063', ?, ?)",
                        (mid, pid, text, created, updated),
                    )

                if _row_savepoint("memories", mid, d, _ins_mem):
                    migrated_memory_ids.add(mid)
                    memc["migrated"] += 1
                else:
                    memc["quarantined"] += 1
            except (sqlite3.Error, ValueError, OverflowError, TypeError) as exc:
                quarantine.write(
                    table="memories",
                    pk=mid,
                    reason="bad_type",
                    column=None,
                    detail=str(exc),
                    row=d,
                )
                memc["quarantined"] += 1

        note_rows = src_conn.execute(
            "SELECT * FROM notes ORDER BY created_at, note_id"
        ).fetchall()
        nc = _init_count("notes", len(note_rows), "mapped")
        for r in note_rows:
            d = dict(r)
            nid = d.get("note_id")
            try:
                if not isinstance(nid, str) or not nid.strip() or _has_lone_surrogate(nid):
                    quarantine.write(
                        table="notes",
                        pk=nid,
                        reason="bad_type",
                        column="note_id",
                        detail="note_id must be a valid non-empty string",
                        row=d,
                    )
                    nc["quarantined"] += 1
                    continue
                pid = d.get("project_id") or "default"
                if pid not in migrated_projects:
                    quarantine.write(
                        table="notes",
                        pk=nid,
                        reason="orphan",
                        column="project_id",
                        detail=f"missing project_id: {pid!r}",
                        row=d,
                    )
                    nc["quarantined"] += 1
                    continue
                created = _parse_ts_ms(d.get("created_at"))
                if created is None:
                    quarantine.write(
                        table="notes",
                        pk=nid,
                        reason="bad_time",
                        column="created_at",
                        detail="invalid note timestamp",
                        row=d,
                    )
                    nc["quarantined"] += 1
                    continue
                if nid in migrated_memory_ids:
                    quarantine.write(
                        table="notes",
                        pk=nid,
                        reason="duplicate",
                        column="note_id",
                        detail=f"note_id collides with memory_id: {nid}",
                        row=d,
                    )
                    nc["quarantined"] += 1
                    continue
                raw_title = d.get("title")
                raw_body = d.get("body")
                for ncol, nval in (("title", raw_title), ("body", raw_body)):
                    if nval is not None and (
                        not isinstance(nval, str) or _has_lone_surrogate(nval)
                    ):
                        raise ValueError(f"note {ncol} must be valid UTF-8 text")
                title = str(raw_title or "").strip()
                body = str(raw_body or "").strip()
                text = f"{title}\n\n{body}" if (title and body) else (title or body)
                if not text:
                    quarantine.write(
                        table="notes",
                        pk=nid,
                        reason="constraint",
                        column="body",
                        detail="empty note",
                        row=d,
                    )
                    nc["quarantined"] += 1
                    continue
                if len(text) > 4000:
                    quarantine.write(
                        table="notes",
                        pk=nid,
                        reason="too_large",
                        column="body",
                        detail=f"note length {len(text)} exceeds 4000",
                        row=d,
                    )
                    nc["quarantined"] += 1
                    continue

                def _ins_note() -> None:
                    assert dst_conn is not None
                    dst_conn.execute(
                        "INSERT INTO memory (id, project_id, text, source, created_at, updated_at) "
                        "VALUES (?, ?, ?, 'v063', ?, ?)",
                        (nid, pid, text, created, created),
                    )

                if _row_savepoint("notes", nid, d, _ins_note):
                    migrated_memory_ids.add(nid)
                    nc["migrated"] += 1
                else:
                    nc["quarantined"] += 1
            except (sqlite3.Error, ValueError, OverflowError, TypeError) as exc:
                quarantine.write(
                    table="notes",
                    pk=nid,
                    reason="bad_type",
                    column=None,
                    detail=str(exc),
                    row=d,
                )
                nc["quarantined"] += 1

        # ----------------------------------------------------- 7. settings, connectors, endpoints
        # Record user_llm_keys provider names so user knows to re-enter them (I10)
        for uk in src_conn.execute(
            "SELECT user_id, provider FROM user_llm_keys ORDER BY user_id, provider"
        ).fetchall():
            omitted_secret_keys.append(f"user_llm_keys:{uk['provider']}")

        set_rows = src_conn.execute("SELECT * FROM settings ORDER BY key").fetchall()
        sc = _init_count("settings", len(set_rows), "mapped")
        for r in set_rows:
            d = dict(r)
            skey = d.get("key")
            try:
                if not isinstance(skey, str) or not skey or _has_lone_surrogate(skey):
                    quarantine.write(
                        table="settings",
                        pk=skey,
                        reason="bad_type",
                        column="key",
                        detail="setting key must be a valid non-empty string",
                        row=d,
                    )
                    sc["quarantined"] += 1
                    continue
                if secret_re.search(skey):
                    omitted_secret_keys.append(f"settings:{skey}")
                    sc["dropped"] += 1
                    continue
                allowed = skey in allow_exact or any(skey.startswith(p) for p in allow_prefixes)
                if not allowed:
                    sc["dropped"] += 1
                    continue
                updated = _parse_ts_ms(d.get("updated_at")) or det_ts
                raw_val = d.get("value")
                if skey == "osd.compute.runbooks":
                    try:
                        parsed_rb = json.loads(raw_val or "{}")
                    except (TypeError, json.JSONDecodeError) as exc:
                        quarantine.write(
                            table="settings",
                            pk=skey,
                            reason="bad_json",
                            column="value",
                            detail=str(exc),
                            row=d,
                        )
                        sc["quarantined"] += 1
                        continue
                    cleaned_rb = _strip_secrets_recursive(
                        parsed_rb, secret_re, "osd.compute.runbooks", omitted_secret_keys
                    )
                    if isinstance(cleaned_rb, dict):
                        for host_cfg in cleaned_rb.values():
                            if isinstance(host_cfg, dict):
                                host_cfg["enabled"] = False
                    json_val = _dumps_strict_json(cleaned_rb)
                else:
                    if raw_val is None:
                        json_val = "null"
                    elif isinstance(raw_val, str):
                        try:
                            parsed_v = json.loads(raw_val)
                            cleaned_v = _strip_secrets_recursive(
                                parsed_v, secret_re, f"settings.{skey}", omitted_secret_keys
                            )
                            json_val = _dumps_strict_json(cleaned_v)
                        except json.JSONDecodeError:
                            json_val = _dumps_strict_json(raw_val)
                    else:
                        json_val = _dumps_strict_json(raw_val)

                def _ins_set() -> None:
                    assert dst_conn is not None
                    dst_conn.execute(
                        "INSERT OR REPLACE INTO setting (key, value, updated_at) VALUES (?, ?, ?)",
                        (skey, json_val, updated),
                    )

                if _row_savepoint("settings", skey, d, _ins_set):
                    sc["migrated"] += 1
                else:
                    sc["quarantined"] += 1
            except (sqlite3.Error, ValueError, OverflowError, TypeError) as exc:
                quarantine.write(
                    table="settings",
                    pk=skey,
                    reason="bad_type",
                    column=None,
                    detail=str(exc),
                    row=d,
                )
                sc["quarantined"] += 1

        # connectors -> setting['mcp.servers'], disabled, env & arg secrets stripped
        conn_rows = src_conn.execute(
            "SELECT * FROM connectors ORDER BY connector_id"
        ).fetchall()
        connc = _init_count("connectors", len(conn_rows), "mapped")
        migrated_connectors: list[dict[str, Any]] = []
        max_conn_ts = det_ts
        for r in conn_rows:
            d = dict(r)
            cid = d.get("connector_id")
            try:
                if not isinstance(cid, str) or not cid or _has_lone_surrogate(cid):
                    quarantine.write(
                        table="connectors",
                        pk=cid,
                        reason="bad_type",
                        column="connector_id",
                        detail="connector_id must be a valid non-empty string",
                        row=d,
                    )
                    connc["quarantined"] += 1
                    continue
                env_raw = d.get("env")
                if isinstance(env_raw, str) and env_raw.strip():
                    try:
                        env_dict = json.loads(env_raw)
                        if isinstance(env_dict, dict):
                            for ek in sorted(env_dict):
                                omitted_secret_keys.append(f"connector:{cid}:env:{ek}")
                    except json.JSONDecodeError as exc:
                        quarantine.write(
                            table="connectors",
                            pk=cid,
                            reason="bad_json",
                            column="env",
                            detail=str(exc),
                            row=d,
                        )
                        connc["quarantined"] += 1
                        continue
                args_parsed: Any = []
                if isinstance(d.get("args"), str) and d["args"].strip():
                    try:
                        args_parsed = json.loads(d["args"])
                    except json.JSONDecodeError as exc:
                        quarantine.write(
                            table="connectors",
                            pk=cid,
                            reason="bad_json",
                            column="args",
                            detail=str(exc),
                            row=d,
                        )
                        connc["quarantined"] += 1
                        continue
                cmd_val: Any = d.get("command") or ""
                if isinstance(cmd_val, str) and cmd_val.strip().startswith("["):
                    with contextlib.suppress(json.JSONDecodeError):
                        cmd_val = json.loads(cmd_val)
                cmd_scrubbed = _scrub_args(
                    cmd_val, secret_re, f"connector:{cid}:command", omitted_secret_keys
                )
                args_scrubbed = _scrub_args(
                    args_parsed, secret_re, f"connector:{cid}", omitted_secret_keys
                )
                ts = _parse_ts_ms(d.get("updated_at")) or det_ts
                max_conn_ts = max(max_conn_ts, ts)
                migrated_connectors.append(
                    {
                        "id": cid,
                        "name": d.get("name") or cid,
                        "description": d.get("description") or "",
                        "command": cmd_scrubbed,
                        "args": args_scrubbed,
                        "enabled": False,
                    }
                )
                connc["migrated"] += 1
            except (sqlite3.Error, ValueError, OverflowError, TypeError) as exc:
                quarantine.write(
                    table="connectors",
                    pk=cid,
                    reason="bad_type",
                    column=None,
                    detail=str(exc),
                    row=d,
                )
                connc["quarantined"] += 1
        if migrated_connectors:
            dst_conn.execute(
                "INSERT OR REPLACE INTO setting (key, value, updated_at) VALUES (?, ?, ?)",
                (
                    "mcp.servers",
                    _dumps_strict_json(migrated_connectors),
                    max_conn_ts,
                ),
            )

        # managed_endpoints -> setting['compute.endpoints'], disabled, secrets scrubbed
        ep_rows = src_conn.execute(
            "SELECT * FROM managed_endpoints ORDER BY name"
        ).fetchall()
        epc = _init_count("managed_endpoints", len(ep_rows), "mapped")
        migrated_eps: list[dict[str, Any]] = []
        max_ep_ts = det_ts
        for r in ep_rows:
            d = dict(r)
            ename = d.get("name")
            try:
                if not isinstance(ename, str) or not ename or _has_lone_surrogate(ename):
                    quarantine.write(
                        table="managed_endpoints",
                        pk=ename,
                        reason="bad_type",
                        column="name",
                        detail="endpoint name must be a valid non-empty string",
                        row=d,
                    )
                    epc["quarantined"] += 1
                    continue
                if d.get("credential"):
                    omitted_secret_keys.append(f"managed_endpoint:{ename}:credential")
                url_val = d.get("url")
                if isinstance(url_val, str) and url_val:
                    url_val, url_ch = _scrub_url_credentials(url_val)
                    if url_ch:
                        omitted_secret_keys.append(f"managed_endpoint:{ename}:url_secret")
                start_script = _scrub_script(
                    d.get("start_script"),
                    secret_re,
                    f"managed_endpoint:{ename}:start_script_secret",
                    omitted_secret_keys,
                )
                stop_script = _scrub_script(
                    d.get("stop_script"),
                    secret_re,
                    f"managed_endpoint:{ename}:stop_script_secret",
                    omitted_secret_keys,
                )
                ts = _parse_ts_ms(d.get("updated_at")) or det_ts
                max_ep_ts = max(max_ep_ts, ts)
                migrated_eps.append(
                    {
                        "name": ename,
                        "url": url_val,
                        "skill": d.get("skill"),
                        "port": d.get("port"),
                        "start_script": start_script,
                        "stop_script": stop_script,
                        "live_route": d.get("live_route"),
                        "enabled": False,
                    }
                )
                epc["migrated"] += 1
            except (sqlite3.Error, ValueError, OverflowError, TypeError) as exc:
                quarantine.write(
                    table="managed_endpoints",
                    pk=ename,
                    reason="bad_type",
                    column=None,
                    detail=str(exc),
                    row=d,
                )
                epc["quarantined"] += 1
        if migrated_eps:
            dst_conn.execute(
                "INSERT OR REPLACE INTO setting (key, value, updated_at) VALUES (?, ?, ?)",
                (
                    "compute.endpoints",
                    _dumps_strict_json(migrated_eps),
                    max_ep_ts,
                ),
            )

        # ----------------------------------------------------- 8. Count rebuilt & kept_in_v06 tables
        for tbl in sorted(table_columns):
            if tbl in table_counts:
                continue
            spec = plan["tables"][tbl]
            total = int(src_conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
            table_counts[tbl] = {
                "status": spec["status"],
                "reason": spec.get("reason", ""),
                "source": total,
                "migrated": 0,
                "dropped": total,
                "quarantined": 0,
            }

        # Commit v1.partial transaction
        dst_conn.execute("COMMIT")

        # Optional test hook to simulate a mid-migration crash before promotion
        if _after_stage_hook is not None:
            _after_stage_hook(staging_dir)

        # Step 5: Verify invariants I1-I11
        invariants = _run_invariants(
            source_dir=src_dir,
            source_db=src_db_path,
            before_manifest=before_manifest,
            source_hashes_before=source_hashes,
            copy_verified=True,
            source_integrity_ok=True,
            plan_verified=True,
            table_counts=table_counts,
            dst_db=dst_conn,
            blobs_dir=blobs_dir,
            expected_msg_hashes=expected_msg_hashes,
            secret_re=secret_re,
            synthesized_default_project=synthesized_default_project,
            quarantine_count=quarantine.count,
        )

        # Checkpoint & close databases before removing staged copy and promoting
        if not rollback_journal:
            dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        dst_conn.close()
        dst_conn = None
        src_conn.close()
        src_conn = None
        quarantine.close()

        shutil.rmtree(src_copy_dir)

        exit_code = EXIT_QUARANTINED if quarantine.count > 0 else EXIT_OK
        receipt: dict[str, Any] = {
            "source_version": plan["meta"]["source_version"],
            "source_user_version": source_user_version,
            "source_schema_sha256": actual_schema_sha256,
            "expected_schema_sha256": expected_schema_sha256,
            "schema_matches_frozen": actual_schema_sha256 == expected_schema_sha256,
            "source_files_sha256": source_hashes,
            "synthesized_default_project": synthesized_default_project,
            "omitted_secret_keys": sorted(set(omitted_secret_keys)),
            "quarantined_total": quarantine.count,
            "exit_code": exit_code,
            "invariants": invariants,
            "tables": table_counts,
        }

        promote(staging_dir, final_dir, receipt)
        promoted = True

        final_quarantine = (
            final_dir / "quarantine.jsonl" if quarantine.count > 0 else None
        )
        return MigrationResult(
            exit_code=exit_code,
            target_dir=final_dir,
            db_path=final_dir / DEFAULT_TARGET_DB_NAME,
            quarantine_path=final_quarantine,
            receipt_path=final_dir / "migration.json",
            receipt=receipt,
        )
    finally:
        with contextlib.suppress(Exception):
            quarantine.close()
        if dst_conn is not None:
            with contextlib.suppress(Exception):
                if dst_conn.in_transaction:
                    dst_conn.execute("ROLLBACK")
                dst_conn.close()
        if src_conn is not None:
            with contextlib.suppress(Exception):
                src_conn.close()
        if not promoted and staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)


def verify_idempotence(
    source_db: str | os.PathLike[str],
    work_dir: str | os.PathLike[str],
    *,
    plan_path: pathlib.Path = DEFAULT_PLAN_PATH,
    ddl_path: pathlib.Path = DEFAULT_DDL_PATH,
) -> bool:
    """Verify I12: two independent migrations produce identical IDs and rows."""
    base = pathlib.Path(os.fspath(work_dir))
    r1 = migrate_v063(source_db, base / "run1", plan_path=plan_path, ddl_path=ddl_path)
    r2 = migrate_v063(source_db, base / "run2", plan_path=plan_path, ddl_path=ddl_path)
    assert r1.db_path is not None and r2.db_path is not None

    def _dump_rows(db_path: pathlib.Path) -> dict[str, list[tuple[Any, ...]]]:
        con = sqlite3.connect(db_path)
        try:
            tables = [
                r[0]
                for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'search%' "
                    "ORDER BY name"
                ).fetchall()
            ]
            out: dict[str, list[tuple[Any, ...]]] = {}
            for tbl in tables:
                cols = [c[1] for c in con.execute(f'PRAGMA table_info("{tbl}")').fetchall()]
                order_by = ", ".join(f'"{c}"' for c in cols)
                out[tbl] = con.execute(
                    f'SELECT * FROM "{tbl}" ORDER BY {order_by}'
                ).fetchall()
            return out
        finally:
            con.close()

    return (
        r1.exit_code == r2.exit_code
        and r1.receipt == r2.receipt
        and _dump_rows(r1.db_path) == _dump_rows(r2.db_path)
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Migrate an OpenSciDesk v0.6.3 database to a standalone v1.0 directory."
    )
    parser.add_argument("source_db", type=pathlib.Path, help="Path to v0.6.3 openai4s.db")
    parser.add_argument("target_dir", type=pathlib.Path, help="New v1.0 output directory")
    parser.add_argument(
        "--rollback-journal",
        action="store_true",
        help="Initialize v1 database in DELETE rollback-journal mode instead of WAL",
    )
    args = parser.parse_args(argv)
    try:
        res = migrate_v063(
            args.source_db,
            args.target_dir,
            rollback_journal=args.rollback_journal,
        )
    except Refuse as exc:
        print(f"migration refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except Exception as exc:
        print(f"migration failed: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    return res.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
