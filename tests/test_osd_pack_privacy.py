"""Defensive contracts for owner-private domain packs."""

from types import SimpleNamespace

from openai4s import execution_principal
from openai4s.server.team_auth import TeamIdentity
from openscidesk.domain_packs import routes
from openscidesk.domain_packs.registry import DomainPackRegistry
from openscidesk.prompt_synthesis import build_session_context_addendum

ALICE = TeamIdentity("alice-id", "alice", "member")
BOB = TeamIdentity("bob-id", "bob", "admin")
PACK = {
    "id": "example_pack",
    "name_en": "Example pack",
    "system_rules": ["Synthetic rule for the test owner"],
    "recommended_skill_ids": ["audit-dataset"],
}


def test_team_pack_routes_are_owner_private(tmp_path):
    cfg = SimpleNamespace(data_dir=tmp_path, team_mode=True)

    def call(identity, method, route, body=None):
        response = []
        handler = SimpleNamespace(
            _team_identity=identity,
            _body=lambda: body,
            _json=lambda payload, status: response.append((payload, status)),
        )
        assert routes.handle(handler, method, route, {}, cfg, None, None)
        return response[0]

    assert call(ALICE, "POST", "/custom", PACK)[1] == 200
    assert call(ALICE, "PUT", "/active", {"pack_id": PACK["id"]})[1] == 200
    assert (
        call(ALICE, "PUT", "/custom/example_pack", {**PACK, "name_en": "Edited"})[1]
        == 200
    )
    assert call(ALICE, "GET", "/list")[0]["active"]["name_en"] == "Edited"
    assert [pack["id"] for pack in call(BOB, "GET", "/list")[0]["packs"]] == [
        "general_science"
    ]
    assert call(BOB, "PUT", "/active", {"pack_id": PACK["id"]})[1] == 404
    assert call(BOB, "PUT", "/custom/example_pack", PACK)[1] == 404
    assert (
        call(BOB, "POST", "/custom", {**PACK, "name_en": "Other owner's pack"})[1]
        == 200
    )
    assert call(BOB, "GET", "/list")[0]["active"]["id"] == "general_science"
    assert call(ALICE, "GET", "/list")[0]["active"]["name_en"] == "Edited"
    assert call(None, "GET", "/list")[1] == 401


def test_runtime_pack_requires_team_actor_and_session_owner_to_match(tmp_path):
    cfg = SimpleNamespace(data_dir=tmp_path, team_mode=True)
    alice = execution_principal.for_identity(ALICE)
    bob = execution_principal.for_identity(BOB)
    owner = SimpleNamespace(session_owner=lambda session: {"user_id": ALICE.user_id})
    store = SimpleNamespace(team=owner)
    packs = DomainPackRegistry(tmp_path, owner=ALICE.user_id)
    packs.create_custom(PACK)
    packs.bind(PACK["id"], project_id="shared")
    for principal, includes_private_rule in [
        (alice, True),
        (bob, False),
        (None, False),
    ]:
        with execution_principal.scope(principal):
            prompt = build_session_context_addendum(
                cfg=cfg, store=store, project_id="shared", session_id="alice-session"
            )
        assert (PACK["system_rules"][0] in prompt) == includes_private_rule


def test_review_pack_preview_and_precheck_keep_owner_policy_private(tmp_path):
    from openscidesk.review import routes as review_routes
    from openscidesk.review.bridge import run_osd_precheck

    cfg = SimpleNamespace(data_dir=tmp_path, team_mode=True)
    frame = {"root_frame_id": "owned", "project_id": "shared"}
    store = SimpleNamespace(
        get_frame=lambda session: frame,
        get_setting=lambda key: None,
        team=SimpleNamespace(
            session_visible_to=lambda session, user: True,
            session_owner=lambda session: {"user_id": ALICE.user_id},
        ),
    )
    packs = DomainPackRegistry(tmp_path, owner=ALICE.user_id)
    packs.create_custom(
        {
            **PACK,
            "review_checklist": ["Synthetic checklist for Alice"],
            "banned_phrases": ["synthetic overclaim"],
        }
    )
    packs.bind(PACK["id"], session_id="owned")

    def preview(identity, domain=None):
        response = []
        handler = SimpleNamespace(
            _team_identity=identity,
            _json=lambda payload, status: response.append((payload, status)),
        )
        query = {"session_id": ["owned"]}
        if domain:
            query["domain_pack"] = [domain]
        assert review_routes.handle(handler, "GET", "/prompt", query, cfg, store, None)
        return response[0]

    assert (
        "Synthetic checklist for Alice" in preview(ALICE)[0]["effective_system_prompt"]
    )
    assert preview(BOB)[0]["active_domain_pack"]["id"] == "general_science"
    assert (
        preview(BOB, PACK["id"])
        == preview(BOB, "absent_fixture_pack")
        == (
            {"ok": False, "error": "domain pack not found"},
            404,
        )
    )

    snapshot = {
        "session_id": "owned",
        "candidate_answer": "A synthetic overclaim appears here.",
    }
    for identity, expected in [(ALICE, True), (BOB, False)]:
        with execution_principal.scope(execution_principal.for_identity(identity)):
            result = run_osd_precheck(
                snapshot, store=store, data_dir=tmp_path, team_mode=True
            )
        assert (
            any("overclaim" in str(finding) for finding in result["findings"])
            == expected
        )


def test_legacy_migration_keeps_originals_and_preserves_new_owner_edits(tmp_path):
    import json

    from scripts.migrate_private_domain_packs import read_legacy

    source = tmp_path / "backed_up.py"
    source.write_text(
        "TEST = DomainPack(id='test_pack', name_en='Example', "
        "recommended_skill_ids=('audit-dataset',))\n",
        encoding="utf-8",
    )
    state_file = tmp_path / "domain_packs.json"
    state_file.write_text(
        json.dumps(
            {
                "custom": {"old_custom": {**PACK, "id": "old_custom"}},
                "bindings": {"default": "old_custom", "project:test": "test_pack"},
            }
        ),
        encoding="utf-8",
    )
    source_bytes = source.read_bytes()
    state_bytes = state_file.read_bytes()

    source_packs, state = read_legacy(tmp_path, source, state_file, None)
    local = DomainPackRegistry(tmp_path)
    team = DomainPackRegistry(tmp_path, owner=ALICE.user_id)
    assert local.resolve()["id"] == "old_custom"
    assert team.resolve()["id"] == "general_science"
    assert local.import_legacy(source_packs, state) == (2, 2)
    assert local.resolve("test")["recommended_skill_ids"] == ["audit-dataset"]
    local.update_custom("old_custom", {"name_en": "Owner edit"})
    local.bind("general_science")
    assert local.import_legacy(source_packs, state) == (2, 2)
    assert local.get("old_custom").name_en == "Owner edit"
    assert local.resolve()["id"] == "general_science"
    assert source.read_bytes() == source_bytes
    assert state_file.read_bytes() == state_bytes
    assert team.get("test_pack") is None
