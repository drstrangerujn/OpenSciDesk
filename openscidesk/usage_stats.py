"""Transparent token and cost metering for single-user OpenSciDesk desktops.

This module keeps an additive, WAL-mode SQLite ledger beside the main store at
``<data_dir>/osd_usage.db`` so desktop token usage is visible without changing
``StoreDB`` migrations. When ``osd_usage.db`` has no events, summary routes fall
back to reading token and cost totals directly from the v1 ``turn`` table.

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
(``promptTokenCount``) plus ``cachedContentTokenCount``, and bills thinking
tokens (``thoughtsTokenCount``) as output outside ``candidatesTokenCount``.
Anthropic's ``input_tokens`` is the *uncached* remainder, so cache reads and
cache writes are both added back into the total input count.  Normalized usage
objects that carry ``cache_read`` as a subset of a complete ``input_tokens``
are taken as they are.

Cache writes are priced at the plain input rate, because the ledger has no
column for them.  Anthropic bills them at 1.25x (5 minutes) or 2x (1 hour), so
the estimate for a cache-writing Claude session is a lower bound.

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
_DAY_MS = 24 * 60 * 60 * 1000
#: Shift that keeps SQLite's truncating division a floor for any valid date.
_DAY_SHIFT = 1_000_000
_VALID_WINDOWS = ("day", "week", "month", "all")
_SCHEMA_LOCK = threading.Lock()

#: Configurable USD list prices per 1M tokens.  Rows are matched by
#: case-insensitive, longest-prefix model family; users can override any family
#: (or add a new one) through ``custom_pricing``.  A vendor's smaller, larger or
#: newer sibling (``gpt-5-pro``, ``gpt-5.2``, ``gemini-3-flash``) that has no row
#: of its own is *unpriced*, not billed at the family's rate.
DEFAULT_PRICE_TABLE_USD_PER_1M: dict[str, dict[str, float]] = {
    "gpt-5": {"input": 1.25, "cached_input": 0.125, "output": 10.0},
    "gpt-5-mini": {"input": 0.25, "cached_input": 0.025, "output": 2.0},
    "gpt-5-nano": {"input": 0.05, "cached_input": 0.005, "output": 0.40},
    "gpt-4o-mini": {"input": 0.15, "cached_input": 0.075, "output": 0.60},
    "gpt-4o": {"input": 2.50, "cached_input": 1.25, "output": 10.0},
    "claude-opus": {"input": 15.0, "cached_input": 1.50, "output": 75.0},
    "claude-opus-4": {"input": 15.0, "cached_input": 1.50, "output": 75.0},
    "claude-opus-4-1": {"input": 15.0, "cached_input": 1.50, "output": 75.0},
    "claude-opus-4-5": {"input": 5.0, "cached_input": 0.50, "output": 25.0},
    "claude-opus-4-6": {"input": 5.0, "cached_input": 0.50, "output": 25.0},
    "claude-opus-4-7": {"input": 5.0, "cached_input": 0.50, "output": 25.0},
    "claude-opus-4-8": {"input": 5.0, "cached_input": 0.50, "output": 25.0},
    "claude-opus-5": {"input": 5.0, "cached_input": 0.50, "output": 25.0},
    "claude-opus-5-5": {"input": 4.0, "cached_input": 0.20, "output": 20.0},
    "claude-opus-5-6": {"input": 4.0, "cached_input": 0.20, "output": 20.0},
    "claude-sonnet": {"input": 3.0, "cached_input": 0.30, "output": 15.0},
    "claude-sonnet-4": {"input": 3.0, "cached_input": 0.30, "output": 15.0},
    "claude-sonnet-4-5": {"input": 3.0, "cached_input": 0.30, "output": 15.0},
    "claude-sonnet-4-6": {"input": 3.0, "cached_input": 0.30, "output": 15.0},
    "claude-sonnet-5": {"input": 2.0, "cached_input": 0.20, "output": 10.0},
    "claude-sonnet-5-5": {"input": 2.0, "cached_input": 0.10, "output": 10.0},
    "claude-sonnet-5-6": {"input": 2.0, "cached_input": 0.10, "output": 10.0},
    "claude-haiku": {"input": 1.0, "cached_input": 0.10, "output": 5.0},
    "claude-haiku-4-5": {"input": 1.0, "cached_input": 0.10, "output": 5.0},
    # Prompts up to 100K tokens; longer prompts are billed at a higher tier.
    "claude-haiku-5-5": {"input": 0.10, "cached_input": 0.01, "output": 0.50},
    "claude-fable-5": {"input": 10.0, "cached_input": 1.0, "output": 50.0},
    "claude-fable-5-1": {"input": 10.0, "cached_input": 0.25, "output": 50.0},
    "claude-fable-5-2": {"input": 8.0, "cached_input": 0.20, "output": 40.0},
    "gemini-2.5-pro": {"input": 1.25, "cached_input": 0.31, "output": 10.0},
    "gemini-2.5-flash": {"input": 0.30, "cached_input": 0.075, "output": 2.50},
    "gemini-2.5-flash-lite": {"input": 0.10, "cached_input": 0.01, "output": 0.40},
    "gemini-3-pro": {"input": 2.0, "cached_input": 0.20, "output": 12.0},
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


# What may not follow a matched prefix, because it names a different product.
_SIBLING_VENDORS = ("gpt-", "claude-", "gemini-")
_SIBLING_TIER = re.compile(
    r"^(?:[.-][0-9.]+)?-(?:mini|nano|lite|flash|pro|max|codex|audio|realtime|image"
    r"|tts|transcribe|search|live|computer)(?=$|[-@.:])"
)
_SIBLING_VERSION = re.compile(r"^[.-][0-9]{1,2}(?=$|[-@.:])")

# Above any real count, and small enough that sums stay inside SQLite's int64.
_MAX_COUNT = 2**53 - 1
_MAX_TS_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z


def _as_count(value: Any) -> int:
    """Coerce a provider counter to a bounded non-negative int, never raising."""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return min(max(0, value), _MAX_COUNT)
    if isinstance(value, float):
        if not math.isfinite(value):
            return 0
        return min(max(0, int(value)), _MAX_COUNT)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0
        try:
            return min(max(0, int(text)), _MAX_COUNT)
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
        usage, ("output_tokens", "completion_tokens")
    ) or (
        _first_count(usage, ("candidatesTokenCount",))
        + _first_count(usage, ("thoughtsTokenCount",))
    )
    input_tokens = _first_count(
        usage, ("input_tokens", "prompt_tokens", "promptTokenCount")
    )
    cache_read = _first_count(usage, ("cache_read_input_tokens",))
    cached_tokens = cache_read or next(
        (
            value
            for value in (
                _nested_count(usage, "prompt_tokens_details", "cached_tokens"),
                _nested_count(usage, "input_tokens_details", "cached_tokens"),
                _first_count(usage, ("cached_tokens",)),
                _first_count(usage, ("cachedContentTokenCount",)),
                _first_count(usage, ("cache_read",)),
            )
            if value > 0
        ),
        0,
    )
    if "prompt_tokens" not in usage:
        # Anthropic's native input_tokens excludes both cache counters. Gateways
        # that relay them next to an OpenAI prompt_tokens already include them.
        input_tokens += cache_read + _first_count(
            usage, ("cache_creation_input_tokens",)
        )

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


def _model_candidates(model: str) -> tuple[str, ...]:
    name = model.strip().lower()
    candidates: list[str] = [name]
    tail = name.rsplit("/", 1)[-1].strip()
    if tail and tail not in candidates:
        candidates.append(tail)
    for candidate in list(candidates):
        canonical = _ANTHROPIC_LEGACY_FAMILY.sub(r"claude-\1", candidate)
        if canonical.startswith("claude-"):
            canonical = canonical.replace(".", "-")
        if canonical and canonical not in candidates:
            candidates.append(canonical)
    return tuple(candidates)


class _PriceBook:
    """Validated default + custom rates, with one lookup per distinct model."""

    def __init__(self, custom_pricing: Mapping[str, Any] | None) -> None:
        custom: dict[str, dict[str, float]] = {}
        if isinstance(custom_pricing, Mapping):
            for key, entry in custom_pricing.items():
                try:
                    normalized, rates = _validate_pricing_entry(key, entry)
                except ValueError:
                    continue
                custom[normalized] = rates
        self._custom = self._longest_first(custom)
        self._default = self._longest_first(DEFAULT_PRICE_TABLE_USD_PER_1M)
        self._found: dict[str, Mapping[str, float] | None] = {}

    @staticmethod
    def _longest_first(
        table: Mapping[str, Mapping[str, float]],
    ) -> list[tuple[str, Mapping[str, float]]]:
        return sorted(table.items(), key=lambda item: (-len(item[0]), item[0]))

    @staticmethod
    def _match(
        candidates: tuple[str, ...],
        table: list[tuple[str, Mapping[str, float]]],
        *siblings: re.Pattern[str],
    ) -> Mapping[str, float] | None:
        for candidate in candidates:
            for key, rates in table:
                if not candidate.startswith(key):
                    continue
                rest = candidate[len(key) :]
                if key.startswith(_SIBLING_VENDORS) and any(
                    pattern.match(rest) for pattern in siblings
                ):
                    continue
                return rates
        return None

    def rates(self, model: str | None) -> Mapping[str, float] | None:
        if not isinstance(model, str) or not model.strip():
            return None
        if model not in self._found:
            names = _model_candidates(model)
            # A user's family row covers that family's versions, and its other
            # tiers only when there is no default row for them.
            self._found[model] = (
                self._match(names, self._custom, _SIBLING_TIER)
                or self._match(names, self._default, _SIBLING_TIER, _SIBLING_VERSION)
                or self._match(names, self._custom)
            )
        return self._found[model]


def estimate_cost_usd(
    model: str | None,
    input_tokens: Any,
    cached_tokens: Any,
    output_tokens: Any,
    billing_mode: str = "api_key",
    custom_pricing: Mapping[str, Any] | _PriceBook | None = None,
) -> float | None:
    """Estimate USD cost for one call, or ``None`` when it cannot be priced.

    ``input_tokens`` is the total prompt count including cached tokens.  Any
    cached count above ``input_tokens`` is clamped before pricing.
    """
    mode = str(billing_mode or "api_key").strip().lower()
    if mode in _UNPRICED_BILLING_MODES:
        return None
    book = (
        custom_pricing
        if isinstance(custom_pricing, _PriceBook)
        else _PriceBook(custom_pricing)
    )
    rates = book.rates(model)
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
    book = _PriceBook(pricing)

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
            custom_pricing=book,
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


def _rounded_micro_usd(micro_usd: float) -> float:
    """One event's cost, rounded exactly as ``estimate_cost_usd`` rounds it.

    Returned in micro-dollars, where every realistic cost is an integer.
    """
    cost = round(micro_usd / 1_000_000, 6)
    return round(cost * 1_000_000) if cost < 1e9 else cost * 1_000_000


# ``micro`` is the unrounded cost of one event in micro-dollars, computed with
# the operations of ``estimate_cost_usd``. Only a cost next to a half needs
# Python's decimal rounding; anywhere else adding a half and truncating agrees.
# LIMIT -1 drops no row. It stops SQLite from merging the subquery into the
# outer query, which would compute ``micro`` again for each mention of it.
_ROLLUP_SQL = f"""
    SELECT group_id, day, COUNT(*), SUM(input_tokens), SUM(cached_tokens),
           SUM(clamped_cached), SUM(output_tokens), SUM(total_tokens),
           SUM(CASE
                 WHEN micro < 1e12
                  AND ABS(micro - CAST(micro AS INTEGER) - 0.5) > 0.001
                 THEN CAST(micro + 0.5 AS INTEGER)
                 WHEN micro IS NOT NULL THEN osd_rounded_micro_usd(micro)
               END)
    FROM (
        SELECT g.id AS group_id,
               (e.ts_ms + {_DAY_SHIFT * _DAY_MS}) / {_DAY_MS} AS day,
               e.input_tokens, e.cached_tokens, e.output_tokens, e.total_tokens,
               MIN(e.cached_tokens, e.input_tokens) AS clamped_cached,
               (MAX(e.input_tokens, 0)
                    - MAX(MIN(e.cached_tokens, e.input_tokens), 0)) * g.input_rate
                 + MAX(MIN(e.cached_tokens, e.input_tokens), 0) * g.cached_rate
                 + MAX(e.output_tokens, 0) * g.output_rate AS micro
        FROM osd_usage_events e CROSS JOIN temp.osd_usage_groups g
          ON g.model IS e.model AND g.role = e.role
         AND g.billing_mode = e.billing_mode
        WHERE {{where}}
        LIMIT -1
    )
    GROUP BY group_id, day
"""


class _Rollup:
    """Token and cost sums for one group of events."""

    __slots__ = (
        "events", "input", "cached", "clamped", "output", "total", "unpriced", "micro",
    )

    def __init__(self) -> None:
        self.events = self.input = self.cached = self.clamped = 0
        self.output = self.total = self.unpriced = 0
        self.micro: float | None = None

    def add(
        self,
        events: int,
        input_: int,
        cached: int,
        clamped: int,
        output: int,
        total: int,
        micro: float | None,
    ) -> None:
        self.events += events
        self.input += input_
        self.cached += cached
        self.clamped += clamped
        self.output += output
        self.total += total
        if micro is None:
            self.unpriced += total
        else:
            self.micro = (self.micro or 0) + micro

    def merge(self, other: "_Rollup") -> None:
        """Add a rollup whose events are all priced or all unpriced."""
        self.add(
            other.events,
            other.input,
            other.cached,
            other.clamped,
            other.output,
            other.total,
            other.micro,
        )

    def cost_usd(self) -> float | None:
        return None if self.micro is None else round(self.micro / 1_000_000, 6)

    def bucket(self) -> dict[str, Any]:
        return {
            "input_tokens": self.input,
            "cached_tokens": self.cached,
            "output_tokens": self.output,
            "total_tokens": self.total,
            "event_count": self.events,
            "estimated_cost_usd": self.cost_usd(),
            "unpriced_tokens": self.unpriced,
        }


def _summarize_events(
    conn: sqlite3.Connection,
    where: str,
    params: tuple[Any, ...],
    pricing: Mapping[str, Mapping[str, float]],
) -> dict[str, Any]:
    """The result of ``_summarize_rows`` for the events matching ``where``.

    A ledger has one row per LLM call but only a handful of models, so prices
    are looked up once per model and SQLite does the sums. Costs are summed as
    whole micro-dollars, which equals rounding a running total after each
    event. ``_summarize_rows`` stays as the reference that tests compare with.
    """
    book = _PriceBook(pricing)
    groups: list[tuple[Any, str, str]] = [
        tuple(row)
        for row in conn.execute(
            "SELECT DISTINCT model, role, billing_mode FROM osd_usage_events e"
            f" WHERE {where}",
            params,
        )
    ]
    group_rows = []
    for group_id, (model, role, billing_mode) in enumerate(groups):
        rates = None
        mode = str(billing_mode or "api_key").strip().lower()
        if mode not in _UNPRICED_BILLING_MODES:
            rates = book.rates(model)
        prices = [float(rates[field]) for field in _PRICING_FIELDS] if rates else [None] * 3
        group_rows.append((group_id, model, role, billing_mode, *prices))

    conn.create_function("osd_rounded_micro_usd", 1, _rounded_micro_usd)
    conn.execute(
        """
        CREATE TEMP TABLE IF NOT EXISTS osd_usage_groups (
            id INTEGER, model, role, billing_mode,
            input_rate REAL, cached_rate REAL, output_rate REAL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS temp.idx_osd_usage_groups ON osd_usage_groups("
        "model, role, billing_mode, id, input_rate, cached_rate, output_rate)"
    )
    conn.execute("DELETE FROM temp.osd_usage_groups")
    conn.executemany(
        "INSERT INTO temp.osd_usage_groups VALUES (?, ?, ?, ?, ?, ?, ?)", group_rows
    )
    rollups = conn.execute(_ROLLUP_SQL.format(where=where), params).fetchall()

    by_group = [_Rollup() for _ in groups]
    daily: dict[int, _Rollup] = {}
    for group_id, day, *sums in rollups:
        by_group[group_id].add(*sums)
        if day not in daily:
            daily[day] = _Rollup()
        daily[day].add(*sums)

    totals = _Rollup()
    by_model: dict[str, _Rollup] = {}
    by_role: dict[str, _Rollup] = {}
    by_billing_mode: dict[str, _Rollup] = {}
    for (model, role, billing_mode), rollup in zip(groups, by_group):
        totals.merge(rollup)
        by_model.setdefault(model or "unknown", _Rollup()).merge(rollup)
        by_role.setdefault(role or "author", _Rollup()).merge(rollup)
        by_billing_mode.setdefault(billing_mode or "api_key", _Rollup()).merge(rollup)

    return {
        "input_tokens": totals.input,
        "cached_tokens": totals.clamped,
        "output_tokens": totals.output,
        "total_tokens": totals.total,
        "event_count": totals.events,
        "by_model": {key: by_model[key].bucket() for key in sorted(by_model)},
        "by_role": {key: by_role[key].bucket() for key in sorted(by_role)},
        "by_billing_mode": {
            key: by_billing_mode[key].bucket() for key in sorted(by_billing_mode)
        },
        "estimated_cost_usd": totals.cost_usd(),
        "unpriced_tokens": totals.unpriced,
        "daily_series": [
            {
                "date": _utc_date((day - _DAY_SHIFT) * _DAY_MS),
                "input_tokens": rollup.input,
                "cached_tokens": rollup.clamped,
                "output_tokens": rollup.output,
                "total_tokens": rollup.total,
                "estimated_cost_usd": rollup.cost_usd(),
            }
            for day, rollup in sorted(daily.items())
        ],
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
            if not 0 <= event_ts <= _MAX_TS_MS:
                raise ValueError("ts_ms must be a millisecond timestamp")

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
            try:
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
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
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
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO osd_usage_settings (key, value_json) "
                    "VALUES (?, ?)",
                    (_CUSTOM_PRICING_KEY, payload),
                )
                conn.commit()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
        return dict(sorted(validated.items()))

    @staticmethod
    def _summary_locked(
        conn: sqlite3.Connection,
        where: str,
        params: tuple[Any, ...],
        pricing: Mapping[str, Mapping[str, float]],
    ) -> dict[str, Any]:
        # One read transaction, so a concurrent writer cannot add a new model
        # between finding the groups and summing them. It writes only to the
        # connection's private temp table, and rolling back discards that.
        conn.execute("BEGIN")
        try:
            return _summarize_events(conn, where, params, pricing)
        finally:
            conn.rollback()

    def session_summary(self, session_id: str) -> dict[str, Any]:
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id is required")
        with self._lock:
            conn = self._require_conn()
            pricing = self._load_custom_pricing_locked()
            summary = self._summary_locked(
                conn, "e.session_id = ?", (session_id,), pricing
            )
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
            if not 0 <= current_ms <= _MAX_TS_MS:
                raise ValueError("now_ms must be a millisecond timestamp")

        with self._lock:
            conn = self._require_conn()
            pricing = self._load_custom_pricing_locked()
            if window == "all":
                # Nearly every row qualifies. The unary plus keeps SQLite off
                # the ts_ms index, which would look up each row separately.
                where, params = "+e.ts_ms <= ?", (current_ms,)
            else:
                where = "e.ts_ms >= ? AND e.ts_ms <= ?"
                params = (current_ms - _WINDOW_MS[window], current_ms)
            summary = self._summary_locked(conn, where, params, pricing)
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


def _summarize_v1_turns(
    store: Any,
    *,
    session_id: str | None = None,
    window: str = "all",
    now_ms: int | None = None,
    pricing: Mapping[str, Mapping[str, float]] | None = None,
) -> dict[str, Any] | None:
    raw = getattr(store, "raw_store", store)
    fetchall = getattr(raw, "fetchall", None)
    if not callable(fetchall):
        return None
    current_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    clauses = ["(tokens_in > 0 OR tokens_out > 0 OR tokens_cache > 0)"]
    params: list[Any] = []
    if session_id is not None:
        clauses.append("session_id = ?")
        params.append(session_id)
    elif window != "all":
        clauses.append("started_at >= ? AND started_at <= ?")
        params.extend([current_ms - _WINDOW_MS[window], current_ms])
    where = " AND ".join(clauses)
    try:
        rows = fetchall(
            f"SELECT session_id, model, tokens_in, tokens_out, tokens_cache, cost_uusd, started_at FROM turn WHERE {where}",
            tuple(params),
        )
    except Exception:  # noqa: BLE001
        return None
    if not rows:
        return None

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
    book = _PriceBook(pricing or {})

    for row in rows:
        model = str(row["model"] or "unknown")
        inp = _as_count(row["tokens_in"])
        cached = min(_as_count(row["tokens_cache"]), inp)
        out = _as_count(row["tokens_out"])
        total = inp + out
        cost_uusd = _as_count(row["cost_uusd"])
        cost = (
            round(cost_uusd / 1_000_000.0, 6)
            if cost_uusd > 0
            else estimate_cost_usd(
                model, inp, cached, out, billing_mode="api_key", custom_pricing=book
            )
        )
        totals["input_tokens"] += inp
        totals["cached_tokens"] += cached
        totals["output_tokens"] += out
        totals["total_tokens"] += total
        totals["event_count"] += 1
        if cost is None:
            unpriced_tokens += total
        else:
            estimated_cost = round((estimated_cost or 0.0) + cost, 6)
        fake_row = {
            "input_tokens": inp,
            "cached_tokens": cached,
            "output_tokens": out,
            "total_tokens": total,
        }
        for table, key in (
            (by_model, model),
            (by_role, "author"),
            (by_billing_mode, "api_key"),
        ):
            _bucket_add(table.setdefault(key, _empty_bucket()), fake_row, cost)
        ts_val = int(row["started_at"] or 0)
        date_key = _utc_date(ts_val)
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
        day["input_tokens"] += inp
        day["cached_tokens"] += cached
        day["output_tokens"] += out
        day["total_tokens"] += total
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
        "daily_series": [daily[k] for k in sorted(daily)],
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
    """Dispatch ``/osd/usage/*`` metering routes."""
    del runner
    method = str(method or "").upper()
    if not isinstance(rest, str):
        return False
    routes = {
        ("GET", "/"),
        ("GET", "/summary"),
        ("GET", "/session"),
        ("GET", "/pricing"),
        ("PUT", "/pricing"),
    }
    if (method, rest) not in routes:
        return False

    try:
        with UsageTracker(_data_dir(cfg, store)) as tracker:
            if rest in ("/", "/summary"):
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
                summary = tracker.aggregate_summary(window=window)
                if summary.get("event_count", 0) == 0:
                    fallback = _summarize_v1_turns(
                        store,
                        window=window,
                        pricing=tracker.get_custom_pricing(),
                    )
                    if fallback is not None:
                        summary = {"window": window, **fallback}
                _json(handler, summary, 200)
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
                sid = raw_session.strip()
                get_frame = getattr(store, "get_frame", None) if store is not None else None
                if callable(get_frame) and get_frame(sid) is None:
                    _error(handler, "session not found", 404, "session_not_found")
                    return True
                summary = tracker.session_summary(sid)
                if summary.get("event_count", 0) == 0:
                    fallback = _summarize_v1_turns(
                        store,
                        session_id=sid,
                        pricing=tracker.get_custom_pricing(),
                    )
                    if fallback is not None:
                        summary = {"session_id": sid, **fallback}
                _json(handler, summary, 200)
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
