"""Finished background jobs must not hold their output in memory for good."""

from __future__ import annotations

import time

import pytest

from openai4s.kernel.background import BackgroundExecutor

SIZE = 1_000_000


class _Kernel:
    def execute(self, code, origin="agent", on_chunk=None):
        on_chunk(code[-1] * SIZE)
        return {"stdout": code[-1] * SIZE, "error": None}

    def interrupt(self):
        return None

    def shutdown(self):
        return None

    kill_worker = shutdown


class _Receipts:
    def __init__(self, broken=False):
        self.rows, self.broken = {}, broken

    def begin(self, *, exec_id, code, origin):
        self.rows[exec_id] = None

    def mark_running(self, *args):
        return None

    save_output = prune = mark_running

    def finish(self, exec_id, **row):
        if self.broken:
            raise OSError("disk full")
        self.rows[exec_id] = row


def _run(executor, count):
    ids = []
    for number in range(count):
        ids.append(executor.launch(f"job {number % 10}")["exec_id"])
        executor._get(ids[-1])._thread.join(10)
        time.sleep(0.002)  # the end times have to differ
    return ids


def _held(executor):
    return sum(len(job["stdout"]) for job in executor.list_jobs())


@pytest.mark.parametrize("receipts", [None, _Receipts(broken=True)])
def test_old_output_is_cut_when_there_is_no_receipt(receipts):
    executor = BackgroundExecutor(_Kernel, None, receipts=receipts)
    ids = _run(executor, 20)
    assert _held(executor) < 9 * SIZE
    old, new = executor.peek(ids[0]), executor.peek(ids[-1])
    assert old["status"] == "done"
    assert old["stdout"].startswith("0" * 4_000 + "\n...(only the first 4000")
    assert new["stdout"] == "9" * SIZE


def test_a_job_with_a_receipt_leaves_the_registry():
    receipts = _Receipts()
    executor = BackgroundExecutor(_Kernel, None, receipts=receipts)
    ids = _run(executor, 20)
    assert _held(executor) <= 8 * SIZE
    with pytest.raises(KeyError):  # the host then answers from the receipt
        executor.peek(ids[0])
    assert receipts.rows[ids[0]]["output"] == "0" * SIZE
    assert executor.peek(ids[-1])["stdout"] == "9" * SIZE


def test_a_few_jobs_keep_everything():
    executor = BackgroundExecutor(_Kernel, None)
    ids = _run(executor, 5)
    assert [len(executor.peek(item)["stdout"]) for item in ids] == [SIZE] * 5
