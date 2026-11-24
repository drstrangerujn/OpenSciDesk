"""Account boundaries for private Skills using only disposable fixtures."""

from types import SimpleNamespace

import pytest

from openai4s import execution_principal
from openai4s.agent.actions import NativeToolBatch, NativeToolCall
from openai4s.agent.control import execute_native_batch
from openai4s.config import Config
from openai4s.host.skills import SkillService
from openai4s.skills_loader import SkillLoader
from openscidesk.domain_packs.registry import owner_data_dir


def _skill(root, name, description):
    folder = root / "user-skills" / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n"
        "license: MIT\n---\n\n# Fixture\n"
    )
    return folder


def test_host_skill_scope_follows_execution_on_shared_dispatcher(tmp_path):
    root, bundled = tmp_path / "data", tmp_path / "bundled"
    bundled_fixture = _skill(tmp_path, "shared-fixture", "shared")
    bundled.mkdir()
    bundled_fixture.rename(bundled / bundled_fixture.name)
    _skill(root, "legacy-fixture", "legacy description")
    _skill(owner_data_dir(root, "a"), "personal-fixture", "owner description")
    _skill(owner_data_dir(root, "a"), "shared-fixture", "personal duplicate")
    _skill(owner_data_dir(root, "b"), "personal-fixture", "peer description")
    cfg = Config(data_dir=root, skills_dir=bundled, team_mode=True)
    store = SimpleNamespace(
        team=SimpleNamespace(session_owner=lambda _sid: {"user_id": "a"})
    )
    service = SkillService(cfg, store=store)
    service.set_scope(session_id="session-a")
    assert {skill.name for skill in SkillLoader(cfg=cfg).discover().values()} == {
        "shared-fixture",
    }
    for uid, role, description in (
        ("a", "member", "owner description"),
        ("b", "admin", None),
        (None, None, None),
        ("a", "member", "owner description"),
    ):
        principal = execution_principal.Principal(uid, uid, role) if uid else None
        with execution_principal.scope(principal):
            assert service.load("shared-fixture")["description"] == "shared"
            assert service.load("legacy-fixture").get("error")
            result = service.load("personal-fixture")
            assert result.get("description") == description
            assert ("owner description" in service.system_context()) is bool(
                description
            )
    calls = NativeToolBatch(
        tuple(
            NativeToolCall(
                id=f"call-{index}",
                wire_id=f"call-{index}",
                name="search_skills",
                ordinal=index,
                arguments={"query": "personal-fixture"},
                raw_arguments='{"query":"personal-fixture"}',
            )
            for index in range(2)
        )
    )

    def invoke(_call):
        result = service.load("personal-fixture")
        return result["description"], True

    with execution_principal.scope(execution_principal.Principal("a", "a", "member")):
        outcome = execute_native_batch(
            calls,
            invoke,
            parallel_policy=lambda call: (True, (f"fixture:{call.ordinal}",)),
        )
    assert [item["content"] for item in outcome.history_messages] == [
        "owner description",
        "owner description",
    ]


@pytest.mark.stubbed_backend
def test_team_http_import_and_catalog_share_the_runtime_owner_scope(
    tmp_path, monkeypatch
):
    from openai4s.skills_loader import SkillVersionService
    from openscidesk.domain_packs import skill_importer
    from tests.test_osd_github_skills import _tar_bytes
    from tests.test_team_auth_routes import _get, _login, _post, _TeamDaemon

    source = tmp_path / "bundled-source"
    fixture = _skill(source, "shared-fixture", "bundled fixture")
    monkeypatch.setenv("OPENAI4S_SKILLS_DIR", str(fixture.parent))
    data = tmp_path / "data"
    _skill(data, "legacy-fixture", "legacy fixture")
    daemon = _TeamDaemon(data)
    try:
        alice = daemon.seed_user("alice", "fixture-password-a")
        admin = daemon.seed_user("admin", "fixture-password-b", role="admin")
        a = _login(daemon, "alice", "fixture-password-a")
        b = _login(daemon, "admin", "fixture-password-b")
        archives = {
            repo: _tar_bytes(
                {
                    "archive/skill/SKILL.md": (
                        f"---\nname: imported-fixture\n"
                        f"description: fixture from {repo}\n"
                        "license: MIT\n---\n# fixture\n"
                    ).encode(),
                    "archive/skill/kernel.py": b"FIXTURE_VALUE = 1\n",
                }
            )
            for repo in ("alice", "admin")
        }

        monkeypatch.setattr(
            skill_importer,
            "_default_fetcher",
            lambda url: archives[url.split("/")[3]],
        )
        route = "/api/v1/osd/skills/github"
        status, _ = _post(
            daemon.port, route + "/install", {"repo": "alice/fixture"}, cookie=a
        )
        assert status == 200
        assert _get(daemon.port, "/api/v1/skills/imported-fixture", cookie=b)[0] == 404
        assert (
            _post(
                daemon.port,
                route + "/install",
                {"repo": "admin/fixture", "overwrite": True},
                cookie=b,
            )[0]
            == 200
        )

        for user, other, cookie in (("alice", "admin", a), ("admin", "alice", b)):
            status, raw = _get(daemon.port, route + "/bundles", cookie=cookie)
            assert status == 200
            assert f"{user}/fixture".encode() in raw
            assert f"{other}/fixture".encode() not in raw
            status, raw = _get(daemon.port, "/api/v1/skills/catalog", cookie=cookie)
            assert status == 200
            assert b"shared-fixture" in raw
            assert f"fixture from {user}".encode() in raw
            assert f"fixture from {other}".encode() not in raw
            assert b"legacy-fixture" not in raw

        versions = SkillVersionService(daemon.cfg, owner=alice["id"])
        saved = versions.install(
            "versioned-fixture",
            {"SKILL.md": "---\nname: versioned-fixture\n---\n# Fixture\n"},
        )
        versions_path = "/api/v1/skills/versioned-fixture/versions"
        status, raw = _get(daemon.port, versions_path, cookie=a)
        assert status == 200 and saved["version_id"].encode() in raw
        status, raw = _get(daemon.port, versions_path, cookie=b)
        assert status == 404 and saved["version_id"].encode() not in raw
        status, _ = _post(
            daemon.port,
            "/api/v1/skills/versioned-fixture/rollback",
            {"version_id": saved["version_id"]},
            cookie=b,
        )
        assert status == 409

        project = daemon.store.create_project(
            name="fixture", description="", context=""
        )
        root = daemon.runner.create_session(
            project["project_id"], owner_user_id=alice["id"]
        )
        st = daemon.runner._state(root, project["project_id"])
        for account, expected in ((alice, "fixture from alice"), (admin, None)):
            principal = execution_principal.Principal(
                account["id"], account["username"], account["role"]
            )
            with execution_principal.scope(principal):
                dispatcher = daemon.runner._ensure_runtime(st)
                loaded = dispatcher("load_skill", ["imported-fixture"])
                assert loaded.get("description") == expected
                loader = daemon.runner._skills_for(st)
                manifests = loader.bootstrap_manifest(persist=False)["entries"]
                assert any(
                    entry["name"] == "imported-fixture" for entry in manifests
                ) == bool(expected)
                isolation = daemon.runner._kernel_read_isolation(
                    st, include_skill_sidecars=True
                )
                package = (
                    owner_data_dir(data, alice["id"])
                    / "user-skills"
                    / "imported-fixture"
                )
                assert (str(package) in isolation.allowed_roots) is bool(expected)
    finally:
        daemon.close()


def test_github_import_refuses_to_replace_an_authored_package(tmp_path):
    from openscidesk.skills_hub import install_github_skills
    from tests.test_osd_github_skills import _tar_bytes

    saved = _skill(tmp_path, "collision-fixture", "authored fixture") / "SKILL.md"
    original = saved.read_bytes()
    archive = _tar_bytes(
        {
            "archive/skill/SKILL.md": (
                b"---\nname: collision-fixture\nlicense: MIT\n---\n# Import\n"
            )
        }
    )
    with pytest.raises(ValueError, match="saved personal Skill"):
        install_github_skills(
            "acct/repo", data_dir=tmp_path, overwrite=True, fetcher=lambda _url: archive
        )
    assert saved.read_bytes() == original


def test_migrate_legacy_skills_once_with_imports_and_rollback_history(tmp_path):
    from openai4s.skills_loader import SkillVersionService
    from openai4s.store import get_store
    from openscidesk.domain_packs.registry import LOCAL_OWNER
    from openscidesk.skills_hub import install_github_skills, list_github_bundles
    from scripts.migrate_private_skills import migrate
    from tests.test_osd_github_skills import _tar_bytes

    cfg = Config(data_dir=tmp_path, skills_dir=tmp_path / "bundled", team_mode=False)
    store = get_store(cfg.db_path)
    a = store.team.create_user(username="alice", password="fixture-password-a")["id"]
    b = store.team.create_user(username="bob", password="fixture-password-b")["id"]
    legacy = SkillVersionService(cfg)
    first = legacy.install(
        "versioned-fixture",
        {
            "SKILL.md": (
                "---\nname: versioned-fixture\ndescription: first\n---\n# First\n"
            )
        },
    )
    legacy.upgrade(
        "versioned-fixture",
        {
            "SKILL.md": (
                "---\nname: versioned-fixture\ndescription: second\n---\n# Second\n"
            )
        },
    )
    archive = _tar_bytes(
        {
            "archive/skill/SKILL.md": (
                b"---\nname: github-fixture\nlicense: MIT\n---\n# Github\n"
            )
        }
    )
    install_github_skills("acct/repo", data_dir=tmp_path, fetcher=lambda _url: archive)
    local = owner_data_dir(tmp_path, LOCAL_OWNER)
    _skill(local, "local-fixture", "local fixture")
    target = owner_data_dir(tmp_path, a)

    assert migrate(tmp_path, a) == {
        "applied": False,
        "user_packages": 3,
        "import_records": 1,
        "versioned_installations": 1,
    }
    assert not target.exists()
    assert migrate(tmp_path, a, apply=True)["applied"] is True
    assert migrate(tmp_path, a, apply=True)["already_migrated"] is True
    with pytest.raises(ValueError, match="assigned to another account"):
        migrate(tmp_path, b, apply=True)
    assert list_github_bundles(target)[0]["repo"] == "acct/repo"
    assert not list_github_bundles(owner_data_dir(tmp_path, b))
    assert (tmp_path / "user-skills" / "github-fixture" / "SKILL.md").is_file()

    cfg.team_mode = True
    owner_versions = SkillVersionService(cfg, owner=a)
    assert len(owner_versions.history("versioned-fixture")["events"]) == 2
    with pytest.raises(KeyError):
        SkillVersionService(cfg, owner=b).history("versioned-fixture")
    owner_versions.rollback("versioned-fixture", first["version_id"])
    loader = SkillLoader(cfg=cfg, owner=a)
    assert loader.get("versioned-fixture").description == "first"
    assert loader.get("local-fixture").description == "local fixture"
    assert not SkillLoader(cfg=cfg, owner=b).discover()
    store.close()
