"""An edit that keeps size and time is still an edit."""

from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s.server.preview_engine import file_identity
from openscidesk.preview import routes, tabular

OLD = "gene,n\nTP53,10\n"
NEW = "gene,n\nTP53,11\n"


def _write(path: Path, text: str, when: int) -> None:
    """Rewrite in place, with the time a coarse clock would give both writes."""
    with path.open("r+") if path.exists() else path.open("w") as handle:
        handle.write(text)
    os.utime(path, ns=(when, when))


def _identity(path: Path):
    with path.open("rb") as handle:
        result = file_identity("x", handle)
        assert handle.tell() == 0
    return result


@pytest.fixture
def frozen_ctime(monkeypatch):
    """Both writes inside one clock tick: the change time does not help."""
    fstat = os.fstat

    def coarse(fd):
        st = fstat(fd)
        names = ("st_mode", "st_ino", "st_dev", "st_nlink", "st_size", "st_mtime_ns")
        return SimpleNamespace(
            **{name: getattr(st, name) for name in names}, st_ctime_ns=st.st_mtime_ns
        )

    monkeypatch.setattr("openai4s.server.preview_engine.cache.os", SimpleNamespace(fstat=coarse))


def test_two_writes_in_one_clock_tick(tmp_path, frozen_ctime):
    path, now = tmp_path / "t.csv", time.time_ns()
    _write(path, OLD, now)
    first = _identity(path)
    assert _identity(path) == first
    _write(path, NEW, now)
    second = _identity(path)
    assert second[0] != first[0] and second[1:] == first[1:]


def test_a_tool_that_keeps_the_old_time(tmp_path):
    path, long_ago = tmp_path / "t.csv", 1_700_000_000_000_000_000
    _write(path, OLD, long_ago)
    first = _identity(path)
    other = tmp_path / "new.csv"
    _write(other, NEW, long_ago)
    other.replace(path)
    assert _identity(path) != first


def test_a_file_at_rest_is_not_read(tmp_path, frozen_ctime):
    path = tmp_path / "t.csv"
    _write(path, OLD, 1_700_000_000_000_000_000)
    with path.open("rb") as handle:
        source, _stamp, _size = file_identity("x", handle)
    assert source.count("|") == 2


def test_previews_show_the_edit(tmp_path, monkeypatch, frozen_ctime):
    workspace = tmp_path / "data" / "workspaces" / "s1"
    workspace.mkdir(parents=True)
    path, now = workspace / "t.csv", time.time_ns()
    cfg = SimpleNamespace(data_dir=str(tmp_path / "data"), artifacts_dir=str(tmp_path / "a"))
    store = SimpleNamespace(get_frame=lambda fid: {"frame_id": fid, "root_frame_id": fid})
    runner = SimpleNamespace(active_workspace_for=lambda _sid: str(workspace))
    monkeypatch.setattr(routes.team_policy, "may_use_session", lambda *_: True)

    def rows():
        replies = []
        handler = SimpleNamespace(_json=lambda body, status=200: replies.append((status, body)))
        query = {"session_id": ["s1"], "path": ["t.csv"]}
        assert routes.handle(handler, "GET", "/table", query, cfg, store, runner)
        assert replies[-1][0] == 200, replies
        return replies[-1][1]["rows"], tabular.inspect_table(path, filename="t.csv")["rows"]

    _write(path, OLD, now)
    before = rows()
    _write(path, NEW, now)
    after = rows()
    assert "10" in str(before[0]) and "10" in str(before[1])
    assert "11" in str(after[0]) and "11" in str(after[1])
