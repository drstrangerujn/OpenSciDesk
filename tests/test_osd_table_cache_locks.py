"""Failed table parses must not leave a lock behind for every file version."""

from __future__ import annotations

import threading

import pytest

from openai4s.server.preview_engine.table_cache import (
    TableMaterializationCache,
)


def _broken():
    raise ValueError("not a table")


def test_failed_parses_leave_nothing_behind() -> None:
    cache = TableMaterializationCache()
    for version in range(20):
        with pytest.raises(ValueError):
            cache.parsed_entry(("bad.xlsx", version), _broken, measure=len)
        with pytest.raises(TypeError):  # the size estimate can fail as well
            cache.parsed_entry(("odd.xlsx", version), lambda: 1, measure=len)
    assert cache._key_locks == {}


def test_a_later_request_parses_again_and_is_kept() -> None:
    cache = TableMaterializationCache()
    with pytest.raises(ValueError):
        cache.parsed_entry(("a.csv", 1), _broken, measure=len)
    assert cache.parsed_entry(("a.csv", 1), lambda: "rows", measure=len) == "rows"
    assert cache.parsed_entry(("a.csv", 1), _broken, measure=len) == "rows"


def test_concurrent_requests_still_share_one_parse() -> None:
    cache = TableMaterializationCache()
    calls: list[int] = []
    started, release = threading.Event(), threading.Event()

    def slow() -> str:
        calls.append(1)
        started.set()
        assert release.wait(10)
        return "rows"

    results: list[str] = []
    threads = [
        threading.Thread(
            target=lambda: results.append(
                cache.parsed_entry(("a.csv", 1), slow, measure=len)
            )
        )
        for _ in range(6)
    ]
    threads[0].start()
    assert started.wait(10)
    for thread in threads[1:]:
        thread.start()
    release.set()
    for thread in threads:
        thread.join(10)

    assert results == ["rows"] * 6
    assert calls == [1]
    assert cache._key_locks == {}
