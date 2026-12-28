"""Tests for transparent desktop token and cost metering."""

from __future__ import annotations

import json
import math
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from openscidesk.usage_stats import (
    DEFAULT_PRICE_TABLE_USD_PER_1M,
    UsageTracker,
    estimate_cost_usd,
    extract_token_counts,
    handle,
)


def test_extract_openai_chat_completions_usage() -> None:
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 200,
        "total_tokens": 1200,
        "prompt_tokens_details": {"cached_tokens": 300},
    }
    assert extract_token_counts(usage) == {
        "input_tokens": 1000,
        "cached_tokens": 300,
        "output_tokens": 200,
        "total_tokens": 1200,
    }


def test_extract_openai_responses_usage() -> None:
    usage = {
        "input_tokens": 800,
        "output_tokens": 120,
        "input_tokens_details": {"cached_tokens": 250},
    }
    assert extract_token_counts(usage) == {
        "input_tokens": 800,
        "cached_tokens": 250,
        "output_tokens": 120,
        "total_tokens": 920,
    }


def test_extract_anthropic_usage_adds_cache_reads_to_total_input() -> None:
    usage = {
        "input_tokens": 500,
        "output_tokens": 100,
        "cache_read_input_tokens": 1500,
        "cache_creation_input_tokens": 400,
    }
    assert extract_token_counts(usage) == {
        "input_tokens": 2000,
        "cached_tokens": 1500,
        "output_tokens": 100,
        "total_tokens": 2100,
    }


def test_extract_anthropic_zero_cache_read_is_still_total_input() -> None:
    usage = {
        "input_tokens": 500,
        "output_tokens": 25,
        "cache_read_input_tokens": 0,
    }
    assert extract_token_counts(usage) == {
        "input_tokens": 500,
        "cached_tokens": 0,
        "output_tokens": 25,
        "total_tokens": 525,
    }


def test_extract_gemini_usage() -> None:
    usage = {
        "promptTokenCount": 800,
        "candidatesTokenCount": 50,
        "cachedContentTokenCount": 200,
        "totalTokenCount": 850,
    }
    assert extract_token_counts(usage) == {
        "input_tokens": 800,
        "cached_tokens": 200,
        "output_tokens": 50,
        "total_tokens": 850,
    }


def test_extract_clamps_cached_tokens_to_input_tokens() -> None:
    assert extract_token_counts(
        {
            "prompt_tokens": 100,
            "completion_tokens": 10,
            "prompt_tokens_details": {"cached_tokens": 500},
        }
    ) == {
        "input_tokens": 100,
        "cached_tokens": 100,
        "output_tokens": 10,
        "total_tokens": 110,
    }


@pytest.mark.parametrize(
    "usage",
    [
        None,
        [],
        "not-a-mapping",
        123,
        {},
        {"prompt_tokens": True, "completion_tokens": True},
        {"input_tokens": -50, "output_tokens": -10},
        {"input_tokens": float("nan"), "output_tokens": float("inf")},
        {"input_tokens": "abc", "output_tokens": {"bad": 1}},
        {"prompt_tokens": 100, "prompt_tokens_details": "malformed"},
        {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": "bad"}},
        {"cache_read_input_tokens": True, "input_tokens": 10},
        {"cache_read_input_tokens": -3, "input_tokens": 10, "output_tokens": 5},
    ],
)
def test_extract_malformed_usage_never_raises(usage) -> None:
    result = extract_token_counts(usage)
    assert set(result) == {
        "input_tokens",
        "cached_tokens",
        "output_tokens",
        "total_tokens",
    }
    assert all(isinstance(value, int) and value >= 0 for value in result.values())
    assert result["cached_tokens"] <= result["input_tokens"]
    assert result["total_tokens"] == result["input_tokens"] + result["output_tokens"]


def test_extract_bools_and_negatives_become_zero() -> None:
    assert extract_token_counts(
        {"prompt_tokens": True, "completion_tokens": -5, "cached_tokens": False}
    ) == {
        "input_tokens": 0,
        "cached_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
    }


def test_default_price_table_has_required_families() -> None:
    assert set(DEFAULT_PRICE_TABLE_USD_PER_1M) >= {
        "gpt-5",
        "gpt-4o-mini",
        "gpt-4o",
        "claude-opus",
        "claude-sonnet",
        "claude-haiku",
        "gemini-2.5-pro",
        "gemini-2.5-flash",
        "gemini-3",
        "deepseek",
        "glm",
        "kimi",
    }
    for rates in DEFAULT_PRICE_TABLE_USD_PER_1M.values():
        assert set(rates) == {"input", "cached_input", "output"}
        assert all(isinstance(value, float) and value >= 0 for value in rates.values())


def test_cost_uses_longest_prefix_case_insensitively() -> None:
    # gpt-4o-mini must beat the shorter gpt-4o prefix.
    assert estimate_cost_usd(
        "GPT-4o-MINI-2024-07-18", 1_000_000, 0, 0
    ) == pytest.approx(0.15)
    assert estimate_cost_usd("openai/GPT-4O-MINI", 1_000_000, 0, 0) == pytest.approx(
        0.15
    )
    assert estimate_cost_usd("gpt-4o-2024-11-20", 1_000_000, 0, 0) == pytest.approx(
        2.50
    )
    assert estimate_cost_usd(
        "claude-3-5-sonnet-20241022", 1_000_000, 0, 0
    ) == pytest.approx(3.0)
    assert estimate_cost_usd(
        "anthropic/claude-sonnet-4-5", 1_000_000, 0, 0
    ) == pytest.approx(3.0)
    assert estimate_cost_usd(
        "gemini-2.5-flash", 1_000_000, 0, 0
    ) == pytest.approx(0.30)
    assert estimate_cost_usd(
        "gemini-2.5-pro", 1_000_000, 0, 0
    ) == pytest.approx(1.25)


def test_cost_formula_counts_cached_discount_and_rounds() -> None:
    cost = estimate_cost_usd("gpt-4o-mini", 1_000_000, 400_000, 200_000)
    # uncached 0.6M * 0.15 + cached 0.4M * 0.075 + output 0.2M * 0.60
    assert cost == 0.24
    assert estimate_cost_usd("gpt-4o-mini", 10, 0, 3) == round(
        (10 * 0.15 + 3 * 0.60) / 1_000_000, 6
    )


@pytest.mark.parametrize("billing_mode", ["chatgpt_web", "local", "subscription"])
def test_cost_none_for_unpriced_billing_modes(billing_mode: str) -> None:
    assert (
        estimate_cost_usd(
            "gpt-4o-mini",
            1_000_000,
            0,
            500_000,
            billing_mode=billing_mode,
        )
        is None
    )


def test_cost_none_for_unknown_or_missing_model() -> None:
    assert estimate_cost_usd("totally-unknown-model", 1000, 0, 100) is None
    assert estimate_cost_usd(None, 1000, 0, 100) is None
    assert estimate_cost_usd("", 1000, 0, 100) is None
    assert estimate_cost_usd("gpt-4o-mini", 1000, 0, 100, billing_mode=None) is not None


def test_custom_pricing_overrides_default_and_adds_families() -> None:
    custom = {
        "gpt-4o-mini": {"input": 1.0, "cached_input": 0.5, "output": 2.0},
        "acme-research": {"input": 2.0, "cached_input": 1.0, "output": 4.0},
    }
    assert estimate_cost_usd(
        "gpt-4o-mini",
        1_000_000,
        200_000,
        500_000,
        custom_pricing=custom,
    ) == pytest.approx(1.9)
    assert estimate_cost_usd(
        "acme-research-1",
        2_000_000,
        0,
        1_000_000,
        custom_pricing=custom,
    ) == pytest.approx(8.0)
    # A malformed override is ignored when pricing a call, never raising.
    assert estimate_cost_usd(
        "gpt-4o-mini", 1_000_000, 0, 0, custom_pricing={"gpt-4o-mini": {"input": -1}}
    ) == pytest.approx(0.15)


def test_tracker_creates_wal_database_and_persists_across_reopen(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    with UsageTracker(data_dir) as tracker:
        result = tracker.record(
            session_id="sess-1",
            project_id="proj-1",
            provider="openai",
            model="gpt-4o-mini",
            usage={"prompt_tokens": 1000, "completion_tokens": 200},
            ts_ms=1_700_000_000_000,
        )
        assert result["recorded"] is True
        assert isinstance(result["id"], int)
        assert result["total_tokens"] == 1200
        assert tracker.db_path == data_dir / "osd_usage.db"
        assert tracker.db_path.is_file()

    conn = sqlite3.connect(data_dir / "osd_usage.db")
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        row = conn.execute(
            "SELECT project_id, provider FROM osd_usage_events LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    assert mode.lower() == "wal"
    assert row == ("proj-1", "openai")

    with UsageTracker(data_dir) as reopened:
        summary = reopened.session_summary("sess-1")
    assert summary["event_count"] == 1
    assert summary["input_tokens"] == 1000
    assert summary["output_tokens"] == 200


def test_record_skips_empty_and_zero_events(tmp_path: Path) -> None:
    with UsageTracker(tmp_path) as tracker:
        skipped_none = tracker.record(session_id="empty", usage=None)
        skipped_zero = tracker.record(
            session_id="empty", usage={"prompt_tokens": 0, "completion_tokens": 0}
        )
        skipped_bool = tracker.record(session_id="empty", input_tokens=True)
        recorded = tracker.record(
            session_id="empty",
            input_tokens=10,
            cached_tokens=99,
            output_tokens=5,
        )
        summary = tracker.session_summary("empty")

    assert skipped_none["recorded"] is False and skipped_none["id"] is None
    assert skipped_zero["recorded"] is False and skipped_zero["id"] is None
    assert skipped_bool["recorded"] is False and skipped_bool["id"] is None
    assert recorded["recorded"] is True
    assert recorded["cached_tokens"] == 10
    assert summary["event_count"] == 1
    assert summary["total_tokens"] == 15


def test_record_rejects_invalid_timestamp(tmp_path: Path) -> None:
    with UsageTracker(tmp_path) as tracker:
        with pytest.raises(ValueError):
            tracker.record(session_id="s", input_tokens=1, ts_ms=True)
        with pytest.raises(ValueError):
            tracker.record(session_id="s", input_tokens=1, ts_ms="not-a-time")


def test_session_summary_groups_models_roles_and_billing_modes(tmp_path: Path) -> None:
    with UsageTracker(tmp_path) as tracker:
        tracker.record(
            session_id="sess-1",
            project_id="p1",
            provider="openai",
            model="gpt-4o-mini",
            role="author",
            billing_mode="api_key",
            usage={
                "prompt_tokens": 1_000_000,
                "completion_tokens": 200_000,
                "prompt_tokens_details": {"cached_tokens": 400_000},
            },
        )
        tracker.record(
            session_id="sess-1",
            model="gpt-4o-mini",
            role="reviewer",
            billing_mode="api_key",
            input_tokens=500_000,
            cached_tokens=100_000,
            output_tokens=100_000,
        )
        tracker.record(
            session_id="sess-1",
            model="unknown-model",
            role="author",
            billing_mode="api_key",
            input_tokens=300_000,
            output_tokens=100_000,
        )
        tracker.record(
            session_id="sess-1",
            model="gpt-4o-mini",
            role="author",
            billing_mode="chatgpt_web",
            input_tokens=100_000,
            output_tokens=50_000,
        )
        tracker.record(
            session_id="sess-other",
            model="gpt-4o",
            input_tokens=9_999,
            output_tokens=1,
        )
        summary = tracker.session_summary("sess-1")

    assert summary["session_id"] == "sess-1"
    assert summary["input_tokens"] == 1_900_000
    assert summary["cached_tokens"] == 500_000
    assert summary["output_tokens"] == 450_000
    assert summary["total_tokens"] == 2_350_000
    assert summary["event_count"] == 4
    assert summary["estimated_cost_usd"] == pytest.approx(0.3675)
    assert summary["unpriced_tokens"] == 550_000

    assert summary["by_model"]["gpt-4o-mini"] == {
        "input_tokens": 1_600_000,
        "cached_tokens": 500_000,
        "output_tokens": 350_000,
        "total_tokens": 1_950_000,
        "event_count": 3,
        "estimated_cost_usd": pytest.approx(0.3675),
        "unpriced_tokens": 150_000,
    }
    assert summary["by_model"]["unknown-model"]["estimated_cost_usd"] is None
    assert summary["by_model"]["unknown-model"]["unpriced_tokens"] == 400_000

    assert summary["by_role"]["reviewer"] == {
        "input_tokens": 500_000,
        "cached_tokens": 100_000,
        "output_tokens": 100_000,
        "total_tokens": 600_000,
        "event_count": 1,
        "estimated_cost_usd": pytest.approx(0.1275),
        "unpriced_tokens": 0,
    }
    assert summary["by_role"]["author"]["event_count"] == 3
    assert summary["by_role"]["author"]["unpriced_tokens"] == 550_000
    assert summary["by_billing_mode"]["api_key"]["event_count"] == 3
    assert summary["by_billing_mode"]["chatgpt_web"]["estimated_cost_usd"] is None
    assert summary["by_billing_mode"]["chatgpt_web"]["unpriced_tokens"] == 150_000
    assert summary["daily_series"][0]["total_tokens"] == 2_350_000


def test_session_summary_empty_session(tmp_path: Path) -> None:
    with UsageTracker(tmp_path) as tracker:
        summary = tracker.session_summary("missing")
    assert summary == {
        "session_id": "missing",
        "input_tokens": 0,
        "cached_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "event_count": 0,
        "by_model": {},
        "by_role": {},
        "by_billing_mode": {},
        "estimated_cost_usd": None,
        "unpriced_tokens": 0,
        "daily_series": [],
    }
    with UsageTracker(tmp_path) as tracker:
        with pytest.raises(ValueError):
            tracker.session_summary("   ")


def test_concurrent_writes_are_thread_safe(tmp_path: Path) -> None:
    tracker = UsageTracker(tmp_path)
    barrier = threading.Barrier(8)
    base_ms = 1_700_000_000_000

    def worker(worker_id: int) -> None:
        barrier.wait()
        for index in range(25):
            tracker.record(
                session_id="concurrent",
                model="gpt-4o-mini",
                usage={"prompt_tokens": 100, "completion_tokens": 20},
                ts_ms=base_ms + worker_id * 100 + index,
            )

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(worker, worker_id) for worker_id in range(8)]
            for future in futures:
                future.result()
        summary = tracker.session_summary("concurrent")
    finally:
        tracker.close()

    assert summary["event_count"] == 200
    assert summary["input_tokens"] == 20_000
    assert summary["output_tokens"] == 4_000
    assert summary["total_tokens"] == 24_000
    assert summary["by_model"]["gpt-4o-mini"]["event_count"] == 200


def test_aggregate_summary_rolling_windows_and_daily_series(tmp_path: Path) -> None:
    now = datetime(2026, 3, 15, 12, 0, 0, tzinfo=timezone.utc)
    now_ms = int(now.timestamp() * 1000)

    def at(delta: timedelta) -> int:
        return int((now - delta).timestamp() * 1000)

    with UsageTracker(tmp_path) as tracker:
        # Inside day: 2026-03-15 UTC.
        tracker.record(
            session_id="s1",
            model="gpt-4o-mini",
            usage={"prompt_tokens": 1000, "completion_tokens": 100},
            cached_tokens=200,
            ts_ms=at(timedelta(hours=1)),
        )
        # Inside week: 3 days ago.
        tracker.record(
            session_id="s1",
            model="gpt-4o",
            input_tokens=2000,
            cached_tokens=0,
            output_tokens=500,
            ts_ms=at(timedelta(days=3)),
        )
        # Inside month: 15 days ago.
        tracker.record(
            session_id="s1",
            model="claude-sonnet-4-5",
            input_tokens=4000,
            cached_tokens=1000,
            output_tokens=300,
            ts_ms=at(timedelta(days=15)),
        )
        # Only in all: 120 days ago.
        tracker.record(
            session_id="s1",
            model="deepseek-chat",
            input_tokens=1000,
            cached_tokens=0,
            output_tokens=100,
            ts_ms=at(timedelta(days=120)),
        )
        # Future event beyond now_ms must not be included.
        tracker.record(
            session_id="s1",
            model="gpt-4o",
            input_tokens=999_999,
            output_tokens=1,
            ts_ms=now_ms + 1000,
        )

        day = tracker.aggregate_summary(window="day", now_ms=now_ms)
        week = tracker.aggregate_summary(window="week", now_ms=now_ms)
        month = tracker.aggregate_summary(window="month", now_ms=now_ms)
        everything = tracker.aggregate_summary(window="all", now_ms=now_ms)

        with pytest.raises(ValueError):
            tracker.aggregate_summary(window="year", now_ms=now_ms)
        with pytest.raises(ValueError):
            tracker.aggregate_summary(window="day", now_ms=True)

    assert day["window"] == "day"
    assert day["event_count"] == 1
    assert day["input_tokens"] == 1000
    assert day["cached_tokens"] == 200
    assert day["output_tokens"] == 100
    assert day["total_tokens"] == 1100
    assert day["estimated_cost_usd"] == pytest.approx(0.000195)

    assert week["event_count"] == 2
    assert week["input_tokens"] == 3000
    assert week["cached_tokens"] == 200
    assert week["output_tokens"] == 600
    assert week["total_tokens"] == 3600
    assert week["estimated_cost_usd"] == pytest.approx(0.010195)

    assert month["event_count"] == 3
    assert month["input_tokens"] == 7000
    assert month["cached_tokens"] == 1200
    assert month["output_tokens"] == 900
    assert month["total_tokens"] == 7900
    assert month["estimated_cost_usd"] == pytest.approx(0.023995)
    assert month["unpriced_tokens"] == 0

    assert everything["event_count"] == 4
    assert everything["input_tokens"] == 8000
    assert everything["cached_tokens"] == 1200
    assert everything["output_tokens"] == 1000
    assert everything["total_tokens"] == 9000
    assert everything["estimated_cost_usd"] == pytest.approx(0.024375)

    month_dates = [row["date"] for row in month["daily_series"]]
    assert month_dates == sorted(month_dates)
    assert month_dates == [
        (now - timedelta(days=15)).strftime("%Y-%m-%d"),
        (now - timedelta(days=3)).strftime("%Y-%m-%d"),
        now.strftime("%Y-%m-%d"),
    ]
    all_dates = [row["date"] for row in everything["daily_series"]]
    assert all_dates == sorted(all_dates)
    assert len(all_dates) == 4
    assert all_dates[0] == (now - timedelta(days=120)).strftime("%Y-%m-%d")
    for entry in everything["daily_series"]:
        assert set(entry) == {
            "date",
            "input_tokens",
            "cached_tokens",
            "output_tokens",
            "total_tokens",
            "estimated_cost_usd",
        }
    today_entry = everything["daily_series"][-1]
    assert today_entry["date"] == "2026-03-15"
    assert today_entry["estimated_cost_usd"] == pytest.approx(0.000195)


def test_unpriced_modes_and_unknown_models_accumulate_unpriced_tokens(
    tmp_path: Path,
) -> None:
    with UsageTracker(tmp_path) as tracker:
        for mode in ("chatgpt_web", "local", "subscription"):
            tracker.record(
                session_id="free",
                model="gpt-4o-mini",
                billing_mode=mode,
                input_tokens=100,
                output_tokens=50,
            )
        tracker.record(
            session_id="free",
            model="mystery-model",
            billing_mode="api_key",
            input_tokens=100,
            output_tokens=50,
        )
        unpriced = tracker.session_summary("free")

        tracker.record(
            session_id="free",
            model="gpt-4o-mini",
            billing_mode="api_key",
            input_tokens=1_000_000,
            output_tokens=0,
        )
        mixed = tracker.session_summary("free")

    assert unpriced["event_count"] == 4
    assert unpriced["estimated_cost_usd"] is None
    assert unpriced["unpriced_tokens"] == 600
    assert unpriced["by_billing_mode"]["local"]["estimated_cost_usd"] is None
    assert unpriced["by_model"]["mystery-model"]["unpriced_tokens"] == 150

    assert mixed["event_count"] == 5
    assert mixed["estimated_cost_usd"] == pytest.approx(0.15)
    assert mixed["unpriced_tokens"] == 600


def test_custom_pricing_roundtrip_and_summary_override(tmp_path: Path) -> None:
    with UsageTracker(tmp_path) as tracker:
        assert tracker.get_custom_pricing() == {}
        saved = tracker.set_custom_pricing(
            {
                "GPT-4o-MINI": {"input": 1.0, "cached_input": 0.5, "output": 2.0},
                "acme-research": {"input": 2.0, "cached_input": 1.0, "output": 4.0},
            }
        )
        assert saved == {
            "acme-research": {"input": 2.0, "cached_input": 1.0, "output": 4.0},
            "gpt-4o-mini": {"input": 1.0, "cached_input": 0.5, "output": 2.0},
        }
        assert tracker.get_custom_pricing() == saved

        tracker.record(
            session_id="custom",
            model="gpt-4o-mini",
            input_tokens=1_000_000,
            cached_tokens=200_000,
            output_tokens=500_000,
        )
        custom_summary = tracker.session_summary("custom")
        assert custom_summary["estimated_cost_usd"] == pytest.approx(1.9)

        cleared = tracker.set_custom_pricing({})
        assert cleared == {}
        default_summary = tracker.session_summary("custom")
        assert default_summary["estimated_cost_usd"] == pytest.approx(0.435)


@pytest.mark.parametrize(
    "pricing_map",
    [
        [("gpt-4o", {"input": 1, "cached_input": 1, "output": 1})],
        {"": {"input": 1, "cached_input": 1, "output": 1}},
        {123: {"input": 1, "cached_input": 1, "output": 1}},
        {"gpt-4o": "not-an-object"},
        {"gpt-4o": {"input": 1, "cached_input": 1}},
        {"gpt-4o": {"input": -1, "cached_input": 1, "output": 1}},
        {"gpt-4o": {"input": 1, "cached_input": -0.1, "output": 1}},
        {"gpt-4o": {"input": 1, "cached_input": 1, "output": -2}},
        {"gpt-4o": {"input": math.nan, "cached_input": 1, "output": 1}},
        {"gpt-4o": {"input": math.inf, "cached_input": 1, "output": 1}},
        {"gpt-4o": {"input": True, "cached_input": 1, "output": 1}},
        {"gpt-4o": {"input": "1.0", "cached_input": 1, "output": 1}},
    ],
)
def test_set_custom_pricing_validation_errors(tmp_path: Path, pricing_map) -> None:
    with UsageTracker(tmp_path) as tracker:
        valid = {"deepseek": {"input": 1.0, "cached_input": 0.5, "output": 2.0}}
        tracker.set_custom_pricing(valid)
        with pytest.raises(ValueError):
            tracker.set_custom_pricing(pricing_map)
        assert tracker.get_custom_pricing() == valid


_NO_BODY = object()


class _FakeHandler:
    def __init__(self, body=_NO_BODY) -> None:
        self._payload = {} if body is _NO_BODY else body
        self.responses: list[tuple[int, dict]] = []

    def _body(self):
        return self._payload

    def _json(self, payload: dict, status: int = 200) -> None:
        self.responses.append((status, payload))


def _route_cfg(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(data_dir=str(tmp_path / "data"))


def test_route_summary_session_and_pricing(tmp_path: Path) -> None:
    cfg = _route_cfg(tmp_path)
    with UsageTracker(cfg.data_dir) as tracker:
        tracker.record(
            session_id="route-session",
            model="gpt-4o-mini",
            usage={"prompt_tokens": 1000, "completion_tokens": 200},
        )

    handler = _FakeHandler()
    assert handle(handler, "GET", "/summary", {}, cfg, None, None) is True
    status, payload = handler.responses[-1]
    assert status == 200
    assert payload["window"] == "month"
    assert payload["event_count"] == 1
    assert payload["total_tokens"] == 1200
    assert "daily_series" in payload

    handler = _FakeHandler()
    assert (
        handle(handler, "GET", "/summary", {"window": ["week"]}, cfg, None, None)
        is True
    )
    assert handler.responses[-1][0] == 200
    assert handler.responses[-1][1]["window"] == "week"

    handler = _FakeHandler()
    assert handle(handler, "GET", "/summary", {"window": "all"}, cfg, None, None)
    assert handler.responses[-1][1]["window"] == "all"

    for bad_query in ({"window": "year"}, {"window": 3}, {"window": "   "}):
        handler = _FakeHandler()
        assert (
            handle(handler, "GET", "/summary", bad_query, cfg, None, None) is True
        )
        status, payload = handler.responses[-1]
        assert status == 400
        assert "error" in payload

    handler = _FakeHandler()
    assert (
        handle(
            handler,
            "GET",
            "/session",
            {"session_id": ["route-session"]},
            cfg,
            None,
            None,
        )
        is True
    )
    status, payload = handler.responses[-1]
    assert status == 200
    assert payload["session_id"] == "route-session"
    assert payload["event_count"] == 1
    assert payload["estimated_cost_usd"] is not None

    for bad_query in ({}, {"session_id": [""]}, {"session_id": [123]}):
        handler = _FakeHandler()
        assert (
            handle(handler, "GET", "/session", bad_query, cfg, None, None) is True
        )
        status, payload = handler.responses[-1]
        assert status == 400
        assert "error" in payload

    handler = _FakeHandler()
    assert handle(handler, "GET", "/pricing", {}, cfg, None, None) is True
    status, payload = handler.responses[-1]
    assert status == 200
    assert payload["custom_pricing"] == {}
    assert "gpt-4o-mini" in payload["default_pricing"]

    handler = _FakeHandler(
        body={
            "custom_pricing": {
                "gpt-4o-mini": {"input": 1, "cached_input": 0.5, "output": 2}
            }
        }
    )
    assert handle(handler, "PUT", "/pricing", {}, cfg, None, None) is True
    status, payload = handler.responses[-1]
    assert status == 200
    assert payload["custom_pricing"] == {
        "gpt-4o-mini": {"input": 1.0, "cached_input": 0.5, "output": 2.0}
    }

    handler = _FakeHandler(
        body=json.dumps(
            {"deepseek": {"input": 0.5, "cached_input": 0.1, "output": 1.0}}
        ).encode("utf-8")
    )
    assert handle(handler, "PUT", "/pricing", {}, cfg, None, None) is True
    status, payload = handler.responses[-1]
    assert status == 200
    assert payload["custom_pricing"] == {
        "deepseek": {"input": 0.5, "cached_input": 0.1, "output": 1.0}
    }

    handler = _FakeHandler()
    assert handle(handler, "GET", "/pricing", {}, cfg, None, None) is True
    assert handler.responses[-1][1]["custom_pricing"]["deepseek"]["input"] == 0.5


@pytest.mark.parametrize(
    "body",
    [
        {"gpt-4o": {"input": -1, "cached_input": 0, "output": 1}},
        {"gpt-4o": {"input": 1, "cached_input": 0}},
        {"gpt-4o": "bad"},
        {"custom_pricing": "bad"},
        [1, 2, 3],
        None,
        b"not-json",
        b"[1, 2]",
    ],
)
def test_route_put_pricing_rejects_invalid_payload(tmp_path: Path, body) -> None:
    cfg = _route_cfg(tmp_path)
    handler = _FakeHandler(body=body)
    assert handle(handler, "PUT", "/pricing", {}, cfg, None, None) is True
    status, payload = handler.responses[-1]
    assert status == 400
    assert "error" in payload


def test_route_unmatched_method_or_path_returns_false(tmp_path: Path) -> None:
    cfg = _route_cfg(tmp_path)
    for method, rest in (
        ("POST", "/summary"),
        ("DELETE", "/session"),
        ("POST", "/pricing"),
        ("GET", "/unknown"),
        ("GET", "/sessions"),
    ):
        handler = _FakeHandler()
        assert handle(handler, method, rest, {}, cfg, None, None) is False
        assert handler.responses == []
