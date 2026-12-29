"""A search over old sessions does not hold up everything else."""

from __future__ import annotations

import threading

import openai4s.storage.frames as frames_module
from openai4s.store import Store


def _session(store, number, code):
    store._conn.execute(
        "INSERT INTO frames(frame_id,kind,name,status,depth,project_id,created_at,"
        "updated_at) VALUES(?,'turn',?,'done',0,'default',?,1)",
        (f"f{number}", f"session {number}", number),
    )
    store._conn.execute(
        "INSERT INTO execution_log(producing_cell_id,frame_id,code,code_hash,stdout,"
        "created_at) VALUES(?,?,?,'h','out',1)",
        (f"c{number}", f"f{number}", code),
    )


class _CountingLock:
    """The Store lock, noting how often it is taken from outside."""

    def __init__(self, lock) -> None:
        self.lock, self.entered = lock, 0

    def __enter__(self):
        self.entered += 1
        return self.lock.__enter__()

    def __exit__(self, *exc):
        return self.lock.__exit__(*exc)


def test_another_thread_gets_the_store_between_sessions(tmp_path, monkeypatch) -> None:
    store = Store(tmp_path / "s.db")
    try:
        for number in range(6):
            _session(store, number, "import pandas" if number % 2 else "x = 1")
        store._conn.commit()
        frames = store._frames
        lock = frames._lock = _CountingLock(frames._lock)
        free = []

        class Watching:
            def search(self, text):
                # While a session's text is matched, others can use the Store.
                def probe():
                    got = lock.lock.acquire(timeout=0.5)
                    free.append(got)
                    if got:
                        lock.lock.release()

                other = threading.Thread(target=probe)
                other.start()
                other.join()
                return "pandas" in text

        monkeypatch.setattr(frames_module.re, "compile", lambda *a, **k: Watching())
        found = store.search_frames("pandas", project_id="default", limit=2)
        monkeypatch.undo()
        assert [row["frame_id"] for row in found] == ["f5", "f3"]
        assert free == [True] * 3
        assert lock.entered == 4
    finally:
        store.close()
