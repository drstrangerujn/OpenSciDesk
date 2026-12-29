"""Kernel recovery after the daemon that ran it, or its kernel, is gone."""

from __future__ import annotations

import pytest

from openai4s.server.recovery_control import RecoveryControlService
from openai4s.server.session_recovery import SessionRecoveryService
from openai4s.store import Store

ROOT = "f-root"


class Daemon:
    """One daemon process: its own store connection and startup pass."""

    def __init__(self, path, instance):
        self.instance = instance
        self.store = Store(path)
        self.startup = SessionRecoveryService(
            store=self.store,
            sessions=lambda: [],
            turn_active=lambda _root: False,
            approval_pending=lambda _root: False,
            background_active=lambda _session: False,
            release_idle=lambda _session, _reason: False,
            owner_instance_id=instance,
        )
        self.startup.reconcile_startup()
        self.control = RecoveryControlService(self.store)

    def record(self, recovery_id, *steps, root=ROOT):
        for phase, status in steps:
            self.control.record(
                {
                    "recovery_id": recovery_id,
                    "root_frame_id": root,
                    "phase": phase,
                    "status": status,
                }
            )

    def kernel(self, root=ROOT):
        return self.store.create_kernel_generation(
            root_frame_id=root,
            language="python",
            state="active",
            owner_instance_id=self.instance,
        )["generation_id"]

    def state(self, root=ROOT):
        return self.control.status(root)["state"]

    def fresh_restart(self, root=ROOT):
        actions = self.control.actions(root)["actions"]
        return next(a for a in actions if a["id"] == "restart_fresh")


@pytest.fixture
def daemon(tmp_path):
    running = []

    def start():
        if running:
            running[-1].store.close()
        running.append(Daemon(tmp_path / "db.sqlite", f"daemon-{len(running)}"))
        return running[-1]

    yield start
    running[-1].store.close()


@pytest.mark.parametrize(
    "steps",
    [
        [("restore", "started")],
        [("restore", "started"), ("build", "completed")],
        [("restore", "started"), ("build", "completed"), ("replay", "skipped")],
    ],
)
def test_a_recovery_cut_off_by_a_crash_can_be_started_again(daemon, steps):
    first = daemon()
    first.record("r1", *steps)
    assert first.fresh_restart()["reason"] == "recovery already running"

    second = daemon()

    assert second.state() == "failed"
    assert second.fresh_restart()["enabled"] is True
    last = second.store.list_recovery_events(recovery_id="r1")[-1]
    assert (last["phase"], last["status"]) == ("session", "failed")
    assert last["detail"] == {
        "reason": "daemon_restart",
        "interrupted_phase": steps[-1][0],
    }


@pytest.mark.parametrize(
    "last",
    [
        ("session", "completed"),
        ("session", "partial"),
        ("publish", "completed"),
        ("build", "failed"),
        ("restore", "cancelled"),
        ("revert_workspace", "started"),
    ],
)
def test_finished_recoveries_and_reverts_are_left_alone(daemon, last):
    daemon().record("r1", ("restore", "started"), last)

    assert len(daemon().store.list_recovery_events(recovery_id="r1")) == 2


def test_an_interrupted_recovery_is_closed_once(daemon):
    daemon().record("r1", ("restore", "started"))
    daemon()
    assert len(daemon().store.list_recovery_events(recovery_id="r1")) == 2


def test_a_recovered_kernel_that_ended_is_no_longer_active(daemon):
    first = daemon()
    first.kernel()
    first.record("r1", ("restore", "started"), ("session", "completed"))
    assert first.state() == "active"

    assert daemon().state() == "ended"


def test_a_recovery_without_kernel_records_keeps_its_result(daemon):
    first = daemon()
    first.record("r1", ("restore", "started"), ("session", "completed"))
    assert first.state() == "active"
