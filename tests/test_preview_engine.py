"""Unit tests for openai4s.server.preview_engine (stdlib unittest; pytest-compatible)."""
from __future__ import annotations

import difflib
import json
import math
import os
import sys
import threading
import time
import unittest

from openai4s.server.preview_engine import (
    BoundedDiff,
    PreviewCache,
    PreviewExecutor,
    PreviewKey,
    PreviewResult,
    SampleIndexCache,
    Saturated,
    TableMaterializationCache,
    encode_columnar_points,
    if_none_match,
)
from openai4s.server.preview_engine.diff import TRUNCATION_MARKER

WAIT = 5.0


def wait_until(pred, timeout: float = WAIT) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met within %.1fs" % timeout)
        time.sleep(0.002)


def key(name: str = "a", kind: str = "csv", **kw) -> PreviewKey:
    return PreviewKey(kind=kind, source="ds/1/" + name, stamp=kw.get("stamp", 1), size=kw.get("size", 10))


def result(n: int, tag: str = "x") -> PreviewResult:
    return PreviewResult(b"z" * n, "application/octet-stream", tag)


# ---------------------------------------------------------------------------
# cache.py
# ---------------------------------------------------------------------------

class PreviewKeyTests(unittest.TestCase):
    def test_etag_deterministic_and_weak(self):
        k1 = PreviewKey("csv", "s", 1, 2, ("a", 1))
        k2 = PreviewKey("csv", "s", 1, 2, ("a", 1))
        self.assertEqual(k1.etag(), k2.etag())
        self.assertRegex(k1.etag(), r'^W/"pv-[0-9a-f]{20}"$')
        self.assertNotEqual(k1.etag(), PreviewKey("csv", "s", 2, 2, ("a", 1)).etag())
        self.assertEqual(hash(k1), hash(k2))


class IfNoneMatchTests(unittest.TestCase):
    ETAG = 'W/"pv-abc"'

    def test_none_and_empty(self):
        self.assertFalse(if_none_match(None, self.ETAG))
        self.assertFalse(if_none_match("", self.ETAG))
        self.assertFalse(if_none_match("   ", self.ETAG))

    def test_weak_and_strong_compare_weakly(self):
        self.assertTrue(if_none_match('W/"pv-abc"', self.ETAG))
        self.assertTrue(if_none_match('"pv-abc"', self.ETAG))
        self.assertTrue(if_none_match('W/"pv-abc"', '"pv-abc"'))
        self.assertTrue(if_none_match('"pv-abc"', '"pv-abc"'))
        self.assertFalse(if_none_match('"pv-abd"', self.ETAG))
        self.assertFalse(if_none_match('W/"pv-ab"', self.ETAG))

    def test_list(self):
        self.assertTrue(if_none_match('"x", W/"y" ,  W/"pv-abc"', self.ETAG))
        self.assertTrue(if_none_match('"x",W/"pv-abc"', self.ETAG))
        self.assertFalse(if_none_match('"x", W/"y"', self.ETAG))
        # commas inside quoted opaque-tags must not split the tag
        self.assertTrue(if_none_match('"a,b", "c"', '"a,b"'))
        self.assertFalse(if_none_match('"a,b"', '"a"'))

    def test_star(self):
        self.assertTrue(if_none_match("*", self.ETAG))
        self.assertTrue(if_none_match(' * ', self.ETAG))
        self.assertTrue(if_none_match('"nope", *', self.ETAG))

    def test_malformed_does_not_raise(self):
        self.assertFalse(if_none_match('W/"unterminated', self.ETAG))
        self.assertTrue(if_none_match("pv-abc", self.ETAG))  # bare token tolerance


class PreviewCacheTests(unittest.TestCase):
    def test_hit_miss_stats(self):
        c = PreviewCache()
        self.assertIsNone(c.get(key("a")))
        c.put(key("a"), result(3))
        self.assertEqual(c.get(key("a")).body, b"zzz")
        s = c.stats()
        self.assertEqual(
            set(s), {"entries", "bytes", "hits", "misses", "evictions", "max_entries", "max_bytes"}
        )
        self.assertEqual((s["entries"], s["bytes"], s["hits"], s["misses"]), (1, 3, 1, 1))

    def test_count_bounded_lru(self):
        c = PreviewCache(max_entries=3, max_bytes=1 << 20)
        for n in "abc":
            c.put(key(n), result(1))
        c.get(key("a"))  # a becomes most recent; b is now LRU
        c.put(key("d"), result(1))
        self.assertIsNone(c.peek(key("b")))
        for n in "acd":
            self.assertIsNotNone(c.peek(key(n)))
        self.assertEqual(c.stats()["evictions"], 1)
        self.assertEqual(c.stats()["entries"], 3)

    def test_byte_bounded_lru(self):
        c = PreviewCache(max_entries=100, max_bytes=400)
        for i in range(4):
            c.put(key(str(i)), result(100))
        self.assertEqual(c.stats()["bytes"], 400)
        c.put(key("4"), result(100))
        s = c.stats()
        self.assertEqual((s["entries"], s["bytes"], s["evictions"]), (4, 400, 1))
        self.assertIsNone(c.peek(key("0")))
        c.put(key("5"), result(50))
        c.put(key("6"), result(60))  # 400 - 100 + 50 + 60 -> evict "1" and "2"
        self.assertLessEqual(c.stats()["bytes"], 400)
        self.assertIsNone(c.peek(key("1")))
        self.assertIsNone(c.peek(key("2")))
        self.assertIsNotNone(c.peek(key("6")))

    def test_oversized_admission_refused(self):
        c = PreviewCache(max_entries=10, max_bytes=400)
        c.put(key("small"), result(10))
        c.put(key("big"), result(101))  # > 400 // 4
        self.assertIsNone(c.peek(key("big")))
        c.put(key("edge"), result(100))  # == max_bytes // 4 admitted
        self.assertIsNotNone(c.peek(key("edge")))
        s = c.stats()
        self.assertEqual((s["entries"], s["bytes"], s["evictions"]), (2, 110, 0))
        # replacing an entry with an oversized value drops the stale one
        c.put(key("small"), result(1000))
        self.assertIsNone(c.peek(key("small")))
        self.assertEqual(c.stats()["bytes"], 100)

    def test_replace_updates_bytes(self):
        c = PreviewCache(max_bytes=1000)
        c.put(key("a"), result(10))
        c.put(key("a"), result(20))
        self.assertEqual(c.stats()["bytes"], 20)
        self.assertEqual(c.stats()["entries"], 1)

    def test_invalidate_prefix_and_clear(self):
        c = PreviewCache()
        c.put(PreviewKey("csv", "ds/1/a", 1, 1), result(5))
        c.put(PreviewKey("csv", "ds/1/b", 1, 1), result(5))
        c.put(PreviewKey("csv", "ds/2/a", 1, 1), result(5))
        self.assertEqual(c.invalidate_prefix("ds/1/"), 2)
        self.assertEqual(c.stats()["entries"], 1)
        self.assertEqual(c.stats()["bytes"], 5)
        self.assertEqual(c.invalidate_prefix("nope"), 0)
        c.clear()
        self.assertEqual(c.stats()["entries"], 0)
        self.assertEqual(c.stats()["bytes"], 0)

    def test_invalid_bounds(self):
        with self.assertRaises(ValueError):
            PreviewCache(max_entries=0)
        with self.assertRaises(ValueError):
            PreviewCache(max_bytes=0)


# ---------------------------------------------------------------------------
# executor.py
# ---------------------------------------------------------------------------

class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.cache = PreviewCache()
        self.ex = PreviewExecutor(self.cache, workers=4, max_pending=32)
        self.gates: list[threading.Event] = []

    def tearDown(self):
        for g in self.gates:
            g.set()
        self.ex.close()

    def gate(self) -> threading.Event:
        g = threading.Event()
        self.gates.append(g)
        return g

    def run_threads(self, n, target):
        results: list = [None] * n
        barrier = threading.Barrier(n)

        def worker(i):
            barrier.wait()
            try:
                results[i] = ("ok", target())
            except BaseException as exc:  # noqa: BLE001
                results[i] = ("err", exc)

        threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(n)]
        for t in threads:
            t.start()
        return threads, results

    def test_cache_hit_skips_build(self):
        k = key("hit")
        self.cache.put(k, PreviewResult(b"cached", "text/plain", k.etag()))
        r = self.ex.get_or_build(k, lambda: self.fail("must not build"))
        self.assertEqual(r.body, b"cached")

    def test_single_flight_16_threads(self):
        k = key("sf")
        gate = self.gate()
        calls = []
        lock = threading.Lock()

        def build():
            with lock:
                calls.append(1)
            self.assertTrue(gate.wait(WAIT))
            return b"payload", "text/plain"

        threads, results = self.run_threads(16, lambda: self.ex.get_or_build(k, build))
        wait_until(lambda: self.ex.waiter_count(k) == 16)
        gate.set()
        for t in threads:
            t.join(WAIT)
            self.assertFalse(t.is_alive())
        self.assertEqual(len(calls), 1)
        self.assertTrue(all(status == "ok" for status, _ in results), results)
        first = results[0][1]
        self.assertEqual(first, PreviewResult(b"payload", "text/plain", k.etag()))
        for _, r in results:
            self.assertIs(r, first)
        self.assertEqual(self.ex.stats()["inflight"], 0)
        self.assertIs(self.cache.get(k), first)

    def test_exception_fanout_without_negative_caching(self):
        k = key("boom")
        gate = self.gate()
        calls = []

        class Boom(Exception):
            pass

        def failing():
            calls.append(1)
            gate.wait(WAIT)
            raise Boom("nope")

        threads, results = self.run_threads(8, lambda: self.ex.get_or_build(k, failing))
        wait_until(lambda: self.ex.waiter_count(k) == 8)
        gate.set()
        for t in threads:
            t.join(WAIT)
        self.assertEqual(len(calls), 1)
        for status, exc in results:
            self.assertEqual(status, "err")
            self.assertIsInstance(exc, Boom)
        self.assertIsNone(self.cache.peek(k))
        self.assertEqual(self.ex.stats()["inflight"], 0)

        r = self.ex.get_or_build(k, lambda: (calls.append(1) or b"ok", "text/plain"))
        self.assertEqual(r.body, b"ok")
        self.assertEqual(len(calls), 2)
        self.assertIsNotNone(self.cache.peek(k))

    def test_bad_build_return_type_propagates(self):
        with self.assertRaises(TypeError):
            self.ex.get_or_build(key("bad"), lambda: ("str-not-bytes", "text/plain"))
        self.assertEqual(self.ex.stats()["inflight"], 0)

    def test_saturated_raised_immediately(self):
        ex = PreviewExecutor(PreviewCache(), workers=2, max_pending=2)
        gate = self.gate()
        try:
            def blocking():
                gate.wait(WAIT)
                return b"done", "text/plain"

            occupy = [key("slot%d" % i) for i in range(4)]
            threads = [
                threading.Thread(target=ex.get_or_build, args=(k, blocking), daemon=True)
                for k in occupy
            ]
            for t in threads:
                t.start()
            wait_until(lambda: ex.stats()["inflight"] == 4)

            t0 = time.monotonic()
            with self.assertRaises(Saturated) as cm:
                ex.get_or_build(key("extra", kind="parquet"), blocking)
            self.assertLess(time.monotonic() - t0, 0.5)
            self.assertEqual(str(cm.exception), "parquet")
            self.assertIsInstance(cm.exception, RuntimeError)

            # a follower of an in-flight key does not need a slot
            follower = threading.Thread(target=ex.get_or_build, args=(occupy[0], blocking), daemon=True)
            follower.start()
            wait_until(lambda: ex.waiter_count(occupy[0]) == 2)

            gate.set()
            for t in threads + [follower]:
                t.join(WAIT)
                self.assertFalse(t.is_alive())
            # slots are released after completion
            r = ex.get_or_build(key("extra"), lambda: (b"fine", "text/plain"))
            self.assertEqual(r.body, b"fine")
        finally:
            gate.set()
            ex.close()

    def test_slots_released_after_failures(self):
        ex = PreviewExecutor(PreviewCache(), workers=1, max_pending=0)
        try:
            for i in range(5):
                with self.assertRaises(ValueError):
                    ex.get_or_build(key("f%d" % i), lambda: (_ for _ in ()).throw(ValueError("x")))
            self.assertEqual(ex.get_or_build(key("ok"), lambda: (b"1", "t")).body, b"1")
        finally:
            ex.close()

    def test_reentrant_cache_access_inside_build(self):
        k, other = key("outer"), key("other")
        seen = {}

        def inner_build():
            return b"inner", "text/plain"

        def build():
            # These would deadlock if any cache/executor lock were held here.
            seen["self"] = self.cache.get(k)
            self.cache.put(other, PreviewResult(b"o", "text/plain", other.etag()))
            seen["other"] = self.cache.get(other)
            seen["stats"] = self.cache.stats()
            seen["nested"] = self.ex.get_or_build(key("nested"), inner_build, timeout=WAIT)
            seen["ex_stats"] = self.ex.stats()
            return b"outer", "text/plain"

        box = {}
        t = threading.Thread(target=lambda: box.setdefault("r", self.ex.get_or_build(k, build)), daemon=True)
        t.start()
        t.join(WAIT)
        self.assertFalse(t.is_alive(), "deadlock: build() blocked on a lock")
        self.assertEqual(box["r"].body, b"outer")
        self.assertIsNone(seen["self"])
        self.assertEqual(seen["other"].body, b"o")
        self.assertEqual(seen["nested"].body, b"inner")

    def test_follower_timeout_leader_warms_cache(self):
        k = key("slow")
        gate = self.gate()
        calls = []

        def slow():
            calls.append(1)
            gate.wait(WAIT)
            return b"slow-result", "text/plain"

        box = {}
        leader = threading.Thread(
            target=lambda: box.setdefault("r", self.ex.get_or_build(k, slow, timeout=WAIT)), daemon=True
        )
        leader.start()
        wait_until(lambda: self.ex.waiter_count(k) == 1)

        t0 = time.monotonic()
        with self.assertRaises(TimeoutError):
            self.ex.get_or_build(k, slow, timeout=0.05)
        self.assertLess(time.monotonic() - t0, 1.0)

        gate.set()
        leader.join(WAIT)
        self.assertEqual(box["r"].body, b"slow-result")
        self.assertEqual(self.cache.peek(k).body, b"slow-result")
        r = self.ex.get_or_build(k, lambda: self.fail("should be cached"))
        self.assertEqual(r.body, b"slow-result")
        self.assertEqual(len(calls), 1)

    def test_sole_caller_timeout_still_warms_cache(self):
        k = key("solo")
        gate = self.gate()

        def slow():
            gate.wait(WAIT)
            return b"later", "text/plain"

        with self.assertRaises(TimeoutError):
            self.ex.get_or_build(k, slow, timeout=0.02)
        gate.set()
        wait_until(lambda: self.cache.peek(k) is not None)
        self.assertEqual(self.ex.get_or_build(k, slow).body, b"later")

    def test_close_rejects_and_cancels_pending(self):
        ex = PreviewExecutor(PreviewCache(), workers=1, max_pending=4)
        gate = self.gate()
        running = threading.Event()

        def blocking():
            running.set()
            gate.wait(WAIT)
            return b"x", "t"

        t1 = threading.Thread(target=lambda: ex.get_or_build(key("r1"), blocking), daemon=True)
        t1.start()
        running.wait(WAIT)
        errors = []

        def queued():
            try:
                ex.get_or_build(key("q1"), blocking, timeout=WAIT)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t2 = threading.Thread(target=queued, daemon=True)
        t2.start()
        wait_until(lambda: ex.stats()["inflight"] == 2)
        ex.close()
        t2.join(WAIT)
        self.assertFalse(t2.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], RuntimeError)
        with self.assertRaises(RuntimeError):
            ex.get_or_build(key("after"), blocking)
        gate.set()
        t1.join(WAIT)


# ---------------------------------------------------------------------------
# diff.py
# ---------------------------------------------------------------------------

def _lines(n, prefix="line"):
    return ["%s %d\n" % (prefix, i) for i in range(n)]


def _reference(a_lines, b_lines, n=3):
    return "".join(difflib.unified_diff(a_lines, b_lines, "a", "b", n=n, lineterm="\n"))


class BoundedDiffTests(unittest.TestCase):
    def check_against_reference(self, a_lines, b_lines, context=3):
        d = BoundedDiff(context=context)
        payload, ctype = d.unified("".join(a_lines).encode(), "".join(b_lines).encode(), "a", "b")
        self.assertEqual(ctype, "text/x-diff; charset=utf-8")
        self.assertEqual(payload.decode(), _reference(a_lines, b_lines, context))
        return payload.decode()

    def test_deep_change_hunk_header(self):
        a = _lines(1000)
        b = list(a)
        b[499] = "CHANGED\n"
        out = self.check_against_reference(a, b)
        self.assertIn("@@ -497,7 +497,7 @@\n", out)
        self.assertIn("-line 499\n+CHANGED\n", out)

    def test_multiple_hunks_and_inserts_deletes(self):
        a = _lines(2000)
        b = list(a)
        b[1500:1502] = ["X\n", "Y\n", "Z\n"]       # replace 2 with 3
        del b[800]                                  # delete
        b.insert(300, "inserted\n")                 # insert
        out = self.check_against_reference(a, b)
        self.assertIn("@@ -298,6 +298,7 @@\n", out)
        self.check_against_reference(a, b, context=0)
        self.check_against_reference(a, b, context=10)

    def test_change_at_edges(self):
        a = _lines(50)
        self.check_against_reference(a, ["new first\n"] + a[1:])
        self.check_against_reference(a, a[:-1] + ["new last\n"])
        self.check_against_reference(a, a[:-1])
        self.check_against_reference(a, ["pre\n"] + a)
        self.check_against_reference([], a[:3])
        self.check_against_reference(a[:3], [])

    def test_single_line_ranges_omit_count(self):
        a = ["one\n"]
        out = self.check_against_reference(a, ["two\n"])
        self.assertIn("@@ -1 +1 @@\n", out)
        a = _lines(100)
        b = list(a)
        b.insert(60, "new\n")
        out = self.check_against_reference(a, b, context=0)
        self.assertIn("@@ -60,0 +61 @@\n", out)

    def test_repeated_lines_suffix_does_not_overlap_prefix(self):
        a = ["x\n"] * 10
        b = ["x\n"] * 12
        self.check_against_reference(a, b)
        self.check_against_reference(b, a)

    def test_identical_inputs(self):
        payload, ctype = BoundedDiff().unified(b"a\nb\n", b"a\nb\n", "a", "b")
        self.assertEqual(payload, b"")
        self.assertTrue(ctype.startswith("text/x-diff"))

    def test_no_trailing_newline(self):
        payload, _ = BoundedDiff().unified(b"a\nb", b"a\nc", "a", "b")
        text = payload.decode()
        self.assertIn("-b\n\\ No newline at end of file\n", text)
        self.assertIn("+c\n\\ No newline at end of file\n", text)

    def test_100k_line_append_fast(self):
        a = "".join(_lines(100_000)).encode()
        b = a + b"appended\n"
        d = BoundedDiff(max_bytes=32 << 20, max_lines=200_000)
        t0 = time.perf_counter()
        payload, ctype = d.unified(a, b, "a", "b")
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 0.2, "took %.3fs" % elapsed)
        self.assertEqual(ctype, "text/x-diff; charset=utf-8")
        text = payload.decode()
        self.assertIn("@@ -99998,3 +99998,4 @@\n", text)
        self.assertTrue(text.endswith("+appended\n"))

        # with default caps the same input falls back to the summary quickly
        t0 = time.perf_counter()
        payload, ctype = BoundedDiff().unified(a, b, "a", "b")
        self.assertLess(time.perf_counter() - t0, 0.2)
        self.assertEqual(ctype, "application/json")
        self.assertEqual(json.loads(payload), {"mode": "summary", "added": 1, "removed": 0})

    def test_binary_detection(self):
        payload, ctype = BoundedDiff().unified(b"abc\0def\nx\n", b"abc\0def\ny\nz\n", "a", "b")
        self.assertEqual(ctype, "application/json")
        self.assertEqual(json.loads(payload), {"mode": "summary", "added": 2, "removed": 1})
        payload, ctype = BoundedDiff().unified(b"text\n", b"\0", "a", "b")
        self.assertEqual(ctype, "application/json")

    def test_size_cap_summary(self):
        d = BoundedDiff(max_bytes=100)
        a = b"".join(b"r%d\n" % i for i in range(40))
        b = a.replace(b"r5\n", b"R5\n") + b"extra\n"
        self.assertGreater(len(a), 100)
        payload, ctype = d.unified(a, b, "a", "b")
        self.assertEqual(ctype, "application/json")
        self.assertEqual(json.loads(payload), {"mode": "summary", "added": 2, "removed": 1})

    def test_line_cap_summary(self):
        d = BoundedDiff(max_lines=10)
        a = "".join(_lines(15)).encode()
        b = "".join(_lines(6)).encode()
        payload, ctype = d.unified(a, b, "a", "b")
        self.assertEqual(ctype, "application/json")
        self.assertEqual(json.loads(payload), {"mode": "summary", "added": 0, "removed": 9})

    def test_max_out_truncation(self):
        a = _lines(500)
        b = [l.upper() for l in a]
        d = BoundedDiff(max_out=1000)
        payload, ctype = d.unified("".join(a).encode(), "".join(b).encode(), "a", "b")
        self.assertEqual(ctype, "text/x-diff; charset=utf-8")
        self.assertLessEqual(len(payload), 1000)
        text = payload.decode()
        self.assertTrue(text.endswith(TRUNCATION_MARKER))
        body = text[: -len(TRUNCATION_MARKER)]
        self.assertTrue(body.endswith("\n"))  # cut on a line boundary
        self.assertTrue(_reference(a, b).startswith(body))

    def test_truncation_with_multibyte_text(self):
        a = ["héllo wörld %d ✓\n" % i for i in range(300)]
        b = ["HÉLLO WÖRLD %d ✓\n" % i for i in range(300)]
        payload, _ = BoundedDiff(max_out=777).unified("".join(a).encode(), "".join(b).encode(), "a", "b")
        self.assertLessEqual(len(payload), 777)
        payload.decode("utf-8")  # must be valid UTF-8


# ---------------------------------------------------------------------------
# table_cache.py
# ---------------------------------------------------------------------------

TABLE = [
    ["id", "name", "score", "note"],
    ["1", "Alice", "9.5", "x"],
    ["2", "bob", "7", ""],
    ["3", "Carol", "", "y"],
    ["4", "alan", "7.0", "z"],
    ["5", "Dave", "12", "x"],
    ["6", "eve", "2.5"],            # short row -> padded
    ["7", "Mallory", "3", "q", "extra"],  # long row -> truncated
]


class CountingLoader:
    def __init__(self, data=TABLE):
        self.data = data
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.data


class TableCacheTests(unittest.TestCase):
    def test_types_and_shape(self):
        tc = TableMaterializationCache()
        page = tc.query_page(("v1", "s1"), CountingLoader())
        self.assertEqual(page["columns"], ["id", "name", "score", "note"])
        self.assertEqual(page["column_types"], ["integer", "string", "number", "string"])
        self.assertEqual(page["total_rows"], 7)
        self.assertEqual(page["rows"][0], [1, "Alice", 9.5, "x"])
        self.assertEqual(page["rows"][2], [3, "Carol", None, "y"])
        self.assertEqual(page["rows"][5], [6, "eve", 2.5, ""])
        self.assertEqual(page["rows"][6], [7, "Mallory", 3.0, "q"])
        self.assertEqual(
            set(page),
            {"columns", "column_types", "rows", "total_rows", "offset", "limit",
             "sorted_by", "descending", "filters"},
        )

    def test_loader_called_once_across_queries(self):
        tc = TableMaterializationCache()
        loader = CountingLoader()
        k = ("v1", "s1")
        p1 = tc.query_page(k, loader, sort="score", descending=True, limit=2)
        self.assertEqual([r[0] for r in p1["rows"]], [5, 1])
        p2 = tc.query_page(k, loader, sort="score", descending=True, offset=2, limit=2)
        self.assertEqual([r[0] for r in p2["rows"]], [2, 4])  # stable for ties (7 == 7.0)
        p3 = tc.query_page(k, loader, sort="score", descending=True, offset=4, limit=10)
        self.assertEqual([r[0] for r in p3["rows"]], [7, 6, 3])  # blanks last
        asc = tc.query_page(k, loader, sort="score")
        self.assertEqual([r[0] for r in asc["rows"]], [6, 7, 2, 4, 1, 5, 3])
        by_name = tc.query_page(k, loader, sort="name")
        self.assertEqual([r[1] for r in by_name["rows"]],
                         ["alan", "Alice", "bob", "Carol", "Dave", "eve", "Mallory"])
        tc.query_page(k, loader, filters={"name": "al"})
        tc.query_page(k, loader, filters={"name": "al"}, offset=1)
        self.assertEqual(loader.calls, 1)
        s = tc.stats()
        self.assertEqual(s["loads"], 1)
        self.assertGreaterEqual(s["query_hits"], 3)
        self.assertEqual(s["query_misses"], 4)

    def test_filters(self):
        tc = TableMaterializationCache()
        loader = CountingLoader()
        k = ("v1", "s1")
        page = tc.query_page(k, loader, filters={"name": "AL"})
        self.assertEqual([r[1] for r in page["rows"]], ["Alice", "alan", "Mallory"])
        self.assertEqual(page["filters"], {"name": "AL"})
        page = tc.query_page(k, loader, filters={"id": " 3 "})
        self.assertEqual([r[0] for r in page["rows"]], [3])
        self.assertEqual(page["filters"], {"id": "3"})
        page = tc.query_page(k, loader, filters={"score": "7"})
        self.assertEqual([r[0] for r in page["rows"]], [2, 4])  # 7 == 7.0
        page = tc.query_page(k, loader, filters={"score": "2.5"})
        self.assertEqual([r[0] for r in page["rows"]], [6])
        page = tc.query_page(k, loader, filters={"score": "abc"})
        self.assertEqual(page["total_rows"], 0)
        page = tc.query_page(k, loader, filters={"name": "a", "note": "X"})
        self.assertEqual([r[1] for r in page["rows"]], ["Alice", "Dave"])
        page = tc.query_page(k, loader, filters={"missing": "1", "name": "  "})
        self.assertEqual(page["total_rows"], 7)
        self.assertEqual(page["filters"], {})
        self.assertEqual(loader.calls, 1)

    def test_filter_order_canonicalized(self):
        tc = TableMaterializationCache()
        loader = CountingLoader()
        k = ("v1", "s1")
        tc.query_page(k, loader, filters={"name": "a", "note": "x"})
        before = tc.stats()["query_hits"]
        tc.query_page(k, loader, filters={"note": " x ", "name": "a"})
        self.assertEqual(tc.stats()["query_hits"], before + 1)

    def test_pagination_clamping(self):
        tc = TableMaterializationCache()
        loader = CountingLoader()
        k = ("v1", "s1")
        p = tc.query_page(k, loader, offset=-5, limit=0)
        self.assertEqual((p["offset"], p["limit"], len(p["rows"])), (0, 1, 1))
        p = tc.query_page(k, loader, limit=10_000)
        self.assertEqual(p["limit"], 500)
        p = tc.query_page(k, loader, offset=100)
        self.assertEqual(p["rows"], [])
        self.assertEqual(p["total_rows"], 7)
        p = tc.query_page(k, loader, sort="nope", descending=True)
        self.assertEqual((p["sorted_by"], p["descending"]), ("", False))

    def test_entry_eviction(self):
        tc = TableMaterializationCache(max_entries=2)
        loaders = {name: CountingLoader() for name in "abc"}
        for name in "abc":
            tc.query_page(("v", name), loaders[name], sort="id")
        self.assertEqual(tc.stats()["tables"], 2)
        self.assertEqual(tc.stats()["evictions"], 1)
        tc.query_page(("v", "c"), loaders["c"])
        self.assertEqual(loaders["c"].calls, 1)
        tc.query_page(("v", "a"), loaders["a"], sort="id")
        self.assertEqual(loaders["a"].calls, 2)  # was evicted -> reloaded
        # query cache entries of evicted tables are purged too
        self.assertFalse(any(q[0] == ("v", "b") for q in tc._queries))

    def test_byte_eviction_and_clear(self):
        big = [["c"]] + [["%06d" % i] for i in range(2000)]
        probe = TableMaterializationCache()
        probe.query_page(("p", "p"), lambda: big)
        one = probe.stats()["bytes"]
        tc = TableMaterializationCache(max_entries=100, max_bytes=int(one * 2.5))
        loaders = [CountingLoader(big) for _ in range(3)]
        for i, ld in enumerate(loaders):
            tc.query_page(("v", str(i)), ld)
        s = tc.stats()
        self.assertEqual(s["tables"], 2)
        self.assertLessEqual(s["bytes"], s["max_bytes"])
        tc.query_page(("v", "0"), loaders[0])
        self.assertEqual(loaders[0].calls, 2)
        tc.clear()
        self.assertEqual(tc.stats()["tables"], 0)
        self.assertEqual(tc.stats()["bytes"], 0)

    def test_concurrent_first_load_single_loader_call(self):
        tc = TableMaterializationCache()
        gate = threading.Event()
        calls = []

        def slow_loader():
            calls.append(1)
            gate.wait(WAIT)
            return TABLE

        out = []
        threads = [
            threading.Thread(target=lambda: out.append(tc.query_page(("v", "s"), slow_loader)), daemon=True)
            for _ in range(8)
        ]
        for t in threads:
            t.start()
        wait_until(lambda: len(calls) == 1)
        time.sleep(0.05)
        gate.set()
        for t in threads:
            t.join(WAIT)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(out), 8)

    def test_empty_and_header_cleanup(self):
        tc = TableMaterializationCache()
        p = tc.query_page(("e", "e"), lambda: [])
        self.assertEqual((p["columns"], p["rows"], p["total_rows"]), ([], [], 0))
        p = tc.query_page(("h", "h"), lambda: [["a", "", "a"], ["1", "x", "2"]])
        self.assertEqual(p["columns"], ["a", "column_2", "a_2"])

    def test_loader_failure_not_cached(self):
        tc = TableMaterializationCache()

        def bad():
            raise OSError("disk")

        with self.assertRaises(OSError):
            tc.query_page(("x", "y"), bad)
        p = tc.query_page(("x", "y"), CountingLoader())
        self.assertEqual(p["total_rows"], 7)


# ---------------------------------------------------------------------------
# matrix_codec.py
# ---------------------------------------------------------------------------

class SampleIndexCacheTests(unittest.TestCase):
    def test_deterministic_reuse(self):
        c = SampleIndexCache()
        a = c.get("v1", 100_000, 1000, seed=7)
        b = c.get("v1", 100_000, 1000, seed=7)
        self.assertIs(a, b)
        self.assertEqual(len(a), 1000)
        self.assertEqual(list(a), sorted(set(a)))
        self.assertTrue(all(0 <= i < 100_000 for i in a))
        self.assertEqual(c.stats()["hits"], 1)
        # a fresh cache produces identical indices (deterministic, not just cached)
        self.assertEqual(SampleIndexCache().get("v1", 100_000, 1000, seed=7), a)
        self.assertNotEqual(c.get("v1", 100_000, 1000, seed=8), a)

    def test_strided_and_small(self):
        c = SampleIndexCache()
        self.assertEqual(c.get("v", 10, 5), (0, 2, 4, 6, 8))
        self.assertEqual(c.get("v", 3, 10), (0, 1, 2))
        self.assertEqual(c.get("v", 10, 0), ())
        with self.assertRaises(ValueError):
            c.get("v", -1, 3)

    def test_lru_bound(self):
        c = SampleIndexCache(max_entries=2)
        for v in ("a", "b", "c"):
            c.get(v, 100, 10)
        self.assertEqual(c.stats()["entries"], 2)
        c.clear()
        self.assertEqual(c.stats()["entries"], 0)

    def test_color_switch_reuses_sample(self):
        c = SampleIndexCache()
        xs = list(range(5000))
        idx1 = c.get("ver", len(xs), 100, seed=3)
        idx2 = c.get("ver", len(xs), 100, seed=3)
        self.assertIs(idx1, idx2)
        colors_a = ["cat%d" % (i % 3) for i in xs]
        colors_b = [float(i) for i in xs]
        e1 = encode_columnar_points([xs[i] for i in idx1], [xs[i] for i in idx1], [colors_a[i] for i in idx1])
        e2 = encode_columnar_points([xs[i] for i in idx2], [xs[i] for i in idx2], [colors_b[i] for i in idx2])
        self.assertEqual(e1["x"], e2["x"])
        self.assertEqual((e1["color_mode"], e2["color_mode"]), ("categorical", "numeric"))


class EncodeColumnarTests(unittest.TestCase):
    def test_basic(self):
        out = encode_columnar_points([1, 2.5], [3, 4])
        self.assertEqual(out, {"format": "columnar_v1", "count": 2, "x": [1.0, 2.5], "y": [3.0, 4.0]})
        json.dumps(out, allow_nan=False)

    def test_length_mismatch(self):
        with self.assertRaises(ValueError):
            encode_columnar_points([1, 2], [1])
        with self.assertRaises(ValueError):
            encode_columnar_points([1, 2], [1, 2], [1])

    def test_non_finite_coords_become_none(self):
        out = encode_columnar_points([math.nan, 1], [math.inf, 2])
        self.assertEqual(out["x"], [None, 1.0])
        self.assertEqual(out["y"], [None, 2.0])

    def test_numeric_auto(self):
        out = encode_columnar_points([0] * 6, [0] * 6, [1, 2.5, None, math.nan, math.inf, -3])
        self.assertEqual(out["color_mode"], "numeric")
        self.assertEqual(out["color_values"], [1, 2.5, None, None, None, -3])
        self.assertNotIn("categories", out)
        json.dumps(out, allow_nan=False)

    def test_numeric_forced(self):
        out = encode_columnar_points([0] * 4, [0] * 4, [1, "abc", "2.5", None], numeric=True)
        self.assertEqual(out["color_mode"], "numeric")
        self.assertEqual(out["color_values"], [1, None, 2.5, None])

    def test_categorical(self):
        vals = ["b", "a", None, "", "b", "c", "a"]
        out = encode_columnar_points([0] * 7, [0] * 7, vals)
        self.assertEqual(out["color_mode"], "categorical")
        self.assertEqual(out["categories"], ["b", "a", "c"])
        self.assertEqual(out["color_codes"], [0, 1, -1, -1, 0, 2, 1])
        self.assertNotIn("color_values", out)

    def test_categorical_forced_on_numbers_and_bools(self):
        out = encode_columnar_points([0] * 3, [0] * 3, [1, 2, 1], numeric=False)
        self.assertEqual(out["categories"], ["1", "2"])
        self.assertEqual(out["color_codes"], [0, 1, 0])
        out = encode_columnar_points([0] * 3, [0] * 3, [True, False, True])
        self.assertEqual(out["color_mode"], "categorical")
        self.assertEqual(out["categories"], ["True", "False"])

    def test_mixed_values_are_categorical(self):
        out = encode_columnar_points([0] * 3, [0] * 3, [1, "x", 2])
        self.assertEqual(out["color_mode"], "categorical")
        self.assertEqual(out["categories"], ["1", "x", "2"])


class PackageExportsTests(unittest.TestCase):
    def test_all(self):
        from openai4s.server import preview_engine as pkg

        for name in ("PreviewKey", "PreviewResult", "PreviewCache", "PreviewExecutor", "Saturated",
                     "if_none_match", "BoundedDiff", "TableMaterializationCache",
                     "encode_columnar_points", "SampleIndexCache"):
            self.assertIn(name, pkg.__all__)
            self.assertTrue(hasattr(pkg, name))


if __name__ == "__main__":
    unittest.main()
