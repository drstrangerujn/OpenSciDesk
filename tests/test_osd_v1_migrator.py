"""Tests for OpenSciDesk v0.6.3 -> v1.0 migrator and frozen v063_plan.toml."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import sqlite3
import stat
import tomllib

import pytest

from tests.fixtures.v063_seed import V063SeedStore as V063Store
from openscidesk.store.v06_migrator import (
    DEFAULT_PLAN_PATH,
    EXIT_OK,
    EXIT_QUARANTINED,
    EXIT_REFUSED,
    Refuse,
    compute_schema_sha256,
    main as migrator_main,
    migrate_v063,
    sha_file,
    verify_idempotence,
)


def _populate_real_v063_db(
    src_dir: pathlib.Path,
    *,
    journal_mode: str = "WAL",
    leave_uncheckpointed_wal: bool = False,
) -> tuple[pathlib.Path, dict[str, str]]:
    """Build a realistic v0.6.3 database using the real `openai4s.store.Store`."""
    src_dir.mkdir(parents=True, exist_ok=True)
    db_path = src_dir / "openai4s.db"
    st = V063Store(str(db_path))

    proj_folder = src_dir / "proj_workspace"
    proj_folder.mkdir(exist_ok=True)
    proj = st.create_project(
        name="Knee OA Single-Cell",
        description="Synovial scRNA-seq",
        folder_path=str(proj_folder),
    )
    pid = proj["project_id"]

    root_fid = st.new_frame(project_id=pid, name="Clustering Session")
    st.add_message(
        root_frame_id=root_fid,
        frame_id=root_fid,
        role="user",
        content="分析滑膜巨噬细胞的代谢通路差异",
    )
    st.add_message(
        root_frame_id=root_fid,
        frame_id=root_fid,
        role="assistant",
        content="已完成差异表达分析，显著富集于氧化磷酸化通路。",
    )
    cell_id = st.log_cell(
        frame_id=root_fid,
        root_frame_id=root_fid,
        project_id=pid,
        code="import math\nprint(round(math.pi, 4))\n",
        result={"stdout": "3.1416\n", "stderr": "", "error": None, "wall_s": 0.12},
        language="python",
    )

    # Create a real artifact file (>64KB to exercise disk blob copy, never hard-link)
    art_file = src_dir / "artifacts" / "heatmap.png"
    art_file.parent.mkdir(parents=True, exist_ok=True)
    art_bytes = b"\x89PNG\r\n\x1a\n" + (b"PIXEL" * 16000)  # ~80 KB
    art_file.write_bytes(art_bytes)
    art_sha = hashlib.sha256(art_bytes).hexdigest()
    art = st.save_artifact(
        path=str(art_file),
        filename="figures/heatmap.png",
        content_type="image/png",
        size_bytes=len(art_bytes),
        checksum=art_sha,
        producing_cell_id=cell_id,
        frame_id=root_fid,
        root_frame_id=root_fid,
        project_id=pid,
    )

    mem = st.add_memory(
        content="Use Ward_label from reclustering_v2_20260525",
        block="protocol",
        project_id=pid,
    )
    note = st.add_note(
        project_id=pid,
        title="QC Note",
        content="Filter cells with mito > 15%",
    )

    # Allowed non-secret setting + disallowed secret setting + connector + runbook
    st.set_setting("theme", '"dark"')
    st.set_setting("openai_api_key", "sk-test-dummy-placeholder-not-real-0000")
    st.set_setting(
        "osd.compute.runbooks",
        json.dumps(
            {
                "ssh:hospital": {
                    "alias": "hospital",
                    "enabled": True,
                    "api_token": "should-be-stripped",
                    "scratch_root": "/scratch/oa",
                }
            }
        ),
    )
    st.upsert_connector(
        connector_id="pubmed-mcp",
        name="PubMed MCP",
        command=["uvx", "pubmed-mcp"],
        args=["--stdio"],
        env={"NCBI_API_KEY": "fake-ncbi-dummy-value"},
        enabled=True,
    )
    st.close()

    # Configure requested journal mode cleanly
    con = sqlite3.connect(db_path, isolation_level=None)
    try:
        con.execute(f"PRAGMA journal_mode={journal_mode}")
        if journal_mode.upper() == "WAL" and leave_uncheckpointed_wal:
            con.execute("PRAGMA wal_autocheckpoint=0")
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "INSERT INTO messages(message_id, root_frame_id, branch_id, frame_id, seq, role, content, created_at) "
                "VALUES ('m_wal_only', ?, ?, ?, 99, 'user', '这条记录只存在于WAL尚未checkpoint', 1799000000000)",
                (root_fid, root_fid, root_fid),
            )
            con.execute("COMMIT")
            # Keep WAL uncheckpointed: open a second reader briefly or inspect -wal
            wal_file = db_path.with_name(db_path.name + "-wal")
            assert wal_file.exists() and wal_file.stat().st_size > 0
            # Snapshot WAL bytes before closing (SQLite closes and checkpoints on last conn close!)
            wal_bytes = wal_file.read_bytes()
            shm_file = db_path.with_name(db_path.name + "-shm")
            shm_bytes = shm_file.read_bytes() if shm_file.exists() else None
            db_bytes_before_close = db_path.read_bytes()
            con.close()
            # Restore exact uncheckpointed .db + -wal (+ -shm) state on disk!
            db_path.write_bytes(db_bytes_before_close)
            wal_file.write_bytes(wal_bytes)
            if shm_bytes is not None:
                shm_file.write_bytes(shm_bytes)
            return db_path, {
                "project_id": pid,
                "session_id": root_fid,
                "artifact_id": art["artifact_id"],
                "version_id": art["version_id"],
                "artifact_sha": art_sha,
                "memory_id": mem["memory_id"],
                "note_id": note["note_id"],
                "art_file": str(art_file),
            }
    finally:
        try:
            con.close()
        except sqlite3.Error:
            pass

    return db_path, {
        "project_id": pid,
        "session_id": root_fid,
        "artifact_id": art["artifact_id"],
        "version_id": art["version_id"],
        "artifact_sha": art_sha,
        "memory_id": mem["memory_id"],
        "note_id": note["note_id"],
        "art_file": str(art_file),
    }


def test_v063_plan_matches_real_store_schema_100_percent(
    tmp_path: pathlib.Path,
) -> None:
    db_path = tmp_path / "fresh_v063.db"
    st = V063Store(str(db_path))
    st.close()

    plan = tomllib.loads(DEFAULT_PLAN_PATH.read_text("utf-8"))
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 47
        assert plan["meta"]["source_user_version"] == 47
        assert compute_schema_sha256(con) == plan["meta"]["source_schema_sha256"]

        real_tables = {
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert len(real_tables) == 85
        assert set(plan["tables"].keys()) == real_tables

        for tbl in sorted(real_tables):
            entry = plan["tables"][tbl]
            assert entry["status"] in ("mapped", "rebuilt", "kept_in_v06")
            real_cols = {
                c[1] for c in con.execute(f'PRAGMA table_info("{tbl}")').fetchall()
            }
            if entry["status"] == "mapped":
                planned = set(entry["columns"]) | set(entry["dropped"])
                assert len(entry["columns"]) + len(entry["dropped"]) == len(planned)
            else:
                planned = set(entry["columns"])
            assert planned == real_cols, f"column mismatch on {tbl}"
    finally:
        con.close()

    # Auxiliary OpenSciDesk DBs documented
    assert {"osd_usage", "osd_knowledge", "osd_aside", "connector_cache", "host_runbook"} <= set(
        plan["auxiliary"].keys()
    )


def test_migrate_wal_mode_preserves_uncheckpointed_sidecars_and_all_invariants(
    tmp_path: pathlib.Path,
) -> None:
    src_dir = tmp_path / "src_wal"
    db_path, ids = _populate_real_v063_db(
        src_dir, journal_mode="WAL", leave_uncheckpointed_wal=True
    )
    wal_path = db_path.with_name("openai4s.db-wal")
    assert wal_path.exists() and wal_path.stat().st_size > 0
    src_sha_before = sha_file(db_path)
    wal_sha_before = sha_file(wal_path)

    target_dir = tmp_path / "v1_wal"
    res = migrate_v063(db_path, target_dir)

    assert res.exit_code == EXIT_OK
    assert res.db_path == target_dir / "openscidesk.db"
    assert res.db_path.is_file()
    assert not (target_dir / "v1.partial").exists()
    assert not (target_dir / "_src_copy").exists()
    assert res.receipt_path is not None and res.receipt_path.is_file()
    assert res.receipt["schema_matches_frozen"] is True

    # All invariants I1-I11 passed
    for inv in [f"I{i}" for i in range(1, 12)]:
        assert res.receipt["invariants"][inv] is True

    # Source DB & WAL untouched
    assert sha_file(db_path) == src_sha_before
    assert sha_file(wal_path) == wal_sha_before

    # Verify WAL-only message survived (0 silent data loss!), IDs preserved, read-only set, no secrets
    con = sqlite3.connect(res.db_path)
    con.row_factory = sqlite3.Row
    try:
        proj = con.execute("SELECT * FROM project WHERE id = ?", (ids["project_id"],)).fetchone()
        assert proj is not None and proj["name"] == "Knee OA Single-Cell"

        sess = con.execute("SELECT * FROM session WHERE id = ?", (ids["session_id"],)).fetchone()
        assert sess is not None and sess["origin"] == "v063" and sess["readonly"] == 1

        texts = [
            r["text"]
            for r in con.execute(
                "SELECT text FROM item WHERE session_id = ? ORDER BY seq", (ids["session_id"],)
            ).fetchall()
        ]
        assert any("只存在于WAL尚未checkpoint" in (t or "") for t in texts)
        assert any("分析滑膜巨噬细胞的代谢通路差异" in (t or "") for t in texts)

        # Artifact copied by hash, NOT hard-linked
        av = con.execute(
            "SELECT * FROM artifact_version WHERE id = ?", (ids["version_id"],)
        ).fetchone()
        assert av is not None and av["sha256"] == ids["artifact_sha"]
        blob_file = target_dir / "blobs" / ids["artifact_sha"][:2] / ids["artifact_sha"][2:4] / ids["artifact_sha"]
        assert blob_file.is_file()
        assert os.stat(blob_file).st_ino != os.stat(ids["art_file"]).st_ino

        # Secrets stripped, connectors & runbooks disabled
        settings = {
            r["key"]: json.loads(r["value"])
            for r in con.execute("SELECT key, value FROM setting").fetchall()
        }
        assert "openai_api_key" not in settings
        assert settings["theme"] == "dark"
        assert settings["mcp.servers"][0]["enabled"] is False
        assert "env" not in settings["mcp.servers"][0]
        assert settings["osd.compute.runbooks"]["ssh:hospital"]["enabled"] is False
        assert "api_token" not in settings["osd.compute.runbooks"]["ssh:hospital"]
        assert "settings:openai_api_key" in res.receipt["omitted_secret_keys"]
        assert "connector:pubmed-mcp:env:NCBI_API_KEY" in res.receipt["omitted_secret_keys"]
    finally:
        con.close()

    # Invariant I12: repeatable migration produces identical IDs, rows, and receipts
    assert verify_idempotence(db_path, tmp_path / "idempotence_check") is True


@pytest.fixture(scope="module")
def delete_mode_seed(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[pathlib.Path, dict[str, str]]:
    """Build one read-only DELETE-mode v0.6.3 seed DB per module; tests copy before mutating."""
    src_dir = tmp_path_factory.mktemp("v063_delete_seed")
    return _populate_real_v063_db(src_dir, journal_mode="DELETE")


def _copy_seed(
    seed: tuple[pathlib.Path, dict[str, str]], dst_dir: pathlib.Path
) -> tuple[pathlib.Path, dict[str, str]]:
    seed_db, ids = seed
    dst_dir.mkdir(parents=True, exist_ok=True)
    db_path = dst_dir / seed_db.name
    shutil.copy2(seed_db, db_path)
    return db_path, dict(ids)


def test_migrate_rollback_journal_mode_with_hot_journal_prevents_dirty_rows(
    tmp_path: pathlib.Path,
    delete_mode_seed: tuple[pathlib.Path, dict[str, str]],
) -> None:
    """Create a real v0.6.3 DB in DELETE mode with a hot -journal (simulated crash)."""
    src_dir = tmp_path / "src_rb"
    db_path, ids = _copy_seed(delete_mode_seed, src_dir)

    # Simulate a crashed writer leaving an uncommitted transaction + hot -journal on disk
    con = sqlite3.connect(db_path, isolation_level=None)
    con.execute("PRAGMA journal_mode=DELETE")
    con.execute("PRAGMA cache_size=2")  # force page spill into -journal
    con.execute("BEGIN IMMEDIATE")
    for idx in range(200):
        con.execute(
            "INSERT INTO messages(message_id, root_frame_id, branch_id, frame_id, seq, role, content, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'user', ?, 1799900000000)",
            (f"m_uncommitted_{idx}", ids["session_id"], ids["session_id"], ids["session_id"], 1000 + idx, "UNCOMMITTED_" + "Z" * 500),
        )
    jpath = db_path.with_name("openai4s.db-journal")
    assert jpath.exists() and jpath.stat().st_size > 0
    # Snapshot hot DB + hot -journal before rolling back the live test handle
    hot_db_bytes = db_path.read_bytes()
    hot_journal_bytes = jpath.read_bytes()
    con.execute("ROLLBACK")
    con.close()

    # Restore exact crashed-writer state (.db + hot -journal)
    db_path.write_bytes(hot_db_bytes)
    jpath.write_bytes(hot_journal_bytes)
    db_sha_before = sha_file(db_path)
    j_sha_before = sha_file(jpath)

    target_dir = tmp_path / "v1_rb"
    res = migrate_v063(db_path, target_dir, rollback_journal=True)
    assert res.exit_code == EXIT_OK

    # Original crashed .db and hot -journal remain 100% untouched!
    assert sha_file(db_path) == db_sha_before
    assert sha_file(jpath) == j_sha_before

    # Uncommitted rows were rolled back on the copy and NEVER entered v1!
    v1 = sqlite3.connect(res.db_path)
    try:
        assert v1.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        leaked = v1.execute(
            "SELECT COUNT(*) FROM item WHERE text LIKE 'UNCOMMITTED_%'"
        ).fetchone()[0]
        assert leaked == 0
        committed = v1.execute(
            "SELECT COUNT(*) FROM item WHERE json_extract(data,'$.source_table')='messages'"
        ).fetchone()[0]
        assert committed == 2
    finally:
        v1.close()


def test_simulated_mid_migration_crash_leaves_source_untouched_and_target_absent(
    tmp_path: pathlib.Path,
    delete_mode_seed: tuple[pathlib.Path, dict[str, str]],
) -> None:
    src_dir = tmp_path / "src_crash"
    db_path, _ = _copy_seed(delete_mode_seed, src_dir)
    src_sha_before = sha_file(db_path)
    target_dir = tmp_path / "v1_crash"

    def _boom(staging_dir: pathlib.Path) -> None:
        assert (staging_dir / "v1.partial").is_file()
        raise RuntimeError("simulated mid-migration crash")

    with pytest.raises(RuntimeError, match="simulated mid-migration crash"):
        migrate_v063(db_path, target_dir, _after_stage_hook=_boom)

    # Target folder does NOT exist; .staging is cleaned up on failure; source is untouched
    assert not target_dir.exists()
    assert not target_dir.with_name(target_dir.name + ".staging").exists()
    assert sha_file(db_path) == src_sha_before

    # Next migration succeeds cleanly (even if a stale .staging from a hard kill exists)
    stale_staging = target_dir.with_name(target_dir.name + ".staging")
    stale_staging.mkdir()
    (stale_staging / "leftover").write_text("stale", encoding="utf-8")
    res = migrate_v063(db_path, target_dir)
    assert res.exit_code == EXIT_OK
    assert target_dir.is_dir()
    assert not stale_staging.exists()


def test_quarantine_jsonl_0600_and_row_count_balance(
    tmp_path: pathlib.Path,
    delete_mode_seed: tuple[pathlib.Path, dict[str, str]],
) -> None:
    src_dir = tmp_path / "src_quarantine"
    db_path, ids = _copy_seed(delete_mode_seed, src_dir)

    # Inject 4 distinct corrupt/invalid rows into the real v0.6.3 database
    con = sqlite3.connect(db_path)
    try:
        # 1. orphan message (unknown root_frame_id)
        con.execute(
            "INSERT INTO messages(message_id, root_frame_id, branch_id, frame_id, seq, role, content, created_at) "
            "VALUES ('m_orphan', 'f-does-not-exist', 'b1', 'f-does-not-exist', 1, 'user', 'lost', 1798635437000)"
        )
        # 2. bad_json in messages.metadata
        con.execute(
            "INSERT INTO messages(message_id, root_frame_id, branch_id, frame_id, seq, role, content, metadata, created_at) "
            "VALUES ('m_badjson', ?, ?, ?, 50, 'user', 'broken meta', '{\"unclosed\": ', 1798635437100)",
            (ids["session_id"], ids["session_id"], ids["session_id"]),
        )
        # 3. blob_missing artifact_version
        con.execute(
            "INSERT INTO artifact_versions(version_id, artifact_id, filename, content_type, size_bytes, checksum, path, created_at) "
            "VALUES ('av_missing', ?, 'missing.csv', 'text/csv', 10, 'abc', '/nonexistent/missing.csv', 1798635437200)",
            (ids["artifact_id"],),
        )
        # 4. blob_mismatch artifact_version (real file, wrong checksum)
        con.execute(
            "INSERT INTO artifact_versions(version_id, artifact_id, filename, content_type, size_bytes, checksum, path, created_at) "
            "VALUES ('av_badhash', ?, 'bad.png', 'image/png', 10, '0000000000000000000000000000000000000000000000000000000000000000', ?, 1798635437300)",
            (ids["artifact_id"], ids["art_file"]),
        )
        # 5. too_large memory (> 4000 chars)
        con.execute(
            "INSERT INTO memories(memory_id, project_id, block, content, created_at, updated_at) "
            "VALUES ('mem_huge', ?, 'general', ?, 1798635437400, 1798635437400)",
            (ids["project_id"], "A" * 4500),
        )
        con.commit()
    finally:
        con.close()

    target_dir = tmp_path / "v1_quarantine"
    res = migrate_v063(db_path, target_dir)
    assert res.exit_code == EXIT_QUARANTINED
    assert res.quarantine_path == target_dir / "quarantine.jsonl"
    assert res.quarantine_path.is_file()

    mode = stat.S_IMODE(res.quarantine_path.stat().st_mode)
    assert mode == 0o600

    records = [
        json.loads(line)
        for line in res.quarantine_path.read_text("utf-8").splitlines()
        if line.strip()
    ]
    assert len(records) == 5
    reasons = {(r["table"], r["pk"], r["reason"]) for r in records}
    assert reasons == {
        ("messages", "m_orphan", "orphan"),
        ("messages", "m_badjson", "bad_json"),
        ("artifact_versions", "av_missing", "blob_missing"),
        ("artifact_versions", "av_badhash", "blob_mismatch"),
        ("memories", "mem_huge", "too_large"),
    }
    for rec in records:
        assert rec["v"] == 1
        assert len(rec["row_sha256"]) == 64

    # I5 row-count balance holds even with quarantined rows
    assert res.receipt["invariants"]["I5"] is True
    assert res.receipt["tables"]["messages"]["source"] == 4
    assert res.receipt["tables"]["messages"]["migrated"] == 2
    assert res.receipt["tables"]["messages"]["quarantined"] == 2


def test_unknown_table_is_refused_with_exit_20(
    tmp_path: pathlib.Path,
    delete_mode_seed: tuple[pathlib.Path, dict[str, str]],
) -> None:
    src_dir = tmp_path / "src_unknown"
    db_path, _ = _copy_seed(delete_mode_seed, src_dir)

    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE unmapped_mystery_table (id TEXT PRIMARY KEY)")
    con.commit()
    con.close()

    target_dir = tmp_path / "v1_refused"
    with pytest.raises(Refuse, match="unmapped_mystery_table"):
        migrate_v063(db_path, target_dir)
    assert not target_dir.exists()

    # CLI returns exit code 20
    rc = migrator_main([str(db_path), str(target_dir)])
    assert rc == EXIT_REFUSED
    assert not target_dir.exists()


def test_unknown_column_running_pid_and_existing_target_refused(
    tmp_path: pathlib.Path,
    delete_mode_seed: tuple[pathlib.Path, dict[str, str]],
) -> None:
    src_dir = tmp_path / "src_guards"
    db_path, _ = _copy_seed(delete_mode_seed, src_dir)

    # 1. Existing target directory containing a DB file (or non-empty state) refused
    existing = tmp_path / "already_exists"
    existing.mkdir()
    (existing / "openscidesk.db").write_bytes(b"existing-db")
    with pytest.raises(Refuse, match="already exists"):
        migrate_v063(db_path, existing)

    # 2. Live PID file in source directory refused
    pid_file = src_dir / "openscidesk.pid"
    pid_file.write_text(str(os.getpid()), encoding="utf-8")
    try:
        with pytest.raises(Refuse, match="is running"):
            migrate_v063(db_path, tmp_path / "v1_pid")
    finally:
        pid_file.unlink()

    # 3. Unknown column added to an existing v0.6.3 table refused (I4)
    con = sqlite3.connect(db_path)
    con.execute("ALTER TABLE projects ADD COLUMN unexpected_extra_col TEXT")
    con.commit()
    con.close()

    with pytest.raises(Refuse, match="unexpected_extra_col"):
        migrate_v063(db_path, tmp_path / "v1_badcol")
    assert not (tmp_path / "v1_badcol").exists()

