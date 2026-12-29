"""The branch list the app asks for shows the checkpoints without their captured state."""

from __future__ import annotations

import http.client
import json
import random
import threading

import pytest

from openai4s.config import Config, LLMConfig
from openai4s.host.session import SessionControlService
from openai4s.server import gateway, local_auth

STATE = (
    "artifact_versions",
    "environment_pins",
    "generation_refs",
    "capability_state",
    "permission_state",
    "recovery_recipe",
)
SOURCE = "a_line_of_an_earlier_cell = 1\n" * 200


@pytest.fixture
def app(tmp_path):
    cfg = Config(
        data_dir=tmp_path / "data",
        llm=LLMConfig(provider="deepseek", api_key="test"),
        max_turns=3,
        host="127.0.0.1",
        port=0,
    )
    cfg.ensure_dirs()
    with gateway.build_app_server(cfg) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        httpd.app_token = local_auth.load_or_mint(cfg.data_dir)
        try:
            yield httpd
        finally:
            httpd.shutdown()
            thread.join(timeout=5)


@pytest.fixture
def store(app):
    return app.runner.store


@pytest.fixture
def domain(app):
    return app.runner.session_domain


def _checkpoint(store, root, *, branch=None, **fields):
    fields.setdefault("reason", "cursor_cell")
    fields.setdefault("recovery_recipe", {"version": 1, "steps": [{"code": SOURCE}]})
    fields.setdefault("permission_state", {"rules": [SOURCE]})
    fields.setdefault("artifact_versions", ["v1", "v2"])
    return store.create_session_checkpoint(
        root_frame_id=root, branch_id=branch or root, workspace_tree_id=None, **fields
    )


def _session(store, seed=0, count=30):
    rng = random.Random(seed)
    root = store.new_frame(name="long", project_id="default")
    metadata = (
        None,
        {},
        {"plans": [{"plan_id": "p"}], "memories": [{"sha256": "0" * 64}]},
        {"undo_checkpoint_id": "cp-undo", "plans": []},
        {"requires_kernel_recovery": True, "undo_checkpoint_id": "cp-u"},
        {"requires_kernel_recovery": False},
        {"note": "the words undo_checkpoint_id inside a value"},
        {"nested": {"undo_checkpoint_id": "cp-nested"}},
    )
    branches = [root]
    for index in range(count):
        branch = rng.choice(branches)
        made = _checkpoint(
            store,
            root,
            branch=branch,
            metadata=rng.choice(metadata),
            internal=rng.random() < 0.7,
            message_cursor=rng.choice((None, index)),
            action_cursor=rng.choice((None, index)),
            cell_cursor=index,
            **(
                {"source_kind": "cell", "source_id": f"cell-{index}"}
                if rng.random() < 0.5
                else {}
            ),
        )
        if rng.random() < 0.15:
            fork = store.fork_session_branch(
                root_frame_id=root, from_checkpoint_id=made["checkpoint_id"], name="f"
            )
            branches.append(fork["branch_id"])
    return root


def _without_state(checkpoint):
    """What a summary must equal, derived from the full checkpoint."""
    expected = {key: value for key, value in checkpoint.items() if key not in STATE}
    expected["metadata"] = {
        key: checkpoint["metadata"][key]
        for key in ("requires_kernel_recovery", "undo_checkpoint_id")
        if key in checkpoint["metadata"]
    }
    return expected


@pytest.mark.parametrize("seed", range(6))
def test_summary_is_the_full_view_without_the_captured_state(store, domain, seed):
    root = _session(store, seed)

    full, summary = domain.branches(root), domain.branch_summary(root)

    for branch in full["branches"]:
        branch["checkpoints"] = [_without_state(cp) for cp in branch["checkpoints"]]
    # As text, because Python calls True and 1 equal and a client does not.
    assert json.dumps(summary, sort_keys=True) == json.dumps(full, sort_keys=True)


def test_summary_rows_follow_filter_order_and_limit(store):
    root = _session(store, 3, count=40)
    for filters in ({}, {"limit": 1}, {"limit": 7}, {"branch_id": root, "limit": 5}):
        full = store.list_session_checkpoints(root, **filters)
        assert store.list_session_checkpoint_summaries(root, **filters) == [
            _without_state(checkpoint) for checkpoint in full
        ]


@pytest.mark.parametrize("stored", ["{broken", "[1]", "null", '"undo_checkpoint_id"'])
def test_unusable_metadata_is_shown_as_none(store, stored):
    root = store.new_frame(name="old", project_id="default")
    made = _checkpoint(store, root)
    store._session_snapshots._connection.execute(
        "UPDATE session_checkpoints SET metadata=? WHERE checkpoint_id=?",
        (stored, made["checkpoint_id"]),
    )

    [summary] = store.list_session_checkpoint_summaries(root)

    assert summary["metadata"] == {}


def test_summary_does_not_decode_captured_state(store, domain, monkeypatch):
    root = _session(store, 1)

    def refuse(cls, row):
        raise AssertionError("a list decoded a whole checkpoint")

    monkeypatch.setattr(
        type(store._session_snapshots), "_decode_checkpoint", classmethod(refuse)
    )
    assert domain.branch_summary(root)["branches"]


def _get(app, path):
    connection = http.client.HTTPConnection("127.0.0.1", app.server_port, timeout=10)
    try:
        connection.request(
            "GET", "/api/v1" + path, headers={"X-OpenAI4S-Token": app.app_token}
        )
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def test_route_sends_state_only_to_callers_that_did_not_ask_for_the_summary(
    app, store, domain
):
    root = _session(store, 2)

    status, summary = _get(app, f"/frames/{root}/branches?view=summary")
    assert status == 200
    assert json.loads(summary) == domain.branch_summary(root)
    assert b"an_earlier_cell" not in summary

    for path in ("/branches", "/branches?view=", "/branches?view=other"):
        status, full = _get(app, f"/frames/{root}{path}")
        assert status == 200
        assert json.loads(full) == domain.branches(root)
        assert b"an_earlier_cell" in full


def test_unknown_session_fails_the_same_way(app):
    plain = _get(app, "/frames/missing/branches")
    summary = _get(app, "/frames/missing/branches?view=summary")
    assert plain[0] == summary[0] == 404
    assert json.loads(plain[1])["error"] == json.loads(summary[1])["error"]


class _OldDomain:
    """A runtime that has only the complete view."""

    def __init__(self, domain):
        self.branches = domain.branches
        self.recovery_status = domain.recovery_status


class _OldStore:
    def __init__(self, store):
        self._store = store

    def __getattr__(self, name):
        if name == "list_session_checkpoint_summaries":
            raise AttributeError(name)
        return getattr(self._store, name)


def test_agent_status_is_the_same_either_way(store, domain):
    root = _session(store, 4)

    new = SessionControlService(
        store, frame_id=lambda: root, domain=lambda: domain
    ).status({})
    old = SessionControlService(
        _OldStore(store), frame_id=lambda: root, domain=lambda: _OldDomain(domain)
    ).status({})

    assert new == old
    assert new["checkpoints"] and new["branches"]
