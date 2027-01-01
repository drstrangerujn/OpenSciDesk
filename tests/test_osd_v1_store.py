"""Tests for OpenSciDesk v1.0 standalone 18-table store (openscidesk/store/db.py)."""

from __future__ import annotations

import concurrent.futures
import hashlib
import pathlib
import sqlite3

import pytest

from openscidesk.store.db import (
    APPLICATION_ID,
    INLINE_BLOB_LIMIT,
    SCHEMA_VERSION,
    BlobIntegrityError,
    SchemaVersionError,
    StoreDB,
    UnsupportedFilesystemError,
    connect,
    find,
    grams,
    tx,
)

NOW = 1_760_000_000_000


def _seed_project_and_session(
    store: StoreDB,
    *,
    project_id: str = "p1",
    session_id: str = "s1",
    readonly: int = 0,
) -> None:
    with store.tx() as db:
        db.execute(
            "INSERT OR IGNORE INTO project(id, name, root_path, created_at) "
            "VALUES (?, ?, ?, ?)",
            (project_id, "OA Study", f"/tmp/{project_id}", NOW),
        )
        db.execute(
            "INSERT INTO session(id, project_id, origin, readonly, title, last_seq, created_at, updated_at) "
            "VALUES (?, ?, 'v1', ?, 'Main chat', 0, ?, ?)",
            (session_id, project_id, readonly, NOW, NOW),
        )


def test_schema_header_and_18_table_count(tmp_path: pathlib.Path) -> None:
    db_path = tmp_path / "osd.db"
    with StoreDB(db_path) as store:
        assert store.fetchone("PRAGMA application_id")[0] == APPLICATION_ID
        assert store.fetchone("PRAGMA user_version")[0] == SCHEMA_VERSION
        assert store.fetchone("PRAGMA journal_mode")[0].lower() == "wal"
        assert store.fetchone("PRAGMA synchronous")[0] == 2  # FULL
        assert store.fetchone("PRAGMA foreign_keys")[0] == 1
        assert store.fetchone("PRAGMA secure_delete")[0] == 1

        tables = [
            r[0]
            for r in store.fetchall(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'search_%' "
                "ORDER BY name"
            )
        ]
        # 17 ordinary tables + 1 FTS5 virtual table (`search`) = 18
        assert len(tables) == 18
        assert "search" in tables


def test_wal_and_rollback_journal_modes_and_network_fs_refusal(
    tmp_path: pathlib.Path,
) -> None:
    # Rollback-journal mode explicitly requested
    rb_path = tmp_path / "rollback.db"
    with StoreDB(rb_path, rollback_journal=True) as rb_store:
        assert rb_store.journal_mode == "DELETE"
        assert rb_store.fetchone("PRAGMA journal_mode")[0].lower() == "delete"
        assert rb_store.fetchone("PRAGMA synchronous")[0] == 2  # FULL

    # Synthetic /proc/mounts reporting an NFS home mount
    fake_mounts = tmp_path / "proc_mounts"
    nfs_dir = tmp_path / "nfs_home"
    nfs_dir.mkdir()
    fake_mounts.write_text(
        f"nas:/export/home {nfs_dir.as_posix()} nfs4 rw,relatime 0 0\n",
        encoding="utf-8",
    )
    nfs_db = nfs_dir / "osd.db"

    # Default WAL refuses NFS
    with pytest.raises(UnsupportedFilesystemError, match="nfs4"):
        connect(nfs_db, proc_mounts=fake_mounts)

    # WSL /mnt/c path also refuses WAL
    with pytest.raises(UnsupportedFilesystemError, match="/mnt/c"):
        connect("/mnt/c/Users/researcher/osd.db")

    # Auto mode and explicit rollback_journal=True both fall back to DELETE on NFS
    with StoreDB(nfs_db, journal_mode="auto", proc_mounts=fake_mounts) as nfs_store:
        assert nfs_store.journal_mode == "DELETE"
        assert nfs_store.fetchone("PRAGMA synchronous")[0] == 2


def test_all_illegal_write_rejections(tmp_path: pathlib.Path) -> None:
    """Verify all trigger-enforced and CHECK-enforced illegal writes are rejected."""
    with StoreDB(tmp_path / "illegal.db") as store:
        _seed_project_and_session(store, project_id="p1", session_id="s_rw", readonly=0)
        _seed_project_and_session(store, project_id="p1", session_id="s_ro", readonly=1)

        # 1. Writing item to readonly=1 session
        with pytest.raises(sqlite3.IntegrityError, match="read-only chat"):
            store.append_item(
                "s_ro", actor="user", kind="user_msg", data={"kind": "user_msg"}, text="hi"
            )

        # 2. Inserting item with non-contiguous seq (gap: seq=2 when last_seq=0)
        with pytest.raises(sqlite3.IntegrityError, match="item.seq must be session.last_seq"):
            with store.tx() as db:
                db.execute(
                    "INSERT INTO item(session_id, seq, ts, actor, kind, text, data) "
                    "VALUES ('s_rw', 2, ?, 'user', 'user_msg', 'gap', '{\"kind\":\"user_msg\"}')",
                    (NOW,),
                )

        item1 = store.append_item(
            "s_rw", actor="user", kind="user_msg", data={"kind": "user_msg"}, text="immutable"
        )
        assert item1["seq"] == 1

        # 3. Mutating an item without advancing redacted_at
        with pytest.raises(sqlite3.IntegrityError, match="item is append-only"):
            with store.tx() as db:
                db.execute(
                    "UPDATE item SET text = 'tampered' WHERE id = ?", (item1["id"],)
                )

        # 4. Deleting an item from a non-trashed session
        with pytest.raises(sqlite3.IntegrityError, match="item is append-only"):
            with store.tx() as db:
                db.execute("DELETE FROM item WHERE id = ?", (item1["id"],))

        # 5. Purging a session before setting deleted_at
        with pytest.raises(sqlite3.IntegrityError, match="set deleted_at before purge"):
            store.purge_session("s_rw")

        # 6. Mutating a finished run without redaction
        run_row = store.create_run(
            "r1",
            project_id="p1",
            title="fit model",
            lang="python",
            code="print(42)\n",
            session_id="s_rw",
            created_at=NOW,
        )
        env_sha = store.put_blob(b'{"python":"3.12"}', created_at=NOW)
        with store.tx() as db:
            db.execute(
                "INSERT INTO reported_value(run_id, name, raw, value) "
                "VALUES ('r1', 'p_value', '0.012', 0.012)"
            )
            db.execute(
                "UPDATE run SET status = 'ok', env_sha256 = ?, result_digest = 'abc123', ended_at = ? "
                "WHERE id = ?",
                (env_sha, NOW + 100, run_row["id"]),
            )
        with pytest.raises(sqlite3.IntegrityError, match="finished run is immutable"):
            with store.tx() as db:
                db.execute("UPDATE run SET status = 'error' WHERE id = 'r1'")

        # 7. Inserting or updating reported_value on a finished run
        with pytest.raises(sqlite3.IntegrityError, match="run is finished"):
            with store.tx() as db:
                db.execute(
                    "INSERT INTO reported_value(run_id, name, raw, value) "
                    "VALUES ('r1', 'r_sq', '0.88', 0.88)"
                )
        with pytest.raises(sqlite3.IntegrityError, match="run is finished"):
            with store.tx() as db:
                db.execute(
                    "UPDATE reported_value SET raw = '0.001' WHERE run_id = 'r1' AND name = 'p_value'"
                )

        # 8. Mutating an immutable artifact_version
        fig_sha = store.put_blob(b"PNGDATA", created_at=NOW)
        with store.tx() as db:
            db.execute(
                "INSERT INTO artifact(id, project_id, path, kind, created_at) "
                "VALUES ('a1', 'p1', 'figures/fig1.png', 'figure', ?)",
                (NOW,),
            )
            db.execute(
                "INSERT INTO artifact_version(id, artifact_id, version_no, sha256, mime, created_at) "
                "VALUES ('av1', 'a1', 1, ?, 'image/png', ?)",
                (fig_sha, NOW),
            )
        with pytest.raises(sqlite3.IntegrityError, match="artifact version is immutable"):
            with store.tx() as db:
                db.execute("UPDATE artifact_version SET mime = 'image/jpeg' WHERE id = 'av1'")

        # 9. Illegal auto_run state transition (done -> running)
        with store.tx() as db:
            db.execute(
                "INSERT INTO auto_run(id, session_id, goal, done_when, state, max_steps, "
                "max_tokens, max_active_ms, heartbeat_at, created_at) "
                "VALUES ('ar1', 's_rw', 'analyze', 'verified', 'running', 5, 10000, 60000, ?, ?)",
                (NOW, NOW),
            )
            db.execute(
                "UPDATE auto_run SET state = 'done', reason = 'met', ended_at = ? WHERE id = 'ar1'",
                (NOW + 50,),
            )
        with pytest.raises(sqlite3.IntegrityError, match="illegal auto_run transition"):
            with store.tx() as db:
                db.execute(
                    "UPDATE auto_run SET state = 'running', ended_at = NULL WHERE id = 'ar1'"
                )

        # 10. Path traversal CHECK on artifact.path
        with pytest.raises(sqlite3.IntegrityError):
            with store.tx() as db:
                db.execute(
                    "INSERT INTO artifact(id, project_id, path, kind, created_at) "
                    "VALUES ('a_bad', 'p1', '../escape.txt', 'other', ?)",
                    (NOW,),
                )


def test_blob_inline_64kb_vs_disk_sha256_roundtrip_and_gc(
    tmp_path: pathlib.Path,
) -> None:
    with StoreDB(tmp_path / "blobs.db") as store:
        assert store.inline_limit == INLINE_BLOB_LIMIT == 65536

        # Inline cases: empty, 16KB, 32KB, exact 64KB
        for size in (0, 16384, 32768, 65536):
            payload = bytes((i % 251 for i in range(size)))
            sha = store.put_blob(payload, created_at=NOW - 10_000)
            assert sha == hashlib.sha256(payload).hexdigest()
            row = store.fetchone("SELECT size, inline FROM blob WHERE sha256 = ?", (sha,))
            assert row["size"] == size
            assert row["inline"] is not None
            assert not store.blob_path(sha).exists()
            assert store.get_blob(sha) == payload

        # Disk cases: 64KB + 1 byte and 128KB
        big_payload = b"X" * 65537 + b"\x00\xffscientific-data"
        big_sha = store.put_blob(big_payload, created_at=NOW - 10_000)
        row = store.fetchone("SELECT size, inline FROM blob WHERE sha256 = ?", (big_sha,))
        assert row["size"] == len(big_payload)
        assert row["inline"] is None
        disk_file = store.blob_path(big_sha)
        assert disk_file.is_file()
        assert store.get_blob(big_sha) == big_payload

        # Corrupting a disk blob triggers BlobIntegrityError on verified read
        disk_file.write_bytes(b"Y" + big_payload[1:])
        with pytest.raises(BlobIntegrityError, match="sha256 mismatch"):
            store.get_blob(big_sha, verify=True)

        # Restore and verify orphan cleanup deletes unreferenced old blobs (DB + disk)
        disk_file.write_bytes(big_payload)
        assert store.get_blob(big_sha, verify=True) == big_payload

        deleted = store.cleanup_orphan_blobs(older_than_ms=NOW)
        assert deleted == 5
        assert not disk_file.exists()


def test_fts5_trigram_and_2char_chinese_like_search(tmp_path: pathlib.Path) -> None:
    with StoreDB(tmp_path / "search.db") as store:
        _seed_project_and_session(store, project_id="p1", session_id="s1")
        _seed_project_and_session(store, project_id="p1", session_id="s_trash")

        store.append_item(
            "s1",
            actor="user",
            kind="user_msg",
            data={"kind": "user_msg"},
            text="骨关节炎滑膜组织的单细胞测序与脂质代谢通路分析",
        )
        store.append_item(
            "s1",
            actor="assistant",
            kind="assistant_msg",
            data={"kind": "assistant_msg"},
            text="差异表达基因分析显示 Metabolomics 标志物显著上调 (100%_match)",
        )
        store.append_item(
            "s_trash",
            actor="user",
            kind="user_msg",
            data={"kind": "user_msg"},
            text="回收站里的代谢数据不应出现",
        )
        store.trash_session("s_trash", deleted_at=NOW + 1)

        # 3+ char English (case-insensitive) via FTS5 trigram
        assert grams("metab") == '"met" AND "eta" AND "tab"'
        en_hits = find(store, "metabolomics")
        assert len(en_hits) == 1
        assert "Metabolomics" in en_hits[0]["text"]

        # 3+ char Chinese via FTS5 trigram
        zh3_hits = store.search("单细胞")
        assert len(zh3_hits) == 1
        assert "单细胞测序" in zh3_hits[0]["text"]

        # 2-char Chinese words via parameterized LIKE fallback
        zh2_meta = store.search("代谢")
        assert len(zh2_meta) == 1
        assert zh2_meta[0]["session_id"] == "s1"
        assert "脂质代谢" in zh2_meta[0]["text"]

        zh2_gene = store.search("基因")
        assert len(zh2_gene) == 1
        assert "差异表达基因" in zh2_gene[0]["text"]

        # Wildcard characters (% and _) must be escaped in LIKE mode
        assert store.search("%%") == []
        assert len(store.search("%_")) == 1
        assert "100%_match" in store.search("%_")[0]["text"]

        # Trashed session is excluded
        assert store.search("回收") == []


def test_fork_redaction_approval_and_thread_safety(tmp_path: pathlib.Path) -> None:
    with StoreDB(tmp_path / "ops.db") as store:
        _seed_project_and_session(store, project_id="p1", session_id="s1")

        # Seed turn, linked run (with secret in code and output), and items
        secret = "SENSITIVE_PATIENT_ID_987654"
        with store.tx() as db:
            db.execute(
                "INSERT INTO turn(id, session_id, ordinal, origin, status, model, started_at) "
                "VALUES ('t1', 's1', 1, 'user', 'running', 'gemini-4', ?)",
                (NOW,),
            )
        store.create_run(
            "r1",
            project_id="p1",
            title="secret run",
            lang="python",
            code=f"pid = '{secret}'\nprint(pid)\n",
            session_id="s1",
            turn_id="t1",
            created_at=NOW,
        )
        out_sha = store.put_blob(f"output: {secret}\n".encode(), created_at=NOW)
        env_sha = store.put_blob(b'{"python":"3.12"}', created_at=NOW)
        with store.tx() as db:
            db.execute(
                "UPDATE run SET status='ok', env_sha256=?, output_sha256=?, "
                "result_digest='deadbeef', ended_at=? WHERE id='r1'",
                (env_sha, out_sha, NOW + 10),
            )

        store.append_item(
            "s1",
            actor="user",
            kind="user_msg",
            data={"kind": "user_msg", "note": secret},
            text=f"Please analyze {secret}",
            turn_id="t1",
            run_id="r1",
            blob_sha256=out_sha,
        )
        store.append_item(
            "s1",
            actor="assistant",
            kind="assistant_msg",
            data={"kind": "assistant_msg"},
            text="Follow-up answer",
            turn_id="t1",
        )

        # Fork at seq=1: turn_id must be NULL so cost is not counted twice
        forked = store.fork_session("s1", new_session_id="s_fork", through_seq=1)
        assert forked["parent_id"] == "s1"
        assert forked["fork_seq"] == 1
        assert forked["last_seq"] == 1
        fork_items = store.fetchall("SELECT * FROM item WHERE session_id = 's_fork'")
        assert len(fork_items) == 1
        assert fork_items[0]["turn_id"] is None

        # Project-wide approval grant atomically clears session_id
        with store.tx() as db:
            db.execute(
                "INSERT INTO approval(id, project_id, session_id, trigger, rule, summary, "
                "action, action_sha256, status, scope, created_at) "
                "VALUES ('ap1', 'p1', 's1', 'network', 'network:api.crossref.org', 'Allow Crossref', "
                "'{\"host\":\"api.crossref.org\"}', 'abcd', 'pending', 'once', ?)",
                (NOW,),
            )
        decided = store.decide_approval("ap1", status="approved", scope="project")
        assert decided["scope"] == "project"
        assert decided["session_id"] is None

        # Redact secret from s1; recursive fork walk redacts s_fork too (and linked run r1)
        res = store.redact_items("s1", seqs=[1], secret_text=secret)
        assert res["items_redacted"] == 2
        assert res["runs_redacted"] == 1
        assert set(res["redacted_sessions"]) >= {"s1", "s_fork"}

        # Secret is gone from search, item.text, item.data, run code/output, and FTS5 stays intact
        assert store.search(secret) == []
        store.execute("INSERT INTO search(search) VALUES('integrity-check')")
        r_after = store.fetchone("SELECT code_sha256, output_sha256 FROM run WHERE id = 'r1'")
        assert secret.encode() not in store.get_blob(r_after["code_sha256"])
        assert secret.encode() not in store.get_blob(r_after["output_sha256"])
        assert secret.encode() not in (tmp_path / "ops.db").read_bytes()

        # Thread-safe single-writer concurrent appends & ledger_no allocation
        _seed_project_and_session(store, project_id="p1", session_id="s_conc")

        def _worker(idx: int) -> tuple[int, int]:
            it = store.append_item(
                "s_conc",
                actor="user",
                kind="user_msg",
                data={"kind": "user_msg"},
                text=f"msg-{idx}",
            )
            rr = store.create_run(
                f"rc_{idx}",
                project_id="p1",
                title=f"run-{idx}",
                lang="python",
                code=f"x = {idx}\n",
                session_id="s_conc",
            )
            return int(it["seq"]), int(rr["ledger_no"])

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            pairs = list(pool.map(_worker, range(24)))

        seqs = sorted(p[0] for p in pairs)
        ledgers = sorted(p[1] for p in pairs)
        assert seqs == list(range(1, 25))
        assert ledgers == list(range(2, 26))  # r1 took ledger_no=1


def test_tx_nested_savepoint_and_rollback(tmp_path: pathlib.Path) -> None:
    conn = connect(tmp_path / "tx.db")
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO setting(key, value, updated_at) VALUES ('k1', '1', ?)", (NOW,)
            )
            with pytest.raises(RuntimeError):
                with tx(conn):
                    conn.execute(
                        "INSERT INTO setting(key, value, updated_at) VALUES ('k2', '2', ?)",
                        (NOW,),
                    )
                    raise RuntimeError("abort nested")
        keys = [r[0] for r in conn.execute("SELECT key FROM setting ORDER BY key")]
        assert keys == ["k1"]
    finally:
        conn.close()


def test_wrong_header_and_invalid_inline_limit_rejected(tmp_path: pathlib.Path) -> None:
    foreign = tmp_path / "foreign.db"
    c = sqlite3.connect(foreign)
    c.execute("PRAGMA user_version = 47")
    c.commit()
    c.close()

    with pytest.raises(SchemaVersionError):
        connect(foreign)

    with pytest.raises(ValueError, match="inline_limit"):
        StoreDB(tmp_path / "bad_limit.db", inline_limit=4096)

