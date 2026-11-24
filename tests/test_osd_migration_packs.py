"""Wave 2D: lossless operon-cli.db import, evidence memory, archive search,
domain packs and the SKILL.md importer."""

from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
import tarfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest


# ---------------------------------------------------------------- helpers


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_operon_db(path: Path) -> None:
    """A synthetic but structurally faithful ``operon-cli.db``."""
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE projects(
            id INTEGER PRIMARY KEY, name TEXT, description TEXT, context TEXT,
            created_at TEXT, updated_at TEXT, archived_at TEXT);
        CREATE TABLE memory_categories(id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE memories(
            id INTEGER PRIMARY KEY, body TEXT, subject_project_id TEXT,
            subject_artifact_id TEXT, subject_frame_id TEXT, source_frame_id TEXT,
            origin TEXT, evidence TEXT, superseded_by TEXT,
            created_at TEXT, updated_at TEXT, category_id INTEGER);
        CREATE TABLE frames(
            id INTEGER PRIMARY KEY, parent_frame_id TEXT, root_frame_id TEXT,
            agent_name TEXT, status TEXT, model TEXT, project_id TEXT, name TEXT,
            conversation_type TEXT, task_summary TEXT,
            created_at TEXT, updated_at TEXT);
        CREATE TABLE frame_messages(frame_id INTEGER, idx INTEGER, msg_json TEXT, msg_uuid TEXT);
        CREATE TABLE compaction_archives(
            id INTEGER PRIMARY KEY, frame_id INTEGER, compaction_index INTEGER,
            message_count INTEGER, summary TEXT, messages TEXT, created_at TEXT);
        CREATE TABLE artifacts(
            id INTEGER PRIMARY KEY, project_id TEXT, root_frame_id TEXT, frame_id TEXT,
            filename TEXT, created_at TEXT, latest_version_id TEXT, priority INTEGER);
        CREATE TABLE artifact_versions(
            id INTEGER PRIMARY KEY, artifact_id INTEGER, version_number INTEGER,
            content_type TEXT, size_bytes INTEGER, checksum TEXT, storage_path TEXT,
            extracted_code TEXT, code_description TEXT, language TEXT, created_at TEXT);
        CREATE TABLE compute_providers(
            name TEXT PRIMARY KEY, family TEXT, memory_md TEXT, environments TEXT,
            memory_rev TEXT, scratch_root TEXT, scheduler TEXT, data_roots TEXT);
        CREATE TABLE user_secrets(id INTEGER PRIMARY KEY, name TEXT, value TEXT);
        """
    )
    conn.execute(
        "INSERT INTO projects(id, name, description, context, created_at, updated_at)"
        " VALUES(1, '蛋白质折叠筛选', '筛选稳定折叠变体',"
        " 'ZETA-CONTEXT-MARKER-8317: 项目长期上下文与实验约束',"
        " '2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z')"
    )
    conn.execute("INSERT INTO memory_categories(id, name) VALUES(7, '实验结论')")
    conn.executemany(
        "INSERT INTO memories(id, body, subject_project_id, subject_artifact_id,"
        " subject_frame_id, source_frame_id, origin, evidence, superseded_by,"
        " created_at, updated_at, category_id) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, "STATED-MARKER: 全部图表使用矢量格式", "1", None, None, None,
             "user", "stated", None, "2026-01-01T01:00:00Z", "2026-01-01T01:00:00Z", 7),
            (2, "OBSERVED-MARKER: fold_scan.py 3 分钟完成 500 条序列", "1", "11", "1", "1",
             "tool", "observed", None, "2026-01-01T02:00:00Z", "2026-01-01T02:00:00Z", 7),
            (3, "INFERRED-MARKER: 截短变体更稳定", "1", None, "1", "1",
             "agent", "inferred", 5, "2026-01-01T03:00:00Z", "2026-01-01T03:00:00Z", 7),
            (4, "HYPOTHESIS-MARKER: 去突变可提高热稳定性", "1", None, None, None,
             "agent", "hypothesis", None, "2026-01-01T04:00:00Z", "2026-01-01T04:00:00Z", 7),
            (5, "INFERRED-MARKER-v2: 截短变体在 25 次重复中更稳定", "1", None, "1", "1",
             "agent", "inferred", None, "2026-01-01T05:00:00Z", "2026-01-01T05:00:00Z", 7),
        ],
    )
    conn.execute(
        "INSERT INTO frames(id, parent_frame_id, root_frame_id, agent_name, status, model,"
        " project_id, name, conversation_type, task_summary, created_at, updated_at)"
        " VALUES(1, NULL, 1, 'scientist', 'done', 'test-model', '1', '参数扫描会话',"
        " 'task', 'FRAME-MARKER: 扫描折叠参数', '2026-01-03T00:00:00Z', '2026-01-03T01:00:00Z')"
    )
    conn.execute(
        "INSERT INTO frame_messages(frame_id, idx, msg_json, msg_uuid) VALUES(1, 0, ?, 'uuid-0')",
        (json.dumps(
            {"role": "user", "content": [{"type": "text", "text": "MESSAGE-MARKER: 请对比 alpha 与 beta 假设"}]}
        ),),
    )
    conn.execute(
        "INSERT INTO frame_messages(frame_id, idx, msg_json, msg_uuid) VALUES(1, 1, ?, 'uuid-1')",
        (json.dumps(
            {"role": "assistant", "content": [{"type": "text", "text": "alpha 假设更符合观测"}]}
        ),),
    )
    conn.execute(
        "INSERT INTO compaction_archives(id, frame_id, compaction_index, message_count,"
        " summary, messages, created_at)"
        " VALUES(1, 1, 0, 2, 'COMPACTION-SUMMARY-MARKER: 早期对话已压缩',"
        " 'VERBATIM-MARKER: 原始消息片段原文', '2026-01-03T02:00:00Z')"
    )
    conn.execute(
        "INSERT INTO artifacts(id, project_id, root_frame_id, frame_id, filename, created_at,"
        " latest_version_id, priority)"
        " VALUES(11, '1', '1', '1', 'fold_scan.py', '2026-01-04T00:00:00Z', '21', 3)"
    )
    conn.execute(
        "INSERT INTO artifact_versions(id, artifact_id, version_number, content_type, size_bytes,"
        " checksum, storage_path, extracted_code, code_description, language, created_at)"
        " VALUES(21, 11, 1, 'text/x-python', 120, 'abc123', 'blobs/fold_scan.py',"
        " 'ARTIFACT-CODE-MARKER: def fold_scan(seqs): ...', '批量折叠扫描脚本', 'python',"
        " '2026-01-04T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO compute_providers(name, family, memory_md, environments, memory_rev,"
        " scratch_root, scheduler, data_roots)"
        " VALUES('gpu-cluster', 'ssh', '# SSH 运行手册: 连接后使用 conda env',"
        " '[\"py311\", \"r4\"]', 'rev-2', '/scratch', 'slurm', '[\"/data\"]')"
    )
    conn.execute(
        "INSERT INTO user_secrets(id, name, value) VALUES(1, 'ANTHROPIC_API_KEY',"
        " 'sk-ant-super-secret-value')"
    )
    conn.commit()
    conn.close()


def _knowledge_row_dump(data_dir: Path) -> str:
    conn = sqlite3.connect(data_dir / "osd_knowledge.db")
    chunks = []
    tables = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'osd_%'"
        )
    ]
    for table in tables:
        for row in conn.execute(f'SELECT * FROM "{table}"'):
            chunks.append(str(tuple(row)))
    conn.close()
    return "\n".join(chunks)


class FakeHandler:
    def __init__(self, body=None):
        self.body = dict(body) if body else {}
        self.sent = []

    def _body(self):
        return self.body

    def _json(self, obj, code=200):
        self.sent.append((obj, code))

    def last(self):
        return self.sent[-1]


def _route(router, method, sub, cfg, body=None, query=None, store=None):
    handler = FakeHandler(body)
    handled = router.handle(handler, method, sub, query or {}, cfg, store, None)
    payload, status = handler.sent[-1]
    return handled, payload, status


def _zip_bytes(entries: dict) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def _tarball_bytes(entries: dict) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 0
            tf.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _write_skill_folder(root: Path) -> Path:
    folder = root / "skills-src" / "my-skill"
    (folder / "scripts").mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: my-skill\ndescription: A test skill\nlicense: MIT\n---\n# Body\n",
        encoding="utf-8",
    )
    (folder / "scripts" / "run.py").write_text("print('hi')\n", encoding="utf-8")
    return root / "skills-src"


# ------------------------------------------------------------ Part 1 tests


def test_import_is_read_only_idempotent_and_secret_free(tmp_path):
    from openscidesk.migration.operon_importer import import_operon_sqlite

    db = tmp_path / "operon-cli.db"
    _build_operon_db(db)
    data = tmp_path / "data"
    sha_before = _sha256(db)

    result = import_operon_sqlite(source_db_path=db, data_dir=data)

    # Read-only proof: the source database is byte-identical after import.
    assert result["source_sha256"] == sha_before
    assert result["source_sha256_after"] == sha_before
    assert _sha256(db) == sha_before

    assert result["projects_imported"] == 1
    assert result["memories_imported"] == 5
    assert result["frames_imported"] == 1
    assert result["messages_imported"] == 2
    assert result["compaction_slices_imported"] == 1
    assert result["artifacts_imported"] == 1
    assert result["artifact_versions_imported"] == 1
    assert result["compute_runbooks_imported"] == 1
    assert result["skipped_secret_tables"] == ["user_secrets"]

    dump = _knowledge_row_dump(data)
    assert "sk-ant-super-secret" not in dump
    assert "ANTHROPIC_API_KEY" not in dump

    # Evidence tiers and the superseded_by chain survive the import verbatim.
    conn = sqlite3.connect(data / "osd_knowledge.db")
    conn.row_factory = sqlite3.Row
    tiers = {
        row["source_id"]: row["evidence_tier"]
        for row in conn.execute("SELECT source_id, evidence_tier FROM osd_memories")
    }
    assert tiers == {
        "1": "stated",
        "2": "observed",
        "3": "inferred",
        "4": "hypothesis",
        "5": "inferred",
    }
    chain = {
        row["source_id"]: row["superseded_by"]
        for row in conn.execute("SELECT source_id, superseded_by FROM osd_memories")
    }
    assert chain["3"] == "5"
    context = conn.execute(
        "SELECT context FROM osd_projects WHERE source_id = '1'"
    ).fetchone()[0]
    assert "ZETA-CONTEXT-MARKER-8317" in context
    counts_before = {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in (
            "osd_projects",
            "osd_memories",
            "osd_frames",
            "osd_frame_messages",
            "osd_compaction_archives",
            "osd_artifacts",
            "osd_artifact_versions",
            "osd_compute_runbooks",
        )
    }
    conn.close()

    # Second run: 100% idempotent, zero duplicate rows anywhere.
    second = import_operon_sqlite(source_db_path=db, data_dir=data)
    for key in (
        "projects_imported",
        "memories_imported",
        "frames_imported",
        "messages_imported",
        "compaction_slices_imported",
        "artifacts_imported",
        "artifact_versions_imported",
        "compute_runbooks_imported",
    ):
        assert second[key] == 0, key
    assert _sha256(db) == sha_before

    conn = sqlite3.connect(data / "osd_knowledge.db")
    counts_after = {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in counts_before
    }
    conn.close()
    assert counts_after == counts_before


def test_importer_bridges_projects_into_store_idempotently(tmp_path):
    from openscidesk.migration.operon_importer import import_operon_sqlite

    db = tmp_path / "operon-cli.db"
    _build_operon_db(db)
    data = tmp_path / "data"

    class FakeStore:
        def __init__(self):
            self.created = []
            self.updated = []
            self.projects = {}

        def get_project(self, project_id):
            return self.projects.get(project_id)

        def create_project(self, **kwargs):
            self.created.append(kwargs)
            self.projects[kwargs["project_id"]] = dict(kwargs)
            return dict(kwargs)

        def update_project(self, project_id, **fields):
            self.updated.append((project_id, fields))
            self.projects[project_id].update(fields)

    store = FakeStore()
    result = import_operon_sqlite(source_db_path=db, data_dir=data, store=store)
    assert result["store_projects_bridged"] == 1
    assert len(store.created) == 1
    created = store.created[0]
    assert created["project_id"] == "operon_1"
    assert created["name"] == "蛋白质折叠筛选"
    assert "ZETA-CONTEXT-MARKER-8317" in created["context"]
    assert store.updated == []

    again = import_operon_sqlite(source_db_path=db, data_dir=data, store=store)
    assert again["store_projects_bridged"] == 1
    assert len(store.created) == 1  # no duplicate project in the store
    assert store.updated == []  # and no pointless rewrite


def test_search_archive_finds_every_kind(tmp_path):
    from openscidesk.migration.archive_search import search_archive
    from openscidesk.migration.operon_importer import import_operon_sqlite

    db = tmp_path / "operon-cli.db"
    _build_operon_db(db)
    data = tmp_path / "data"
    import_operon_sqlite(source_db_path=db, data_dir=data)

    hits = search_archive(data, "ZETA-CONTEXT-MARKER-8317")
    assert hits and hits[0]["kind"] == "project"
    # FTS5 snippet() brackets each matched token: [ZETA]-[CONTEXT]-…
    assert "项目长期上下文与实验约束" in hits[0]["snippet"].replace("[", "").replace("]", "")

    hits = search_archive(data, "OBSERVED-MARKER")
    memory_hits = [hit for hit in hits if hit["kind"] == "memory"]
    assert memory_hits and memory_hits[0]["evidence_tier"] == "observed"

    hits = search_archive(data, "MESSAGE-MARKER")
    assert any(
        hit["kind"] == "message" and hit["frame_id"] == "1" for hit in hits
    )

    hits = search_archive(data, "VERBATIM-MARKER")
    assert any(hit["kind"] == "compaction" for hit in hits)

    hits = search_archive(data, "ARTIFACT-CODE-MARKER")
    assert any(hit["kind"] == "artifact" for hit in hits)

    # kind and project_id filters behave.
    hits = search_archive(data, "MARKER", kind="memory")
    assert hits and all(hit["kind"] == "memory" for hit in hits)
    assert search_archive(data, "MARKER", project_id="999") == []
    assert search_archive(data, "   ") == []


def test_search_archive_falls_back_without_fts5(tmp_path, monkeypatch):
    from openscidesk.migration import archive_search
    from openscidesk.migration.operon_importer import import_operon_sqlite

    db = tmp_path / "operon-cli.db"
    _build_operon_db(db)
    data = tmp_path / "data"
    import_operon_sqlite(source_db_path=db, data_dir=data)

    monkeypatch.setattr(archive_search, "_FORCE_NO_FTS", True)
    assert archive_search.fts_available() is False

    hits = archive_search.search_archive(data, "VERBATIM-MARKER")
    assert any(hit["kind"] == "compaction" for hit in hits)

    hits = archive_search.search_archive(data, "OBSERVED MARKER")
    assert any(hit["kind"] == "memory" and hit["evidence_tier"] == "observed" for hit in hits)

    hits = archive_search.search_archive(data, "ZETA-CONTEXT-MARKER-8317")
    assert any(hit["kind"] == "project" for hit in hits)


def test_evidence_memory_tiers_supersede_and_prompt(tmp_path):
    from openscidesk.migration.evidence_memory import EvidenceMemory

    memory = EvidenceMemory(tmp_path / "data")
    stated = memory.add_memory(project_id="p1", body="用户要求全部图表矢量", evidence_tier="stated")
    observed = memory.add_memory(project_id="p1", body="脚本跑通并落盘", evidence_tier="observed")

    with pytest.raises(ValueError):
        memory.add_memory(body="x", evidence_tier="rumor")
    with pytest.raises(ValueError):
        memory.add_memory(body="   ", evidence_tier="stated")

    replacement = memory.supersede_memory(observed["id"], "脚本跑通且结果落盘", "observed")
    assert replacement["id"] != observed["id"]
    old = memory.get_memory(observed["id"])
    assert old["superseded_by"] == str(replacement["id"])
    assert old["superseded_at"] is not None

    active = memory.list_memories(project_id="p1")
    assert [row["id"] for row in active] == [stated["id"], replacement["id"]]
    everything = memory.list_memories(project_id="p1", include_superseded=True)
    # Same tier sorts newest-first; the replacement (id 3) outranks its origin.
    assert [row["id"] for row in everything] == [
        stated["id"],
        replacement["id"],
        observed["id"],
    ]
    assert [row["id"] for row in memory.list_memories(tier="stated")] == [stated["id"]]

    with pytest.raises(KeyError):
        memory.supersede_memory(99999, "x", "observed")

    again = memory.supersede_memory(replacement["id"], "再次修订", "inferred")
    with pytest.raises(ValueError):
        # replacement is already superseded by `again`; the chain stays intact.
        memory.supersede_memory(replacement["id"], "重复取代", "observed")

    prompt = memory.format_project_memory_prompt("p1")
    assert prompt.startswith("[STATED]")
    assert "用户要求全部图表矢量" in prompt
    assert "再次修订" in prompt
    assert "[HYPOTHESIS]" not in prompt

    # Hypotheses stay queryable but never enter prompt injection as fact.
    memory.add_memory(project_id="p1", body="未验证的升温猜想", evidence_tier="hypothesis")
    prompt = memory.format_project_memory_prompt("p1")
    assert "未验证的升温猜想" not in prompt
    assert "未验证的升温猜想" in [row["body"] for row in memory.list_memories(project_id="p1")]


def test_imported_memories_surface_in_prompt(tmp_path):
    from openscidesk.migration.evidence_memory import EvidenceMemory
    from openscidesk.migration.operon_importer import import_operon_sqlite

    db = tmp_path / "operon-cli.db"
    _build_operon_db(db)
    data = tmp_path / "data"
    import_operon_sqlite(source_db_path=db, data_dir=data)

    prompt = EvidenceMemory(data).format_project_memory_prompt("1")
    assert prompt.startswith("[STATED]")
    assert "STATED-MARKER" in prompt and "OBSERVED-MARKER" in prompt
    assert "INFERRED-MARKER-v2" in prompt
    assert "INFERRED-MARKER:" not in prompt  # superseded row hidden
    assert "HYPOTHESIS-MARKER" not in prompt  # hypotheses excluded by design


def test_migration_cli_run_import_and_summary(tmp_path, capsys):
    from openscidesk.migration.cli import run_import, run_import_summary

    db = tmp_path / "operon-cli.db"
    _build_operon_db(db)
    data = tmp_path / "data"

    summary = run_import_summary(db=str(db), data_dir=data)
    assert summary["projects_imported"] == 1
    assert summary["memories_imported"] == 5
    assert summary["skipped_secret_tables"] == ["user_secrets"]

    assert run_import(db=str(db), data_dir=data) == 0
    out = capsys.readouterr().out
    assert '"projects_imported": 0' in out  # idempotent second run

    assert run_import(db=str(tmp_path / "missing.db"), data_dir=data) == 2
    assert "migration module" in capsys.readouterr().err

    assert run_import(db=None, db_path=None, data_dir=data) == 2
    assert "migration module" in capsys.readouterr().err


def test_migration_routes_end_to_end(tmp_path):
    from openscidesk import router

    db = tmp_path / "operon-cli.db"
    _build_operon_db(db)
    cfg = SimpleNamespace(data_dir=tmp_path / "data")

    handled, payload, status = _route(
        router, "POST", "/osd/migration/import-operon", cfg, body={"db_path": str(db)}
    )
    assert handled is True and status == 200
    assert payload["ok"] is True
    assert payload["result"]["projects_imported"] == 1

    handled, payload, status = _route(router, "GET", "/osd/migration/stats", cfg)
    assert status == 200
    assert payload["counts"]["projects"] == 1
    assert payload["counts"]["memories"] == 5
    assert payload["fts_available"] is True
    assert payload["last_import"]["source_sha256"]

    handled, payload, status = _route(
        router, "GET", "/osd/migration/memories", cfg, query={"project_id": ["1"]}
    )
    assert status == 200
    # Source memory 3 is already superseded by 5, so the default view hides it.
    assert len(payload["memories"]) == 4
    handled, payload, status = _route(
        router,
        "GET",
        "/osd/migration/memories",
        cfg,
        query={"project_id": ["1"], "include_superseded": ["true"]},
    )
    assert len(payload["memories"]) == 5

    handled, payload, status = _route(
        router,
        "POST",
        "/osd/migration/memories",
        cfg,
        body={"body": "路由新增记忆", "evidence_tier": "observed", "project_id": "1"},
    )
    assert status == 200
    created_id = payload["memory"]["id"]

    handled, payload, status = _route(
        router,
        "POST",
        "/osd/migration/memories/supersede",
        cfg,
        body={"old_id": created_id, "new_body": "改口后的结论", "evidence_tier": "stated"},
    )
    assert status == 200 and payload["memory"]["evidence_tier"] == "stated"

    handled, payload, status = _route(router, "GET", "/osd/migration/memories", cfg)
    assert all(row["id"] != created_id for row in payload["memories"])

    handled, payload, status = _route(
        router, "GET", "/osd/migration/search", cfg, query={"q": ["OBSERVED-MARKER"]}
    )
    assert status == 200 and payload["results"]
    assert any(row["kind"] == "memory" for row in payload["results"])

    handled, payload, status = _route(router, "GET", "/osd/migration", cfg)
    assert status == 200 and payload["ok"] is True

    assert _route(router, "GET", "/osd/migration/search", cfg)[2] == 400
    assert _route(
        router, "GET", "/osd/migration/search", cfg, query={"q": ["x"], "kind": ["bogus"]}
    )[2] == 400
    assert _route(
        router, "POST", "/osd/migration/memories", cfg, body={"body": "x", "evidence_tier": "nope"}
    )[2] == 400
    assert _route(router, "POST", "/osd/migration/import-operon", cfg, body={})[2] == 400
    assert _route(
        router, "POST", "/osd/migration/import-operon", cfg, body={"db_path": "nope.db"}
    )[2] == 400
    assert _route(router, "GET", "/osd/migration/nope", cfg)[2] == 404
    assert _route(router, "DELETE", "/osd/migration/stats", cfg)[2] == 405


# ------------------------------------------------------------ Part 2 tests


def test_builtin_packs_are_complete_and_clean():
    from openscidesk.domain_packs import builtin_packs

    packs = builtin_packs.BUILTIN_PACKS
    assert [pack.id for pack in packs] == ["general_science"]
    for pack in packs:
        assert pack.name_zh and pack.name_en
        assert len(pack.system_rules) >= 3
        assert pack.review_checklist
        blob = json.dumps(pack.to_dict(), ensure_ascii=False).lower()
        assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", blob), pack.id
        for marker in ("api_key", "apikey", "password", "secret", "sk-", "bearer ", "token"):
            assert marker not in blob, (pack.id, marker)
    assert packs[0].require_frozen_plan is False


def test_domain_pack_registry_binding_prompt_and_custom(tmp_path):
    from openscidesk.domain_packs.registry import DomainPackRegistry

    registry = DomainPackRegistry(tmp_path / "data")

    assert [pack["id"] for pack in registry.list_packs()] == ["general_science"]
    registry.create_custom({
        "id": "test_plan", "name_en": "Example plan",
        "system_rules": ["Review the recorded protocol"],
        "review_checklist": ["Verify the date"],
        "require_frozen_plan": True,
    })
    registry.create_custom({
        "id": "test_review", "name_en": "Example review",
        "banned_phrases": ["synthetic phrase"],
    })
    registry.bind("test_plan", project_id="p1")
    registry.bind("test_review", session_id="s9")
    assert registry.resolve(project_id="p1")["id"] == "test_plan"
    assert registry.resolve(project_id="p2")["id"] == "general_science"
    assert registry.resolve(project_id="p1", session_id="s9")["id"] == "test_review"

    with pytest.raises(KeyError):
        registry.bind("nope", project_id="p1")

    prompt = registry.render_prompt(project_id="p1")
    assert "Review the recorded protocol" in prompt
    assert "## 审查清单" in prompt
    assert "## 冻结计划" in prompt
    assert registry.render_review_policy("test_review")["banned_phrases"] == ["synthetic phrase"]
    assert registry.render_review_policy()["pack_id"] == "general_science"

    created = registry.create_custom(
        {"id": "my_lab", "name_zh": "实验室包", "system_rules": ["保持记录"]}
    )
    assert created["name_en"] == "实验室包"  # name fallback
    assert registry.get("my_lab") is not None
    assert "my_lab" in {pack["id"] for pack in registry.list_packs()}
    with pytest.raises(ValueError):
        registry.create_custom({"id": "my_lab", "name_zh": "重复"})
    with pytest.raises(ValueError):
        registry.create_custom({"id": "general_science", "name_zh": "撞内置"})
    with pytest.raises(ValueError):
        registry.create_custom({"id": "Bad Id!", "name_zh": "坏 id"})
    with pytest.raises(ValueError):
        registry.create_custom({"id": "ok_id"})  # no name at all


def test_skill_importer_folder_zip_github_and_traversal(tmp_path):
    from openscidesk.domain_packs.skill_importer import SkillImporter

    data = tmp_path / "data"
    importer = SkillImporter(data)
    skills_src = _write_skill_folder(tmp_path)

    found = importer.scan_directory(skills_src)
    assert len(found) == 1
    assert found[0]["name"] == "my-skill"
    assert found[0]["description"] == "A test skill"
    assert found[0]["license"] == "MIT"

    records = importer.import_directory(skills_src)
    assert len(records) == 1
    record = records[0]
    assert record["enabled"] is True
    skill_root = data / "imported_skills" / "my-skill"
    assert (skill_root / "SKILL.md").is_file()
    assert (skill_root / "scripts" / "run.py").is_file()
    assert [skill["name"] for skill in importer.list_skills()] == ["my-skill"]

    disabled = importer.set_enabled("my-skill", False)
    assert disabled["enabled"] is False
    with pytest.raises(KeyError):
        importer.set_enabled("nope", True)

    # ZIP import
    zip_path = tmp_path / "bundle.zip"
    zip_path.write_bytes(
        _zip_bytes(
            {
                "bundle/SKILL.md": (
                    "---\nname: zip-skill\ndescription: From a zip\nlicense: Apache-2.0\n---\nbody"
                ).encode("utf-8"),
                "bundle/data.csv": b"a,b\n1,2\n",
            }
        )
    )
    assert importer.scan_zip(zip_path)[0]["name"] == "zip-skill"
    records = importer.import_zip(zip_path)
    assert records[0]["license"] == "Apache-2.0"
    assert (data / "imported_skills" / "zip-skill" / "data.csv").is_file()

    # GitHub import with an injectable offline fetcher
    urls = []

    def fake_fetcher(url):
        urls.append(url)
        return _tarball_bytes(
            {
                "repo-main/SKILL.md": (
                    "---\nname: gh-skill\ndescription: From github\nlicense: MIT\n---\nbody"
                ).encode("utf-8"),
                "repo-main/examples/a.txt": b"x",
            }
        )

    records = importer.import_github("acme/tools@v2", fetcher=fake_fetcher)
    assert records[0]["name"] == "gh-skill"
    assert records[0]["source"].startswith("github:acme/tools@")
    assert urls == ["https://codeload.github.com/acme/tools/tar.gz/v2"]
    assert (data / "imported_skills" / "gh-skill" / "examples" / "a.txt").is_file()

    with pytest.raises(ValueError):
        importer.import_github("not-a-repo-spec", fetcher=fake_fetcher)

    # Path traversal in a zip entry is rejected, and nothing escapes.
    evil_zip = tmp_path / "evil.zip"
    evil_zip.write_bytes(
        _zip_bytes(
            {
                "pack/SKILL.md": b"---\nname: evil-skill\ndescription: x\n---\nbody",
                "pack/../../evil.txt": b"pwned",
            }
        )
    )
    with pytest.raises(ValueError):
        importer.import_zip(evil_zip)
    for suspect in (
        tmp_path / "evil.txt",
        data / "evil.txt",
        data / "imported_skills" / "evil.txt",
        data / "imported_skills" / "evil-skill" / "evil.txt",
    ):
        assert not suspect.exists()
    assert "evil-skill" not in {skill["name"] for skill in importer.list_skills()}

    # An absolute member path is rejected the same way.
    absolute_zip = tmp_path / "absolute.zip"
    absolute_zip.write_bytes(
        _zip_bytes(
            {
                "pack/SKILL.md": b"---\nname: abs-skill\ndescription: x\n---\nbody",
                "/etc/evil.txt": b"pwned",
            }
        )
    )
    with pytest.raises(ValueError):
        importer.import_zip(absolute_zip)


def test_domain_pack_routes_end_to_end(tmp_path):
    from openscidesk import router
    from openscidesk.domain_packs.registry import DomainPackRegistry

    cfg = SimpleNamespace(data_dir=tmp_path / "data")
    skills_src = _write_skill_folder(tmp_path)

    handled, payload, status = _route(router, "GET", "/osd/packs/list", cfg)
    assert handled is True and status == 200
    assert len(payload["packs"]) == 1
    assert payload["active"]["id"] == "general_science"

    custom = {
        "id": "my_lab",
        "name_zh": "实验室包",
        "name_en": "Lab Pack",
        "description": "d",
        "system_rules": ["保持记录"],
        "banned_phrases": ["完美"],
    }
    assert _route(router, "POST", "/osd/packs/custom", cfg, body=custom)[2] == 200
    assert _route(router, "POST", "/osd/packs/custom", cfg, body=custom)[2] == 400
    assert _route(router, "POST", "/osd/packs/custom", cfg, body={"id": "Bad!"})[2] == 400

    handled, payload, status = _route(
        router, "PUT", "/osd/packs/active", cfg, body={"pack_id": "my_lab", "session_id": "s1"}
    )
    assert status == 200 and payload["binding"]["scope"] == "session:s1"
    assert DomainPackRegistry(cfg.data_dir).resolve(session_id="s1")["id"] == "my_lab"
    assert _route(router, "PUT", "/osd/packs/active", cfg, body={})[2] == 400
    assert _route(
        router, "PUT", "/osd/packs/active", cfg, body={"pack_id": "nope"}
    )[2] == 404

    handled, payload, status = _route(
        router, "POST", "/osd/packs/skills/import-dir", cfg, body={"dir_path": str(skills_src)}
    )
    assert status == 200 and payload["imported"][0]["name"] == "my-skill"

    handled, payload, status = _route(router, "GET", "/osd/packs/skills", cfg)
    assert status == 200 and [s["name"] for s in payload["skills"]] == ["my-skill"]

    handled, payload, status = _route(
        router, "PATCH", "/osd/packs/skills/my-skill", cfg, body={"enabled": False}
    )
    assert status == 200 and payload["skill"]["enabled"] is False
    assert _route(
        router, "PATCH", "/osd/packs/skills/my-skill", cfg, body={"enabled": "yes"}
    )[2] == 400
    assert _route(
        router, "PATCH", "/osd/packs/skills/nope", cfg, body={"enabled": True}
    )[2] == 404

    assert _route(router, "GET", "/osd/packs", cfg)[2] == 200
    assert _route(router, "GET", "/osd/packs/nope", cfg)[2] == 404
    assert _route(router, "DELETE", "/osd/packs/list", cfg)[2] == 405


def test_router_lazy_modules_load_without_error():
    import importlib

    migration_routes = importlib.import_module("openscidesk.migration.routes")
    pack_routes = importlib.import_module("openscidesk.domain_packs.routes")
    assert callable(migration_routes.handle)
    assert callable(pack_routes.handle)


def test_importer_bridges_full_workbench_store_artifacts_cells_memories_and_skills(tmp_path):
    from openai4s.config import Config
    from openai4s.skills_loader.loader import SkillLoader
    from openai4s.store import Store
    from openscidesk.migration.operon_importer import import_operon_sqlite

    archive_dir = tmp_path / "local-archive"
    archive_dir.mkdir()
    db = archive_dir / "operon-cli.db"
    _build_operon_db(db)

    # Add an execution_log table + harness/attachment messages + real blob + sibling skills
    conn = sqlite3.connect(db)
    conn.execute(
        """
        CREATE TABLE execution_log(
            id TEXT PRIMARY KEY, frame_id TEXT, cell_index INTEGER,
            conda_env TEXT, language TEXT, source TEXT, stdout TEXT,
            stderr TEXT, exit_status TEXT, created_at TEXT,
            files_read TEXT, files_written TEXT, origin TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO execution_log VALUES('cell-1', '1', 0, 'python', 'python',"
        " 'print(42)', '42\\n', '', 'ok', '2026-01-03T00:10:00Z', '[]', '[\"fold_scan.py\"]', 'agent')"
    )
    conn.execute(
        "INSERT INTO frame_messages(frame_id, idx, msg_json, msg_uuid) VALUES(1, 2, ?, 'uuid-2')",
        (
            json.dumps(
                {
                    "_harness_notice": True,
                    "role": "user",
                    "content": [{"type": "text", "text": "[System] internal harness notice"}],
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO frame_messages(frame_id, idx, msg_json, msg_uuid) VALUES(1, 3, ?, 'uuid-3')",
        (
            json.dumps(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": '{"type":"attachment","id":"11","version_id":"21","filename":"fold_scan.py"}\n请检查这个脚本',
                        }
                    ],
                }
            ),
        ),
    )
    conn.commit()
    conn.close()

    blob_file = archive_dir / "artifacts" / "blobs" / "fold_scan.py"
    blob_file.parent.mkdir(parents=True)
    blob_bytes = b"def fold_scan(seqs):\n    return len(seqs)\n"
    blob_file.write_bytes(blob_bytes)

    open_skill = archive_dir / "skills" / "custom-oa-skill"
    open_skill.mkdir(parents=True)
    (open_skill / "SKILL.md").write_text(
        "---\nname: custom-oa-skill\ndescription: Custom OA workflow\nlicense: MIT\n---\n# OA\n",
        encoding="utf-8",
    )
    prop_skill = archive_dir / "skills" / "computer-use-prop"
    prop_skill.mkdir(parents=True)
    (prop_skill / "SKILL.md").write_text(
        "---\nname: computer-use-prop\ndescription: Proprietary skill\nlicense: Proprietary. LICENSE.txt\n---\n# Prop\n",
        encoding="utf-8",
    )

    sha_before = _sha256(db)
    data_dir = tmp_path / "osd-data"
    cfg = Config(data_dir=data_dir)
    store = Store(cfg.db_path)
    try:
        res = import_operon_sqlite(source_db_path=db, data_dir=data_dir, store=store)
        assert _sha256(db) == sha_before
        assert res["store_projects_bridged"] == 1
        assert res["store_frames_bridged"] == 1
        assert res["store_messages_bridged"] == 3  # harness notice skipped, attachment formatted
        assert res["store_cells_bridged"] == 1
        assert res["store_memories_bridged"] == 4  # superseded memory 3 excluded from active store
        assert res["store_artifacts_bridged"] == 1
        assert res["store_artifact_versions_bridged"] == 1
        assert res["skills_imported"] == 1
        assert res["skills_skipped_proprietary"] == 1

        projects = store.list_projects()
        operon_proj = next(p for p in projects if p["project_id"] == "operon_1")
        assert operon_proj["conversation_count"] == 1

        frames = store.browse_frames(project_id="operon_1")
        assert [f["frame_id"] for f in frames] == ["1"]

        msgs = store.list_branch_message_boundaries("1")
        assert len(msgs) == 3
        assert all("[System]" not in m["content"] for m in msgs)
        assert "fold_scan.py" in msgs[-1]["content"] and "请检查这个脚本" in msgs[-1]["content"]

        cells = store.list_cells("1")
        assert len(cells) == 1 and cells[0]["code"] == "print(42)"

        mems = store.list_memories(project_id="operon_1")
        assert len(mems) == 4
        assert store.get_setting("memory_enabled") == "1"

        arts = store.list_artifacts({"project_id": "operon_1"})
        assert len(arts) == 1 and arts[0]["filename"] == "fold_scan.py"
        resolved_path = store.resolve_artifact_path("21")
        assert resolved_path and Path(resolved_path).read_bytes() == blob_bytes
        assert (data_dir / "agent-workspaces" / "1" / "fold_scan.py").read_bytes() == blob_bytes

        # SkillLoader discovers custom-oa-skill via user-skills, never computer-use-prop
        discovered = SkillLoader(cfg=cfg).discover()
        assert "custom-oa-skill" in discovered
        assert "computer-use-prop" not in discovered

        # Idempotent re-run
        res2 = import_operon_sqlite(source_db_path=db, data_dir=data_dir, store=store)
        assert res2["store_messages_bridged"] == 3
        assert len(store.list_branch_message_boundaries("1")) == 3
    finally:
        store.close()
