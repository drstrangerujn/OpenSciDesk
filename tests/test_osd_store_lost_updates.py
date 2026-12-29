"""Two changes to one plan or connector do not undo each other."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from openai4s.store import Store
from openai4s.storage import connectors


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(tmp_path))
    made = Store(tmp_path / "s.db")
    kept: dict[str, str] = {}

    def put(scope, name, value):
        kept[f"secret://v1/{scope}/{name}"] = value
        return f"secret://v1/{scope}/{name}"

    broker = SimpleNamespace(
        put=put, get=kept.get, delete=lambda ref: kept.pop(ref, None), kept=kept
    )
    monkeypatch.setattr(Store, "secrets", broker)
    yield made
    made.close()


def test_two_steps_finishing_together_are_both_kept(store, monkeypatch) -> None:
    plan = store.create_plan(
        frame_id="f",
        title="P",
        rationale=None,
        confidence=None,
        steps=[{"id": "a"}, {"id": "b"}],
    )
    plan_id = plan["plan_id"]
    repository = store._plans
    real, both_read = repository.get, threading.Barrier(2)

    def slow_get(wanted):
        row = real(wanted)
        try:
            # Both threads hold their copy before either writes, if they can.
            both_read.wait(timeout=0.3)
        except threading.BrokenBarrierError:
            pass
        return row

    monkeypatch.setattr(repository, "get", slow_get)
    workers = [
        threading.Thread(
            target=repository.set_step_status, args=(plan_id, step, "completed")
        )
        for step in "ab"
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(10)
    assert set(real(plan_id)["step_status"]) == {"a", "b"}


def test_a_connector_switched_off_while_a_key_is_saved_stays_off(
    store, monkeypatch
) -> None:
    store.upsert_connector(connector_id="c", name="C", command="run", enabled=True)
    real = connectors.broker_connector_env

    def save_key(*args):
        # Saving a key asks the keychain, which takes a while.
        store.set_connector_enabled("c", False)
        return real(*args)

    monkeypatch.setattr("openai4s.store.broker_connector_env", save_key)
    store.patch_connector("c", env_updates={"API": "value"})
    saved = store.get_connector("c")
    assert not saved["enabled"]
    assert "API" in saved["env"]


def test_a_connector_deleted_while_a_key_is_saved_stays_deleted(
    store, monkeypatch
) -> None:
    store.upsert_connector(connector_id="c", name="C", command="run", enabled=True)
    real = connectors.broker_connector_env

    def save_key(*args):
        store.delete_connector("c")
        return real(*args)

    monkeypatch.setattr("openai4s.store.broker_connector_env", save_key)
    assert store.patch_connector("c", env_updates={"API": "value"}) is None
    assert store.get_connector("c") is None
    assert store.secrets.kept == {}
