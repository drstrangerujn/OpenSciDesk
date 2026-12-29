"""The SQLite rollup returns what the per-row reference summary returns."""

from __future__ import annotations

import json
import random
import threading
from pathlib import Path

import pytest

from openscidesk import usage_stats
from openscidesk.usage_stats import UsageTracker

NOW = 1_790_000_000_000
DAY = 86_400_000
MODELS = [
    None, "", "  ", "gpt-5", "GPT-5-mini", "claude-3-5-sonnet-20241022",
    "claude-opus-4", "openai/gpt-4o", "x/deepseek", "odd'\"name", "local-x",
]
BILLING = ["api_key", "api_key", "", "Local", " subscription ", "chatgpt_web", "other"]


def _insert(tracker: UsageTracker, rows: list[tuple]) -> None:
    conn = tracker._require_conn()
    conn.executemany(
        "INSERT INTO osd_usage_events (ts_ms, session_id, model, role, billing_mode,"
        " input_tokens, cached_tokens, output_tokens, total_tokens)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()


def _random_rows(rng: random.Random, count: int) -> list[tuple]:
    rows = []
    for _ in range(count):
        inp = rng.randint(0, 90_000)
        cached = rng.choice([0, inp // 3, inp, inp + 5])
        out = rng.randint(0, 4_000)
        ts = NOW - rng.choice(
            [0, -1, DAY, DAY - 1, DAY + 1, 30 * DAY, NOW + 1, rng.randint(0, 400 * DAY)]
        )
        rows.append(
            (
                ts, rng.choice(["a", "b", None]), rng.choice(MODELS),
                rng.choice(["author", "reviewer", ""]), rng.choice(BILLING),
                inp, cached, out, inp + out,
            )
        )
    return rows


def _reference(tracker: UsageTracker, where: str, params: tuple) -> dict:
    conn = tracker._require_conn()
    rows = conn.execute(
        f"SELECT * FROM osd_usage_events WHERE {where} ORDER BY ts_ms, id", params
    ).fetchall()
    return usage_stats._summarize_rows(rows, tracker.get_custom_pricing())


@pytest.mark.parametrize("seed", range(12))
def test_summaries_equal_the_per_row_reference(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    with UsageTracker(tmp_path) as tracker:
        _insert(tracker, _random_rows(rng, rng.randint(0, 400)))
        if seed % 2:
            tracker.set_custom_pricing(
                {
                    "local": {"input": 0.1, "cached_input": rng.random(), "output": 1e-7},
                    "gpt-5": {"input": 2.5, "cached_input": 0.0625, "output": 0},
                }
            )
        for window in ("day", "week", "month", "all"):
            start = NOW - usage_stats._WINDOW_MS.get(window, 10 * NOW)
            expected = {
                "window": window,
                **_reference(tracker, "ts_ms >= ? AND ts_ms <= ?", (start, NOW)),
            }
            actual = tracker.aggregate_summary(window=window, now_ms=NOW)
            # Serialized, so key order and int-versus-float must agree as well.
            assert json.dumps(actual) == json.dumps(expected)
        for session in ("a", "missing"):
            expected = {
                "session_id": session,
                **_reference(tracker, "session_id = ?", (session,)),
            }
            assert json.dumps(tracker.session_summary(session)) == json.dumps(expected)


def test_each_cost_keeps_its_own_rounding(tmp_path: Path) -> None:
    # 0.5 micro-dollars each: rounding a sum instead of each event would differ.
    with UsageTracker(tmp_path) as tracker:
        tracker.set_custom_pricing(
            {"half": {"input": 0.5, "cached_input": 0.5, "output": 0.5}}
        )
        _insert(
            tracker,
            [(NOW, "s", "half", "author", "api_key", n, 0, 0, n) for n in range(1, 200)],
        )
        expected = _reference(tracker, "1 = 1", ())
        actual = tracker.session_summary("s")
        assert actual["estimated_cost_usd"] == expected["estimated_cost_usd"]


def test_price_lookup_does_not_grow_with_the_ledger(tmp_path: Path, monkeypatch) -> None:
    calls = []
    real = usage_stats._PriceBook.rates
    monkeypatch.setattr(
        usage_stats._PriceBook,
        "rates",
        lambda self, *a: calls.append(a) or real(self, *a),
    )
    with UsageTracker(tmp_path) as tracker:
        _insert(
            tracker,
            [(NOW - i, "s", "gpt-5", "author", "api_key", 9, 0, 1, 10) for i in range(3000)],
        )
        assert tracker.aggregate_summary(window="all", now_ms=NOW)["event_count"] == 3000
    assert len(calls) == 1


def test_summary_leaves_no_transaction_and_no_schema_change(tmp_path: Path) -> None:
    with UsageTracker(tmp_path) as tracker:
        _insert(tracker, _random_rows(random.Random(3), 50))
        conn = tracker._require_conn()
        schema = "SELECT type, name, sql FROM main.sqlite_master ORDER BY name"
        before = [tuple(row) for row in conn.execute(schema)]
        tracker.aggregate_summary(window="all", now_ms=NOW)
        assert not conn.in_transaction
        assert [tuple(row) for row in conn.execute(schema)] == before
        assert tracker.record(session_id="a", model="gpt-5", input_tokens=1)["recorded"]


def test_concurrent_writes_never_split_a_summary(tmp_path: Path) -> None:
    errors: list[BaseException] = []

    def write(worker: int) -> None:
        try:
            with UsageTracker(tmp_path) as tracker:
                for i in range(40):
                    tracker.record(
                        session_id="s", model=f"gpt-5-{worker}-{i}",
                        input_tokens=10, output_tokens=1, ts_ms=NOW,
                    )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(n,)) for n in range(3)]
    for thread in threads:
        thread.start()
    with UsageTracker(tmp_path) as reader:
        while any(thread.is_alive() for thread in threads):
            seen = reader.aggregate_summary(window="all", now_ms=NOW)
            assert seen["event_count"] == sum(
                row["event_count"] for row in seen["by_model"].values()
            )
            assert seen["total_tokens"] == 11 * seen["event_count"]
        for thread in threads:
            thread.join()
        assert not errors
        assert reader.aggregate_summary(window="all", now_ms=NOW)["event_count"] == 120
