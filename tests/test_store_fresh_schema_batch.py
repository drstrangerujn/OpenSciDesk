"""A new database is created in a few transactions, not one per statement."""

import sqlite3
from pathlib import Path

import pytest

import openai4s.store as store_module
from openai4s.storage.migrations import SCHEMA_VERSION
from openai4s.store import Store


def _shape(path):
    connection = sqlite3.connect(path)
    try:
        return (
            connection.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY rowid"
            ).fetchall(),
            connection.execute("PRAGMA user_version").fetchone()[0],
            connection.execute(
                "SELECT version,name,checksum FROM schema_migrations ORDER BY version"
            ).fetchall(),
            connection.execute("PRAGMA integrity_check").fetchone()[0],
        )
    finally:
        connection.close()


def _write_transactions(path):
    """The header's file change counter: one step per committed transaction."""
    return int.from_bytes(Path(path).read_bytes()[24:28], "big")


@pytest.fixture
def reference(tmp_path, monkeypatch):
    """The database the statement-at-a-time path creates."""
    path = tmp_path / "reference" / "store.db"
    with monkeypatch.context() as patch:
        patch.setattr(Store, "_is_empty_database", lambda self: False)
        Store(path).close()
    return path


def test_new_database_is_identical_and_uses_few_transactions(tmp_path, reference):
    path = tmp_path / "new" / "store.db"
    Store(path).close()

    assert _shape(path) == _shape(reference)
    assert _shape(path)[1] == SCHEMA_VERSION
    assert _write_transactions(reference) > 50
    assert _write_transactions(path) <= 8


def test_reopening_writes_nothing_and_needs_no_write_lock(tmp_path):
    path = tmp_path / "store.db"
    Store(path).close()
    before = path.read_bytes()

    writer = sqlite3.connect(path, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        Store(path).close()
        writer.execute("ROLLBACK")
    finally:
        writer.close()

    assert path.read_bytes() == before


@pytest.mark.parametrize("failing", [1, 2, 3])
def test_failed_creation_rolls_back_and_the_next_open_completes(
    tmp_path, monkeypatch, reference, failing
):
    path = tmp_path / "store.db"
    create = Store._create_schema
    calls = []

    def broken(self, *scripts, **options):
        calls.append(scripts)
        if len(calls) == failing:
            scripts += ("CREATE TABLE broken(",)
        before = self._conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        try:
            return create(self, *scripts, **options)
        except sqlite3.Error:
            assert not self._conn.in_transaction
            after = self._conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
            assert after == before
            raise

    with monkeypatch.context() as patch:
        patch.setattr(Store, "_create_schema", broken)
        with pytest.raises(sqlite3.Error):
            Store(path)

    Store(path).close()
    assert _shape(path)[1:] == _shape(reference)[1:]
    assert sorted(_shape(path)[0], key=str) == sorted(_shape(reference)[0], key=str)


def test_failing_ledger_guard_leaves_no_ledger_tables(tmp_path, monkeypatch):
    path = tmp_path / "store.db"

    def refuse(connection):
        raise RuntimeError("guard refused")

    with monkeypatch.context() as patch:
        patch.setattr(store_module, "install_auto_mode_action_guards", refuse)
        with pytest.raises(RuntimeError, match="guard refused"):
            Store(path)

    connection = sqlite3.connect(path)
    try:
        assert not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='action_events'"
        ).fetchone()
    finally:
        connection.close()


def test_opening_after_only_the_base_schema_was_committed(tmp_path, reference):
    """A kill between two creation transactions leaves this file behind."""
    path = tmp_path / "store.db"
    connection = sqlite3.connect(path)
    connection.executescript(store_module._SCHEMA)
    connection.close()

    Store(path).close()

    assert _shape(path) == _shape(reference)
