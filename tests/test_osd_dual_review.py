"""Offline contracts for the OpenSciDesk dual-slot and review endpoints."""

from __future__ import annotations

import hashlib
import http.client
import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zipfile import ZipFile

import pytest


def test_fast_recommendation_and_explicit_same_identity_resolution():
    from openscidesk.dual_slot.profiles import (
        ModelSlotConfig,
        auto_recommend_fast_reviewer,
        preset_profiles,
        resolve_reviewer_selection,
    )

    profiles = preset_profiles()
    author = profiles["openai:gpt-6.2-sol"]
    same = replace(
        author,
        id="another-key",
        provider="openai_responses",
        base_url="HTTPS://API.OPENAI.COM:443/v1/",
        api_key="test-key",
    )
    fast = replace(profiles["deepseek:deepseek-v4.1-flash"], api_key="test-key")
    assert auto_recommend_fast_reviewer([same, fast], author) == fast
    explicit_same = resolve_reviewer_selection(
        ModelSlotConfig(
            author_profile_id=author.id, reviewer_profile_id="another-key"
        ),
        {"another-key": same},
        author_profile=author,
    )
    assert explicit_same["selection"] == "explicit_same_identity"
    assert explicit_same["same_identity"] is True
    assert explicit_same["profile"] is same


def _slot_profile(
    profile_id,
    *,
    provider="deepseek",
    model=None,
    fast=False,
    api_key="test-key",
    runtime=False,
    base_url="https://api.example/v1",
):
    from openscidesk.dual_slot.profiles import ModelProfile

    return ModelProfile(
        id=profile_id,
        provider=provider,
        base_url=base_url,
        model=model or profile_id,
        api_key=api_key,
        is_fast_tier=fast,
        uses_runtime_config=runtime,
    )


def test_resolve_reviewer_selection_handles_zero_one_and_many_profiles():
    from openscidesk.dual_slot.profiles import (
        ModelSlotConfig,
        resolve_reviewer_selection,
    )

    slots = ModelSlotConfig(
        author_profile_id="author", reviewer_profile_id="", review_mode="auto_fix"
    )
    author = _slot_profile("author", provider="openai", model="author-model")

    empty = resolve_reviewer_selection(slots, {}, author_profile=author)
    assert empty["selection"] == "unavailable"
    assert empty["profile"] is None
    assert empty["requested_profile_id"] == ""

    fast = _slot_profile("fast", model="fast-flash", fast=True)
    one = resolve_reviewer_selection(slots, {"fast": fast}, author_profile=author)
    assert one["selection"] == "automatic"
    assert one["profile"] is fast
    assert one["same_identity"] is False

    same = resolve_reviewer_selection(
        slots, {"author": author}, author_profile=author
    )
    assert same["selection"] == "automatic_same_identity"
    assert same["profile"] is author
    assert same["same_identity"] is True

    runtime = _slot_profile(
        "runtime",
        provider="openai",
        model="author-model",
        fast=True,
        runtime=True,
    )
    slow = _slot_profile("slow", model="slow-pro")
    other = _slot_profile("other", model="other-flash", fast=True)
    many = resolve_reviewer_selection(
        slots,
        {"author": author, "runtime": runtime, "slow": slow, "other": other},
        author_profile=author,
    )
    assert many["selection"] == "automatic"
    assert many["profile"] is other

    # A model available only through the active runtime configuration is
    # eligible when it is the only reviewer option.
    runtime_only = _slot_profile(
        "runtime-only", model="runtime-flash", fast=True, runtime=True
    )
    auto_runtime = resolve_reviewer_selection(
        slots, {"runtime-only": runtime_only}, author_profile=author
    )
    assert auto_runtime["selection"] == "automatic"
    assert auto_runtime["profile"] is runtime_only


def test_resolve_reviewer_selection_preserves_explicit_and_reports_stale():
    from openscidesk.dual_slot.profiles import (
        ModelSlotConfig,
        resolve_reviewer_selection,
    )

    author = _slot_profile("author", provider="openai", model="author-model")
    explicit = _slot_profile("reviewer", model="reviewer-pro")
    slots = ModelSlotConfig(
        author_profile_id="author",
        reviewer_profile_id="reviewer",
        review_mode="auto_fix",
    )
    chosen = resolve_reviewer_selection(
        slots, {"reviewer": explicit}, author_profile=author
    )
    assert chosen["selection"] == "explicit"
    assert chosen["profile"] is explicit
    assert chosen["requested_profile_id"] == "reviewer"

    missing = resolve_reviewer_selection(
        replace(slots, reviewer_profile_id="ghost"),
        {"reviewer": explicit},
        author_profile=author,
    )
    assert missing["selection"] == "missing"
    assert missing["profile"] is None

    stale = _slot_profile("stale", api_key="")
    unavailable = resolve_reviewer_selection(
        replace(slots, reviewer_profile_id="stale"),
        {"stale": stale},
        author_profile=author,
    )
    assert unavailable["selection"] == "unavailable"
    assert unavailable["profile"] is None
    assert unavailable["profile_id"] is None

    explicit_same = resolve_reviewer_selection(
        replace(slots, reviewer_profile_id="author"),
        {"author": author},
        author_profile=author,
    )
    assert explicit_same["selection"] == "explicit_same_identity"
    assert explicit_same["same_identity"] is True
    assert explicit_same["profile"] is author

    off = resolve_reviewer_selection(
        replace(slots, review_mode="off"),
        {"reviewer": explicit},
        author_profile=author,
    )
    assert off["selection"] == "off"
    assert off["profile"] is None


@pytest.fixture
def osd_request(tmp_path, monkeypatch):
    from openai4s.config import Config
    from openai4s.server import gateway, local_auth
    from openai4s.store import get_store

    monkeypatch.delenv("OPENAI4S_LLM_API_KEY", raising=False)
    monkeypatch.setattr("openscidesk.chatgpt_plan_auth.plan_access_token", lambda _: None)
    monkeypatch.setattr("openscidesk.chatgpt_plan_auth.plan_status", lambda _: {"status": "authorization_required"})
    cfg = Config(host="127.0.0.1", port=0)
    with gateway.build_app_server(cfg) as server:
        token = local_auth.load_or_mint(cfg.data_dir)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)

        def request(method, path, body=None):
            conn.request(
                method,
                "/api/v1/osd/" + path,
                None if body is None else json.dumps(body),
                {"X-OpenAI4S-Token": token, "Content-Type": "application/json"},
            )
            reply = conn.getresponse()
            return reply.status, json.load(reply)

        try:
            yield request, cfg, get_store(cfg.db_path)
        finally:
            conn.close()
            server.shutdown()
            thread.join(timeout=5)


def _configure_slot_models(request):
    for profile_id, provider, model in (
        ("author", "openai", "author-model"),
        ("same-author", "openai_responses", "author-model"),
        ("reviewer", "deepseek", "reviewer-flash"),
    ):
        status, _ = request(
            "POST",
            "models/profiles",
            {"id": profile_id, "provider": provider, "model": model, "api_key": "test-key"},
        )
        assert status == 200


def test_http_allows_explicit_same_model_and_persists_slots(osd_request):
    request, _, _ = osd_request
    _configure_slot_models(request)
    status, settings = request("PUT", "models/slots", {"review_mode": "off"})
    assert status == 200
    assert settings["slots"]["review_mode"] == "off"

    slots = {
        "author_profile_id": "author",
        "reviewer_profile_id": "same-author",
        "review_mode": "auto_fix",
    }
    status, same = request("PUT", "models/slots", slots)
    assert status == 200
    assert same["slots"]["reviewer_profile_id"] == "same-author"
    assert same["reviewer_selection"] == "explicit_same_identity"
    assert same["reviewer_same_identity"] is True
    assert same["effective_reviewer_profile_id"] == "same-author"

    slots["reviewer_profile_id"] = "reviewer"
    status, accepted = request("PUT", "models/slots", slots)
    assert status == 200
    assert accepted["slots"]["review_mode"] == "auto_fix"
    assert accepted["reviewer_selection"] == "explicit"
    assert accepted["reviewer_same_identity"] is False
    assert request("GET", "models/slots") == (200, accepted)
    status, lint = request("POST", "review/lint-style", {"text": "综上所述"})
    assert status == 200
    assert lint["violations"][0]["phrase"] == "综上所述"


def test_http_automatic_reviewer_keeps_empty_binding_and_reports_effective(osd_request):
    request, _, _ = osd_request
    _configure_slot_models(request)
    status, saved = request(
        "PUT",
        "models/slots",
        {
            "author_profile_id": "author",
            "reviewer_profile_id": "",
            "review_mode": "auto_fix",
        },
    )
    assert status == 200
    assert saved["slots"]["reviewer_profile_id"] == ""
    assert saved["requested_reviewer_profile_id"] == ""
    assert saved["reviewer_selection"] == "automatic"
    assert saved["effective_reviewer_profile_id"] == "reviewer"
    assert saved["reviewer"]["id"] == "reviewer"
    assert saved["reviewer_same_identity"] is False

    status, fetched = request("GET", "models/slots")
    assert status == 200
    assert fetched["slots"] == saved["slots"]
    assert fetched["requested_reviewer_profile_id"] == ""
    assert fetched["effective_reviewer_profile_id"] == "reviewer"
    assert fetched["reviewer_selection"] == "automatic"


def test_http_automatic_single_model_labels_same_identity(osd_request):
    request, _, _ = osd_request
    status, _ = request(
        "POST",
        "models/profiles",
        {
            "id": "author",
            "provider": "openai",
            "model": "author-model",
            "api_key": "test-key",
        },
    )
    assert status == 200
    status, saved = request(
        "PUT",
        "models/slots",
        {
            "author_profile_id": "author",
            "reviewer_profile_id": "",
            "review_mode": "auto_fix",
        },
    )
    assert status == 200
    assert saved["slots"]["reviewer_profile_id"] == ""
    assert saved["reviewer_selection"] == "automatic_same_identity"
    assert saved["effective_reviewer_profile_id"] == "author"
    assert saved["reviewer_same_identity"] is True


def test_http_slots_report_missing_explicit_reviewer_without_substitution(osd_request):
    from openscidesk.dual_slot.profiles import ModelSlotConfig

    request, _, store = osd_request
    _configure_slot_models(request)
    ModelSlotConfig(
        author_profile_id="author",
        reviewer_profile_id="ghost",
        review_mode="auto_fix",
    ).save(store)
    status, payload = request("GET", "models/slots")
    assert status == 200
    assert payload["requested_reviewer_profile_id"] == "ghost"
    assert payload["effective_reviewer_profile_id"] is None
    assert payload["reviewer_selection"] == "missing"
    assert payload["reviewer"] is None


def test_http_slots_report_unavailable_explicit_reviewer(osd_request):
    from openscidesk.dual_slot.profiles import ModelSlotConfig

    request, _, store = osd_request
    _configure_slot_models(request)
    bound = "ollama_local:gemma4:31b"
    ModelSlotConfig(
        author_profile_id="author",
        reviewer_profile_id=bound,
        review_mode="auto_fix",
    ).save(store)
    status, payload = request("GET", "models/slots")
    assert status == 200
    assert payload["requested_reviewer_profile_id"] == bound
    assert payload["reviewer_selection"] == "unavailable"
    assert payload["effective_reviewer_profile_id"] is None
    assert payload["reviewer"] is None


def test_doctor_labels_automatic_same_identity(osd_request):
    from openscidesk.cli import _slot_diagnostics

    request, cfg, store = osd_request
    assert (
        request(
            "POST",
            "models/profiles",
            {
                "id": "author",
                "provider": "openai",
                "model": "author-model",
                "api_key": "test-key",
            },
        )[0]
        == 200
    )
    assert (
        request(
            "PUT",
            "models/slots",
            {
                "author_profile_id": "author",
                "reviewer_profile_id": "",
                "review_mode": "auto_fix",
            },
        )[0]
        == 200
    )
    diagnostics = _slot_diagnostics(store, cfg)
    assert diagnostics["requested_reviewer_profile_id"] == ""
    assert diagnostics["effective_reviewer_profile_id"] == "author"
    assert diagnostics["reviewer_selection"] == "automatic_same_identity"
    assert (
        diagnostics["anti_self_review"]["status"] == "automatic_same_identity"
    )
    assert diagnostics["anti_self_review"]["independent"] is False


def test_http_profile_secret_and_catalog(osd_request, monkeypatch):
    request, _, store = osd_request
    assert request("GET", "models/profiles") == (200, {"ok": True, "profiles": []})
    status, body = request("GET", "models/catalog")
    assert status == 200
    assert body["catalog"] == []
    key = "test-profile-credential"
    status, created = request(
        "POST",
        "models/profiles",
        {
            "provider": "openrouter",
            "model": "example/author",
            "api_key": key,
        },
    )
    assert status == 200
    assert created["profile"]["available"]
    assert key not in json.dumps(created)
    assert key not in store.get_setting("osd.model_profiles")
    _, profiles = request("GET", "models/profiles")
    assert profiles["profiles"] == [created["profile"]]
    assert key not in json.dumps(profiles)


def test_http_retains_only_the_bound_unconfigured_preset(osd_request, monkeypatch):
    from openscidesk.dual_slot.profiles import ModelSlotConfig

    request, _, store = osd_request
    bound_id = "ollama_local:gemma4:31b"
    ModelSlotConfig(author_profile_id=bound_id).save(store)
    assert request("PUT", "models/slots", {"author_profile_id": "openai:gpt-6.2-sol"})[0] == 400
    status, payload = request("GET", "models/profiles")
    assert status == 200
    assert [(p["id"], p["available"]) for p in payload["profiles"]] == [(bound_id, False)]
    assert request("GET", "models/slots")[1]["author"] == payload["profiles"][0]


def test_http_lists_only_the_configured_loopback_model_when_served(osd_request, monkeypatch):
    from openai4s.config import LLMConfig

    class Models(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/v1/models"
            assert self.headers.get("Authorization") is None
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"data":[{"id":"local-model"},{"id":"other-model"}]}')

    request, cfg, _ = osd_request
    with ThreadingHTTPServer(("127.0.0.1", 0), Models) as server:
        cfg.llm = LLMConfig(
            provider="chatgpt",
            base_url=f"http://127.0.0.1:{server.server_port}/v1",
            model="missing-model",
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            assert request("GET", "models/profiles")[1]["profiles"] == []
            cfg.llm = replace(cfg.llm, model="local-model")
            status, payload = request("GET", "models/profiles")
            assert status == 200
            assert [(p["model"], p["available"]) for p in payload["profiles"]] == [
                ("local-model", True),
            ]
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.stubbed_backend
def test_http_plan_catalog_requires_app_authorization(osd_request, monkeypatch):
    from openai4s.llm import chatgpt_plan
    from openscidesk import chatgpt_plan_auth

    request, cfg, store = osd_request
    home = cfg.data_dir / "fake-home"
    monkeypatch.setenv("HOME", str(home))
    host = home / ".codex" / "auth.json"
    host.parent.mkdir(parents=True)
    host.write_text('{"tokens":{"access_token":"test-old-host-credential"}}')
    assert request("GET", "models/chatgpt-plan")[1]["state"] == "login_required"
    assert request("GET", "models/profiles")[1]["profiles"] == []
    for action in ("login", "logout", "use-host"):
        assert request("POST", f"models/codex-auth/{action}", {})[0] == 404
    assert host.is_file()

    active = {"token": "test-app-credential"}
    monkeypatch.setattr(chatgpt_plan_auth, "plan_access_token", lambda _: active["token"])
    monkeypatch.setattr(chatgpt_plan_auth, "plan_status", lambda _: {
        "status": "connected" if active["token"] else "authorization_required",
    })
    monkeypatch.setattr(
        chatgpt_plan,
        "_fetch_catalog",
        lambda _: ((("account-model", "Account Model"),), {}),
    )
    chatgpt_plan.clear_plan_catalog()

    assert request("GET", "models/chatgpt-plan")[1]["models"] == [
        {"slug": "account-model", "display_name": "Account Model"}
    ]
    _, payload = request("GET", "models/profiles")
    assert [(p["model"], p["available"]) for p in payload["profiles"]] == [
        ("account-model", True),
    ]
    plan_id = payload["profiles"][0]["id"]
    assert request("PUT", "models/slots", {"author_profile_id": plan_id})[0] == 200
    active_id = store.get_setting("active_model_profile")
    assert active_id

    def disconnect(_):
        active["token"] = ""
        return {"revocation_confirmed": False}

    monkeypatch.setattr(chatgpt_plan_auth, "disconnect_plan", disconnect)
    status, body = request("POST", "models/chatgpt-plan/disconnect", {})
    assert status == 200
    assert body["state"] == "login_required"
    assert body["revocation_confirmed"] is False
    assert store.get_setting("active_model_profile") == active_id
    assert request("GET", "models/slots")[1]["author"]["id"] == plan_id
    assert request("GET", "models/slots")[1]["author"]["available"] is False


def test_http_lists_the_configured_runtime_model_without_expanding_vendor_presets(osd_request):
    from openai4s.config import LLMConfig

    request, cfg, _ = osd_request
    cfg.llm = LLMConfig(
        provider="chatgpt", model="configured-model", api_key="test-runtime-key"
    )
    status, payload = request("GET", "models/profiles")
    assert status == 200
    assert [(p["model"], p["available"]) for p in payload["profiles"]] == [
        ("configured-model", True),
    ]
    assert "test-runtime-key" not in json.dumps(payload)


@pytest.mark.stubbed_backend
def test_http_check_uses_session_artifacts_and_frozen_plan(osd_request, monkeypatch):
    from openscidesk.review import fast_auditor

    request, cfg, store = osd_request
    _configure_slot_models(request)
    session = store.new_frame(project_id="default", kind="session")
    workspace = cfg.data_dir / "agent-workspaces" / session
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "data.csv").write_text("value\n3\n4\n")
    scope = {"project_id": "default", "session_id": session}
    status, frozen = request("POST", "review/freeze-plan", {**scope, "plan": {"n": 2}})
    assert status == 200
    digest = frozen["record"]["plan_hash"]
    status, plans = request(
        "GET", f"review/plans?project_id=default&session_id={session}"
    )
    assert status == 200
    assert plans["verified"]
    assert plans["plans"] == [frozen["record"]]
    assert plans["head_hash"] == digest
    status, _ = request(
        "PUT",
        "models/slots",
        {
            "author_profile_id": "author",
            "reviewer_profile_id": "reviewer",
        },
    )
    assert status == 200

    observed = []

    def audit(profile, messages, *, max_tokens):
        payload = json.loads(messages[1]["content"])
        observed.append(payload)
        return {"verdict": "pass", "findings": []}

    monkeypatch.setattr(fast_auditor, "complete_profile", audit)
    body = {
        **scope,
        "candidate_text": "N=2",
        "declared_artifacts": ["data.csv"],
        "author_tokens": 2000,
        "author_thinking": "private reasoning",
        "history": ["earlier message"],
    }
    status, result = request("POST", "review/check", body)
    assert status == 200
    assert result["status"] == "verified"
    assert result["gate_receipt"]["table_summaries"][0]["row_count"] == 2
    assert len(observed) == 1
    assert observed[0]["frozen_plan_hash"] == digest
    assert "private reasoning" not in json.dumps(observed)
    assert "earlier message" not in json.dumps(observed)
    status, _ = request("POST", "review/check", {**body, "frozen_plan_hash": "stale"})
    assert status == 409
    assert len(observed) == 1


@pytest.mark.stubbed_backend
def test_http_manual_review_uses_automatic_reviewer(osd_request, monkeypatch):
    from openscidesk.review import fast_auditor

    request, _, _ = osd_request
    _configure_slot_models(request)
    status, saved = request(
        "PUT",
        "models/slots",
        {
            "author_profile_id": "author",
            "reviewer_profile_id": "",
            "review_mode": "auto_fix",
        },
    )
    assert status == 200
    assert saved["reviewer_selection"] == "automatic"

    called = []

    def audit(profile, messages, *, max_tokens):
        called.append(profile.id)
        return {"verdict": "pass", "findings": []}

    monkeypatch.setattr(fast_auditor, "complete_profile", audit)
    status, result = request(
        "POST",
        "review/check",
        {
            "user_prompt": "Check the observed count",
            "candidate_text": "The observed count was N=2.",
            "author_tokens": 2000,
        },
    )
    assert status == 200
    assert called == ["reviewer"]
    assert result["status"] == "verified"
    assert result["requested_reviewer_profile_id"] == ""
    assert result["effective_reviewer_profile_id"] == "reviewer"
    assert result["reviewer_selection"] == "automatic"
    assert result["reviewer_same_identity"] is False


def _write_docx(path, broken=False, payload='{"citationItems":[{"id":1}]}'):
    end = "" if broken else '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    xml = f"""
    <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
      <w:body><w:p>
        <w:r><w:t>Observed result </w:t></w:r>
        <w:r><w:fldChar w:fldCharType="begin"/></w:r>
        <w:r><w:instrText> ADDIN ZOTERO_ITEM CSL_CITATION {payload}</w:instrText></w:r>
        <w:r><w:fldChar w:fldCharType="separate"/></w:r>
        <w:r><w:t>(Doe, 2025)</w:t></w:r>{end}
      </w:p></w:body>
    </w:document>
    """
    with ZipFile(path, "w") as doc:
        doc.writestr("word/document.xml", xml)


def _write_docx_field(path, instruction, *, closed=True):
    from xml.sax.saxutils import escape

    end = "" if not closed else '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    xml = f"""
    <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
      <w:body><w:p>
        <w:r><w:fldChar w:fldCharType="begin"/></w:r>
        <w:r><w:instrText>{escape(instruction)}</w:instrText></w:r>
        <w:r><w:fldChar w:fldCharType="separate"/></w:r>
        <w:r><w:t>(Doe, 2025)</w:t></w:r>{end}
      </w:p></w:body>
    </w:document>
    """
    with ZipFile(path, "w") as doc:
        doc.writestr("word/document.xml", xml)


def test_endnote_and_word_citation_fields_are_validated(tmp_path):
    from openscidesk.review.deterministic_gates import run_deterministic_gates
    from openscidesk.review.readonly_probes import read_docx_paragraph

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write_docx_field(
        workspace / "endnote.docx",
        " ADDIN EN.CITE <EndNote><Cite><Author>Doe</Author></Cite></EndNote>",
    )
    _write_docx_field(
        workspace / "endnote-broken.docx", " ADDIN EN.CITE <EndNote><Cite>"
    )
    _write_docx_field(workspace / "word.docx", " CITATION Doe25 \\l 1033 ")
    _write_docx_field(
        workspace / "word-open.docx", " CITATION Doe25 \\l 1033 ", closed=False
    )

    paragraph = read_docx_paragraph(workspace, "endnote.docx", 0)
    assert paragraph["citation_field_count"] == 1
    assert paragraph["zotero_field_count"] == 1

    receipt = run_deterministic_gates(
        "Observed N=1.",
        workspace,
        ["endnote.docx", "endnote-broken.docx", "word.docx", "word-open.docx"],
    )
    checks = {item["path"]: item for item in receipt["docx_checks"]}
    assert checks["endnote.docx"]["passed"] is True
    assert checks["endnote-broken.docx"]["passed"] is False
    assert checks["word.docx"]["passed"] is True
    assert checks["word-open.docx"]["passed"] is False


def test_zero_token_gates_check_citations_tables_word_fields_and_style(tmp_path):
    from openscidesk.review.deterministic_gates import run_deterministic_gates

    results = {
        ("doi", "10.1234/fake"): {"exists": False},
        ("doi", "10.1234/retracted"): {"exists": True, "is_retracted": True},
        ("pmid", "12345"): {"exists": True, "is_retracted": False},
    }
    (tmp_path / "empty.csv").touch()
    (tmp_path / "measurements.csv").write_text("value,missing\n2,NaN\n4,\n")
    _write_docx(tmp_path / "valid.docx")
    _write_docx(tmp_path / "broken.docx", broken=True)
    _write_docx(tmp_path / "malformed.docx", payload="{bad JSON}")
    receipt = run_deterministic_gates(
        "综上所述，值得注意的是 🟢🟡🔴\n\n"
        "N=3. 10.1234/fake; 10.1234/retracted. PMID:12345",
        tmp_path,
        [
            "empty.csv",
            "measurements.csv",
            "valid.docx",
            "broken.docx",
            "malformed.docx",
        ],
        lambda kind, identifier: results[kind, identifier],
    )
    assert receipt["tokens_used"] == 0
    assert receipt["passed"] is False
    assert {item["category"] for item in receipt["findings"]} >= {
        "nonexistent_citation",
        "retracted_citation",
        "empty_artifact",
        "all_nan_columns",
        "row_count_mismatch",
        "broken_docx_field",
    }
    assert receipt["table_summaries"][0]["row_count"] == 2
    assert receipt["table_summaries"][0]["all_nan_columns"] == ["missing"]
    assert receipt["table_summaries"][0]["inf_count"] == 0
    assert (
        receipt["table_summaries"][0]["sha256"]
        == hashlib.sha256((tmp_path / "measurements.csv").read_bytes()).hexdigest()
    )
    assert {check["path"]: check["passed"] for check in receipt["docx_checks"]} == {
        "valid.docx": True,
        "broken.docx": False,
        "malformed.docx": False,
    }
    assert {item["phrase"] for item in receipt["style_violations"]} == {
        "综上所述",
        "值得注意的是",
        "🟢",
        "🟡",
        "🔴",
    }


def test_review_probes_confine_paths_and_return_exact_values(tmp_path):
    from openscidesk.review.readonly_probes import (
        inspect_table_slice,
        read_docx_paragraph,
    )

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "values.tsv").write_text("v\tgroup\n2\ta\n4\tb\nnan\tc\n")
    (tmp_path / "private.csv").write_text("v\n99\n")
    (workspace / "outside.csv").symlink_to(tmp_path / "private.csv")
    for path in ("../private.csv", "outside.csv", str(tmp_path / "private.csv")):
        assert "error" in inspect_table_slice(workspace, path)
    table = inspect_table_slice(workspace, "values.tsv", ["v"], limit=1)
    assert table["row_count"] == 3
    assert table["rows"] == [{"v": "2"}]
    assert table["stats"]["v"] == {
        "count": 2,
        "mean": 3.0,
        "std": pytest.approx(2**0.5),
        "min": 2.0,
        "max": 4.0,
        "nan_count": 1,
    }
    _write_docx(workspace / "paper.docx")
    paragraph = read_docx_paragraph(workspace, "paper.docx", 0)
    assert paragraph["text"] == "Observed result (Doe, 2025)"
    assert paragraph["zotero_field_count"] == 1


def _review_options():
    from openscidesk.dual_slot.profiles import preset_profiles

    profiles = preset_profiles()
    return {
        "author_profile": profiles["openai:gpt-6.2-sol"],
        "reviewer_profile": profiles["deepseek:deepseek-v4.1-flash"],
        "author_tokens": 2000,
    }


def test_casual_chat_skips_model_review():
    from openscidesk.review.fast_auditor import run_review_and_repair_loop

    def unexpected(*args, **kwargs):
        pytest.fail("a casual response should use no reviewer calls")

    result = run_review_and_repair_loop(
        "Hi", "Hello there!", reviewer_fn=unexpected, **_review_options()
    )
    assert result["status"] == "candidate"
    assert result["stop_reason"] == "casual_chat"
    assert result["reviewer_calls"] == 0


def _mean_finding():
    return {
        "severity": "high",
        "category": "numeric_mismatch",
        "claim_ref": "mean",
        "anchor": {"kind": "docx_paragraph", "target": "paper.docx", "index": 0},
        "evidence": "CSV mean is 3.",
        "suggested_fix": "Use the recomputed mean.",
    }


def test_auditor_checks_mean_using_probe_and_verifies_repair(tmp_path):
    from openscidesk.review.fast_auditor import run_review_and_repair_loop

    (tmp_path / "values.csv").write_text("v\n2\n4\n")
    _write_docx(tmp_path / "paper.docx")
    repaired = []

    def reviewer(profile, messages, *, max_tokens):
        assert 0 < max_tokens <= 300
        evidence = json.loads(messages[1]["content"])
        assert set(evidence) == {
            "user_prompt",
            "project_redlines",
            "frozen_plan_hash",
            "candidate_text",
            "gate_receipt",
        }
        if len(messages) == 2:
            return {
                "probe": {
                    "name": "inspect_table_slice",
                    "arguments": {"rel_path": "values.csv", "columns": ["v"]},
                }
            }
        assert json.loads(messages[-1]["content"])["result"]["stats"]["v"]["mean"] == 3
        if evidence["candidate_text"] == "Mean = 4":
            return {"verdict": "fail", "findings": [_mean_finding()]}
        return {"verdict": "pass", "findings": []}

    def repair(candidate, findings):
        repaired.append((candidate, findings))
        return "Mean = 3"

    result = run_review_and_repair_loop(
        "Summarize the measured mean",
        "Mean = 4",
        reviewer_fn=reviewer,
        repair_fn=repair,
        workspace_dir=tmp_path,
        artifacts=["values.csv", "paper.docx"],
        **_review_options(),
    )
    assert result["status"] == "verified"
    assert result["repair_rounds"] == 1
    assert result["reviewer_calls"] == 4
    assert repaired == [("Mean = 4", [_mean_finding()])]
    assert (
        result["reviewed_candidate_sha256"] == hashlib.sha256(b"Mean = 3").hexdigest()
    )


def test_repeated_finding_stops_even_if_candidate_changed():
    from openscidesk.review.fast_auditor import run_review_and_repair_loop

    calls = []

    def reviewer(profile, messages, *, max_tokens):
        assert max_tokens == 300
        return {"verdict": "fail", "findings": [_mean_finding()]}

    def repair(candidate, findings):
        calls.append(candidate)
        return "Rephrased mean = 4"

    result = run_review_and_repair_loop(
        "Report the measured mean",
        "Mean = 4",
        reviewer_fn=reviewer,
        repair_fn=repair,
        **_review_options(),
    )
    assert result["status"] == "completed_with_issues"
    assert result["stop_reason"] == "loop_detected"
    assert result["reviewer_calls"] == 2
    assert calls == ["Mean = 4"]


def test_plan_freeze_appends_and_detects_tampering(tmp_path):
    from openai4s.store import Store
    from openscidesk.review.plan_freeze import (
        freeze_analysis_plan,
        list_analysis_plans,
        verify_plan_chain,
    )

    store = Store(tmp_path / "data" / "store.db")
    try:
        plan = {"endpoint": "incidence", "n": 20}
        first = freeze_analysis_plan(store, "project", "session", plan)
        plan["n"] = 21
        second = freeze_analysis_plan(store, "project", "session", plan)
        records = list_analysis_plans(store, "project", "session")
        assert first["plan"]["n"] == 20
        assert second["prev_hash"] == first["plan_hash"]
        assert records == [first, second]
        assert verify_plan_chain(records)
        assert not verify_plan_chain(records[::-1])
        records[0]["plan"]["n"] = 99
        assert not verify_plan_chain(records)
        assert verify_plan_chain(list_analysis_plans(store, "project", "session"))
        assert list_analysis_plans(store, "project", "another") == []
    finally:
        store.close()


def test_endpoint_discovery_probe_comparison_and_json_fallback(tmp_path):
    from openscidesk.dual_slot.profiles import (
        ModelSlotConfig,
        compare_models,
        discover_endpoint_models,
        preset_profiles,
        probe_model_profile,
    )

    def get_models(url, headers):
        assert url == "https://custom.example/v1/models"
        assert headers["Authorization"] == "Bearer test-key"
        return {"data": [{"id": "endpoint/model"}, {"id": "test-key"}]}

    assert discover_endpoint_models(
        "https://custom.example/v1/", "test-key", "openai", get_models
    ) == ["endpoint/model"]

    def unavailable(*args):
        raise OSError("server offline")

    assert "gpt-6.2-sol" in discover_endpoint_models("", "", "openai", unavailable)
    profiles = preset_profiles()
    author = replace(profiles["openai:gpt-6.2-sol"], api_key="test-key")
    reviewer = profiles["deepseek:deepseek-v4.1-flash"]

    def transport(profile, messages, *, max_tokens):
        return {
            "content": f"{profile.model} replies to {messages[-1]['content']} test-key"
        }

    assert probe_model_profile(author, transport)["ok"]
    assert not probe_model_profile(author, unavailable)["ok"]
    rows = compare_models([author, reviewer], "hello", transport=transport)
    assert [row["profile_id"] for row in rows] == [author.id, reviewer.id]
    assert rows[0]["text"] == f"{author.model} replies to hello [redacted]"
    assert rows[0]["latency_ms"] >= 0

    config = ModelSlotConfig(author.id, reviewer.id, "review_only")
    config.save(data_dir=tmp_path)
    assert ModelSlotConfig.load(data_dir=tmp_path) == config


def test_connector_results_distinguish_missing_and_unavailable():
    from openscidesk.review.deterministic_gates import run_deterministic_gates

    def resolve(kind, identifier):
        if identifier == "10.1234/missing":
            upstream = RuntimeError("upstream returned HTTP 404")
            upstream.status = 404
            raise RuntimeError("DOI not found") from upstream
        if identifier == "12345":
            return {"verified": False, "error": "PMID not found"}
        if identifier == "10.1234/timeout":
            raise TimeoutError
        return {"verified": True, "is_retracted": False}

    receipt = run_deterministic_gates(
        "10.1234/known; 10.1234/missing; 10.1234/timeout; PMID:12345",
        citation_resolver=resolve,
    )
    statuses = {row["identifier"]: row["status"] for row in receipt["citation_checks"]}
    assert statuses == {
        "10.1234/known": "verified",
        "10.1234/missing": "nonexistent_citation",
        "10.1234/timeout": "citation_unverified",
        "12345": "nonexistent_citation",
    }


def test_runtime_runs_same_model_reviewer_as_separate_call():
    from openscidesk.review.fast_auditor import run_review_and_repair_loop

    calls = []

    def reviewer(profile, messages, *, max_tokens):
        calls.append(profile.id)
        return {"verdict": "pass", "findings": []}

    options = _review_options()
    options["reviewer_profile"] = options["author_profile"]
    result = run_review_and_repair_loop(
        "Check N", "N=2", reviewer_fn=reviewer, **options
    )
    # The same identity is allowed; the reviewer still runs as its own call.
    assert calls == [options["author_profile"].id]
    assert result["status"] == "verified"


def _plan_sse(output_tokens=120, verdict='"verdict":"pass","findings":[]'):
    def post_sse(url, payload, headers, timeout, on_event):
        post_sse.calls.append((url, payload, headers))
        on_event({"type": "response.output_text.delta", "delta": "{" + verdict + "}"})
        on_event(
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [],
                    "usage": {
                        "input_tokens": 900,
                        "output_tokens": output_tokens,
                        "total_tokens": 900 + output_tokens,
                    },
                },
            }
        )

    post_sse.calls = []
    return post_sse


def _plan_reviewer(tmp_path):
    from openscidesk.dual_slot.profiles import ModelProfile

    return ModelProfile(
        id="plan",
        provider="chatgpt_plan",
        base_url="https://api.openai.com/v1",
        model="test-plan-model",
        protocol="chatgpt_plan",
        data_dir=tmp_path,
        plan_state="ready",
    )


def _mock_plan_auth(monkeypatch):
    from openai4s.llm import chatgpt_plan
    from openscidesk import chatgpt_plan_auth

    monkeypatch.setattr(chatgpt_plan_auth, "plan_access_token", lambda _: "test-app-token")
    monkeypatch.setattr(
        chatgpt_plan, "plan_catalog", lambda _: (("test-plan-model", "Test Plan Model"),)
    )


def test_manual_fast_plan_reviewer_uses_responses_transport(tmp_path, monkeypatch):
    from openai4s import llm
    from openscidesk.review.fast_auditor import run_review_and_repair_loop

    _mock_plan_auth(monkeypatch)
    transport = _plan_sse(output_tokens=120)
    monkeypatch.setattr(llm.transport, "post_sse", transport)
    author = _slot_profile("author", provider="deepseek", model="author-model")

    result = run_review_and_repair_loop(
        "Check the observed count",
        "The observed count was N=12.",
        author_profile=author,
        reviewer_profile=_plan_reviewer(tmp_path),
        author_tokens=2000,
    )

    assert result["status"] == "verified"
    (url, payload, headers), = transport.calls
    assert url == "https://api.openai.com/v1/responses"
    assert payload["model"] == "test-plan-model"
    # The plan Responses payload uses the account-authorized API contract.
    assert "max_output_tokens" not in payload
    assert "reasoning" not in payload
    assert headers["Authorization"] == "Bearer test-app-token"
    assert "ChatGPT-Account-Id" not in headers
    assert result["audit"]["reviewer_max_tokens"] == 300
    assert result["audit"]["reviewer_tokens_reserved"] == 120


def test_manual_fast_plan_reviewer_reports_budget_overrun(tmp_path, monkeypatch):
    from openai4s import llm
    from openscidesk.review.fast_auditor import run_review_and_repair_loop

    _mock_plan_auth(monkeypatch)
    transport = _plan_sse(output_tokens=500)
    monkeypatch.setattr(llm.transport, "post_sse", transport)
    author = _slot_profile("author", provider="deepseek", model="author-model")

    result = run_review_and_repair_loop(
        "Check the observed count",
        "The observed count was N=12.",
        author_profile=author,
        reviewer_profile=_plan_reviewer(tmp_path),
        author_tokens=2000,
    )

    assert result["status"] == "completed_with_issues"
    assert result["stop_reason"] == "reviewer_budget_overrun"
    assert result["audit"]["reviewer_max_tokens"] == 300
    # The provider ignored the requested cap, so the real spend is reported.
    assert result["audit"]["reviewer_tokens_reserved"] == 500


def test_delivery_mutation_and_failed_gates_prevent_verified():
    from openscidesk.review.fast_auditor import run_review_and_repair_loop

    def passes(*args, **kwargs):
        return {"verdict": "pass", "findings": []}

    options = {**_review_options(), "reviewer_fn": passes, "review_mode": "review_only"}
    result = run_review_and_repair_loop(
        "Check N", "N=2", delivered_text="N=3", **options
    )
    assert result["status"] == "completed_with_issues"
    assert result["stop_reason"] == "delivery_changed"
    result = run_review_and_repair_loop("Check N", "综上所述 N=2", **options)
    assert result["status"] == "completed_with_issues"
    assert result["stop_reason"] == "review_only"


def test_probe_cap_and_budget_include_refused_requests(tmp_path):
    from openscidesk.review.fast_auditor import run_review_and_repair_loop

    (tmp_path / "public.csv").write_text("v\n1\n")
    (tmp_path / "private.csv").write_text("v\n99\n")
    limits = []

    def reviewer(profile, messages, *, max_tokens):
        limits.append(max_tokens)
        if len(messages) > 2:
            result = json.loads(messages[-1]["content"])["result"]
            assert "error" in result
            assert "99" not in json.dumps(result)
        return {
            "probe": {
                "name": "inspect_table_slice",
                "arguments": {"rel_path": "private.csv"},
            }
        }

    result = run_review_and_repair_loop(
        "Check the table",
        "Mean = 1",
        reviewer_fn=reviewer,
        workspace_dir=tmp_path,
        artifacts=["public.csv"],
        **_review_options(),
    )
    assert result["stop_reason"] == "probe_limit"
    assert result["status"] == "completed_with_issues"
    assert result["audit"]["probe_calls"] == 3
    assert len(limits) == 4
    assert sum(limits) == 300


def test_keyless_lan_profile_does_not_inherit_another_providers_key(monkeypatch):
    from openscidesk.dual_slot import profiles

    monkeypatch.setenv("OPENAI4S_LLM_API_KEY", "test-daemon-key")
    observed = []

    def complete(messages, runtime, *, max_tokens):
        observed.append((runtime.base_url, runtime.api_key, max_tokens))
        return {"content": "OK"}

    monkeypatch.setattr(profiles, "chat", complete)
    model = profiles.parse_profile(
        {
            "provider": "ollama_local",
            "base_url": "http://model-server.local:11434/v1",
            "model": "local:model",
        }
    )
    reply = profiles.complete_profile(
        model, [{"role": "user", "content": "Reply OK"}], max_tokens=100
    )
    assert reply["content"] == "OK"
    assert observed == [("http://model-server.local:11434/v1", "", 100)]


def test_frozen_plan_appends_concurrently_without_losing_records(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from openai4s.store import Store
    from openscidesk.review.plan_freeze import (
        freeze_analysis_plan,
        list_analysis_plans,
        verify_plan_chain,
    )

    store = Store(tmp_path / "data" / "store.db")
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(
                pool.map(
                    lambda index: freeze_analysis_plan(
                        store, "project", "session", {"index": index}
                    ),
                    range(8),
                )
            )
        records = list_analysis_plans(store, "project", "session")
        assert verify_plan_chain(records)
        assert {record["plan"]["index"] for record in records} == set(range(8))
        assert [record["sequence"] for record in records] == list(range(1, 9))
    finally:
        store.close()


def test_review_prompt_endpoints_and_domain_checklist_bridge(osd_request, tmp_path):
    from openscidesk.domain_packs.registry import DomainPackRegistry
    from openscidesk.dual_slot.profiles import preset_profiles
    from openscidesk.review.bridge import run_osd_turn_review

    request, cfg, store = osd_request
    packs = DomainPackRegistry(cfg.data_dir)
    packs.create_custom({"id": "test_pack", "name_en": "Fixture domain",
                         "review_checklist": ["Verify example measurements"]})
    packs.bind("test_pack")

    status, prompt_info = request("GET", "review/prompt")
    assert status == 200
    assert prompt_info["config"]["rigor_profile"] == "brutal_peer_review"
    assert prompt_info["config"]["enable_pushback_protocol"] is True
    assert prompt_info["active_domain_pack"]["id"] == "test_pack"
    system_prompt = prompt_info["effective_system_prompt"]
    assert "Causal overclaiming" in system_prompt
    assert "Statistical & cohort rigor" in system_prompt
    assert "Verify example measurements" in system_prompt
    assert "Push back" in prompt_info["effective_repair_prompt"]

    status, bad = request("PUT", "review/prompt", {"rigor_profile": "unknown"})
    assert status == 400
    assert bad["ok"] is False

    status, updated = request(
        "PUT",
        "review/prompt",
        {
            "rigor_profile": "strict_submission",
            "project_redlines": "Report pseudobulk N in supplement",
            "custom_reviewer_prompt": "Check FDR threshold explicitly",
            "enable_pushback_protocol": True,
        },
    )
    assert status == 200
    assert updated["config"]["rigor_profile"] == "strict_submission"
    assert "Pre-submission tightening" in updated["effective_system_prompt"]
    assert "Check FDR threshold explicitly" in updated["effective_system_prompt"]

    # Also verify run_osd_turn_review forwards persisted redlines, rigor, and domain checklist.
    profiles = preset_profiles()
    author = profiles["openai:gpt-6.2-sol"]
    reviewer = profiles["deepseek:deepseek-v4.1-flash"]
    seen_messages = []

    def audit(_profile, messages, *, max_tokens):
        seen_messages.append(messages)
        return {"verdict": "pass", "findings": []}

    session = store.new_frame(project_id="default", kind="session")
    res = run_osd_turn_review(
        {
            "identity": {"root_frame_id": session, "turn_id": "t-1"},
            "user_request": "Check cluster annotation",
            "candidate_answer": "Mast cells show GALC enrichment (p=0.01).",
            "artifacts": [],
        },
        store=store,
        data_dir=cfg.data_dir,
        author_profile=author,
        reviewer_profile=reviewer,
        author_tokens=2000,
        reviewer_fn=audit,
    )
    assert res["status"] == "verified"
    assert len(seen_messages) == 1
    sys_msg = seen_messages[0][0]["content"]
    user_payload = json.loads(seen_messages[0][1]["content"])
    assert "Pre-submission tightening" in sys_msg
    assert "Check FDR threshold explicitly" in sys_msg
    assert "Verify example measurements" in sys_msg
    assert "Report pseudobulk N in supplement" in user_payload["project_redlines"]



def test_http_short_turn_min_tokens_validation_and_persistence(osd_request):
    request, _, _ = osd_request
    status, bad = request("PUT", "models/slots", {"short_turn_min_tokens": 128})
    assert status == 400
    assert "256 to 512" in bad["error"]

    status, saved = request("PUT", "models/slots", {"short_turn_min_tokens": 384})
    assert status == 200
    assert saved["slots"]["short_turn_min_tokens"] == 384
    assert request("GET", "models/slots")[1]["slots"]["short_turn_min_tokens"] == 384


def test_parse_verdict_normalizes_zero_based_markdown_anchor_and_rejects_negative():
    from openscidesk.review.fast_auditor import _parse_json_object, _parse_verdict

    assert _parse_verdict({"verdict": "pass"}) == ("pass", [])
    assert _parse_json_object('Result:\n{"verdict":"pass","findings":[]}') == {
        "verdict": "pass",
        "findings": [],
    }

    verdict, findings = _parse_verdict(
        {
            "verdict": "fail",
            "findings": [
                {
                    "severity": "high",
                    "category": "artifact_number_mismatch",
                    "claim_ref": "c1",
                    "evidence": "Claim N=6 lacks matching artifact row count.",
                    "suggested_fix": "Verify row count in CSV.",
                    "anchor": {"kind": "markdown_line", "target": "candidate", "index": 0},
                },
                {
                    "severity": "medium",
                    "category": "artifact_number_mismatch",
                    "claim_ref": "c2",
                    "evidence": "Cell mismatch",
                    "suggested_fix": "Fix cell value",
                    "anchor": {"kind": "csv_cell", "target": "a.csv", "index": "2,1", "column": "v"},
                },
            ],
        }
    )
    assert verdict == "fail"
    assert findings[0]["anchor"]["index"] == 1
    assert findings[1]["anchor"] == {"kind": "csv_cell", "target": "a.csv", "index": 2}

    for bad_idx in (-1, "bad", True):
        with pytest.raises(ValueError, match="invalid review anchor"):
            _parse_verdict(
                {
                    "verdict": "fail",
                    "findings": [
                        {
                            "severity": "high",
                            "category": "artifact_number_mismatch",
                            "claim_ref": "c1",
                            "evidence": "Bad index",
                            "suggested_fix": "Fix",
                            "anchor": {"kind": "markdown_line", "target": "candidate", "index": bad_idx},
                        }
                    ],
                }
            )


def test_run_fast_audit_parses_fenced_json_verdict_and_zero_based_anchor():
    from openscidesk.dual_slot.profiles import preset_profiles
    from openscidesk.review.fast_auditor import run_fast_audit

    profiles = preset_profiles()
    author = profiles["openai:gpt-6.2-sol"]
    reviewer = profiles["deepseek:deepseek-v4.1-flash"]

    def fenced_audit(_profile, _messages, *, max_tokens):
        return {
            "content": (
                "```json\n"
                '{"verdict":"fail","findings":[{"severity":"medium","category":"missing_evidence",'
                '"claim_ref":"c_fenced","evidence":"Unsubstantiated cutoff","suggested_fix":"Cite FDR",'
                '"anchor":{"kind":"markdown_line","target":"candidate","index":0}}]}\n'
                "```"
            ),
            "usage": {"output_tokens": 45},
        }

    out = run_fast_audit(
        "Summarize DE genes",
        "Gene X upregulated (n=6).",
        author_profile=author,
        reviewer_profile=reviewer,
        author_tokens=400,
        gate_receipt={"passed": True, "tokens_used": 0, "findings": [], "artifacts": []},
        reviewer_fn=fenced_audit,
        short_turn_min_tokens=384,
    )
    assert out["verdict"] == "fail"
    assert out["reviewer_max_tokens"] == 384
    assert out["findings"][0]["anchor"]["index"] == 1


def test_run_review_and_repair_loop_forwards_short_turn_min_tokens():
    from openscidesk.dual_slot.profiles import preset_profiles
    from openscidesk.review.fast_auditor import run_review_and_repair_loop

    profiles = preset_profiles()
    author = profiles["openai:gpt-6.2-sol"]
    reviewer = profiles["deepseek:deepseek-v4.1-flash"]
    seen_max_tokens = []

    def audit(_profile, _messages, *, max_tokens):
        seen_max_tokens.append(max_tokens)
        return {"verdict": "pass", "findings": []}

    out = run_review_and_repair_loop(
        "Analyze assay.csv",
        "Sample mean is 12.4 (n=6).",
        author_profile=author,
        reviewer_profile=reviewer,
        author_tokens=400,
        reviewer_fn=audit,
        short_turn_min_tokens=384,
    )
    assert out["status"] == "verified"
    assert seen_max_tokens == [384]
    assert out["audit"]["reviewer_max_tokens"] == 384


def test_parse_verdict_normalizes_verdict_and_severity_case_and_rejects_unknown():
    from openscidesk.review.fast_auditor import _parse_verdict

    assert _parse_verdict({"verdict": " PASS "}) == ("pass", [])
    verdict, findings = _parse_verdict(
        {
            "verdict": " Fail ",
            "findings": [
                {
                    "severity": " HIGH ",
                    "category": "missing_evidence",
                    "claim_ref": "c_case",
                    "evidence": "Missing effect size.",
                    "suggested_fix": "Add effect size.",
                    "anchor": {"kind": "markdown_line", "target": "candidate", "index": 1},
                }
            ],
        }
    )
    assert verdict == "fail"
    assert findings[0]["severity"] == "high"

    with pytest.raises(ValueError, match="invalid review verdict"):
        _parse_verdict({"verdict": "unknown", "findings": []})
    with pytest.raises(ValueError, match="invalid review finding"):
        _parse_verdict(
            {
                "verdict": "fail",
                "findings": [
                    {
                        "severity": "unknown",
                        "category": "missing_evidence",
                        "claim_ref": "c_bad",
                        "evidence": "Missing effect size.",
                        "suggested_fix": "Add effect size.",
                        "anchor": {"kind": "markdown_line", "target": "candidate", "index": 1},
                    }
                ],
            }
        )


def test_run_fast_audit_avoids_probe_starvation_on_tight_remaining_budget(tmp_path):
    from openscidesk.dual_slot.profiles import preset_profiles
    from openscidesk.review.fast_auditor import run_fast_audit

    (tmp_path / "data.csv").write_text("group,v\na,1\nb,2\n")
    profiles = preset_profiles()
    author = profiles["openai:gpt-6.2-sol"]
    reviewer = profiles["deepseek:deepseek-v4.1-flash"]

    seen_tight = []

    def pass_audit(_profile, _messages, *, max_tokens):
        seen_tight.append(max_tokens)
        return {"verdict": "pass", "findings": []}

    gate_ok = {
        "passed": True,
        "tokens_used": 0,
        "findings": [],
        "artifacts": [{"path": "data.csv", "size": 18, "sha256": "x"}],
    }
    res_278 = run_fast_audit(
        "Summarize data.csv",
        "Group a=1, b=2.",
        author_profile=author,
        reviewer_profile=reviewer,
        author_tokens=400,
        gate_receipt=gate_ok,
        reviewer_fn=pass_audit,
        workspace_dir=tmp_path,
        artifacts=["data.csv"],
        remaining_tokens=278,
        remaining_probes=3,
        short_turn_min_tokens=512,
    )
    assert res_278["verdict"] == "pass"
    assert seen_tight == [278]

    seen_one_probe = []

    def one_probe_audit(_profile, _messages, *, max_tokens):
        seen_one_probe.append(max_tokens)
        return {"verdict": "pass", "findings": []}

    res_340 = run_fast_audit(
        "Summarize data.csv",
        "Group a=1, b=2.",
        author_profile=author,
        reviewer_profile=reviewer,
        author_tokens=400,
        gate_receipt=gate_ok,
        reviewer_fn=one_probe_audit,
        workspace_dir=tmp_path,
        artifacts=["data.csv"],
        remaining_tokens=340,
        remaining_probes=3,
        short_turn_min_tokens=512,
    )
    assert res_340["verdict"] == "pass"
    assert seen_one_probe == [292]


def test_run_fast_audit_normalizes_bare_probe_call_before_verdict(tmp_path):
    from openscidesk.dual_slot.profiles import preset_profiles
    from openscidesk.review.fast_auditor import run_fast_audit

    (tmp_path / "data.csv").write_text("group,v\na,1\nb,2\n")
    profiles = preset_profiles()
    author = profiles["openai:gpt-6.2-sol"]
    reviewer = profiles["deepseek:deepseek-v4.1-flash"]
    calls = []

    def bare_probe_then_pass(_profile, messages, *, max_tokens):
        calls.append(len(messages))
        if len(calls) == 1:
            return {
                "content": '{"name":"inspect_table_slice","arguments":{"rel_path":"data.csv"}}',
                "usage": {"output_tokens": 18},
            }
        return {"content": '{"verdict":"pass","findings":[]}', "usage": {"output_tokens": 10}}

    gate_ok = {
        "passed": True,
        "tokens_used": 0,
        "findings": [],
        "artifacts": [{"path": "data.csv", "size": 18, "sha256": "x"}],
    }
    res = run_fast_audit(
        "Summarize data.csv",
        "Group a=1, b=2.",
        author_profile=author,
        reviewer_profile=reviewer,
        author_tokens=400,
        gate_receipt=gate_ok,
        reviewer_fn=bare_probe_then_pass,
        workspace_dir=tmp_path,
        artifacts=["data.csv"],
        short_turn_min_tokens=512,
    )
    assert res["verdict"] == "pass"
    assert res["probe_calls"] == 1
    assert calls == [2, 4]
