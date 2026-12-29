"""The heatmap counts in slices, and counts exactly what one query would."""

from __future__ import annotations

import random
import threading
import time
from collections import Counter

import pytest

from openai4s.storage.frames import visible_session_clause
from openai4s.store import Store
from openscidesk import activity_routes as activity

DAY = 86_400_000
TABLES = (
    ("messages", "root_frame_id"),
    ("frame_steps", "frame_id"),
    ("action_groups", "root_frame_id"),
)


@pytest.fixture(params=["UTC", "Asia/Kathmandu", "America/St_Johns", "Pacific/Apia"])
def zone(request, monkeypatch):
    monkeypatch.setenv("TZ", request.param)
    time.tzset()
    yield request.param
    monkeypatch.undo()
    time.tzset()


def _fill(store: Store, *, seed: int, rows: int) -> list[str]:
    rng = random.Random(seed)
    now = int(time.time() * 1000)
    connection = store._conn
    connection.execute("PRAGMA foreign_keys=OFF")
    projects = [
        store.create_project(name=name, description="", context="")["project_id"]
        for name in ("Same", "Same", "Other", "Empty")
    ]
    frames = [
        store.new_frame(name="S", project_id=rng.choice(projects[:3]), status="completed")
        for _ in range(8)
    ]
    # Rows of a session that no longer exists are not counted, and rows of a
    # project that no longer exists count for the days only.
    connection.execute("UPDATE frames SET project_id='gone' WHERE frame_id=?", (frames[0],))
    owners = [*frames, "no-such-frame"]
    for number, frame in enumerate(frames[:-1]):  # The last one has no owner.
        connection.execute(
            "INSERT INTO session_owners(session_id,user_id,visibility) VALUES(?,?,?)",
            (frame, f"u{number % 2}", "private"),
        )

    def moment() -> int | float:
        value = now - int(rng.random() * 430 * DAY) + rng.choice([0, 0, 0, 3 * DAY])
        kind = rng.randrange(12)
        if kind == 0:
            return value // 1000  # Older rows hold seconds.
        if kind == 1:
            return value + 0.5
        if kind == 2:
            return value - value % DAY + rng.choice([-1, 0, 1])
        return value

    for number in range(rows):
        owner = rng.choice(owners)
        connection.execute(
            "INSERT INTO messages(message_id,root_frame_id,seq,role,created_at) "
            "VALUES(?,?,?,'user',?)",
            (f"m{number}", owner, number, moment()),
        )
        connection.execute(
            "INSERT INTO frame_steps(step_id,frame_id,seq,kind,created_at,updated_at) "
            "VALUES(?,?,?,'code',?,0)",
            (f"s{number}", owner, number, moment()),
        )
        connection.execute(
            "INSERT INTO action_groups"
            "(group_id,root_frame_id,branch_id,turn_id,ordinal,kind,created_at) "
            "VALUES(?,?,?,'t',?,'code',?)",
            (f"g{number}", owner, owner, number, moment()),
        )
    for table, _owner in TABLES:  # Leave holes in the row ids.
        connection.execute(f"DELETE FROM {table} WHERE rowid % 7 = 3")
    connection.commit()
    return projects


def _one_query(store, table, owner, *, scope, visible_to, start_ms, start_s):
    """The two aggregate queries this replaced."""

    day = activity._day_expr("x.created_at")
    pred, params = activity._window_start_pred("x.created_at", start_ms, start_s)
    clause, visible = "", []
    if visible_to is not None:
        clause, visible = visible_session_clause(visible_to, table="f")
        clause = f" AND {clause}"
    source = f"FROM {table} x JOIN frames f ON f.frame_id = x.{owner} "
    scoped = " AND f.project_id = ?" if scope else ""
    days = store._conn.execute(
        f"SELECT {day} AS d, COUNT(*) {source}"
        f"WHERE x.created_at IS NOT NULL AND {pred}{scoped}{clause} GROUP BY d",
        [*params, *([scope] if scope else []), *visible],
    ).fetchall()
    projects = store._conn.execute(
        f"SELECT p.project_id, COUNT(*) {source}"
        "JOIN projects p ON p.project_id = f.project_id "
        f"WHERE x.created_at IS NOT NULL AND {pred}{clause} GROUP BY p.project_id",
        [*params, *visible],
    ).fetchall()
    return dict(map(tuple, days)), dict(map(tuple, projects))


@pytest.mark.parametrize("hold", [1, 7, 64, 10_000])
def test_slices_count_what_one_query_counts(tmp_path, monkeypatch, zone, hold):
    monkeypatch.setattr(activity, "_ROWS_PER_HOLD", hold)
    store = Store(tmp_path / "s.db")
    projects = _fill(store, seed=hold, rows=260)
    known = {row[0] for row in store._conn.execute("SELECT project_id FROM projects")}
    seen: Counter[str | None] = Counter()
    for visible_to in (None, "u0", "nobody"):
        where, params = "1=1", []
        if visible_to is not None:
            where, params = visible_session_clause(visible_to, table="f")
        frames = dict(
            map(
                tuple,
                store._conn.execute(
                    f"SELECT f.frame_id, f.project_id FROM frames f WHERE {where}", params
                ),
            )
        )
        for scope in (None, projects[0], "gone", "unknown"):
            for weeks in (12, 53):
                start_ms, start_s = activity._heatmap_window_start(weeks)
                for table, owner in TABLES:
                    per_project, per_moment = activity._count_rows(
                        store, table, owner, frames, scope, start_ms, start_s
                    )
                    dates = activity._local_dates(store, per_moment)
                    days: Counter[str] = Counter()
                    for moment, count in per_moment.items():
                        days[dates[moment]] += count
                    expected = _one_query(
                        store,
                        table,
                        owner,
                        scope=scope,
                        visible_to=visible_to,
                        start_ms=start_ms,
                        start_s=start_s,
                    )
                    counted = {p: n for p, n in per_project.items() if p in known}
                    assert (dict(days), counted) == expected
                    seen[visible_to] += sum(days.values())
    assert seen[None] > seen["u0"] > 100
    assert not seen["nobody"]


def test_payload_totals(tmp_path, monkeypatch):
    monkeypatch.setattr(activity, "_ROWS_PER_HOLD", 9)
    store = Store(tmp_path / "s.db")
    _fill(store, seed=5, rows=120)
    payload = activity._heatmap_payload(
        store, scope_pid=None, weeks=53, visible_to=None
    )
    summary = payload["summary"]
    for field in ("messages", "steps", "actions"):
        assert summary[f"total_{field}"] == sum(
            day[field] for day in payload["days"].values()
        )
        assert summary[f"total_{field}"] > 0
    totals = [item["total"] for item in payload["top_projects"]]
    assert totals == sorted(totals, reverse=True)


def test_empty_store(tmp_path):
    payload = activity._heatmap_payload(
        Store(tmp_path / "s.db"), scope_pid=None, weeks=12, visible_to=None
    )
    assert payload["days"] == {}
    assert payload["top_projects"] == []


def test_the_lock_is_free_between_slices(tmp_path, monkeypatch):
    monkeypatch.setattr(activity, "_ROWS_PER_HOLD", 10)
    store = Store(tmp_path / "s.db")
    _fill(store, seed=2, rows=100)

    class Watched:
        """The store's lock, noting that another thread can take it in between."""

        def __init__(self, lock) -> None:
            self.lock = lock
            self.holds = 0
            self.taken_by_another = 0

        def __enter__(self):
            self.lock.acquire()
            self.holds += 1

        def __exit__(self, *_error):
            self.lock.release()
            thread = threading.Thread(target=self._try)
            thread.start()
            thread.join()

        def _try(self) -> None:
            if self.lock.acquire(blocking=False):
                self.taken_by_another += 1
                self.lock.release()

    watched = Watched(store._lock)
    monkeypatch.setattr(store, "_lock", watched)
    activity._heatmap_payload(store, scope_pid=None, weeks=53, visible_to=None)
    assert watched.holds > 25
    assert watched.taken_by_another == watched.holds


def test_a_new_row_is_counted_next_time(tmp_path, monkeypatch):
    monkeypatch.setattr(activity, "_ROWS_PER_HOLD", 10)
    store = Store(tmp_path / "s.db")
    _fill(store, seed=3, rows=50)
    frames = dict(map(tuple, store._conn.execute("SELECT frame_id, project_id FROM frames")))
    per_project, _moments = activity._count_rows(
        store, "messages", "root_frame_id", frames, None, 0, 0
    )
    before = sum(per_project.values())
    store.add_message(
        root_frame_id=next(iter(frames)), frame_id=None, role="user", content="x"
    )
    per_project, _moments = activity._count_rows(
        store, "messages", "root_frame_id", frames, None, 0, 0
    )
    assert sum(per_project.values()) == before + 1
