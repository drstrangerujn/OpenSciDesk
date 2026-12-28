"""Rediscovering an unchanged Skill catalogue must not parse it again.

Every Host skill call and every system prompt rediscovers the catalogue, on
purpose: an edit has to be visible to the next call. These tests pin both
halves: unchanged files are not parsed or queried one by one, and nothing a
file, a sidecar, a scope or the inventory can change is ever missed.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from openai4s.capabilities import CapabilityStateService
from openai4s.config import Config, LLMConfig
from openai4s.host.skills import SkillService
from openai4s.skills_loader import capabilities as network_policy
from openai4s.skills_loader import loader as loader_module
from openai4s.skills_loader.loader import SkillLoader
from openai4s.store import get_store


def _write(
    root: Path, directory: str, body: str = "body words", head: str = ""
) -> Path:
    folder = root / directory
    folder.mkdir(parents=True, exist_ok=True)
    document = folder / "SKILL.md"
    document.write_text(
        f"---\nname: {directory}\ndescription: about {directory}\n{head}---\n\n{body}\n",
        "utf-8",
    )
    return document


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(tmp_path / "data"))
    config = Config(
        data_dir=tmp_path / "data",
        llm=LLMConfig(provider="deepseek", api_key="k"),
        max_turns=2,
    )
    config.skills_dir = tmp_path / "skills"
    for index in range(30):
        _write(config.skills_dir, f"skill-{index}", body=f"alpha word{index}")
    monkeypatch.setattr(loader_module, "_PARSED_DOCUMENTS", {})
    return config


@pytest.fixture
def parses(monkeypatch):
    """Count SKILL.md parses."""

    seen: list[int] = []
    original = loader_module._parse_frontmatter

    def counting(text):
        seen.append(1)
        return original(text)

    monkeypatch.setattr(loader_module, "_parse_frontmatter", counting)
    return seen


def test_unchanged_catalogue_is_parsed_once_for_the_whole_process(cfg, parses):
    service = SkillService(cfg)
    prompt = service.system_context()
    assert len(parses) == 30
    assert service.load("skill-3")["name"] == "skill-3"
    service.search({"query": "word4"})
    service.list()
    assert service.system_context() == prompt
    assert SkillService(cfg).system_context() == prompt
    assert len(parses) == 30


def test_enablement_is_one_query_not_one_per_skill(cfg):
    loader = SkillLoader(cfg=cfg)
    loader.discover()
    loader.skills()
    statements: list[str] = []
    database = get_store(cfg.db_path).capability_state().repository._connection
    database.set_trace_callback(statements.append)
    try:
        assert len(loader.skills()) == 30
        assert len(loader.catalog()) == 30
    finally:
        database.set_trace_callback(None)
    assert len([s for s in statements if "capability_states" in s]) <= 3


def test_an_edit_is_seen_even_when_size_and_times_are_unchanged(cfg):
    loader = SkillLoader(cfg=cfg)
    document = _write(cfg.skills_dir, "skill-1", body="alpha gammaray")
    loader.discover()
    before = document.stat()
    document.write_text(document.read_text("utf-8").replace("gammaray", "deltaray"))
    os.utime(document, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert document.stat().st_size == before.st_size

    loader.discover()
    assert "deltaray" in loader.get("skill-1").doc
    assert [hit["name"] for hit in loader.search("deltaray")] == ["skill-1"]
    assert loader.search("gammaray") == []


def test_added_removed_and_renamed_skills_are_seen(cfg):
    service = SkillService(cfg)
    assert service.search({"query": "zebrafish"}) == []
    _write(cfg.skills_dir, "extra", body="zebrafish")
    assert [hit["name"] for hit in service.search({"query": "zebrafish"})] == ["extra"]
    (cfg.skills_dir / "extra").rename(cfg.skills_dir / "moved")
    assert service.loader.discover()["moved"].name == "extra"
    (cfg.skills_dir / "moved" / "SKILL.md").unlink()
    assert service.search({"query": "zebrafish"}) == []


def test_same_length_catalogue_with_a_different_skill_is_reindexed(cfg):
    loader = SkillLoader(cfg=cfg)
    loader.search("alpha")
    first = loader._search_index
    loader.discover()
    loader.search("alpha")
    assert loader._search_index.document_frequency is first.document_frequency
    assert loader._search_index.corpus is loader._skills

    _write(cfg.skills_dir, "skill-2", body="alpha unique9")
    loader.discover()
    loader.search("alpha")
    assert loader._search_index.document_frequency["unique9"] == 1
    assert "word2" not in loader._search_index.document_frequency

    (cfg.skills_dir / "skill-2" / "SKILL.md").unlink()
    loader.discover()
    loader.search("alpha")
    assert "unique9" not in loader._search_index.document_frequency
    assert len(loader._search_index.corpus) == 29


def test_the_sidecar_is_never_reused(cfg):
    loader = SkillLoader(cfg=cfg)
    assert loader.discover()["skill-5"].has_kernel is False
    sidecar = cfg.skills_dir / "skill-5" / "kernel.py"
    sidecar.write_text("x = 1\n")
    first = loader.discover()["skill-5"]
    sidecar.write_text("x = 2\n")
    second = loader.discover()["skill-5"]
    assert first.has_kernel and second.has_kernel
    assert first.sidecar_sha256 != second.sidecar_sha256
    assert (first.version, second.version) == (
        first.sidecar_sha256[:12],
        second.sidecar_sha256[:12],
    )
    sidecar.unlink()
    assert loader.discover()["skill-5"].sidecar_sha256 is None


def test_each_discovery_publishes_its_own_skill_objects(cfg):
    loader = SkillLoader(cfg=cfg)
    first = dict(loader.discover())
    first["skill-0"].description = "changed by a caller"
    second = loader.discover()
    assert second["skill-0"].description == "about skill-0"
    assert second["skill-0"] is not first["skill-0"]
    assert second["skill-0"].keywords is first["skill-0"].keywords


def test_a_document_is_parsed_per_source(cfg, tmp_path):
    shared = tmp_path / "elsewhere"
    _write(shared, "mine", head="origin: organization\n")
    bundled = SkillLoader(skills_dir=shared, cfg=cfg).discover()["mine"]
    key = (str(shared / "mine" / "SKILL.md"), "bundled", None)
    assert key in loader_module._PARSED_DOCUMENTS
    as_user = loader_module._parse_document(key[0], "mine", "user", None)
    assert (bundled.origin, as_user.origin) == ("organization", "user")


def test_a_new_network_inventory_is_applied(cfg, monkeypatch):
    loader = SkillLoader(cfg=cfg)
    assert loader.discover()["skill-7"].network.mode != "none"
    inventory = {"collections": {}, "skills": {"skill-7": {"mode": "none"}}}
    monkeypatch.setattr(network_policy, "load_bundled_inventory", lambda: inventory)
    assert loader.discover()["skill-7"].network.mode == "none"


@pytest.mark.parametrize("newline", ["\r\n", "\r"])
def test_newlines_are_translated_as_before(cfg, newline):
    document = cfg.skills_dir / "skill-8" / "SKILL.md"
    plain = SkillLoader(cfg=cfg).discover()["skill-8"]
    document.write_bytes(document.read_bytes().replace(b"\n", newline.encode()))
    translated = SkillLoader(cfg=cfg).discover()["skill-8"]
    assert translated.doc == plain.doc
    assert translated.document_sha256 == plain.document_sha256


def test_an_undecodable_document_still_fails_every_time(cfg):
    (cfg.skills_dir / "skill-9" / "SKILL.md").write_bytes(b"---\nname: \xff\n---\n")
    loader = SkillLoader(cfg=cfg)
    for _ in range(2):
        with pytest.raises(UnicodeDecodeError):
            loader.discover()


def test_links_and_plain_files_are_treated_as_before(cfg, tmp_path):
    outside = tmp_path / "outside"
    _write(outside, "linked", body="linked words")
    root = cfg.skills_dir
    (root / "linked").symlink_to(outside / "linked")
    (root / "loop").symlink_to(root / "loop")
    (root / "gone").symlink_to(root / "nowhere")
    (root / "README").write_text("not a skill")
    names = list(SkillLoader(cfg=cfg).discover())
    assert "linked" in names
    assert not {"loop", "gone", "README"} & set(names)
    assert names == sorted(names)


def test_the_parse_table_is_bounded(cfg, monkeypatch):
    monkeypatch.setattr(loader_module, "_PARSED_DOCUMENTS_MAX", 10)
    loader = SkillLoader(cfg=cfg)
    for _ in range(3):
        assert len(loader.discover()) == 30
        assert len(loader_module._PARSED_DOCUMENTS) == 10


def test_snapshot_equals_resolving_each_name(cfg):
    repository = get_store(cfg.db_path).capability_state().repository
    names = [f"Name {index}" for index in range(1203)]
    for index, name in enumerate(names):
        for step, (scope, scope_id) in enumerate(
            [
                ("global", ""),
                ("project", "p1"),
                ("session", "s1"),
                ("project", "p2"),
                ("session", "s2"),
            ]
        ):
            if (index >> step) & 1 and index < 64:
                repository.set_enabled(
                    "skill",
                    name,
                    bool((index + step) % 3),
                    scope=scope,
                    scope_id=scope_id,
                    metadata={"step": step},
                )
    repository.set_enabled("specialist", names[0], False)
    for late in (499, 500, 1202):
        repository.set_enabled("skill", names[late], False)
    asked = [name.upper() for name in names[:70]] + names
    for project_id in (None, "p1", "p3"):
        for session_id in (None, "s1", "s3"):
            scope = {"project_id": project_id, "session_id": session_id}
            assert repository.snapshot("skill", asked, **scope) == {
                name: repository.resolve("skill", name, **scope) for name in asked
            }
    assert repository.snapshot("skill", []) == {}
    with pytest.raises(ValueError):
        repository.snapshot("skill", ["ok", "  "])


def test_disabling_a_skill_applies_to_the_next_call(cfg):
    service = SkillService(cfg)
    service.set_scope(project_id="p1", session_id="s1")
    assert "- skill-11:" in service.system_context()
    get_store(cfg.db_path).set_capability_enabled(
        "skill", "SKILL-11", False, scope="project", scope_id="p1"
    )
    assert "- skill-11:" not in service.system_context()
    assert "error" in service.load("skill-11")
    get_store(cfg.db_path).set_capability_enabled(
        "skill", "skill-11", True, scope="session", scope_id="s1"
    )
    assert "- skill-11:" in service.system_context()


def test_other_capability_services_are_still_asked_per_skill(cfg):
    class Repository:
        def snapshot(self, *args, **kwargs):
            raise AssertionError("the subclass must be asked instead")

    class OneByOne(CapabilityStateService):
        def is_enabled(self, kind, name):
            return name != "skill-4"

    loader = SkillLoader(cfg=cfg, capabilities=OneByOne(repository=Repository()))
    assert "skill-4" not in loader.skills()
    assert len(loader.skills()) == 29
