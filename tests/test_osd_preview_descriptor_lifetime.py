"""A preview build reads its own file, even after the request has given up."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openscidesk.preview import routes

SID = "s1"


class _Handler:
    def __init__(self) -> None:
        self.replies: list[tuple[int, dict]] = []

    def _body(self) -> dict:
        return {}

    def _json(self, payload: dict, status: int = 200) -> None:
        self.replies.append((status, payload))


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data = tmp_path / "data"
    workspace = data / "workspaces" / SID
    workspace.mkdir(parents=True)
    cfg = SimpleNamespace(data_dir=str(data), artifacts_dir=str(tmp_path / "artifacts"))
    store = SimpleNamespace(
        get_frame=lambda fid: {"frame_id": fid, "root_frame_id": fid}
    )
    runner = SimpleNamespace(active_workspace_for=lambda _sid: str(workspace))
    monkeypatch.setattr(routes.team_policy, "may_use_session", lambda *_: True)

    def get(route: str, name: str) -> tuple[int, dict]:
        handler = _Handler()
        assert routes.handle(
            handler, "GET", route, {"session_id": [SID], "path": [name]},
            cfg, store, runner,
        )
        return handler.replies[-1]

    return workspace, get


def _open_descriptors(workspace: Path) -> int:
    """Descriptors on this test's own files.

    Other tests leave servers and stores behind in the same process, whose
    descriptors close whenever their threads get to it.
    """
    root = str(workspace.parents[2])
    count = 0
    for name in os.listdir("/proc/self/fd"):
        try:
            count += os.readlink(f"/proc/self/fd/{name}").startswith(root)
        except OSError:
            pass  # closed since the listing
    return count


needs_proc = pytest.mark.skipif(
    not Path("/proc/self/fd").is_dir(), reason="needs /proc/self/fd"
)


@needs_proc
def test_late_build_never_reads_a_recycled_descriptor(world, tmp_path, monkeypatch):
    workspace, get = world
    (workspace / "mine.txt").write_text("MINE")
    other = tmp_path / "other-session.txt"
    other.write_text("SECRET OF ANOTHER SESSION")
    started, go = threading.Event(), threading.Event()
    seen: list[str] = []

    def slow(path, *, filename):
        started.set()
        assert go.wait(10)
        seen.append(Path(path).read_text())
        return {"text": seen[-1]}

    monkeypatch.setitem(routes._ROUTES, "/tree", (slow, ()))
    monkeypatch.setattr(routes, "_PREVIEW_BUILD_TIMEOUT", 0.05)
    status, _ = get("/tree", "mine.txt")
    assert status == 504 and started.is_set()

    # The request is over. Whatever numbers it released now name other files.
    handles = [other.open() for _ in range(64)]
    try:
        go.set()
        deadline = time.monotonic() + 10
        while not seen and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        for handle in handles:
            handle.close()
    assert seen == ["MINE"]

    monkeypatch.setattr(routes, "_PREVIEW_BUILD_TIMEOUT", 10)
    status, payload = get("/tree", "mine.txt")
    assert (status, payload["text"]) == (200, "MINE")


@needs_proc
def test_no_descriptor_is_left_behind(world, monkeypatch):
    workspace, get = world

    def read(path, *, filename):
        text = Path(path).read_text()
        if text.startswith("bad"):
            raise ValueError("unreadable")
        return {"text": text}

    monkeypatch.setitem(routes._ROUTES, "/tree", (read, ()))
    (workspace / "warm.txt").write_text("warm")
    get("/tree", "warm.txt")
    before = _open_descriptors(workspace)
    for index in range(20):
        (workspace / f"{index}.txt").write_text(("bad" if index % 2 else "ok") + str(index))
        first = get("/tree", f"{index}.txt")
        again = get("/tree", f"{index}.txt")  # cached, or built and refused again
        assert first[0] == again[0] == (400 if index % 2 else 200)
    assert _open_descriptors(workspace) == before


@needs_proc
def test_requests_that_share_a_build_release_their_descriptors(world, monkeypatch):
    workspace, get = world
    (workspace / "shared.txt").write_text("shared")
    go = threading.Event()
    builds: list[int] = []

    def slow(path, *, filename):
        builds.append(1)
        assert go.wait(10)
        return {"text": Path(path).read_text()}

    monkeypatch.setitem(routes._ROUTES, "/tree", (slow, ()))
    before = _open_descriptors(workspace)
    replies: list[tuple[int, dict]] = []
    threads = [
        threading.Thread(target=lambda: replies.append(get("/tree", "shared.txt")))
        for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    time.sleep(0.2)
    go.set()
    for thread in threads:
        thread.join(10)
    assert [status for status, _ in replies] == [200] * 8
    assert len(builds) == 1
    deadline = time.monotonic() + 5
    while _open_descriptors(workspace) != before and time.monotonic() < deadline:
        time.sleep(0.01)
    assert _open_descriptors(workspace) == before
