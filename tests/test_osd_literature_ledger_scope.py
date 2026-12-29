"""A literature review only reads and writes a ledger its caller may use."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openscidesk.connectors import routes
from openscidesk.connectors.literature_ledger import LiteratureLedger

MEMBERS = {("alpha", "alice")}
SESSION_OWNER = {"alice-session": "alice", "bob-session": "bob"}


class _Governance:
    def is_project_participant(self, project_id: str, user_id: str) -> bool:
        return (project_id, user_id) in MEMBERS


class _Team:
    def session_owner(self, session_id: str) -> dict | None:
        owner = SESSION_OWNER.get(session_id)
        return {"user_id": owner} if owner else None


class _Store:
    governance = _Governance()
    team = _Team()

    def __init__(self, data_dir: Path) -> None:
        self.db_path = str(data_dir / "openai4s.db")


@pytest.fixture
def review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = _Store(tmp_path)
    searched: list[str] = []

    class _Connector:
        def __init__(self, **_options) -> None:
            pass

        def search(self, name: str, text: str, *, limit: int) -> dict:
            searched.append(text)
            return {"results": [{"title": text, "doi": f"10.1000/{text}"}]}

    monkeypatch.setattr(routes, "UnifiedScienceConnector", _Connector)

    def call(user: str | None, query: str = "paper", **scope) -> tuple[int, dict]:
        out: list[tuple[int, dict]] = []
        handler = SimpleNamespace(
            _team_identity=user
            and SimpleNamespace(user_id=user, is_admin=user == "root"),
            _body=lambda: {"query": query, "databases": ["pubmed"], **scope},
            _json=lambda payload, status=200: out.append((status, payload)),
        )
        assert routes.handle(
            handler, "POST", "/literature-review", {}, None, store, None
        )
        return out[-1]

    call.searched = searched
    call.dir = tmp_path / "literature-ledgers"
    return call


@pytest.mark.parametrize(
    "scope",
    [
        {"project_id": "alpha"},
        {"project": "alpha"},
        {"session_id": "alice-session"},
        {"session": "alice-session"},
        {"project_id": "alpha", "session_id": "bob-session"},
        {"project_id": "unknown"},
    ],
)
def test_other_members_ledger_is_refused_and_untouched(review, scope):
    review("root", "private", **{k: v for k, v in scope.items()})
    before = {p.name: p.read_bytes() for p in review.dir.iterdir()}
    review.searched.clear()

    status, payload = review("bob", "intruder", **scope)

    assert status == 404
    assert "records" not in payload and "private" not in str(payload)
    assert {p.name: p.read_bytes() for p in review.dir.iterdir()} == before
    assert review.searched == []


def test_members_and_single_user_mode_keep_their_ledger(review):
    assert review("alice", "one", project_id="alpha")[0] == 200
    assert review("alice", "two", project_id="alpha")[1]["count"] == 2
    assert review("bob", "one", session_id="bob-session")[1]["count"] == 1
    assert review(None, "one", project_id="anything")[0] == 200
    status, payload = review("bob", "one")  # no scope: nothing is stored
    assert (status, payload["ledger_path"]) == (200, None)


def test_reply_names_the_ledger_without_the_server_path(review, tmp_path):
    _, payload = review("alice", "one", project_id="alpha")
    assert payload["ledger_path"] == "literature-ledgers/alpha.jsonl"
    assert str(tmp_path) not in str(payload)


def test_scopes_with_similar_names_have_their_own_files(review):
    names = ["a_b", "a/b", "a b", "x" * 64, "x" * 65, "x" * 66]
    for index, name in enumerate(names):
        _, payload = review(None, f"paper{index}", project_id=name)
        assert payload["count"] == 1, name
    assert len(list(review.dir.iterdir())) == len(names)


def test_reviews_at_the_same_time_keep_every_record(review, monkeypatch):
    save = LiteratureLedger.save

    def slow_save(self, path=None):
        time.sleep(0.02)  # widen the gap between reading and writing
        return save(self, path)

    monkeypatch.setattr(LiteratureLedger, "save", slow_save)
    failures: list[object] = []

    def work(index: int) -> None:
        try:
            status, _ = review(None, f"paper{index}", project_id="alpha")
            assert status == 200
        except BaseException as error:  # noqa: BLE001 - reported below
            failures.append(error)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert failures == []
    assert len(LiteratureLedger(review.dir / "alpha.jsonl")) == 8
