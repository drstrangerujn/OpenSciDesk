"""Permission matrix for the OSD pack, migration and connector routes.

Every assertion drives a real route entrypoint with a mock identity, never a
live daemon: the point is that a member's reach into instance-global state is
refused while their own session/project writes still work, and that a
single-user install (no identity) is untouched.
"""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

from openai4s.store import Store
from openscidesk import router
from openscidesk.connectors import routes as connector_routes


class Handler:
    """The gateway surface these routes touch: `_body`, `_json`, identity."""

    def __init__(self, body=None, identity=None):
        self.body = dict(body or {})
        self.sent: list[tuple[dict, int]] = []
        self._team_identity = identity

    def _body(self):
        return self.body

    def _json(self, payload, status=200):
        self.sent.append((payload, status))

    def last(self):
        return self.sent[-1]


def _identity(user_id, *, admin=False):
    return SimpleNamespace(user_id=user_id, is_admin=admin, username=user_id, role="member" if not admin else "admin", kind="user")


def _route(method, sub, cfg, *, body=None, query=None, store=None, identity=None):
    handler = Handler(body, identity)
    handled = router.handle(handler, method, sub, query or {}, cfg, store, None)
    return handled, *handler.sent[-1]


@pytest.fixture
def world(tmp_path):
    """A store with an owned project, an unowned one, and an owned session."""
    store = Store(tmp_path / "matrix.db")
    cfg = SimpleNamespace(data_dir=tmp_path / "data", artifacts_dir=tmp_path / "artifacts")
    mine = store.create_project(name="mine", description="", context="")
    theirs = store.create_project(name="theirs", description="", context="")
    mine_id = mine["project_id"] if isinstance(mine, dict) else mine
    theirs_id = theirs["project_id"] if isinstance(theirs, dict) else theirs
    alice = store.team.create_user(username="alice", password="fake-pw-a")
    bob = store.team.create_user(username="bob", password="fake-pw-b")
    store.governance.set_member(mine_id, alice["id"])
    store.governance.set_member(theirs_id, bob["id"])
    session = store.new_frame(kind="turn", project_id=mine_id, status="ready")
    store.team.set_session_owner(session, alice["id"], project_id=mine_id)
    try:
        yield SimpleNamespace(
            store=store,
            cfg=cfg,
            alice=_identity(alice["id"]),
            bob=_identity(bob["id"]),
            admin=_identity("root", admin=True),
            mine=mine_id,
            theirs=theirs_id,
            session=session,
        )
    finally:
        store.close()


# ------------------------------------------------------------ domain packs


def test_pack_custom_is_personal_and_server_path_import_is_admin_only(world, tmp_path):
    pack = {"id": "my_lab", "name_zh": "实验室包", "name_en": "Lab Pack"}

    _, body, status = _route(
        "POST", "/osd/packs/custom", world.cfg, body=pack, store=world.store, identity=world.alice
    )
    assert status == 200 and body["pack"]["id"] == "my_lab"

    _, body, status = _route(
        "POST", "/osd/packs/custom", world.cfg, body=pack, store=world.store
    )
    assert status == 200 and body["pack"]["id"] == "my_lab"

    skills_src = tmp_path / "skills-src" / "my-skill"
    skills_src.mkdir(parents=True)
    (skills_src / "SKILL.md").write_text(
        "---\nname: my-skill\ndescription: t\nlicense: MIT\n---\n# body\n",
        encoding="utf-8",
    )
    _, body, status = _route(
        "POST",
        "/osd/packs/skills/import-dir",
        world.cfg,
        body={"dir_path": str(tmp_path / "skills-src")},
        store=world.store,
        identity=world.alice,
    )
    assert status == 403

    _, body, status = _route(
        "PATCH",
        "/osd/packs/skills/my-skill",
        world.cfg,
        body={"enabled": False},
        store=world.store,
        identity=world.alice,
    )
    assert status == 404


def test_pack_reads_and_owned_bindings_stay_permitted(world):
    _, body, status = _route(
        "GET", "/osd/packs/list", world.cfg, store=world.store, identity=world.alice
    )
    assert status == 200 and body["packs"]
    _, _, status = _route(
        "GET", "/osd/packs/skills", world.cfg, store=world.store, identity=world.alice
    )
    assert status == 200

    _, body, status = _route(
        "PUT",
        "/osd/packs/active",
        world.cfg,
        body={"pack_id": "general_science", "project_id": world.mine},
        store=world.store,
        identity=world.alice,
    )
    assert status == 200 and body["binding"]["scope"] == f"project:{world.mine}"

    _, body, status = _route(
        "PUT",
        "/osd/packs/active",
        world.cfg,
        body={"pack_id": "general_science", "session_id": world.session},
        store=world.store,
        identity=world.alice,
    )
    assert status == 200 and body["binding"]["scope"] == f"session:{world.session}"


def test_pack_binding_into_another_project_is_refused(world):
    _, body, status = _route(
        "PUT",
        "/osd/packs/active",
        world.cfg,
        body={"pack_id": "general_science", "project_id": world.theirs},
        store=world.store,
        identity=world.alice,
    )
    assert status == 403 and body["error"]

    _, body, status = _route(
        "PUT",
        "/osd/packs/active",
        world.cfg,
        body={"pack_id": "general_science"},
        store=world.store,
        identity=world.alice,
    )
    assert status == 200 and body["binding"]["scope"] == "default"

    # A single-owner daemon uses a separate owner binding.
    _, body, status = _route(
        "PUT", "/osd/packs/active", world.cfg, body={"pack_id": "general_science"}
    )
    assert status == 200 and body["binding"]["scope"] == "default"


def test_pack_admin_can_set_a_personal_project_binding(world):
    _, body, status = _route(
        "PUT",
        "/osd/packs/active",
        world.cfg,
        body={"pack_id": "general_science", "project_id": world.theirs},
        store=world.store,
        identity=world.admin,
    )
    assert status == 200


# --------------------------------------------------------------- migration


def _seed_memory(cfg, project_id, body="note"):
    from openscidesk.migration.evidence_memory import EvidenceMemory, knowledge_db_path

    if not knowledge_db_path(cfg.data_dir).exists():
        EvidenceMemory(cfg.data_dir)
    return EvidenceMemory(cfg.data_dir).add_memory(
        body=body, evidence_tier="observed", project_id=project_id
    )


def test_migration_import_is_admin_only(world, tmp_path):
    db = tmp_path / "operon-cli.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE projects(id INTEGER PRIMARY KEY, name TEXT, description TEXT,"
        " context TEXT, created_at TEXT, updated_at TEXT, archived_at TEXT);"
        "CREATE TABLE memories(id INTEGER PRIMARY KEY, body TEXT,"
        " subject_project_id TEXT, subject_artifact_id TEXT, subject_frame_id TEXT,"
        " source_frame_id TEXT, origin TEXT, evidence TEXT, superseded_by TEXT,"
        " created_at TEXT, updated_at TEXT, category_id INTEGER);"
        "CREATE TABLE memory_categories(id INTEGER PRIMARY KEY, name TEXT);"
        "CREATE TABLE frames(id INTEGER PRIMARY KEY, parent_frame_id TEXT,"
        " root_frame_id TEXT, agent_name TEXT, status TEXT, model TEXT,"
        " project_id TEXT, name TEXT, conversation_type TEXT, task_summary TEXT,"
        " created_at TEXT, updated_at TEXT);"
        "CREATE TABLE frame_messages(frame_id INTEGER, idx INTEGER, msg_json TEXT,"
        " msg_uuid TEXT);"
        "CREATE TABLE compaction_archives(id INTEGER PRIMARY KEY, frame_id INTEGER,"
        " compaction_index INTEGER, message_count INTEGER, summary TEXT,"
        " messages TEXT, created_at TEXT);"
        "CREATE TABLE artifacts(id INTEGER PRIMARY KEY, project_id TEXT,"
        " root_frame_id TEXT, frame_id TEXT, filename TEXT, created_at TEXT,"
        " latest_version_id TEXT, priority INTEGER);"
        "CREATE TABLE artifact_versions(id INTEGER PRIMARY KEY, artifact_id INTEGER,"
        " version_number INTEGER, content_type TEXT, size_bytes INTEGER,"
        " checksum TEXT, storage_path TEXT, extracted_code TEXT,"
        " code_description TEXT, language TEXT, created_at TEXT);"
        "CREATE TABLE compute_providers(name TEXT PRIMARY KEY, family TEXT,"
        " memory_md TEXT, environments TEXT, memory_rev TEXT, scratch_root TEXT,"
        " scheduler TEXT, data_roots TEXT);"
        "CREATE TABLE user_secrets(id INTEGER PRIMARY KEY, name TEXT, value TEXT);"
    )
    conn.commit()
    conn.close()

    _, body, status = _route(
        "POST",
        "/osd/migration/import-operon",
        world.cfg,
        body={"db_path": str(db)},
        store=world.store,
        identity=world.alice,
    )
    assert status == 403 and "administrator" in body["error"]

    _, body, status = _route(
        "POST",
        "/osd/migration/import-operon",
        world.cfg,
        body={"db_path": str(db)},
        store=world.store,
        identity=world.admin,
    )
    assert status == 200 and body["ok"] is True


def test_migration_memory_writes_follow_project_membership(world):
    _, body, status = _route(
        "POST",
        "/osd/migration/memories",
        world.cfg,
        body={"body": "mine", "evidence_tier": "observed", "project_id": world.mine},
        store=world.store,
        identity=world.alice,
    )
    assert status == 200 and body["memory"]["body"] == "mine"

    _, body, status = _route(
        "POST",
        "/osd/migration/memories",
        world.cfg,
        body={"body": "theirs", "evidence_tier": "observed", "project_id": world.theirs},
        store=world.store,
        identity=world.alice,
    )
    assert status == 404 and body["error"] == "project not found"

    _, body, status = _route(
        "POST",
        "/osd/migration/memories",
        world.cfg,
        body={"body": "global", "evidence_tier": "observed", "scope": "profile"},
        store=world.store,
        identity=world.alice,
    )
    assert status == 403

    # Single-user install: unchanged.
    _, _, status = _route(
        "POST",
        "/osd/migration/memories",
        world.cfg,
        body={"body": "solo", "evidence_tier": "observed", "project_id": world.theirs},
        store=world.store,
    )
    assert status == 200


def test_migration_memory_reads_are_filtered_per_project(world):
    _seed_memory(world.cfg, world.mine, "alice-note")
    _seed_memory(world.cfg, world.theirs, "bob-note")

    _, body, status = _route(
        "GET", "/osd/migration/memories", world.cfg, store=world.store, identity=world.alice
    )
    assert status == 200
    assert {row["body"] for row in body["memories"]} == {"alice-note"}

    _, body, status = _route(
        "GET",
        "/osd/migration/memories",
        world.cfg,
        query={"project_id": [world.theirs]},
        store=world.store,
        identity=world.alice,
    )
    assert status == 404

    _, body, status = _route(
        "GET",
        "/osd/migration/memories",
        world.cfg,
        query={"project_id": [world.mine]},
        store=world.store,
        identity=world.alice,
    )
    assert status == 200 and [row["body"] for row in body["memories"]] == ["alice-note"]

    # A single-user read still sees everything.
    _, body, status = _route("GET", "/osd/migration/memories", world.cfg, store=world.store)
    assert status == 200 and len(body["memories"]) == 2


def test_migration_supersede_checks_the_old_rows_scope(world):
    created = _seed_memory(world.cfg, world.theirs, "bob-note")
    _, body, status = _route(
        "POST",
        "/osd/migration/memories/supersede",
        world.cfg,
        body={"old_id": created["id"], "new_body": "hijack", "evidence_tier": "stated"},
        store=world.store,
        identity=world.alice,
    )
    assert status == 404

    _, body, status = _route(
        "POST",
        "/osd/migration/memories/supersede",
        world.cfg,
        body={"old_id": created["id"], "new_body": "ok", "evidence_tier": "stated"},
        store=world.store,
        identity=world.bob,
    )
    assert status == 200 and body["memory"]["body"] == "ok"


def test_migration_search_is_scoped(world):
    _seed_memory(world.cfg, world.mine, "MARKER-ALICE note")
    _seed_memory(world.cfg, world.theirs, "MARKER-BOB note")

    _, body, status = _route(
        "GET",
        "/osd/migration/search",
        world.cfg,
        query={"q": ["MARKER"]},
        store=world.store,
        identity=world.alice,
    )
    assert status == 200
    projects = {hit.get("project_id") for hit in body["results"] if hit.get("kind") == "memory"}
    assert projects == {world.mine}

    _, body, status = _route(
        "GET",
        "/osd/migration/search",
        world.cfg,
        query={"q": ["MARKER"], "project_id": [world.theirs]},
        store=world.store,
        identity=world.alice,
    )
    assert status == 404


def test_migration_stats_stay_open(world):
    _, body, status = _route(
        "GET", "/osd/migration/stats", world.cfg, store=world.store, identity=world.alice
    )
    assert status == 200 and body["ok"] is True


# -------------------------------------------------------------- connectors


def _connector(world, *, method, sub, body=None, identity=None):
    handler = Handler(body, identity)
    assert connector_routes.handle(handler, method, sub, {}, None, world.store, None) is True
    return handler.last()


def test_connector_preferences_write_is_admin_only(world):
    body, status = _connector(
        world,
        method="PUT",
        sub="/preferences",
        body={"id": "pubmed", "enabled": False},
        identity=world.alice,
    )
    assert status == 403 and body["code"] == "forbidden"

    # Nothing changed: the catalog read is open and shows the default.
    body, status = _connector(world, method="GET", sub="/catalog", identity=world.alice)
    assert status == 200
    assert next(row for row in body["databases"] if row["id"] == "pubmed")["enabled"] is True

    body, status = _connector(
        world,
        method="PUT",
        sub="/preferences",
        body={"id": "pubmed", "enabled": False},
        identity=world.admin,
    )
    assert status == 200
    assert next(row for row in body["databases"] if row["id"] == "pubmed")["enabled"] is False

    # Single-user install: unchanged.
    body, status = _connector(
        world, method="PUT", sub="/preferences", body={"reset": True}
    )
    assert status == 200


def test_connector_web_pool_write_is_admin_only(world):
    candidate = {"web_pool": {"providers": [], "keyless_fallback": True}}
    body, status = _connector(
        world, method="PUT", sub="/web-pool", body=candidate, identity=world.alice
    )
    assert status == 403 and body["code"] == "forbidden"

    body, status = _connector(
        world, method="PUT", sub="/web-pool", body=candidate, identity=world.admin
    )
    assert status == 200

    body, status = _connector(world, method="GET", sub="/web-pool", identity=world.alice)
    assert status == 200 and body["web_pool"]["keyless_fallback"] is True
