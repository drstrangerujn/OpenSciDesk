"""Timeline pages read only the groups they show, and show what they always did."""

from __future__ import annotations

import random

import pytest

from openai4s.server.action_timeline import ActionTimelineService
from openai4s.server.global_views import GlobalResearchViewService
from openai4s.store import Store


class WholeBranchStore:
    """A store without the page readers: the service reads each whole branch."""

    def __init__(self, store: Store) -> None:
        self._store = store

    def __getattr__(self, name: str):
        if name.startswith("action_timeline_"):
            raise AttributeError(name)
        return getattr(self._store, name)


def _views(store):
    timeline = ActionTimelineService(store)
    return timeline, GlobalResearchViewService(store, timeline)


def _ledger(store: Store, *, sessions: int, groups: int, seed: int) -> tuple[str, list[str]]:
    rng = random.Random(seed)
    project = store.create_project(name="P", description="", context="")["project_id"]
    roots = []
    for number in range(sessions):
        root = store.new_frame(
            name=f"Session {number}", project_id=project, status="completed"
        )
        roots.append(root)
        for branch in (root, f"{root}-fork"):
            for ordinal in range(rng.randrange(groups + 1)):
                kind = rng.choice(["user", "code", "native_tools", "terminal"])
                group = store._actions.append_group(
                    root_frame_id=root,
                    branch_id=branch,
                    turn_id=f"t{ordinal // 3}",
                    kind=kind,
                    assistant_message={"role": "user", "content": f"Ask {ordinal}"},
                    usage={"input_tokens": ordinal},
                    # Few distinct values: ties and clocks that step back.
                    created_at=1_790_000_000_000 + rng.randrange(6),
                )["group_id"]
                for sequence in range(rng.randrange(4)):
                    store._actions.append_event(
                        group_id=group,
                        type=rng.choice(["proposed", "result", "observation", "failed"]),
                        canonical_arguments={"name": "read_file", "code": f"x = {sequence}"},
                        result={"status": "ok", "filename": f"f{sequence}.csv"},
                        resource_keys=["file:a"],
                    )
                for attempt in range(rng.randrange(3)):
                    store._actions.allocate_attempt(
                        group_id=group, producing_cell_id=f"{group}-{attempt}"
                    )
    return project, roots


@pytest.fixture
def store(tmp_path):
    opened = Store(tmp_path / "openai4s.db")
    opened._conn.execute("PRAGMA synchronous=OFF")  # throwaway data
    yield opened
    opened.close()


@pytest.mark.parametrize("seed", range(4))
def test_pages_match_a_read_of_the_whole_branch(store, seed):
    _project, roots = _ledger(store, sessions=2, groups=14, seed=seed)
    paged, _ = _views(store)
    whole, _ = _views(WholeBranchStore(store))
    cursors = [{}]
    for ordinal in (0, 1, 5, 13, 99, 2**70):
        cursors.append({"before_ordinal": ordinal})
    for ordinal in (0, 1, 5, 13, 99):
        cursors.append({"after_ordinal": ordinal})
    for root in roots:
        for branch in (None, root, f"{root}-fork", "unknown"):
            for cursor in cursors:
                for limit in (1, 4, 500):
                    query = {"branch_id": branch, "limit": limit, **cursor}
                    assert paged.get(root, **query) == whole.get(root, **query), query


@pytest.mark.parametrize("seed", range(4))
def test_project_view_matches_a_read_of_every_session(store, seed):
    project, _roots = _ledger(store, sessions=6, groups=12, seed=seed)
    _, paged = _views(store)
    _, whole = _views(WholeBranchStore(store))
    for limit in (1, 2, 7, 25, 2000):
        assert paged.timeline_view(project, limit=limit) == whole.timeline_view(
            project, limit=limit
        ), limit


def test_views_do_not_decode_groups_they_leave_out(store, monkeypatch):
    project, roots = _ledger(store, sessions=5, groups=40, seed=11)
    decoded = []
    normalize = store._actions._normalize_group

    def counting(row, *, events):
        decoded.append(row["group_id"])
        return normalize(row, events=events)

    monkeypatch.setattr(store._actions, "_normalize_group", counting)
    timeline, views = _views(store)
    assert views.timeline_view(project, limit=6)["count"] == 6
    assert len(decoded) == 6
    decoded.clear()
    assert timeline.get(roots[0], limit=3)["count"] == len(decoded) <= 3


def test_a_session_deleted_during_the_read_is_left_out(store, monkeypatch):
    project, _roots = _ledger(store, sessions=3, groups=9, seed=2)
    timeline, views = _views(store)
    before = views.timeline_view(project, limit=500)
    gone = before["groups"][0]["root_frame_id"]
    read = timeline.groups_at

    def groups_at(root, ordinals):
        if root == gone:
            store._conn.execute("DELETE FROM action_groups WHERE root_frame_id=?", (root,))
        return read(root, ordinals)

    monkeypatch.setattr(timeline, "groups_at", groups_at)
    after = views.timeline_view(project, limit=500)
    assert after["groups"] == [
        group for group in before["groups"] if group["root_frame_id"] != gone
    ]
    assert after["count"] == len(after["groups"])


@pytest.mark.parametrize(
    "query",
    [
        {"after_ordinal": -1},
        {"before_ordinal": -1},
        {"after_ordinal": 1, "before_ordinal": 2},
        {"limit": 0},
        {"limit": 501},
    ],
)
def test_invalid_cursors_are_still_refused(store, query):
    _project, roots = _ledger(store, sessions=1, groups=3, seed=1)
    timeline, _ = _views(store)
    with pytest.raises(ValueError):
        timeline.get(roots[0], **query)
