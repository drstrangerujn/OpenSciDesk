"""Files read from a provider's storage must arrive complete."""

from __future__ import annotations

import errno
import os
import re
from pathlib import Path

import pytest

from openai4s_compute_provider._resident import ByocResident


class _Provider:
    token_scrub_regex = re.compile("(?!)")

    def __init__(self, chunks: list) -> None:
        self.chunks = chunks

    def read_file(self, _root: str, _path: str):
        yield from self.chunks


@pytest.fixture()
def read(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(ByocResident, "_stage", staticmethod(lambda _r: str(tmp_path)))

    def run(chunks: list, cap: int = 10**6) -> tuple[dict, bytes]:
        resident = ByocResident(_Provider(chunks))
        answer = resident._op_read_file({"root": "/v", "cap_bytes": cap})
        return answer, (tmp_path / "out.bin").read_bytes()

    return run


def test_partial_writes_are_continued(read, monkeypatch) -> None:
    real = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: real(fd, bytes(data[:7])))
    data = bytes(range(256)) * 4
    answer, stored = read([data[:300], b"", bytearray(data[300:])])
    assert stored == data
    assert answer == {"ok": True, "size": len(data)}


def test_a_full_disk_is_an_error_and_not_a_short_file(read, monkeypatch) -> None:
    real, calls = os.write, []

    def nearly_full(fd, data):
        calls.append(1)
        if len(calls) > 1:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(fd, bytes(data[:7]))

    monkeypatch.setattr(os, "write", nearly_full)
    with pytest.raises(OSError, match="No space left"):
        read([b"x" * 100])


def test_the_transfer_limit_still_applies(read) -> None:
    with pytest.raises(Exception, match="transfer cap"):
        read([b"x" * 60, b"x" * 60], cap=100)
