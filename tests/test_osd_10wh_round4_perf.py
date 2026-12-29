"""Equivalence and regression tests for Round 4 10x Hidden Wins optimizations."""

from __future__ import annotations

import threading
import time

from openai4s.compute.manifest import reconcile
from openai4s.kernel import worker
from openai4s.kernel.manager import Kernel


def test_kernel_stdout_coalesce_reduces_frames_and_preserves_host_call_ordering():
    events: list[tuple[str, str]] = []
    chunk_count = 0

    def on_chunk(text: str) -> None:
        nonlocal chunk_count
        chunk_count += 1
        events.append(("chunk", text))

    def dispatcher(method: str, args: list):
        events.append(("host_call", method))
        return {"ok": True, "method": method, "args": args}

    with Kernel(dispatcher=dispatcher) as kernel:
        # 1) Tight loop of 1,000 3-arg prints (6,000 write() calls) coalesces dramatically
        r = kernel.execute(
            "for i in range(1000):\n    print('epoch', i, 0.5)\n",
            on_chunk=on_chunk,
        )
        expected = "".join(f"epoch {i} 0.5\n" for i in range(1000))
        assert r["stdout"] == expected
        streamed = "".join(text for kind, text in events if kind == "chunk")
        assert streamed == expected
        assert chunk_count < 200, f"expected coalescing, got {chunk_count} frames"

        # 2) Output printed right before a host_call MUST flush before the RPC
        events.clear()
        r2 = kernel.execute(
            "print('before-rpc')\nhost.save_artifact('result.csv')\nprint('after-rpc')\n",
            on_chunk=on_chunk,
        )
        assert r2["error"] is None
        assert r2["stdout"] == "before-rpc\nafter-rpc\n"
        rpc_idx = next(i for i, (k, _) in enumerate(events) if k == "host_call")
        before_text = "".join(t for k, t in events[:rpc_idx] if k == "chunk")
        assert "before-rpc\n" in before_text

        # 3) Output before a sleep still arrives promptly via the one-shot timer
        seen_early = threading.Event()
        early_chunks: list[str] = []

        def on_early(text: str) -> None:
            early_chunks.append(text)
            if "tick\n" in "".join(early_chunks):
                seen_early.set()

        t0 = time.monotonic()
        r3 = kernel.execute(
            "import time\nprint('tick')\ntime.sleep(0.25)\nprint('tock')\n",
            on_chunk=on_early,
        )
        assert r3["stdout"] == "tick\ntock\n"
        assert seen_early.is_set()
        assert time.monotonic() - t0 >= 0.2


def test_streaming_stdout_background_thread_and_close_safety(monkeypatch):
    frames: list[dict] = []
    monkeypatch.setattr(worker, "_write_frame", frames.append)

    buf = worker._StreamingStdout("cell-bg")
    errs: list[BaseException] = []

    def writer(tid: int) -> None:
        try:
            for i in range(50):
                buf.write(f"t{tid}:{i}\n")
        except BaseException as exc:  # noqa: BLE001
            errs.append(exc)

    threads = [threading.Thread(target=writer, args=(t,)) for t in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    buf.close()

    assert not errs
    streamed = "".join(f["text"] for f in frames if f["type"] == "stdout_chunk")
    assert streamed == buf.captured()
    assert streamed.count("\n") == 200

    # Writes after close must never emit extra frames
    before = len(frames)
    buf.write("late-thread-output\n")
    buf.flush()
    assert len(frames) == before


def test_harvest_reconcile_preserves_order_deduplicates_and_tracks_unmatched():
    entries = [
        {"path": f"shards/part_{i:04d}.csv", "sha256": f"h{i}"}
        for i in range(500)
    ]
    entries.append({"path": "shards/missing_hash.csv"})
    ordered, unmatched = reconcile(
        entries,
        ["*.csv", "shards/part_00*.csv", "*.parquet"],
    )
    assert len(ordered) == 500
    assert ordered[0] == "shards/part_0000.csv"
    assert ordered[-1] == "shards/part_0499.csv"
    assert unmatched == ["*.parquet"]


def test_provenance_file_reader_2000_line_threshold(tmp_path):
    import io
    from openai4s.kernel import provenance

    tags = frozenset({"ver-src-1"})

    # 1) Exactly 2,000 lines: every line stays tagged via iteration & readlines
    exact_2k = tmp_path / "exact_2000.txt"
    exact_2k.write_text("".join(f"row-{i}\n" for i in range(2000)), encoding="utf-8")
    with open(exact_2k, encoding="utf-8") as fh:
        reader = provenance._ProvFileReader(fh, tags)
        lines = list(reader)
    assert len(lines) == 2000
    assert all(isinstance(ln, provenance._TaggedStr) for ln in lines)
    assert provenance.get_tags(lines[0]) == tags
    assert provenance.get_tags(lines[-1]) == tags

    with open(exact_2k, encoding="utf-8") as fh:
        reader = provenance._ProvFileReader(fh, tags)
        all_lines = reader.readlines()
    assert len(all_lines) == 2000
    assert all(isinstance(ln, provenance._TaggedStr) for ln in all_lines)

    # 2) 2,001 lines (with and without trailing newline): skips line tagging -> plain str
    over_2k = tmp_path / "over_2001.fa"
    over_2k.write_text(">seq\n" + "".join("ACGT" * 20 + "\n" for _ in range(2000)), encoding="utf-8")
    with open(over_2k, encoding="utf-8") as fh:
        reader = provenance._ProvFileReader(fh, tags)
        first = reader.readline()
        assert type(first) is str
        seq = ""
        for ln in reader:
            assert type(ln) is str
            seq += ln.strip()
    assert len(seq) == 2000 * 80

    # 2,001 lines without trailing newline on final line
    over_2k_nonl = tmp_path / "over_2001_nonl.txt"
    over_2k_nonl.write_text("\n".join(f"r{i}" for i in range(2001)), encoding="utf-8")
    with open(over_2k_nonl, encoding="utf-8") as fh:
        reader = provenance._ProvFileReader(fh, tags)
        lines_nonl = list(reader)
    assert len(lines_nonl) == 2001
    assert all(type(ln) is str for ln in lines_nonl)

    # 3) Non-seekable stream (StringIO): tags up to 2,000 lines, then plain str
    stream = io.StringIO("".join(f"s{i}\n" for i in range(2010)))
    reader = provenance._ProvFileReader(stream, tags)
    s_lines = list(reader)
    assert len(s_lines) == 2010
    assert isinstance(s_lines[0], provenance._TaggedStr)
    assert isinstance(s_lines[1999], provenance._TaggedStr)
    assert type(s_lines[2000]) is str
    assert type(s_lines[-1]) is str

    # 4) Whole-file read() still preserves object provenance
    with open(exact_2k, encoding="utf-8") as fh:
        reader = provenance._ProvFileReader(fh, tags)
        blob = reader.read()
    assert isinstance(blob, provenance._TaggedStr)
    assert provenance.get_tags(blob) == tags
