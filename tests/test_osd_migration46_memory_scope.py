"""Tests for Migration 46 (memories.root_frame_id) fixing Round 5 P1-5."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from openai4s.config import Config, LLMConfig
from openai4s.host_dispatch import HostDispatcher
from openai4s.server import gateway as gateway_mod
from openai4s.server import local_auth
from openai4s.server.session_domain import SessionDomainService
from openai4s.server.session_package import SessionPackageService
from openai4s.storage.checkpoint_state import SCHEMA_VERSION as SNAPSHOT_SCHEMA_VERSION
from openai4s.storage.migrations import SCHEMA_VERSION
from openai4s.storage.snapshots import WorkspaceCAS
from openai4s.store import Store


def _make_session_env(tmp_path: Path):
    database = tmp_path / "openai4s.db"
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = Store(database)
    store.create_project(name="Science", project_id="science")
    session_a = store.new_frame(project_id="science", kind="turn", status="ready")
    session_b = store.new_frame(project_id="science", kind="turn", status="ready")
    service = SessionDomainService(
        store,
        data_dir=tmp_path,
        workspace=lambda _root, _branch: workspace,
    )
    return database, workspace, store, session_a, session_b, service


def _raw_root_frame_id(store: Store, memory_id: str) -> str | None:
    row = store._conn.execute(
        "SELECT root_frame_id FROM memories WHERE memory_id=?",
        (memory_id,),
    ).fetchone()
    assert row is not None
    return row["root_frame_id"]


@pytest.mark.parametrize("start_version", [44, 45])
def test_migration46_upgrades_existing_db_preserving_rows(tmp_path, start_version):
    db = tmp_path / f"legacy_{start_version}.db"
    store = Store(db)
    store.create_project(name="Legacy", project_id="legacy")
    existing = store.add_memory(project_id="legacy", block="facts", content="keep me")
    store.close()

    conn = sqlite3.connect(db)
    conn.execute("DROP INDEX IF EXISTS ix_memories_project_frame")
    conn.execute(
        "CREATE TABLE memories_old ("
        "memory_id TEXT PRIMARY KEY, "
        "project_id TEXT NOT NULL DEFAULT 'default', "
        "block TEXT, content TEXT, "
        "created_at INTEGER NOT NULL, "
        "updated_at INTEGER)"
    )
    conn.execute(
        "INSERT INTO memories_old(memory_id,project_id,block,content,created_at,updated_at) "
        "SELECT memory_id,project_id,block,content,created_at,updated_at FROM memories"
    )
    conn.execute("DROP TABLE memories")
    conn.execute("ALTER TABLE memories_old RENAME TO memories")
    conn.execute("DELETE FROM schema_migrations WHERE version > ?", (start_version,))
    if start_version < 45:
        for index in ("artifacts_root", "ver_frame", "frames_root", "host_calls_frame"):
            conn.execute(f"DROP INDEX IF EXISTS ix_{index}")
    conn.execute(f"PRAGMA user_version = {start_version}")
    conn.commit()
    conn.close()

    upgraded = Store(db)
    assert upgraded._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert upgraded._conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    cols = {
        row[1]
        for row in upgraded._conn.execute("PRAGMA table_info(memories)").fetchall()
    }
    assert "root_frame_id" in cols
    indexes = {
        row[0]
        for row in upgraded._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        ).fetchall()
    }
    assert "ix_memories_project_frame" in indexes
    assert _raw_root_frame_id(upgraded, existing["memory_id"]) is None
    assert upgraded.list_memories(project_id="legacy") == [existing]
    upgraded.close()


def test_revert_session_a_preserves_session_b_memory_and_undoes_cleanly(tmp_path):
    cfg = Config(data_dir=tmp_path)
    _db, _ws, store, session_a, session_b, service = _make_session_env(tmp_path)

    shared = store.add_memory(project_id="science", block="facts", content="shared note")
    cp1 = service.create_checkpoint(session_a, reason="before-a-memory")

    disp_a = HostDispatcher(cfg, frame_id=session_a)
    res_a = disp_a._m_remember({"content": "memory from session A", "block": "facts"})
    assert res_a["ok"] is True
    mem_a_id = res_a["memory_id"]
    assert _raw_root_frame_id(store, mem_a_id) == session_a
    service.create_checkpoint(session_a, reason="after-a-memory")

    disp_b = HostDispatcher(cfg, frame_id=session_b)
    res_b = disp_b._m_remember({"content": "memory from session B", "block": "facts"})
    assert res_b["ok"] is True
    mem_b_id = res_b["memory_id"]
    assert _raw_root_frame_id(store, mem_b_id) == session_b

    # Revert session A to before memory A existed.
    reverted = service.revert_apply(session_a, target_checkpoint_id=cp1["checkpoint_id"])
    assert reverted["ok"] is True
    after_revert = {item["memory_id"] for item in store.list_memories(project_id="science")}
    assert shared["memory_id"] in after_revert
    assert mem_b_id in after_revert
    assert mem_a_id not in after_revert

    # Undo session A's revert: memory A returns and session B's memory stays intact.
    undone = service.revert_undo(
        session_a, revert_checkpoint_id=reverted["checkpoint"]["checkpoint_id"]
    )
    assert undone["ok"] is True
    after_undo = {item["memory_id"] for item in store.list_memories(project_id="science")}
    assert {shared["memory_id"], mem_a_id, mem_b_id} == after_undo
    assert _raw_root_frame_id(store, mem_a_id) == session_a
    assert _raw_root_frame_id(store, mem_b_id) == session_b
    store.close()


def test_foreign_session_memory_id_in_snapshot_fails_closed(tmp_path):
    _db, _ws, store, session_a, session_b, service = _make_session_env(tmp_path)
    cp = service.create_checkpoint(session_a, reason="base")
    mem_b = store.add_memory(
        project_id="science",
        block="facts",
        content="belongs to B",
        root_frame_id=session_b,
    )

    tampered_state = {
        "version": SNAPSHOT_SCHEMA_VERSION,
        "plans": [],
        "review": {
            "steps": [],
            "annotations": [],
            "settings": {
                "auto_review": {"present": False, "value": None, "updated_at": None},
                "reviewer_model": {"present": False, "value": None, "updated_at": None},
            },
        },
        "memory": {
            "project_id": "science",
            "entries": [
                {
                    "memory_id": mem_b["memory_id"],
                    "project_id": "science",
                    "block": "facts",
                    "content": "tampered",
                    "created_at": 1,
                    "updated_at": None,
                    "root_frame_id": None,
                }
            ],
        },
    }
    encoded = json.dumps(
        tampered_state, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    with store._lock:
        store._conn.execute(
            "UPDATE checkpoint_state_snapshots SET state_json=?, state_sha256=? "
            "WHERE checkpoint_id=?",
            (encoded.decode("utf-8"), digest, cp["checkpoint_id"]),
        )
        store._conn.commit()

    with pytest.raises(ValueError, match="another scope"):
        store._checkpoint_states.restore_checkpoint(
            checkpoint_id=cp["checkpoint_id"],
            root_frame_id=session_a,
            project_id="science",
        )
    # Session B's memory remains untouched.
    assert [m["memory_id"] for m in store.list_memories(project_id="science")] == [
        mem_b["memory_id"]
    ]
    assert _raw_root_frame_id(store, mem_b["memory_id"]) == session_b
    store.close()


def test_pre_migration46_snapshot_without_root_frame_id_restores_cleanly(tmp_path):
    _db, _ws, store, session_a, session_b, service = _make_session_env(tmp_path)
    legacy_mem = store.add_memory(
        project_id="science", block="facts", content="legacy pre-46"
    )
    cp = service.create_checkpoint(session_a, reason="pre-46")

    # Strip root_frame_id key from the persisted snapshot entry to emulate pre-46 data.
    row = store._conn.execute(
        "SELECT state_json FROM checkpoint_state_snapshots WHERE checkpoint_id=?",
        (cp["checkpoint_id"],),
    ).fetchone()
    state = json.loads(row["state_json"])
    for entry in state["memory"]["entries"]:
        entry.pop("root_frame_id", None)
    encoded = json.dumps(
        state, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    with store._lock:
        store._conn.execute(
            "UPDATE checkpoint_state_snapshots SET state_json=?, state_sha256=? "
            "WHERE checkpoint_id=?",
            (encoded.decode("utf-8"), digest, cp["checkpoint_id"]),
        )
        store._conn.commit()

    mem_b = store.add_memory(
        project_id="science",
        block="facts",
        content="session B survives legacy restore",
        root_frame_id=session_b,
    )
    result = store._checkpoint_states.restore_checkpoint(
        checkpoint_id=cp["checkpoint_id"],
        root_frame_id=session_a,
        project_id="science",
    )
    assert result["applied"] is True
    remaining = {m["memory_id"] for m in store.list_memories(project_id="science")}
    assert remaining == {legacy_mem["memory_id"], mem_b["memory_id"]}
    assert _raw_root_frame_id(store, legacy_mem["memory_id"]) is None
    assert _raw_root_frame_id(store, mem_b["memory_id"]) == session_b
    store.close()


def test_session_export_import_remaps_checkpoint_memory_root_frame_id(tmp_path):
    import io
    import zipfile

    _db, workspace, store, session_a, session_b, service = _make_session_env(tmp_path)
    shared = store.add_memory(
        project_id="science",
        block="facts",
        content="shared project note",
    )
    mem_a = store.add_memory(
        project_id="science",
        block="facts",
        content="session A exported note",
        root_frame_id=session_a,
    )
    mem_b = store.add_memory(
        project_id="science",
        block="facts",
        content="session B private note",
        root_frame_id=session_b,
    )
    cp = service.create_checkpoint(session_a, reason="export-cp")

    cas = WorkspaceCAS(tmp_path / "cas")
    packager = SessionPackageService(
        store,
        data_dir=tmp_path,
        workspace=lambda _root, _branch: workspace,
        cas=cas,
    )
    exported = packager.export(session_a)
    with zipfile.ZipFile(io.BytesIO(exported["data"])) as archive:
        exported_memories = json.loads(archive.read("memory.json"))["memories"]
    exported_contents = {item["content"] for item in exported_memories}
    assert exported_contents == {"shared project note", "session A exported note"}
    assert "session B private note" not in exported_contents
    assert mem_b["memory_id"] not in {item["memory_id"] for item in exported_memories}
    assert shared["memory_id"] in {item["memory_id"] for item in exported_memories}

    imported = packager.import_bytes(exported["data"])
    new_root = imported["root_frame_id"]
    assert new_root != session_a

    # Imported live memories include shared + session A and exclude session B.
    new_project = imported["project_id"]
    imported_mem_rows = store._conn.execute(
        "SELECT memory_id, content, root_frame_id FROM memories "
        "WHERE project_id=? AND root_frame_id=?",
        (new_project, new_root),
    ).fetchall()
    imported_contents = {row["content"] for row in imported_mem_rows}
    assert imported_contents == {"shared project note", "session A exported note"}
    assert "session B private note" not in imported_contents

    # Imported checkpoint snapshot remaps root_frame_id without leaking old session_a.
    snap_rows = store._conn.execute(
        "SELECT state_json FROM checkpoint_state_snapshots WHERE root_frame_id=?",
        (new_root,),
    ).fetchall()
    assert snap_rows
    for row in snap_rows:
        state = json.loads(row["state_json"])
        for entry in state["memory"]["entries"]:
            assert entry["memory_id"] not in {mem_a["memory_id"], mem_b["memory_id"]}
            assert entry["content"] != "session B private note"
            assert entry.get("root_frame_id") in (None, new_root)
            assert entry.get("root_frame_id") != session_a
    # Original checkpoint remains scoped to session_a.
    orig_snap = store.get_checkpoint_state_snapshot(cp["checkpoint_id"])
    assert orig_snap is not None
    store.close()


class _Hub:
    def emitter(self, root_frame_id):
        return lambda event: None

    def broadcast(self, root_frame_id, event):
        return None


def test_gateway_post_memory_binds_and_validates_frame_id(tmp_path):
    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="test-key"),
        max_turns=1,
    )
    runner = gateway_mod.SessionRunner(cfg, _Hub())
    store = runner.store
    store.create_project(name="Alpha", project_id="proj_alpha")
    store.create_project(name="Beta", project_id="proj_beta")
    frame_a = store.new_frame(project_id="proj_alpha", kind="turn", status="ready")
    frame_b = store.new_frame(project_id="proj_beta", kind="turn", status="ready")
    handler_cls = gateway_mod.make_handler(cfg, _Hub(), runner)
    token = local_auth.read_token(tmp_path) or ""

    def post_memory(body: dict) -> tuple[int, dict]:
        handler = object.__new__(handler_cls)
        handler._correlation_id = "req-m46"
        sent: dict = {}

        def _send(code, payload, ctype, extra=None):
            sent["code"] = code
            sent["body"] = json.loads(payload.decode("utf-8"))

        handler._send = _send
        handler.command = "POST"
        handler.path = "/api/v1/memory"
        handler.headers = {"Content-Length": "0", local_auth.TOKEN_HEADER: token}
        handler._body = lambda: body
        handler._route("POST")
        return sent["code"], sent["body"]

    # Without frame_id -> project-wide (NULL root_frame_id).
    code, shared = post_memory({"project_id": "proj_alpha", "content": "shared"})
    assert code == 200
    assert "root_frame_id" not in shared
    assert _raw_root_frame_id(store, shared["memory_id"]) is None

    # With valid same-project frame_id -> bound to session root.
    code, scoped = post_memory(
        {"project_id": "proj_alpha", "frame_id": frame_a, "content": "scoped"}
    )
    assert code == 200
    assert "root_frame_id" not in scoped
    assert _raw_root_frame_id(store, scoped["memory_id"]) == frame_a

    # With cross-project frame_id -> 400 memory_frame_invalid.
    code, err = post_memory(
        {"project_id": "proj_alpha", "frame_id": frame_b, "content": "bad"}
    )
    assert code == 400
    assert err["code"] == "memory_frame_invalid"

    # With non-string frame_id -> 400 memory_frame_invalid.
    code, err2 = post_memory(
        {"project_id": "proj_alpha", "frame_id": 123, "content": "bad type"}
    )
    assert code == 400
    assert err2["code"] == "memory_frame_invalid"
    store.close()
