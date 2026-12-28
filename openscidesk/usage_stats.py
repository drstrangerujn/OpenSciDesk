"""Transparent token and cost metering for single-user OpenSciDesk desktops.

``openai4s.storage.governance.record_session_llm_usage`` intentionally skips
the team ``usage_ledger`` when a session has no team owner, which is every
session in single-user desktop mode.  This module keeps an additive, WAL-mode
SQLite ledger beside the main store at ``<data_dir>/osd_usage.db`` so desktop
token usage is visible without changing ``Store`` migrations or team policy.

Token normalization
-------------------
All providers are normalized to four non-negative integers:

``input_tokens``
    Total prompt tokens, *including* cached prompt tokens.
``cached_tokens``
    The cached subset of ``input_tokens``; always clamped to
    ``0 <= cached_tokens <= input_tokens``.
``output_tokens``
    Completion / candidate tokens.
``total_tokens``
    ``input_tokens + output_tokens``.

OpenAI reports total prompt tokens (``prompt_tokens`` / ``input_tokens``) plus
``prompt_tokens_details.cached_tokens`` or
``input_tokens_details.cached_tokens``.  Gemini reports total prompt tokens
(``promptTokenCount``) plus ``cachedContentTokenCount``.  Anthropic's
``input_tokens`` is the *uncached* remainder, so when
``cache_read_input_tokens`` is present it is added back into the total input
count.

Costs are only returned when both a known model family and a metered billing
mode are available.  Interactive subscription plans, local models and unknown
models return ``None`` rather than a fabricated dollar figure; their tokens are
reported separately as ``unpriced_tokens``.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

__all__ = [
    "DEFAULT_PRICE_TABLE_USD_PER_1M",
    "UsageTracker",
    "estimate_cost_usd",
    "extract_token_counts",
    "handle",
]

DB_FILENAME = "osd_usage.db"
_CUSTOM_PRICING_KEY = "custom_pricing"
_PRICING_FIELDS = ("input", "cached_input", "output")
_UNPRICED_BILLING_MODES = frozenset({"chatgpt_web", "local", "subscription"})
_WINDOW_MS = {
    "day": 24 * 60 * 60 * 1000,
    "week": 7 * 24 * 60 * 60 * 1000,
    "month": 30 * 24 * 60 * 60 * 1000,
}
_VALID_WINDOWS = ("day", "week", "month", "all")
_SCHEMA_LOCK = threading.Lock()

#: Configurable USD list prices per 1M tokens.  Rows are matched by
#: case-insensitive, longest-prefix model family; users can override any family
#: (or add a new one) through ``custom_pricing``.
DEFAULT_PRICE_TABLE_USD_PER_1M: dict[str, dict[str, float]] = {
    "gpt-5": {"input": 1.25, "cached_input": 0.125, "output": 10.0},
    "gpt-4o-mini": {"input": 0.15, "cached_input": 0.075, "output": 0.60},
    "gpt-4o": {"input": 2.50, "cached_input": 1.25, "output": 10.0},
    "claude-opus": {"input": 15.0, "cached_input": 1.50, "output": 75.0},
    "claude-sonnet": {"input": 3.0, "cached_input": 0.30, "output": 15.0},
    "claude-haiku": {"input": 1.0, "cached_input": 0.10, "output": 5.0},
    "gemini-2.5-pro": {"input": 1.25, "cached_input": 0.31, "output": 10.0},
    "gemini-2.5-flash": {"input": 0.30, "cached_input": 0.075, "output": 2.50},
    "gemini-3": {"input": 2.0, "cached_input": 0.20, "output": 12.0},
    "deepseek": {"input": 0.27, "cached_input": 0.07, "output": 1.10},
    "glm": {"input": 0.60, "cached_input": 0.11, "output": 2.20},
    "kimi": {"input": 0.60, "cached_input": 0.15, "output": 2.50},
}

# Legacy Anthropic names put the version before the family, e.g.
# ``claude-3-5-sonnet-20241022``.  Canonicalize that ordering so the family
# prefixes above still match.
_ANTHROPIC_LEGACY_FAMILY = re.compile(
    r"^claude(?:-[0-9]+(?:[.-][0-9]+)*)?-(opus|sonnet|haiku)(?=$|[-@.])"
)


def _as_count(value: Any) -> int:
    """Coerce a provider counter to a non-negative int, never raising."""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return 0
        return max(0, int(value))
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0
        try:
            return max(0, int(text))
        except (TypeError, ValueError, OverflowError):
            return 0
    return 0


def _present_number(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float)):
        return True
    if isinstance(value, str):
        return bool(value.strip())
    return False


def _first_count(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> int:
    for key in keys:
        if key not in mapping:
            continue
        value = mapping.get(key)
        if _present_number(value):
            return _as_count(value)
    return 0


def _nested_count(mapping: Mapping[str, Any], container: str, key: str) -> int:
    details = mapping.get(container)
    if not isinstance(details, Mapping):
        return 0
    value = details.get(key)
    return _as_count(value) if _present_number(value) else 0


def extract_token_counts(usage: Mapping[str, Any] | None) -> dict[str, int]:
    """Normalize OpenAI, Anthropic or Gemini token usage to four counters.

    Malformed inputs (``None``, non-mappings, booleans, negatives, non-finite
    floats, nested garbage) never raise and contribute zero.
    """
    if not isinstance(usage, Mapping):
        return {
            "input_tokens": 0,
            "cached_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
        }

    output_tokens = _first_count(
        usage, ("output_tokens", "completion_tokens", "candidatesTokenCount")
    )

    anthropic_cached = 0
    has_anthropic_cache = False
    if "cache_read_input_tokens" in usage and _present_number(
        usage.get("cache_read_input_tokens")
    ):
        anthropic_cached = _as_count(usage.get("cache_read_input_tokens"))
        has_anthropic_cache = True

    input_tokens = _first_count(
        usage, ("input_tokens", "prompt_tokens", "promptTokenCount")
    )

    if has_anthropic_cache:
        # Anthropic's input_tokens excludes cache reads; expose total input.
        input_tokens += anthropic_cached
        cached_tokens = anthropic_cached
    else:
        cached_candidates = (
            _nested_count(usage, "prompt_tokens_details", "cached_tokens"),
            _nested_count(usage, "input_tokens_details", "cached_tokens"),
            _as_count(usage.get("cached_tokens"))
            if _present_number(usage.get("cached_tokens"))
            else 0,
            _as_count(usage.get("cachedContentTokenCount"))
            if _present_number(usage.get("cachedContentTokenCount"))
            else 0,
        )
        cached_tokens = next((value for value in cached_candidates if value > 0), 0)

    cached_tokens = min(cached_tokens, input_tokens)
    return {
        "input_tokens": input_tokens,
        "cached_tokens": cached_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
    }


def _validate_pricing_entry(
    model_key: Any, entry: Any
) -> tuple[str, dict[str, float]]:
    if not isinstance(model_key, str) or not model_key.strip():
        raise ValueError("pricing keys must be non-empty model strings")
    if not isinstance(entry, Mapping):
        raise ValueError(f"pricing for {model_key!r} must be an object")
    rates: dict[str, float] = {}
    for field in _PRICING_FIELDS:
        if field not in entry:
            raise ValueError(f"pricing for {model_key!r} is missing {field!r}")
        value = entry[field]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                f"{field!r} for {model_key!r} must be a finite non-negative number"
            )
        number = float(value)
        if not math.isfinite(number) or number < 0:
            raise ValueError(
                f"{field!r} for {model_key!r} must be a finite non-negative number"
            )
        rates[field] = number
    return model_key.strip().lower(), rates


def _merged_pricing(
    custom_pricing: Mapping[str, Any] | None,
) -> dict[str, dict[str, float]]:
    table = {
        str(key).strip().lower(): {
            "input": float(rates["input"]),
            "cached_input": float(rates["cached_input"]),
            "output": float(rates["output"]),
        }
        for key, rates in DEFAULT_PRICE_TABLE_USD_PER_1M.items()
    }
    if isinstance(custom_pricing, Mapping):
        for key, entry in custom_pricing.items():
            try:
                normalized, rates = _validate_pricing_entry(key, entry)
            except ValueError:
                continue
            table[normalized] = rates
    return table


def _model_candidates(model: str) -> tuple[str, ...]:
    name = model.strip().lower()
    candidates: list[str] = [name]
    tail = name.rsplit("/", 1)[-1].strip()
    if tail and tail not in candidates:
        candidates.append(tail)
    for candidate in list(candidates):
        canonical = _ANTHROPIC_LEGACY_FAMILY.sub(r"claude-\1", candidate)
        if canonical and canonical not in candidates:
            candidates.append(canonical)
    return tuple(candidates)


def _match_pricing(
    model: str, table: Mapping[str, Mapping[str, float]]
) -> Mapping[str, float] | None:
    if not isinstance(model, str) or not model.strip():
        return None
    keys = sorted(table, key=lambda key: (-len(key), key))
    for candidate in _model_candidates(model):
        for key in keys:
            if candidate.startswith(key):
                return table[key]
    return None


def estimate_cost_usd(
    model: str | None,
    input_tokens: Any,
    cached_tokens: Any,
    output_tokens: Any,
    billing_mode: str = "api_key",
    custom_pricing: Mapping[str, Any] | None = None,
) -> float | None:
    """Estimate USD cost for one call, or ``None`` when it cannot be priced.

    ``input_tokens`` is the total prompt count including cached tokens.  Any
    cached count above ``input_tokens`` is clamped before pricing.
    """
    mode = str(billing_mode or "api_key").strip().lower()
    if mode in _UNPRICED_BILLING_MODES:
        return None
    if not isinstance(model, str) or not model.strip():
        return None
    rates = _match_pricing(model, _merged_pricing(custom_pricing))
    if rates is None:
        return None

    total_input = _as_count(input_tokens)
    cached = min(_as_count(cached_tokens), total_input)
    uncached = total_input - cached
    output = _as_count(output_tokens)
    total = (
        uncached * float(rates["input"])
        + cached * float(rates["cached_input"])
        + output * float(rates["output"])
    ) / 1_000_000
    return round(total, 6)


_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS osd_usage_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ms INTEGER NOT NULL,
        session_id TEXT,
        project_id TEXT,
        provider TEXT,
        model TEXT,
        role TEXT NOT NULL DEFAULT 'author',
        billing_mode TEXT NOT NULL DEFAULT 'api_key',
        input_tokens INTEGER NOT NULL DEFAULT 0,
        cached_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        total_tokens INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_osd_usage_events_ts
    ON osd_usage_events(ts_ms)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_osd_usage_events_session_ts
    ON osd_usage_events(session_id, ts_ms)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_osd_usage_events_model_ts
    ON osd_usage_events(model, ts_ms)
    """,
    """
    CREATE TABLE IF NOT EXISTS osd_usage_settings (
        key TEXT PRIMARY KEY,
        value_json TEXT NOT NULL
    )
    """,
)


def _opt_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _empty_bucket() -> dict[str, Any]:
    return {
        "input_tokens": 0,
        "cached_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "event_count": 0,
        "estimated_cost_usd": None,
        "unpriced_tokens": 0,
    }


def _bucket_add(
    bucket: dict[str, Any],
    row: Mapping[str, Any],
    cost: float | None,
) -> None:
    total = int(row["total_tokens"])
    bucket["input_tokens"] += int(row["input_tokens"])
    bucket["cached_tokens"] += int(row["cached_tokens"])
    bucket["output_tokens"] += int(row["output_tokens"])
    bucket["total_tokens"] += total
    bucket["event_count"] += 1
    if cost is None:
        bucket["unpriced_tokens"] += total
    else:
        previous = bucket["estimated_cost_usd"]
        bucket["estimated_cost_usd"] = round((previous or 0.0) + cost, 6)


def _utc_date(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime(
        "%Y-%m-%d"
    )


def _summarize_rows(
    rows: list[sqlite3.Row],
    pricing: Mapping[str, Mapping[str, float]],
) -> dict[str, Any]:
    totals = {
        "input_tokens": 0,
        "cached_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "event_count": 0,
    }
    by_model: dict[str, dict[str, Any]] = {}
    by_role: dict[str, dict[str, Any]] = {}
    by_billing_mode: dict[str, dict[str, Any]] = {}
    daily: dict[str, dict[str, Any]] = {}
    estimated_cost: float | None = None
    unpriced_tokens = 0

    for row in rows:
        model = row["model"] or "unknown"
        role = row["role"] or "author"
        billing_mode = row["billing_mode"] or "api_key"
        input_tokens = int(row["input_tokens"])
        cached_tokens = min(int(row["cached_tokens"]), input_tokens)
        output_tokens = int(row["output_tokens"])
        total_tokens = int(row["total_tokens"])
        cost = estimate_cost_usd(
            row["model"],
            input_tokens,
            cached_tokens,
            output_tokens,
            billing_mode=billing_mode,
            custom_pricing=pricing,
        )

        totals["input_tokens"] += input_tokens
        totals["cached_tokens"] += cached_tokens
        totals["output_tokens"] += output_tokens
        totals["total_tokens"] += total_tokens
        totals["event_count"] += 1

        if cost is None:
            unpriced_tokens += total_tokens
        else:
            estimated_cost = round((estimated_cost or 0.0) + cost, 6)

        for table, key in (
            (by_model, model),
            (by_role, role),
            (by_billing_mode, billing_mode),
        ):
            bucket = table.setdefault(key, _empty_bucket())
            _bucket_add(bucket, row, cost)

        date_key = _utc_date(int(row["ts_ms"]))
        day = daily.setdefault(
            date_key,
            {
                "date": date_key,
                "input_tokens": 0,
                "cached_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "estimated_cost_usd": None,
            },
        )
        day["input_tokens"] += input_tokens
        day["cached_tokens"] += cached_tokens
        day["output_tokens"] += output_tokens
        day["total_tokens"] += total_tokens
        if cost is not None:
            day["estimated_cost_usd"] = round(
                (day["estimated_cost_usd"] or 0.0) + cost, 6
            )

    return {
        **totals,
        "by_model": dict(sorted(by_model.items())),
        "by_role": dict(sorted(by_role.items())),
        "by_billing_mode": dict(sorted(by_billing_mode.items())),
        "estimated_cost_usd": estimated_cost,
        "unpriced_tokens": unpriced_tokens,
        "daily_series": [daily[key] for key in sorted(daily)],
    }


class UsageTracker:
    """Thread-safe owner of the additive ``osd_usage.db`` ledger."""

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / DB_FILENAME
        self._lock = threading.RLock()
        self._closed = False
        self._conn: sqlite3.Connection | None = sqlite3.connect(
            str(self.db_path), timeout=30.0, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_and_migrate()

    def _configure_and_migrate(self) -> None:
        with self._lock, _SCHEMA_LOCK:
            conn = self._require_conn()
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            for statement in _SCHEMA_STATEMENTS:
                conn.execute(statement)
            conn.commit()

    def _require_conn(self) -> sqlite3.Connection:
        if self._closed or self._conn is None:
            raise RuntimeError("usage tracker is closed")
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            self._closed = True

    def __enter__(self) -> "UsageTracker":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def record(
        self,
        *,
        session_id: str | None = None,
        project_id: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        role: str = "author",
        billing_mode: str = "api_key",
        usage: Mapping[str, Any] | None = None,
        input_tokens: Any = None,
        cached_tokens: Any = None,
        output_tokens: Any = None,
        ts_ms: Any = None,
    ) -> dict[str, Any]:
        normalized = extract_token_counts(usage)
        total_input = (
            normalized["input_tokens"]
            if input_tokens is None
            else _as_count(input_tokens)
        )
        total_cached = (
            normalized["cached_tokens"]
            if cached_tokens is None
            else _as_count(cached_tokens)
        )
        total_output = (
            normalized["output_tokens"]
            if output_tokens is None
            else _as_count(output_tokens)
        )
        total_cached = min(total_cached, total_input)
        total_tokens = total_input + total_output

        if ts_ms is None:
            event_ts = int(time.time() * 1000)
        else:
            if isinstance(ts_ms, bool):
                raise ValueError("ts_ms must be a millisecond timestamp")
            try:
                event_ts = int(ts_ms)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("ts_ms must be a millisecond timestamp") from exc

        clean_session = _opt_text(session_id)
        clean_project = _opt_text(project_id)
        clean_provider = _opt_text(provider)
        clean_model = _opt_text(model)
        clean_role = _opt_text(role) or "author"
        clean_billing = (_opt_text(billing_mode) or "api_key").lower()
        event = {
            "ts_ms": event_ts,
            "session_id": clean_session,
            "project_id": clean_project,
            "provider": clean_provider,
            "model": clean_model,
            "role": clean_role,
            "billing_mode": clean_billing,
            "input_tokens": total_input,
            "cached_tokens": total_cached,
            "output_tokens": total_output,
            "total_tokens": total_tokens,
        }
        if total_tokens == 0:
            return {"recorded": False, "id": None, **event}

        with self._lock:
            conn = self._require_conn()
            cursor = conn.execute(
                """
                INSERT INTO osd_usage_events (
                    ts_ms, session_id, project_id, provider, model, role,
                    billing_mode, input_tokens, cached_tokens, output_tokens,
                    total_tokens
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_ts,
                    clean_session,
                    clean_project,
                    clean_provider,
                    clean_model,
                    clean_role,
                    clean_billing,
                    total_input,
                    total_cached,
                    total_output,
                    total_tokens,
                ),
            )
            conn.commit()
            row_id = cursor.lastrowid
        return {"recorded": True, "id": row_id, **event}

    def _load_custom_pricing_locked(self) -> dict[str, dict[str, float]]:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT value_json FROM osd_usage_settings WHERE key = ?",
            (_CUSTOM_PRICING_KEY,),
        ).fetchone()
        if row is None:
            return {}
        try:
            raw = json.loads(row["value_json"])
        except (TypeError, ValueError):
            return {}
        if not isinstance(raw, Mapping):
            return {}
        pricing: dict[str, dict[str, float]] = {}
        for key, entry in raw.items():
            try:
                normalized, rates = _validate_pricing_entry(key, entry)
            except ValueError:
                continue
            pricing[normalized] = rates
        return dict(sorted(pricing.items()))

    def get_custom_pricing(self) -> dict[str, dict[str, float]]:
        with self._lock:
            return self._load_custom_pricing_locked()

    def set_custom_pricing(
        self, pricing_map: Mapping[str, Any]
    ) -> dict[str, dict[str, float]]:
        if not isinstance(pricing_map, Mapping):
            raise ValueError("pricing map must be an object keyed by model")
        validated: dict[str, dict[str, float]] = {}
        for key, entry in pricing_map.items():
            normalized, rates = _validate_pricing_entry(key, entry)
            validated[normalized] = rates
        payload = json.dumps(dict(sorted(validated.items())), sort_keys=True)
        with self._lock:
            conn = self._require_conn()
            conn.execute(
                "INSERT OR REPLACE INTO osd_usage_settings (key, value_json) "
                "VALUES (?, ?)",
                (_CUSTOM_PRICING_KEY, payload),
            )
            conn.commit()
        return dict(sorted(validated.items()))

    def session_summary(self, session_id: str) -> dict[str, Any]:
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id is required")
        with self._lock:
            conn = self._require_conn()
            pricing = self._load_custom_pricing_locked()
            rows = conn.execute(
                """
                SELECT ts_ms, model, role, billing_mode, input_tokens,
                       cached_tokens, output_tokens, total_tokens
                FROM osd_usage_events
                WHERE session_id = ?
                ORDER BY ts_ms, id
                """,
                (session_id,),
            ).fetchall()
        summary = _summarize_rows(rows, pricing)
        return {"session_id": session_id, **summary}

    def aggregate_summary(
        self, *, window: str = "month", now_ms: int | None = None
    ) -> dict[str, Any]:
        if not isinstance(window, str) or window not in _VALID_WINDOWS:
            raise ValueError("window must be one of: day, week, month, all")
        if now_ms is None:
            current_ms = int(time.time() * 1000)
        else:
            if isinstance(now_ms, bool):
                raise ValueError("now_ms must be a millisecond timestamp")
            try:
                current_ms = int(now_ms)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("now_ms must be a millisecond timestamp") from exc

        with self._lock:
            conn = self._require_conn()
            pricing = self._load_custom_pricing_locked()
            if window == "all":
                rows = conn.execute(
                    """
                    SELECT ts_ms, model, role, billing_mode, input_tokens,
                           cached_tokens, output_tokens, total_tokens
                    FROM osd_usage_events
                    WHERE ts_ms <= ?
                    ORDER BY ts_ms, id
                    """,
                    (current_ms,),
                ).fetchall()
            else:
                start_ms = current_ms - _WINDOW_MS[window]
                rows = conn.execute(
                    """
                    SELECT ts_ms, model, role, billing_mode, input_tokens,
                           cached_tokens, output_tokens, total_tokens
                    FROM osd_usage_events
                    WHERE ts_ms >= ? AND ts_ms <= ?
                    ORDER BY ts_ms, id
                    """,
                    (start_ms, current_ms),
                ).fetchall()
        summary = _summarize_rows(rows, pricing)
        return {"window": window, **summary}


def _json(handler: Any, payload: Any, status: int = 200) -> None:
    handler._json(payload, status)


def _error(
    handler: Any, message: str, status: int = 400, code: str = "invalid_request"
) -> None:
    _json(handler, {"error": str(message), "code": code}, status)


def _read_body(handler: Any) -> Any:
    reader = getattr(handler, "_body", None)
    if not callable(reader):
        return {}
    try:
        value = reader()
    except Exception:  # noqa: BLE001 — malformed request bodies are a 400
        return None
    if isinstance(value, (bytes, bytearray)):
        try:
            return json.loads(bytes(value).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _query_value(query: Any, key: str) -> Any:
    if not isinstance(query, Mapping):
        return None
    value = query.get(key)
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    return value


def _data_dir(cfg: Any, store: Any) -> Path:
    raw = getattr(cfg, "data_dir", None) if cfg is not None else None
    if raw is None and store is not None:
        db_path = getattr(store, "db_path", None)
        if db_path is not None:
            raw = Path(db_path).parent
    if raw is None:
        raw = Path.cwd() / ".openscidesk"
    return Path(raw)


def _pricing_payload(tracker: UsageTracker) -> dict[str, Any]:
    return {
        "default_pricing": {
            key: dict(rates)
            for key, rates in sorted(DEFAULT_PRICE_TABLE_USD_PER_1M.items())
        },
        "custom_pricing": tracker.get_custom_pricing(),
    }


def handle(
    handler: Any,
    method: str,
    rest: str,
    query: dict,
    cfg: Any,
    store: Any,
    runner: Any,
) -> bool:
    """Dispatch ``/osd/tokens`` (or similar) usage metering routes."""
    method = str(method or "").upper()
    if not isinstance(rest, str):
        return False
    routes = {
        ("GET", "/summary"),
        ("GET", "/session"),
        ("GET", "/pricing"),
        ("PUT", "/pricing"),
    }
    if (method, rest) not in routes:
        return False

    try:
        with UsageTracker(_data_dir(cfg, store)) as tracker:
            if rest == "/summary":
                raw_window = _query_value(query, "window")
                if raw_window is None or raw_window == "":
                    window = "month"
                elif isinstance(raw_window, str):
                    window = raw_window.strip().lower()
                else:
                    _error(
                        handler,
                        "window must be one of: day, week, month, all",
                        400,
                        "invalid_window",
                    )
                    return True
                if window not in _VALID_WINDOWS:
                    _error(
                        handler,
                        "window must be one of: day, week, month, all",
                        400,
                        "invalid_window",
                    )
                    return True
                _json(handler, tracker.aggregate_summary(window=window), 200)
                return True

            if rest == "/session":
                raw_session = _query_value(query, "session_id")
                if not isinstance(raw_session, str) or not raw_session.strip():
                    _error(
                        handler,
                        "session_id is required",
                        400,
                        "invalid_session_id",
                    )
                    return True
                _json(
                    handler,
                    tracker.session_summary(raw_session.strip()),
                    200,
                )
                return True

            if method == "GET":
                _json(handler, _pricing_payload(tracker), 200)
                return True

            # PUT /pricing
            body = _read_body(handler)
            if not isinstance(body, Mapping):
                _error(
                    handler,
                    "request body must be a JSON object",
                    400,
                    "invalid_pricing",
                )
                return True
            pricing_map: Any = body
            for wrapper_key in ("custom_pricing", "pricing"):
                if wrapper_key in body:
                    pricing_map = body[wrapper_key]
                    break
            tracker.set_custom_pricing(pricing_map)
            _json(handler, _pricing_payload(tracker), 200)
            return True
    except ValueError as exc:
        _error(handler, str(exc), 400, "invalid_request")
        return True
    except (sqlite3.Error, OSError, RuntimeError):
        _error(handler, "usage statistics unavailable", 500, "usage_unavailable")
        return True
