"""Tests for shareable Lab Profile (.osd-profile) export/import and scrubbing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openai4s.store import Store
from openscidesk import lab_profile
from openscidesk.review.writing_profile import (
    WRITING_PROFILE_SETTING,
    load_writing_profile,
    save_writing_profile,
)

FAKE_IP_A = "192.0.2.10"
FAKE_IP_B = "198.51.100.5"
FAKE_SK = "sk-test-FAKEKEY000000"
FAKE_GHP = "ghp_FAKEKEY0000000000"
FAKE_BEARER = "Bearer FAKE-TOKEN-0000"
FAKE_PEM = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"


@pytest.fixture
def store(tmp_path):
    st = Store(tmp_path / "lab_profile.db")
    try:
        yield st
    finally:
        st.close()


def test_scrub_strips_secret_ssh_and_ip_without_leaking_values():
    payload = {
        "name": "My Lab",
        "model_guidance": "Prefer concise methods sections.",
        "api_key": FAKE_SK,
        "Token": "plain-token-value",
        "ssh_hosts": ["lab-node.example.invalid"],
        "hostname": "workstation.invalid",
        "ip_address": FAKE_IP_A,
        "runbooks": ["restart-service"],
        "proxy_jump": "bastion.invalid",
        "mcp_presets": [
            {
                "name": "pubmed",
                "headers": {"Authorization": FAKE_BEARER, "X-Trace": "ok"},
                "url": f"http://{FAKE_IP_B}:8080/search",
                "note": f"token {FAKE_GHP} is fake",
                "private_key": FAKE_PEM,
            },
            {
                "name": "clean",
                "endpoint": "https://example.invalid/api",
            },
        ],
        "notes": [
            f"connect to {FAKE_IP_A}",
            "ordinary note",
            FAKE_SK,
        ],
    }

    cleaned, stripped = lab_profile.scrub_sensitive_fields(payload)

    dumped = json.dumps(cleaned, ensure_ascii=False)
    stripped_dump = json.dumps(stripped, ensure_ascii=False)
    for forbidden in (
        FAKE_IP_A,
        FAKE_IP_B,
        FAKE_SK,
        FAKE_GHP,
        "FAKE-TOKEN-0000",
        "plain-token-value",
        "lab-node.example.invalid",
        "workstation.invalid",
        "bastion.invalid",
        "restart-service",
        "PRIVATE KEY",
    ):
        assert forbidden not in dumped
        assert forbidden not in stripped_dump

    assert cleaned["name"] == "My Lab"
    assert cleaned["model_guidance"] == "Prefer concise methods sections."
    assert "api_key" not in cleaned
    assert "Token" not in cleaned
    assert "ssh_hosts" not in cleaned
    assert "hostname" not in cleaned
    assert "ip_address" not in cleaned
    assert "runbooks" not in cleaned
    assert "proxy_jump" not in cleaned

    preset = cleaned["mcp_presets"][0]
    assert preset["name"] == "pubmed"
    assert "Authorization" not in preset["headers"]
    assert "X-Trace" in preset["headers"]
    assert preset["url"] == ""
    assert preset["note"] == ""
    assert "private_key" not in preset
    assert cleaned["mcp_presets"][1]["endpoint"] == "https://example.invalid/api"
    assert cleaned["notes"] == ["ordinary note"]

    for expected_path in (
        "api_key",
        "Token",
        "ssh_hosts",
        "hostname",
        "ip_address",
        "runbooks",
        "proxy_jump",
        "mcp_presets[0].headers.Authorization",
        "mcp_presets[0].url",
        "mcp_presets[0].note",
        "mcp_presets[0].private_key",
        "notes[0]",
        "notes[2]",
    ):
        assert expected_path in stripped


def test_seed_default_writing_profile_respects_existing_customizations(store):
    # Untouched default in store is considered empty and gets seeded.
    first = lab_profile.seed_default_writing_profile(store)
    assert first["seeded"] is True
    assert first["profile"]["default_tone"] == "academic"
    assert first["profile"]["default_surface"] == "manuscript"
    for phrase in (
        "赋能",
        "抓手",
        "显著赋能",
        "值得一提的是",
        "delve into",
        "tapestry",
        "testament to",
        "in conclusion, it is noteworthy",
    ):
        assert phrase in first["profile"]["dont_use_words"]
    assert "associated with" in first["profile"]["preferred_terms"]

    # Already seeded: repeated non-forced seeding does not rewrite.
    second = lab_profile.seed_default_writing_profile(store)
    assert second["seeded"] is False
    assert second["profile"] == first["profile"]

    # User customization is preserved unless force=True.
    custom = save_writing_profile(
        store,
        {
            "voice_rules": "Keep every claim tied to its exact figure panel.",
            "default_tone": "grant",
            "default_surface": "grant_proposal",
            "dont_use_words": ["my-custom-banned-phrase"],
            "preferred_terms": ["my-custom-term"],
        },
    )
    preserved = lab_profile.seed_default_writing_profile(store)
    assert preserved["seeded"] is False
    assert preserved["profile"] == custom
    assert load_writing_profile(store) == custom

    # Custom tone/surface alone also counts as customization.
    save_writing_profile(
        store,
        {
            "voice_rules": "",
            "default_tone": "executive",
            "default_surface": "message",
            "dont_use_words": [],
            "preferred_terms": [],
        },
    )
    tone_only = lab_profile.seed_default_writing_profile(store)
    assert tone_only["seeded"] is False
    assert tone_only["profile"]["default_tone"] == "executive"

    # force=True resets everything to the bundled academic preset.
    forced = lab_profile.seed_default_writing_profile(store, force=True)
    assert forced["seeded"] is True
    assert forced["profile"] == lab_profile.DEFAULT_ACADEMIC_WRITING_PROFILE
    assert load_writing_profile(store) == lab_profile.DEFAULT_ACADEMIC_WRITING_PROFILE


def test_seed_default_writing_profile_detects_empty_string_setting(store):
    store.set_setting(WRITING_PROFILE_SETTING, "")
    result = lab_profile.seed_default_writing_profile(store)
    assert result["seeded"] is True
    assert result["profile"]["default_tone"] == "academic"


def test_bundled_cn_academic_writing_skill_exists_and_matches_source():
    status = lab_profile.bundled_writing_skill_status()
    assert status["complete"] is True
    assert status["skill_md"] is True
    assert status["cn_writing_check"] is True
    assert status["humanizer_check"] is True
    assert status["references"] is True

    bundled = Path(status["path"])
    source = (
        Path(__file__).resolve().parents[2]
        / "cn-academic-writing"
        / "skills"
        / "cn-academic-writing"
    )
    assert (bundled / "SKILL.md").is_file()
    assert (bundled / "scripts" / "cn_writing_check.py").is_file()
    assert (bundled / "scripts" / "humanizer_check.py").is_file()
    assert (bundled / "references").is_dir()

    if not source.is_dir():
        pytest.skip("sibling cn-academic-writing source checkout is not present")

    def _relative_files(root: Path) -> set[str]:
        files = set()
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            if "__pycache__" in path.parts or ".git" in path.parts:
                continue
            files.add(str(path.relative_to(root)))
        return files

    assert _relative_files(bundled) == _relative_files(source)
    for rel in _relative_files(source):
        assert (bundled / rel).read_bytes() == (source / rel).read_bytes(), rel


def test_export_and_import_scrub_secrets_and_persist_preferences(store, tmp_path):
    save_writing_profile(
        store,
        {
            "default_tone": "academic",
            "default_surface": "manuscript",
            "voice_rules": "Report effect sizes with confidence intervals.",
            "dont_use_words": ["game changer"],
            "preferred_terms": ["associated with"],
        },
    )
    store.set_setting(lab_profile.SETTING_ENABLED_SKILLS, json.dumps(["pubmed", "scvi-tools"]))
    store.set_setting(
        lab_profile.SETTING_MCP_PRESETS,
        json.dumps(
            [
                {
                    "name": "internal",
                    "api_key": FAKE_SK,
                    "endpoint": f"http://{FAKE_IP_A}:9000",
                },
                {"name": "public", "endpoint": "https://example.invalid"},
            ]
        ),
    )
    store.set_setting(
        lab_profile.SETTING_MODEL_GUIDANCE,
        json.dumps(f"route via {FAKE_IP_B} with {FAKE_BEARER}"),
    )
    store.set_setting(
        lab_profile.SETTING_SYSTEM_PROMPT,
        f"Use the lab template. ssh {FAKE_SK} at {FAKE_IP_A}",
    )
    store.set_setting(lab_profile.SETTING_DOMAIN_PACK_ID, "lab_pack")

    exported = lab_profile.export_lab_profile(
        store,
        name="Shared Lab",
        description="Public bundle",
        custom_system_prompt="fallback prompt",
    )
    assert exported["format"] == lab_profile.PROFILE_FORMAT
    assert exported["schema_version"] == lab_profile.PROFILE_SCHEMA_VERSION
    assert exported["name"] == "Shared Lab"
    assert exported["domain_pack_id"] == "lab_pack"
    assert exported["writing_profile"]["default_tone"] == "academic"
    assert exported["enabled_skills"] == ["pubmed", "scvi-tools"]
    assert exported["mcp_presets"][0] == {"name": "internal", "endpoint": ""}
    assert exported["mcp_presets"][1]["name"] == "public"
    assert exported["model_guidance"] == ""
    assert exported["custom_system_prompt"] == ""
    assert exported["stripped_fields"]
    dumped_export = json.dumps(exported, ensure_ascii=False)
    for forbidden in (FAKE_SK, FAKE_IP_A, FAKE_IP_B, "FAKE-TOKEN-0000"):
        assert forbidden not in dumped_export
        assert forbidden not in json.dumps(exported["stripped_fields"], ensure_ascii=False)

    # Import into a clean store. Domain pack only persists when explicitly applied.
    target = Store(tmp_path / "target.db")
    try:
        imported = lab_profile.import_lab_profile(target, exported)
        assert imported["ok"] is True
        assert imported["stripped_fields"] == []
        assert imported["applied"]["writing_profile"] is True
        assert imported["applied"]["domain_pack"] is False
        assert target.get_setting(lab_profile.SETTING_DOMAIN_PACK_ID) is None
        assert target.get_setting(lab_profile.SETTING_ACTIVE) == "true"
        assert json.loads(target.get_setting(lab_profile.SETTING_ENABLED_SKILLS)) == [
            "pubmed",
            "scvi-tools",
        ]
        assert json.loads(target.get_setting(lab_profile.SETTING_MCP_PRESETS)) == [
            {"name": "internal", "endpoint": ""},
            {"name": "public", "endpoint": "https://example.invalid"},
        ]
        assert load_writing_profile(target)["preferred_terms"] == ["associated with"]
        assert not target.get_setting(lab_profile.SETTING_SYSTEM_PROMPT)

        imported_domain = lab_profile.import_lab_profile(
            target, exported, apply_domain_pack=True, apply_writing=False
        )
        assert imported_domain["applied"]["writing_profile"] is False
        assert imported_domain["applied"]["domain_pack"] is True
        assert target.get_setting(lab_profile.SETTING_DOMAIN_PACK_ID) == "lab_pack"
    finally:
        target.close()


def test_import_scrubs_malicious_payload_before_persisting(store):
    payload = {
        "format": lab_profile.PROFILE_FORMAT,
        "schema_version": lab_profile.PROFILE_SCHEMA_VERSION,
        "name": "Unclean",
        "description": "Valid bundle",
        "domain_pack_id": "general_science",
        "ssh_hosts": ["hospital.invalid"],
        "api_key": FAKE_SK,
        "writing_profile": {
            "default_tone": "academic",
            "default_surface": "manuscript",
            "voice_rules": f"Never leak {FAKE_IP_A} or {FAKE_SK}",
            "dont_use_words": ["delve into"],
            "preferred_terms": [],
        },
        "enabled_skills": ["cn-academic-writing"],
        "mcp_presets": [
            {
                "name": "bad",
                "token": "plain-secret-value",
                "url": f"http://{FAKE_IP_B}/mcp",
            }
        ],
        "model_guidance": f"connect to {FAKE_IP_B}",
        "custom_system_prompt": f"Authorization: {FAKE_BEARER}",
    }
    result = lab_profile.import_lab_profile(store, payload, apply_domain_pack=True)
    assert result["ok"] is True
    assert result["stripped_fields"]
    stripped_dump = json.dumps(result["stripped_fields"], ensure_ascii=False)
    result_dump = json.dumps(result, ensure_ascii=False)
    for forbidden in (
        FAKE_SK,
        FAKE_IP_A,
        FAKE_IP_B,
        "FAKE-TOKEN-0000",
        "plain-secret-value",
        "hospital.invalid",
    ):
        assert forbidden not in stripped_dump
        assert forbidden not in result_dump

    assert "ssh_hosts" not in result["profile"]
    assert "api_key" not in result["profile"]
    assert result["profile"]["writing_profile"]["voice_rules"] == ""
    assert result["profile"]["mcp_presets"] == [
        {"name": "bad", "url": ""}
    ]
    assert result["profile"]["model_guidance"] == ""
    assert result["profile"]["custom_system_prompt"] == ""

    persisted = json.dumps(
        {
            "mcp": store.get_setting(lab_profile.SETTING_MCP_PRESETS),
            "guidance": store.get_setting(lab_profile.SETTING_MODEL_GUIDANCE),
            "prompt": store.get_setting(lab_profile.SETTING_SYSTEM_PROMPT),
            "writing": store.get_setting(WRITING_PROFILE_SETTING),
            "domain": store.get_setting(lab_profile.SETTING_DOMAIN_PACK_ID),
        },
        ensure_ascii=False,
    )
    for forbidden in (FAKE_SK, FAKE_IP_A, FAKE_IP_B, "FAKE-TOKEN-0000", "plain-secret-value"):
        assert forbidden not in persisted


def test_validate_lab_profile_rejects_bad_format_and_schema():
    valid = {
        "format": lab_profile.PROFILE_FORMAT,
        "schema_version": lab_profile.PROFILE_SCHEMA_VERSION,
        "name": "Valid",
    }
    cleaned = lab_profile.validate_lab_profile(valid)
    assert cleaned["profile"]["name"] == "Valid"
    assert cleaned["stripped_fields"] == []

    with pytest.raises(ValueError):
        lab_profile.validate_lab_profile({**valid, "format": "other-format"})
    with pytest.raises(ValueError):
        lab_profile.validate_lab_profile({**valid, "schema_version": 2})
    with pytest.raises(ValueError):
        lab_profile.validate_lab_profile({**valid, "schema_version": "1"})
    with pytest.raises(ValueError):
        lab_profile.validate_lab_profile([])  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        lab_profile.import_lab_profile(None, {**valid, "format": "wrong"})


class _Handler:
    def __init__(self, body=None):
        self._payload = body if body is not None else {}
        self.sent: list[tuple[dict, int]] = []

    def _body(self):
        return self._payload

    def _json(self, obj, code=200):
        self.sent.append((obj, code))

    def last(self):
        return self.sent[-1]


def test_handle_dispatches_all_lab_profile_routes(store):
    # GET /export
    handler = _Handler()
    assert lab_profile.handle(handler, "GET", "/export", {}, None, store, None) is True
    body, code = handler.last()
    assert code == 200
    assert body["ok"] is True
    assert body["format"] == lab_profile.PROFILE_FORMAT

    # POST /import (valid)
    payload = {
        "format": lab_profile.PROFILE_FORMAT,
        "schema_version": lab_profile.PROFILE_SCHEMA_VERSION,
        "name": "Route Import",
        "enabled_skills": ["cn-academic-writing"],
    }
    handler = _Handler(body=payload)
    assert lab_profile.handle(handler, "POST", "/import", {}, None, store, None) is True
    body, code = handler.last()
    assert code == 200
    assert body["ok"] is True
    assert body["profile"]["name"] == "Route Import"

    # POST /import (invalid schema -> 400)
    handler = _Handler(body={**payload, "schema_version": 99})
    assert lab_profile.handle(handler, "POST", "/import", {}, None, store, None) is True
    body, code = handler.last()
    assert code == 400
    assert body["ok"] is False
    assert "schema_version" in body["error"]

    # GET /writing-preset
    handler = _Handler()
    assert (
        lab_profile.handle(handler, "GET", "/writing-preset", {}, None, store, None)
        is True
    )
    body, code = handler.last()
    assert code == 200
    assert body["ok"] is True
    assert body["default_profile"] == lab_profile.DEFAULT_ACADEMIC_WRITING_PROFILE
    assert body["current_profile"]["default_tone"] == "lab_notebook"
    assert body["bundled_skill"]["complete"] is True

    # POST /writing-preset/apply
    save_writing_profile(store, {"voice_rules": "Custom rule", "dont_use_words": ["x"]})
    handler = _Handler(body={"force": False})
    assert (
        lab_profile.handle(
            handler, "POST", "/writing-preset/apply", {}, None, store, None
        )
        is True
    )
    body, code = handler.last()
    assert code == 200
    assert body["seeded"] is False
    assert body["profile"]["voice_rules"] == "Custom rule"

    handler = _Handler(body={"force": True})
    assert (
        lab_profile.handle(
            handler, "POST", "/writing-preset/apply", {}, None, store, None
        )
        is True
    )
    body, code = handler.last()
    assert code == 200
    assert body["seeded"] is True
    assert body["profile"] == lab_profile.DEFAULT_ACADEMIC_WRITING_PROFILE

    # Invalid force type -> 400
    handler = _Handler(body={"force": "yes"})
    assert (
        lab_profile.handle(
            handler, "POST", "/writing-preset/apply", {}, None, store, None
        )
        is True
    )
    body, code = handler.last()
    assert code == 400

    # Unmatched method/path return False and send nothing.
    for method, rest in (
        ("GET", "/unknown"),
        ("POST", "/export"),
        ("GET", "/import"),
        ("PUT", "/writing-preset"),
    ):
        handler = _Handler()
        assert (
            lab_profile.handle(handler, method, rest, {}, None, store, None) is False
        )
        assert handler.sent == []


# ---------------------------------------------------------------------------
# Regressions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "secret",
    [
        "gho_" + "a1" * 10,
        "ghs_" + "a1" * 10,
        "glpat-" + "a1" * 10,
        "hf_" + "a1" * 10,
        "xoxb-" + "12345-" * 3 + "abc",
        "AKIA" + "A1B2" * 4,
        "sk_live_" + "a1" * 8,
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abc",
        "postgres://lab:s3cret@db.invalid/x",
        "ssh -p 2222 alice@cluster.invalid",
        "password=hunter22",
        "API key: abc12345",
        "2001:db8::17",
        "fe80::1ff:fe23:4567:890a",
    ],
)
def test_secrets_in_free_text_are_not_exported(store, secret) -> None:
    store.set_setting(lab_profile.SETTING_SYSTEM_PROMPT, f"Use this ({secret}) please")
    exported = lab_profile.export_lab_profile(store)
    assert secret not in json.dumps(exported)
    assert "custom_system_prompt" in exported["stripped_fields"]


@pytest.mark.parametrize("key", ["passphrase", "db_pwd", "aws_access_key", "ACCESS-KEY"])
def test_more_credential_key_names_are_stripped(key) -> None:
    cleaned, stripped = lab_profile.scrub_sensitive_fields({key: "plain"})
    assert (cleaned, stripped) == ({}, [key])


@pytest.mark.parametrize(
    "text",
    [
        "She was the standard bearer throughout the trial.",
        "State the password: required fields only.",
        "Samples were taken at 10:15:30 and at 11:20.",
        "Call dplyr::filter() and stats::sd().",
        "Write to the corresponding author, not to me.",
    ],
)
def test_ordinary_prose_survives_scrubbing(text) -> None:
    assert lab_profile.scrub_sensitive_fields({"note": text}) == ({"note": text}, [])


def test_token_limits_are_kept_but_token_values_are_not() -> None:
    cleaned, _ = lab_profile.scrub_sensitive_fields(
        {"max_tokens": 4096, "access_tokens": "abc", "token": 123456}
    )
    assert cleaned == {"max_tokens": 4096}


def test_import_never_replaces_local_settings_with_nothing(store) -> None:
    mine = {
        lab_profile.SETTING_SYSTEM_PROMPT: "my prompt",
        lab_profile.SETTING_ENABLED_SKILLS: json.dumps(["mine"]),
        lab_profile.SETTING_MCP_PRESETS: json.dumps([{"name": "mine"}]),
        lab_profile.SETTING_MODEL_GUIDANCE: json.dumps("mine"),
        lab_profile.SETTING_DOMAIN_PACK_ID: "mine",
    }
    for key, value in mine.items():
        store.set_setting(key, value)
    save_writing_profile(store, {"voice_rules": "my rules", "preferred_terms": ["mine"]})
    base = {
        "format": lab_profile.PROFILE_FORMAT,
        "schema_version": lab_profile.PROFILE_SCHEMA_VERSION,
    }
    redacted = {
        "custom_system_prompt": f"key {FAKE_SK}",
        "model_guidance": f"host {FAKE_IP_A}",
        "enabled_skills": [],
        "mcp_presets": [],
        "writing_profile": {"voice_rules": FAKE_SK, "preferred_terms": ["theirs"]},
    }
    for payload in (base, {**base, **redacted}):
        result = lab_profile.import_lab_profile(store, payload, apply_domain_pack=True)
        assert {key: store.get_setting(key) for key in mine} == mine
        assert result["applied"]["settings"] == [lab_profile.SETTING_ACTIVE]
        assert result["applied"]["domain_pack"] is False
    writing = load_writing_profile(store)
    assert writing["voice_rules"] == "my rules"
    assert writing["preferred_terms"] == ["theirs"]


def _statuses(result) -> dict[str, str]:
    return {row["id"]: row["status"] for row in result["sections"]}


def _profile(**extra) -> dict:
    return {
        "format": lab_profile.PROFILE_FORMAT,
        "schema_version": lab_profile.PROFILE_SCHEMA_VERSION,
        **extra,
    }


def test_import_says_which_sections_take_effect(store) -> None:
    result = lab_profile.import_lab_profile(
        store,
        _profile(
            writing_profile={"voice_rules": "Report effect sizes."},
            custom_system_prompt="Answer in SI units.",
            enabled_skills=["cn-academic-writing"],
            mcp_presets=[{"id": "preset-zq1"}],
            model_guidance="guidance-zq2",
            domain_pack_id="pack-zq3",
        ),
    )
    assert _statuses(result) == {
        "writing_profile": "applied",
        "custom_system_prompt": "applied",
        "enabled_skills": "reference",
        "mcp_presets": "reference",
        "model_guidance": "reference",
        "domain_pack_id": "not_applied",
    }
    # "applied" has to mean that the agent really sees it.
    from openscidesk import prompt_synthesis

    prompt = prompt_synthesis.build_session_context_addendum(
        cfg=None, store=store, include_turn_memory=False
    )
    assert "Answer in SI units." in prompt
    assert "Report effect sizes." in prompt
    for unread in ("preset-zq1", "guidance-zq2", "pack-zq3"):
        assert unread not in prompt


def test_empty_sections_are_reported_as_not_included(store) -> None:
    result = lab_profile.import_lab_profile(
        store, _profile(enabled_skills=[], mcp_presets=[], writing_profile={})
    )
    statuses = _statuses(result)
    # An empty writing profile is normalized to the default tone and surface.
    assert statuses.pop("writing_profile") == "applied"
    assert set(statuses.values()) == {"not_included"}


def test_nothing_is_called_saved_without_a_store() -> None:
    result = lab_profile.import_lab_profile(
        None, _profile(enabled_skills=["a"], custom_system_prompt="x")
    )
    statuses = _statuses(result)
    assert statuses["enabled_skills"] == statuses["custom_system_prompt"] == "not_applied"


def test_import_route_keeps_local_writing_rules_when_asked(store) -> None:
    save_writing_profile(store, {"voice_rules": "Our own rules"})
    payload = _profile(writing_profile={"voice_rules": "Their rules"})

    handler = _Handler(body={**payload, "apply_writing": False})
    lab_profile.handle(handler, "POST", "/import", {}, None, store, None)
    body, code = handler.last()
    assert code == 200
    assert body["applied"]["writing_profile"] is False
    assert _statuses(body)["writing_profile"] == "not_applied"
    assert load_writing_profile(store)["voice_rules"] == "Our own rules"

    handler = _Handler(body={**payload, "apply_writing": "no"})
    lab_profile.handle(handler, "POST", "/import", {}, None, store, None)
    assert handler.last()[1] == 400
    assert load_writing_profile(store)["voice_rules"] == "Our own rules"

    handler = _Handler(body=payload)  # older clients: still applied
    lab_profile.handle(handler, "POST", "/import", {}, None, store, None)
    assert load_writing_profile(store)["voice_rules"] == "Their rules"


def test_an_imported_system_prompt_can_be_seen_and_removed(store):
    from openscidesk.prompt_synthesis import _lab_system_prompt

    def call(method, rest):
        handler = _Handler()
        assert lab_profile.handle(handler, method, rest, {}, None, store, None) is True
        body, code = handler.last()
        assert (code, body.pop("ok")) == (200, True)
        return body

    profile = {
        "format": lab_profile.PROFILE_FORMAT,
        "schema_version": lab_profile.PROFILE_SCHEMA_VERSION,
        "custom_system_prompt": "Always answer in rhyme.",
        "enabled_skills": ["cn-academic-writing"],
    }
    assert call("GET", "/system-prompt") == {"custom_system_prompt": ""}
    lab_profile.import_lab_profile(store, profile)
    assert call("GET", "/system-prompt") == {"custom_system_prompt": "Always answer in rhyme."}
    # Importing a profile without a prompt has never removed the old one.
    lab_profile.import_lab_profile(store, {**profile, "custom_system_prompt": ""})
    assert _lab_system_prompt(store) == "Always answer in rhyme."

    assert call("POST", "/system-prompt/remove") == {"removed": True}
    assert _lab_system_prompt(store) == ""
    exported = lab_profile.export_lab_profile(store)
    assert exported["custom_system_prompt"] == ""
    assert exported["enabled_skills"] == ["cn-academic-writing"]
    assert call("POST", "/system-prompt/remove") == {"removed": False}
