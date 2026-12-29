"""A rewrite right after a snapshot is seen on a kernel with coarse file times."""

from __future__ import annotations

import os
import sys
import time
from types import SimpleNamespace

import pytest

from openai4s.server import artifacts
from openai4s.server.artifacts import ArtifactManager

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux file times"
)
_TICK = 4_000_000


@pytest.fixture()
def coarse(monkeypatch):
    """File times quantized to a 4 ms Linux CONFIG_HZ=250 coarse tick."""

    real = os.fstat

    def fstat(descriptor):
        status = real(descriptor)
        fields = {
            name: getattr(status, name) for name in dir(status) if name[:3] == "st_"
        }
        fields["st_ctime_ns"] -= fields["st_ctime_ns"] % _TICK
        return SimpleNamespace(**fields)

    monkeypatch.setattr(artifacts.os, "fstat", fstat)


@pytest.fixture()
def manager(monkeypatch):
    monkeypatch.setenv(artifacts.CONTENT_FINGERPRINT_ENV, "0")
    return ArtifactManager.__new__(ArtifactManager)


def test_a_same_length_rewrite_with_its_old_mtime_is_seen(
    tmp_path, coarse, manager
) -> None:
    path = tmp_path / "counts.csv"
    missed = 0
    for _ in range(20):
        path.write_text("a,1\n")
        kept = path.stat().st_mtime_ns
        before = manager.snapshot(tmp_path)
        path.write_text("a,2\n")
        os.utime(path, ns=(kept, kept))
        missed += manager.snapshot(tmp_path) == before
    assert missed == 0


def test_real_filesystem_same_length_rewrite_is_seen(tmp_path, manager) -> None:
    path = tmp_path / "counts_real.csv"
    missed = 0
    for _ in range(20):
        path.write_text("a,1\n")
        kept = path.stat().st_mtime_ns
        before = manager.snapshot(tmp_path)
        path.write_text("a,2\n")
        os.utime(path, ns=(kept, kept))
        missed += manager.snapshot(tmp_path) == before
    assert missed == 0


def test_a_settled_workspace_is_not_waited_for(tmp_path, manager, monkeypatch) -> None:
    (tmp_path / "old.csv").write_text("a,1\n")
    time.sleep(0.02)
    monkeypatch.setattr(
        artifacts.time, "sleep", lambda _s: pytest.fail("waited for nothing")
    )
    manager.snapshot(tmp_path)


def test_a_clock_set_back_does_not_stall_a_cell(tmp_path, manager, monkeypatch) -> None:
    (tmp_path / "f.csv").write_text("a,1\n")
    monkeypatch.setattr(artifacts.time, "time_ns", lambda: 1_000_000_000)
    monkeypatch.setattr(artifacts.time, "sleep", lambda _s: pytest.fail("stalled"))
    manager.snapshot(tmp_path)
