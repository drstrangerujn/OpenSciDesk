"""Phase 1 knowledge search, index migration and compaction on real SQLite."""

import hashlib
import json
import sqlite3
import stat
import sys
from contextlib import closing

import pytest

from openscidesk.migration import archive_search
from openscidesk.migration.cjk_fts import cjk_match_expression
from openscidesk.migration.evidence_memory import (
    EvidenceMemory,
    connect_knowledge_db,
    knowledge_db_path,
    rebuild_memory_fts,
)

_QUERY = "入会介绍书"
_TITLE = "请查阅学会入会介绍书填写指南"
_MIXED = "使用DESeq2差异分析报告复核结果"
_IMAGE = "data:image/png;base64," + "QWxhZGRpbi8+" * 20_000
_RAW_BASE64 = "QUJDREVGR0hJ" * 100
_ARCHIVE = f"{_TITLE}\n{_IMAGE}\n{_RAW_BASE64}\n{_MIXED}"


def _snapshot(path):
    info = path.stat()
    return info.st_mtime_ns, info.st_size, hashlib.sha256(path.read_bytes()).hexdigest()


def _seed_archive(data_dir):
    with closing(connect_knowledge_db(data_dir)) as conn, conn:
        conn.execute(
            "INSERT INTO osd_compaction_archives(source_origin, source_id, messages)"
            " VALUES ('test', 'archive', ?)",
            (_ARCHIVE,),
        )
        conn.execute(
            "INSERT INTO osd_projects(source_origin, source_id, name)"
            " VALUES ('test', 'mixed', ?), ('test', 'partial', ?)",
            (_MIXED, "只有DESeq2"),
        )


def _forbid_scan(*args, **kwargs):
    pytest.fail("archive search used the scan fallback")


def _fts_memory_ids(conn):
    return [
        row[0]
        for row in conn.execute(
            "SELECT rowid FROM osd_memory_text WHERE osd_memory_text MATCH ?",
            (cjk_match_expression(_QUERY),),
        )
    ]


def test_archive_cjk_fts_and_clean_snippets(tmp_path, monkeypatch):
    _seed_archive(tmp_path)
    assert archive_search.sync_archive_index(tmp_path)
    monkeypatch.setattr(archive_search, "_search_like", _forbid_scan)
    path = knowledge_db_path(tmp_path)
    before = _snapshot(path)

    (hit,) = archive_search.search_archive(tmp_path, _QUERY, kind="compaction")
    assert hit["snippet"] == f"{_TITLE}\n[base64 omitted]\n[base64 omitted]\n{_MIXED}"
    original = archive_search.read_archive_entry(
        tmp_path, hit["ref_id"], kind="compaction", limit=len(_ARCHIVE)
    )
    assert original["text"] == _ARCHIVE

    (hit,) = archive_search.search_archive(tmp_path, "DESeq2 差异分析报告", kind="project")
    assert hit["snippet"] == _MIXED
    (hit,) = archive_search.search_archive(tmp_path, "DESeq2 不存在", kind="compaction")
    assert _MIXED in hit["snippet"]
    assert _snapshot(path) == before


def test_memory_cjk_fts_uses_real_matches_and_preserves_reads(tmp_path):
    memory = EvidenceMemory(tmp_path)
    seeded = memory.add_memory(_TITLE)
    distractor = memory.add_memory("近期工作安排")

    assert memory.recall_items(_QUERY, limit=1)[0]["id"] == seeded["id"]
    path = knowledge_db_path(tmp_path)
    before = _snapshot(path)
    assert memory.recall_items("不存在 " + _QUERY, limit=1)[0]["id"] == seeded["id"]
    assert _snapshot(path) == before

    added = memory.add_memory(_TITLE + "更新版")
    with closing(sqlite3.connect(path)) as conn, conn:
        assert set(_fts_memory_ids(conn)) == {seeded["id"], added["id"]}
        assert distractor["id"] not in _fts_memory_ids(conn)
        conn.execute("DELETE FROM osd_memories WHERE id=?", (seeded["id"],))
        assert _fts_memory_ids(conn) == [added["id"]]


def test_legacy_memory_fts_keeps_working_until_explicit_rebuild(tmp_path):
    memory = EvidenceMemory(tmp_path)
    seeded = memory.add_memory(_TITLE)
    path = knowledge_db_path(tmp_path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(
            "CREATE VIRTUAL TABLE osd_memory_text USING"
            " fts5(body, content='osd_memories', content_rowid='id');"
            "INSERT INTO osd_memory_text(osd_memory_text) VALUES ('rebuild');"
            "CREATE TRIGGER osd_memory_text_add AFTER INSERT ON osd_memories BEGIN"
            " INSERT INTO osd_memory_text(rowid,body) VALUES(new.id,new.body); END;"
            "CREATE TRIGGER osd_memory_text_remove AFTER DELETE ON osd_memories BEGIN"
            " INSERT INTO osd_memory_text(osd_memory_text,rowid,body)"
            " VALUES('delete',old.id,old.body); END;"
        )

    before = _snapshot(path)
    assert memory.recall_items(_QUERY, limit=1)[0]["id"] == seeded["id"]
    assert _snapshot(path) == before
    added = memory.add_memory("补交入会介绍书原件")
    with closing(sqlite3.connect(path)) as conn, conn:
        assert _fts_memory_ids(conn) == []
        conn.execute("DELETE FROM osd_memories WHERE id=?", (added["id"],))
        conn.execute(
            "INSERT INTO osd_memory_text(osd_memory_text,rank)"
            " VALUES ('integrity-check',1)"
        )
    with closing(sqlite3.connect(path)) as conn:
        assert rebuild_memory_fts(conn) == 1
        assert _fts_memory_ids(conn) == [seeded["id"]]
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE name GLOB 'osd_memory_text_*'"
            " AND type='trigger'"
        ).fetchall() == [("osd_memory_text_remove",)]


def test_old_archive_version_scans_without_writes_until_sync(tmp_path, monkeypatch):
    _seed_archive(tmp_path)
    assert archive_search.warm_archive_index(tmp_path)
    path = knowledge_db_path(tmp_path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DROP TABLE osd_archive_fts")
        conn.execute("CREATE VIRTUAL TABLE osd_archive_fts USING fts5(text)")
        conn.execute("INSERT INTO osd_archive_fts(text) VALUES ('old index')")
        conn.execute("UPDATE osd_meta SET value='legacy' WHERE key='archive_fts_version'")
    before = _snapshot(path)
    real_scan = archive_search._search_like
    scanned = []

    def record_scan(*args, **kwargs):
        scanned.append(True)
        return real_scan(*args, **kwargs)

    monkeypatch.setattr(archive_search, "_search_like", record_scan)
    assert archive_search.search_archive(tmp_path, _QUERY)
    assert scanned == [True]
    assert _snapshot(path) == before
    assert archive_search.sync_archive_index(tmp_path)
    monkeypatch.setattr(archive_search, "_search_like", _forbid_scan)
    assert archive_search.search_archive(tmp_path, _QUERY)


def test_compact_removes_legacy_index_and_preserves_all_source_rows(tmp_path, monkeypatch):
    from openscidesk.migration.compact_kb import compact_knowledge_db

    _seed_archive(tmp_path)
    memory = EvidenceMemory(tmp_path)
    seeded = memory.add_memory(_TITLE)
    memory.add_memory("第二条原始记忆")
    assert archive_search.warm_archive_index(tmp_path)
    path = knowledge_db_path(tmp_path)
    with closing(sqlite3.connect(path)) as conn, conn:
        # The source fingerprints still match. Only a forced rebuild removes
        # this extra row from the current-version archive index.
        conn.execute("INSERT INTO osd_archive_fts(search_text) VALUES ('stale')")
        conn.execute("CREATE VIRTUAL TABLE osd_fts USING fts5(body)")
        conn.executemany(
            "INSERT INTO osd_fts(body) VALUES (?)", [(_ARCHIVE,)] * 12
        )
        source_tables = ("osd_memories", "osd_projects", "osd_compaction_archives")
        source_rows = {
            table: conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
            for table in source_tables
        }
        legacy_tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'osd_fts%'"
            )
        }
    path.chmod(0o644)
    before_size = path.stat().st_size

    receipt = compact_knowledge_db(tmp_path)
    assert receipt["before_bytes"] == before_size
    assert receipt["after_bytes"] == path.stat().st_size < before_size
    assert receipt["saved_bytes"] == before_size - receipt["after_bytes"]
    assert receipt["path"] == str(path)
    assert set(receipt["dropped_tables"]) == legacy_tables
    assert receipt["integrity_ok"] is True
    assert receipt["memory_rows"] == 2
    assert receipt["archive_rows"] == 5
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    with closing(sqlite3.connect(path)) as conn:
        assert not conn.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'osd_fts%'"
        ).fetchall()
        assert {
            table: conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
            for table in source_tables
        } == source_rows
        assert _fts_memory_ids(conn) == [seeded["id"]]

    monkeypatch.setattr(archive_search, "_search_like", _forbid_scan)
    hits = archive_search.search_archive(tmp_path, _QUERY)
    assert {hit["kind"] for hit in hits} == {"memory", "compaction"}
    assert memory.recall_items(_QUERY, limit=1)[0]["id"] == seeded["id"]


def test_compact_requires_existing_knowledge_database(tmp_path):
    from openscidesk.migration.compact_kb import compact_knowledge_db

    with pytest.raises(FileNotFoundError):
        compact_knowledge_db(tmp_path)
    assert not knowledge_db_path(tmp_path).exists()


def _tables(path):
    with closing(sqlite3.connect(path)) as conn:
        return {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }


def test_contentless_archive_index_has_no_shadow_table(tmp_path):
    from openscidesk.migration.compact_kb import compact_knowledge_db

    _seed_archive(tmp_path)
    assert archive_search.sync_archive_index(tmp_path)
    path = knowledge_db_path(tmp_path)

    tables = _tables(path)
    assert "osd_archive_fts" in tables
    assert "osd_archive_meta" in tables
    assert "osd_archive_fts_content" not in tables

    receipt = compact_knowledge_db(tmp_path)
    assert receipt["has_content_shadow_table"] is False
    assert "osd_archive_fts_content" not in _tables(path)


def test_contentless_archive_cjk_queries_are_exact_and_read_only(tmp_path, monkeypatch):
    with closing(connect_knowledge_db(tmp_path)) as conn, conn:
        conn.execute(
            "INSERT INTO osd_projects(source_origin, source_id, name)"
            " VALUES ('test', 'intro', ?)",
            (_TITLE,),
        )
        conn.execute(
            "INSERT INTO osd_projects(source_origin, source_id, name)"
            " VALUES ('test', 'resume', ?)",
            ("简历筛选流程说明",),
        )
        conn.execute(
            "INSERT INTO osd_projects(source_origin, source_id, name)"
            " VALUES ('test', 'mixed', ?)",
            (_MIXED,),
        )
        conn.execute(
            "INSERT INTO osd_frame_messages(source_origin, source_id, frame_id, msg_json)"
            " VALUES ('test', 'm1', 'f1', ?)",
            (json.dumps([{"role": "user", "content": "请提供入会介绍书"}]),),
        )
    assert archive_search.sync_archive_index(tmp_path)
    path = knowledge_db_path(tmp_path)
    monkeypatch.setattr(archive_search, "_search_like", _forbid_scan)
    before = _snapshot(path)

    hits = archive_search.search_archive(tmp_path, _QUERY)
    assert hits and all(hit["snippet"] for hit in hits)

    (resume,) = archive_search.search_archive(tmp_path, "简历", kind="project")
    assert "简历" in resume["snippet"]

    (mixed,) = archive_search.search_archive(tmp_path, "DESeq2差异分析", kind="project")
    assert "DESeq2差异分析" in mixed["snippet"]

    assert _snapshot(path) == before


def test_prune_orphan_settings_keeps_live_and_unparsable(tmp_path):
    from openai4s.store import Store

    from openscidesk.migration.compact_kb import prune_orphan_settings

    store = Store(tmp_path / "openai4s.db")
    try:
        live = store.new_frame(kind="turn", name="live")
        store.set_setting(f"osd.session_specialist.{live}", "kept")
        store.set_setting("osd.session_specialist.dead-frame", "orphan")
        store.set_setting(
            "osd.review.turn:live",
            json.dumps({"session_id": live}),
        )
        store.set_setting(
            "osd.review.turn:dead",
            json.dumps({"root_frame_id": "dead-frame", "frame_id": "dead-frame"}),
        )
        store.set_setting("osd.review.turn:broken", "not-json")
        store.set_setting("osd.review.turn:empty", json.dumps({"other": 1}))
    finally:
        store.close()

    counts = prune_orphan_settings(tmp_path)
    assert counts["pruned_specialist_keys"] == 1
    assert counts["kept_specialist_keys"] == 1
    assert counts["pruned_review_turn_keys"] == 1
    assert counts["kept_review_turn_keys"] == 3

    store = Store(tmp_path / "openai4s.db")
    try:
        assert store.get_setting(f"osd.session_specialist.{live}") == "kept"
        assert store.get_setting("osd.session_specialist.dead-frame") is None
        assert store.get_setting("osd.review.turn:live") is not None
        assert store.get_setting("osd.review.turn:dead") is None
        assert store.get_setting("osd.review.turn:broken") == "not-json"
        assert store.get_setting("osd.review.turn:empty") is not None
    finally:
        store.close()


def test_compact_cli_prune_orphans_flag(tmp_path, monkeypatch, capsys):
    from openai4s.store import Store

    from openscidesk.migration import compact_kb

    _seed_archive(tmp_path)
    assert archive_search.sync_archive_index(tmp_path)
    store = Store(tmp_path / "openai4s.db")
    try:
        store.set_setting("osd.session_specialist.orphan", "x")
        store.set_setting("osd.review.turn:orphan", json.dumps({"session_id": "gone"}))
    finally:
        store.close()

    monkeypatch.setattr(sys, "argv", ["compact_kb", str(tmp_path), "--prune-orphans"])
    compact_kb.main()
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["has_content_shadow_table"] is False
    assert receipt["orphans"]["pruned_specialist_keys"] == 1
    assert receipt["orphans"]["pruned_review_turn_keys"] == 1


def test_source_document_uses_indexed_pk_lookup_without_scan(tmp_path):
    from openai4s.store import Store

    _seed_archive(tmp_path)
    store = Store(tmp_path / "openai4s.db")
    try:
        pid = store.create_project(name="PlanP")["project_id"]
        sid = store.new_frame(kind="turn", name="PlanS", project_id=pid)
        store._conn.execute(
            "INSERT INTO execution_log(producing_cell_id, frame_id, root_frame_id, project_id,"
            " cell_seq, cell_index, language, status, origin, code, code_hash, visibility, created_at)"
            " VALUES (?, ?, ?, ?, 1, 1, 'python', 'ok', 'agent', ?, 'h1', 'scientific', 100)",
            ("cell-plan-1", sid, sid, pid, "x = 'PLAN_CELL_TOKEN'"),
        )
        store._conn.commit()
    finally:
        store.close()

    with closing(connect_knowledge_db(tmp_path)) as conn, conn:
        conn.execute(
            "INSERT INTO osd_artifacts(source_origin, source_id, project_id, frame_id, filename, created_at)"
            " VALUES ('store', 'art-1', ?, ?, 'report.py', 100)",
            (pid, sid),
        )
        conn.execute(
            "INSERT INTO osd_artifact_versions(source_origin, source_id, artifact_id, version_number, code_description)"
            " VALUES ('store', 'ver-1', 'art-1', 1, 'PLAN_ARTIFACT_TOKEN')"
        )
    assert archive_search.sync_archive_index(tmp_path)

    with (
        closing(sqlite3.connect(knowledge_db_path(tmp_path))) as conn,
        closing(sqlite3.connect(tmp_path / "openai4s.db")) as native,
    ):
        conn.row_factory = sqlite3.Row
        native.row_factory = sqlite3.Row
        for prefix, (single_query, _kind, _fields) in archive_search._KNOWLEDGE_SINGLE_QUERY.items():
            plan = " | ".join(
                row["detail"]
                for row in conn.execute(f"EXPLAIN QUERY PLAN {single_query}", (1,)).fetchall()
            )
            assert "SCAN" not in plan, f"{prefix}: {plan}"
        art_plan = " | ".join(
            row["detail"]
            for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT code_description, extracted_code FROM osd_artifact_versions"
                " WHERE source_origin = ? AND artifact_id = ? ORDER BY version_number, id",
                ("store", "art-1"),
            ).fetchall()
        )
        assert "ix_osd_artifact_versions_origin_art" in art_plan
        assert "SCAN" not in art_plan
        spec = archive_search._native_table_spec(native, "execution_log")
        assert spec is not None
        assert "CAST" not in spec["single_query"].split(" WHERE ")[1]
        native_plan = " | ".join(
            row["detail"]
            for row in native.execute(
                f"EXPLAIN QUERY PLAN {spec['single_query']}", ("cell-plan-1",)
            ).fetchall()
        )
        assert "SCAN" not in native_plan

        art_doc = archive_search._source_document(conn, native, "osd:artifact:1", "artifact")
        cell_doc = archive_search._source_document(
            conn, native, "store:execution_log:cell-plan-1", "cell"
        )
        assert art_doc is not None and "PLAN_ARTIFACT_TOKEN" in art_doc["text"]
        assert cell_doc is not None and "PLAN_CELL_TOKEN" in cell_doc["text"]


def test_moved_frame_cell_cannot_leak_under_old_workbench_scope(tmp_path):
    from openai4s.store import Store

    store = Store(tmp_path / "openai4s.db")
    try:
        p1 = store.create_project(name="ProjA")["project_id"]
        p2 = store.create_project(name="ProjB")["project_id"]
        fid = store.new_frame(kind="turn", name="MovedFrame", project_id=p1)
        store._conn.execute(
            "INSERT INTO execution_log(producing_cell_id, frame_id, root_frame_id, project_id,"
            " cell_seq, cell_index, language, status, origin, code, code_hash, visibility, created_at)"
            " VALUES (?, ?, ?, ?, 1, 1, 'python', 'ok', 'agent', ?, 'h2', 'scientific', 100)",
            ("cell-moved-1", fid, fid, p1, "MOVED_SCOPE_UNIQUE = 99"),
        )
        store._conn.commit()
    finally:
        store.close()

    with closing(connect_knowledge_db(tmp_path)):
        pass
    assert archive_search.sync_archive_index(tmp_path)
    assert [
        h["ref_id"]
        for h in archive_search.search_archive(
            tmp_path, "MOVED_SCOPE_UNIQUE", project_id=p1, workbench_scope=True
        )
    ] == ["cell-moved-1"]

    with closing(sqlite3.connect(tmp_path / "openai4s.db")) as native, native:
        native.execute("UPDATE frames SET project_id=? WHERE frame_id=?", (p2, fid))
        native.execute(
            "UPDATE execution_log SET project_id=? WHERE producing_cell_id=?",
            (p2, "cell-moved-1"),
        )

    # First verify _search_fts directly against stale FTS metadata before re-sync.
    with (
        closing(sqlite3.connect(knowledge_db_path(tmp_path))) as conn,
        closing(sqlite3.connect(tmp_path / "openai4s.db")) as native,
    ):
        conn.row_factory = sqlite3.Row
        native.row_factory = sqlite3.Row
        stale_leaks = archive_search._search_fts(
            conn,
            native,
            "MOVED_SCOPE_UNIQUE",
            archive_search._tokens("MOVED_SCOPE_UNIQUE"),
            p1,
            None,
            20,
            "workbench_project",
        )
        assert stale_leaks == []

    # Next verify search_archive detects the drift via fingerprint and returns p2 only.
    assert (
        archive_search.search_archive(
            tmp_path, "MOVED_SCOPE_UNIQUE", project_id=p1, workbench_scope=True
        )
        == []
    )
    hits_p2 = archive_search.search_archive(
        tmp_path, "MOVED_SCOPE_UNIQUE", project_id=p2, workbench_scope=True
    )
    assert len(hits_p2) == 1
    assert hits_p2[0]["project_id"] == p2


def test_bridge_persists_session_id_and_prunes_orphans_atomically(tmp_path):
    from openai4s.store import Store

    from openscidesk.migration.compact_kb import prune_orphan_settings
    from openscidesk.review.bridge import run_osd_turn_review

    store = Store(tmp_path / "openai4s.db")
    try:
        pid = store.create_project(name="BridgeSess")["project_id"]
        sid = store.new_frame(kind="turn", name="LiveSess", project_id=pid)
        run_osd_turn_review(
            {
                "candidate_answer": (
                    "Differential expression analysis across 24 OA cartilage samples identified "
                    "COL1A1 (log2FC=2.14, p=0.001) and MMP13 (log2FC=1.85, p=0.003)."
                ),
                "user_request": "Analyze differential expression p-values in the OA cartilage cohort.",
                "identity": {"root_frame_id": sid, "branch_id": sid, "turn_id": "turn-1"},
            },
            store=store,
            data_dir=tmp_path,
            author_tokens=400,
            reviewer_selection={"selection": "unavailable"},
        )
        turn_rows = store._conn.execute(
            "SELECT key, value FROM settings WHERE key LIKE 'osd.review.turn:%'"
        ).fetchall()
        assert len(turn_rows) == 1
        live_key = turn_rows[0]["key"]
        assert json.loads(turn_rows[0]["value"])["session_id"] == sid

        store.set_setting("osd.review.turn:dead", json.dumps({"session_id": "gone"}))
        store.set_setting("osd.session_specialist.dead", "stale")
    finally:
        store.close()

    res = prune_orphan_settings(tmp_path)
    assert res["pruned_review_turn_keys"] == 1
    assert res["pruned_specialist_keys"] == 1
    reopened = Store(tmp_path / "openai4s.db")
    try:
        assert reopened.get_setting(live_key) is not None
        assert reopened.get_setting("osd.review.turn:dead") is None
        assert reopened.get_setting("osd.session_specialist.dead") is None
    finally:
        reopened.close()


def test_archive_fts_ready_ignores_frame_mtime_but_catches_execution_log_move(tmp_path):
    from openai4s.store import Store

    store = Store(tmp_path / "openai4s.db")
    try:
        p1 = store.create_project(name="FtsP1")["project_id"]
        p2 = store.create_project(name="FtsP2")["project_id"]
        fid = store.new_frame(kind="turn", name="FtsFrame", project_id=p1)
        store._conn.execute(
            "INSERT INTO execution_log(producing_cell_id, frame_id, root_frame_id, project_id,"
            " cell_seq, cell_index, language, status, origin, code, code_hash, visibility, created_at)"
            " VALUES (?, ?, ?, ?, 1, 1, 'python', 'ok', 'agent', ?, 'h3', 'scientific', 100)",
            ("cell-fts-1", fid, fid, p1, "FTS_READY_TOKEN = 1"),
        )
        store._conn.commit()
    finally:
        store.close()

    with closing(connect_knowledge_db(tmp_path)):
        pass
    assert archive_search.sync_archive_index(tmp_path)

    with (
        closing(sqlite3.connect(knowledge_db_path(tmp_path))) as conn,
        closing(sqlite3.connect(tmp_path / "openai4s.db")) as native,
    ):
        conn.row_factory = sqlite3.Row
        native.row_factory = sqlite3.Row
        assert archive_search._fts_ready(conn, native) is True

        native.execute(
            "UPDATE frames SET updated_at = COALESCE(updated_at, 0) + 1000 WHERE frame_id = ?",
            (fid,),
        )
        native.commit()
        assert archive_search._fts_ready(conn, native) is True

        native.execute(
            "UPDATE execution_log SET project_id = ? WHERE producing_cell_id = ?",
            (p2, "cell-fts-1"),
        )
        native.commit()
        assert archive_search._fts_ready(conn, native) is False


def test_archive_freshness_catches_non_max_row_project_swap(tmp_path):
    from openai4s.store import Store

    store = Store(tmp_path / "openai4s.db")
    try:
        p1 = store.create_project(name="SwapP1")["project_id"]
        p2 = store.create_project(name="SwapP2")["project_id"]
        f1 = store.new_frame(kind="turn", name="SwapF1", project_id=p1)
        f2 = store.new_frame(kind="turn", name="SwapF2", project_id=p2)
        rows = [
            ("cell-swap-1", f1, p1, "SWAP_UNIQUE_ALPHA = 1"),
            ("cell-swap-2", f2, p2, "SWAP_UNIQUE_BETA = 2"),
            ("cell-anchor-1", f1, p1, "ANCHOR_P1 = 3"),
            ("cell-anchor-2", f2, p2, "ANCHOR_P2 = 4"),
        ]
        for idx, (cid, fid, pid, code) in enumerate(rows, start=1):
            store._conn.execute(
                "INSERT INTO execution_log(producing_cell_id, frame_id, root_frame_id, project_id,"
                " cell_seq, cell_index, language, status, origin, code, code_hash, visibility, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, 'python', 'ok', 'agent', ?, ?, 'scientific', 100)",
                (cid, fid, fid, pid, idx, idx, code, f"h{idx}"),
            )
        store._conn.commit()
    finally:
        store.close()

    with closing(connect_knowledge_db(tmp_path)):
        pass
    assert archive_search.sync_archive_index(tmp_path)
    assert [
        h["ref_id"]
        for h in archive_search.search_archive(
            tmp_path, "SWAP_UNIQUE_ALPHA", project_id=p1, workbench_scope=True
        )
    ] == ["cell-swap-1"]

    with closing(sqlite3.connect(tmp_path / "openai4s.db")) as native, native:
        # Swap non-maximum rowid rows between p1 and p2: COUNT(*) and MAX(rowid) stay identical.
        native.execute(
            "UPDATE execution_log SET project_id = ? WHERE producing_cell_id = ?",
            (p2, "cell-swap-1"),
        )
        native.execute(
            "UPDATE execution_log SET project_id = ? WHERE producing_cell_id = ?",
            (p1, "cell-swap-2"),
        )

    with (
        closing(sqlite3.connect(knowledge_db_path(tmp_path))) as conn,
        closing(sqlite3.connect(tmp_path / "openai4s.db")) as native,
    ):
        conn.row_factory = sqlite3.Row
        native.row_factory = sqlite3.Row
        assert archive_search._fts_ready(conn, native) is False

    assert [
        h["ref_id"]
        for h in archive_search.search_archive(
            tmp_path, "SWAP_UNIQUE_ALPHA", project_id=p2, workbench_scope=True
        )
    ] == ["cell-swap-1"]
    assert [
        h["ref_id"]
        for h in archive_search.search_archive(
            tmp_path, "SWAP_UNIQUE_BETA", project_id=p1, workbench_scope=True
        )
    ] == ["cell-swap-2"]
