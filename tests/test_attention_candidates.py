"""Attention reads only sessions that can have a card, and misses none."""

from __future__ import annotations

import json
import random
import time

import pytest

from openai4s import permissions
from openai4s.config import Config, LLMConfig
from openai4s.server import attention
from openai4s.server import gateway as gateway_mod
from openai4s.server.session_package import session_import_quarantine_key
from openai4s.storage.snapshots import revert_recovery_setting_key


@pytest.fixture()
def runner(tmp_path):
    config = Config(
        data_dir=tmp_path / "data",
        llm=LLMConfig(provider="deepseek", api_key="test-key"),
        max_turns=3,
        host="127.0.0.1",
        port=0,
    )
    config.ensure_dirs()
    with gateway_mod.build_app_server(config) as httpd:
        yield httpd.runner


def _reading_everything(runner) -> attention.AttentionService:
    """The service without the shortcut: every projection of every session."""

    return attention.AttentionService(
        runner.store,
        workbench=runner.workbench,
        recovery_status=runner.session_domain.recovery_status,
        recovery_actions=runner.session_domain.recovery_actions,
        execution_snapshot=runner.executions.snapshot,
        workspace_key=lambda root: attention.workspace_key_for(runner, root),
    )


def _insert(store, table: str, **values) -> None:
    names = ",".join(values)
    marks = ",".join("?" * len(values))
    with store._lock:
        store._conn.execute(
            f"INSERT INTO {table}({names}) VALUES({marks})", tuple(values.values())
        )
        store._conn.commit()


class _Sessions:
    """Sessions given random records of every kind a card is built from."""

    def __init__(self, runner, seed: int, count: int) -> None:
        self.runner, self.store = runner, runner.store
        self.rng = random.Random(seed)
        self.number = 0
        self.now = int(time.time() * 1000)
        projects = [
            self.store.create_project(name=f"p{n}", description="", context="")[
                "project_id"
            ]
            for n in range(3)
        ]
        self.roots = []
        for n in range(count):
            project = self.rng.choice(projects)
            root = self.store.new_frame(name=f"session {n}", project_id=project)
            self.roots.append(root)
            for kind in self.rng.sample(self.KINDS, self.rng.choice((0, 0, 1, 1, 2, 4))):
                getattr(self, "_" + kind)(root)
        # Records of sessions that are not listed must not leak in.
        self._approval("elsewhere")
        self._delegation("elsewhere")

    KINDS = "approval branch recovery generation marker delegation compute review".split()

    def _next(self) -> int:
        self.number += 1
        return self.number

    def _approval(self, root):
        for _ in range(self.rng.randint(1, 2)):
            n = self._next()
            _insert(
                self.store,
                "permission_requests",
                decision_id=f"d{n}",
                root_frame_id=root,
                frame_id=root,
                tool="bash",
                payload=json.dumps({"decision_id": f"d{n}"}),
                state=self.rng.choice(("pending", "pending", "approved", "denied")),
                created_at=self.now + n,
                expires_at=self.rng.choice((None, self.now - 1000, self.now + 10**7)),
            )

    def _branch(self, root):
        _insert(
            self.store,
            "session_branch_selection",
            root_frame_id=root,
            current_branch_id=f"br-{root}",
            updated_at=self.now,
        )

    def _recovery(self, root):
        for sequence in range(1, self.rng.randint(2, 4)):
            n = self._next()
            _insert(
                self.store,
                "recovery_journal",
                entry_id=f"e{n}",
                recovery_id=f"r-{root}",
                root_frame_id=root,
                branch_id=self.rng.choice((root, self.store.active_session_branch(root))),
                sequence=n,
                phase=self.rng.choice(("build", "replay", "publish", "revert_workspace")),
                status=self.rng.choice(("completed", "failed", "partial", "started")),
                detail="{}",
                created_at=self.now + n,
            )

    def _generation(self, root):
        for ordinal in range(1, self.rng.randint(2, 4)):
            _insert(
                self.store,
                "kernel_generations",
                generation_id=f"g{self._next()}",
                root_frame_id=root,
                branch_id=self.store.active_session_branch(root),
                language=self.rng.choice(("python", "r")),
                ordinal=ordinal,
                state=self.rng.choice(
                    ("active", "busy", "crashed", "failed", "partial", "released")
                ),
                started_at=self.now,
                last_activity_at=self.now,
            )

    def _marker(self, root):
        key = self.rng.choice((session_import_quarantine_key, revert_recovery_setting_key))
        self.store.set_setting(key(root), json.dumps({"state": "recovery_required"}))

    def _delegation(self, root):
        common = dict(owner_instance_id="o", runner_instance_id="r")
        _insert(
            self.store,
            "delegation_sessions",
            root_frame_id=root,
            budget_limit=5,
            created_at=self.now,
            updated_at=self.now,
            **common,
        )
        for _ in range(self.rng.randint(1, 3)):
            _insert(
                self.store,
                "delegation_children",
                root_frame_id=root,
                child_id=f"c{self._next()}",
                depth=1,
                status=self.rng.choice(("running", "pending", "done", "failed")),
                created_at=self.now / 1000,
                **common,
            )

    def _compute(self, root):
        for _ in range(self.rng.randint(1, 3)):
            n = self._next()
            _insert(
                self.store,
                "compute_jobs",
                job_id=f"j{n}",
                provider="ssh",
                status=self.rng.choice(
                    ("running", "queued", "unknown", "succeeded", "failed", "cancelled")
                ),
                owner_key=attention.workspace_key_for(self.runner, root),
                created_at=self.now + n,
                updated_at=self.now + n,
            )

    def _review(self, root):
        self.store.set_setting(
            f"osd.review.latest:{root}",
            json.dumps(
                {
                    "status": self.rng.choice(("completed_with_issues", "verified")),
                    "review_run_id": f"run-{root}",
                    "gates_completion": False,
                    "updated_at": self.now + self._next(),
                }
            ),
        )


@pytest.mark.parametrize("seed", range(6))
def test_cards_match_reading_every_session(runner, seed, monkeypatch):
    sessions = _Sessions(runner, seed, count=40)
    # A card can also be waiting in memory only, on a live turn.
    in_memory = sessions.rng.choice(sessions.roots)
    broker = permissions.broker()
    monkeypatch.setitem(broker._by_root, in_memory, {"live"})
    monkeypatch.setitem(
        broker._pending,
        "live",
        type("Pending", (), {"payload": {"decision_id": "live"}})(),
    )

    fast, full = attention.service_for(runner), _reading_everything(runner)
    kinds = set()
    for options in ({}, {"include_results": True}):
        cursor = None
        while True:
            page = fast.list(limit=7, cursor=cursor, **options)
            assert page == full.list(limit=7, cursor=cursor, **options)
            kinds |= {item["source_kind"] for item in page["items"]}
            cursor = page["next_cursor"]
            if not cursor:
                break
    assert {"approval", "recovery", "blocked", "compute", "running"} <= kinds
    cards = fast.list(limit=100)["items"]
    assert any(
        card["source_kind"] == "approval" and card["frame_id"] == in_memory
        for card in cards
    )


def test_expired_requests_are_still_timed_out(runner):
    store = runner.store
    root = store.new_frame(name="s", project_id="default")
    past = int(time.time() * 1000) - 1000
    _insert(
        store,
        "permission_requests",
        decision_id="old",
        root_frame_id="not listed",
        tool="bash",
        state="pending",
        created_at=past,
        expires_at=past,
    )
    assert root
    attention.service_for(runner).list()
    (row,) = store.list_permission_requests(root_frame_id="not listed")
    assert row["state"] == "timed_out"


def test_a_failing_shortcut_reads_everything(runner, monkeypatch):
    _Sessions(runner, 1, count=10)
    expected = _reading_everything(runner).list(include_results=True)

    def broken(*_args):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(runner.store, "sessions_with_attention_records", broken)
    assert attention.service_for(runner).list(include_results=True) == expected
    assert expected["items"]


def _queries(store, call) -> int:
    count = 0

    def trace(_statement):
        nonlocal count
        count += 1

    store._conn.set_trace_callback(trace)
    try:
        call()
    finally:
        store._conn.set_trace_callback(None)
    return count


def test_idle_sessions_add_no_queries(runner):
    service = attention.service_for(runner)

    def read():
        service.list(include_results=True)

    for n in range(5):
        runner.store.new_frame(name=f"s{n}", project_id="default")
    few = _queries(runner.store, read)
    for n in range(75):
        runner.store.new_frame(name=f"t{n}", project_id="default")
    assert _queries(runner.store, read) == few
