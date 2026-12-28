"""OpenSciDesk release flows through a loopback gateway and the companion CLI."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import subprocess
import sys
import threading
from html.parser import HTMLParser
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlencode, urlsplit
from zipfile import ZipFile

import pytest

from openai4s.config import Config
from openai4s.server import gateway, local_auth
from openai4s.store import get_store
from openai4s.tools.science import ScienceListDatabasesTool, ScienceSearchTool
from openscidesk import __version__ as OSD_VERSION
from tests.test_osd_compute_docs import _citation, _docx
from tests.test_osd_migration_packs import _build_operon_db


class Workbench:
    def __init__(self, cfg, server):
        self.cfg = cfg
        self.server = server
        self.store = get_store(cfg.db_path)
        self.token = local_auth.load_or_mint(cfg.data_dir)

    def request(self, method, path, body=None, *, headers=None):
        if headers is None:
            headers = {"X-OpenAI4S-Token": self.token}
        if body is not None:
            headers = {**headers, "Content-Type": "application/json"}
            body = json.dumps(body).encode()
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    def api(self, method, path, body=None, *, status=200):
        actual, _, payload = self.request(method, "/api/v1/osd" + path, body)
        assert actual == status, payload
        return json.loads(payload)

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "openscidesk", *args],
            env={
                **os.environ,
                "OPENAI4S_DATA_DIR": str(self.cfg.data_dir),
                "OPENAI4S_HOST": "127.0.0.1",
                "OPENAI4S_PORT": str(self.server.server_port),
            },
            capture_output=True,
            text=True,
            timeout=45,
        )


@pytest.fixture
def workbench(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI4S_WEBUI", raising=False)
    monkeypatch.setenv("OPENAI4S_LLM_PROVIDER", "chatgpt")
    monkeypatch.setenv("OPENAI4S_LLM_MODEL", "gpt-6.2-sol")
    cfg = Config(data_dir=tmp_path / "workbench", host="127.0.0.1", port=0, team_mode=False)
    with gateway.build_app_server(cfg) as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        try:
            yield Workbench(cfg, server)
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


class ScriptTags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.scripts.append(dict(attrs).get("src"))


def test_static_workbench_cookie_bootstrap(workbench):
    status, headers, _ = workbench.request(
        "GET", "/?" + urlencode({"token": workbench.token}), headers={}
    )
    assert status == 303
    assert headers["Location"] == "/"
    cookie = SimpleCookie(headers["Set-Cookie"])["os_token"]
    assert cookie["httponly"]
    assert cookie["samesite"] == "Lax"
    assert cookie["max-age"] == "2592000"

    status, _, body = workbench.request("GET", "/", headers={"Cookie": f"os_token={cookie.value}"})
    assert status == 200
    html = body.decode()
    assert "<title>OpenSciDesk</title>" in html
    scripts = ScriptTags()
    scripts.feed(html)
    assert scripts.scripts and all(scripts.scripts)
    assert any(src.startswith("/static/dist/") for src in scripts.scripts)


def test_health_keeps_telemetry_disabled(workbench, monkeypatch):
    monkeypatch.setenv("OPENAI4S_TELEMETRY_ENDPOINT", "https://telemetry.example.invalid")
    health = workbench.api("GET", "/health")
    assert health["telemetry_disabled"] is True
    assert health["cookie_max_age_days"] == 30
    assert health["pubmed_enabled"] is True


def _configure_slots(workbench):
    for name, provider, model, key in [
        ("author", "openai", "gpt-6.2-sol", "test-author-key"),
        ("reviewer", "deepseek", "deepseek-v4.1-flash", "test-review-key"),
    ]:
        payload = workbench.api(
            "POST", "/models/profiles",
            {"id": name, "provider": provider, "model": model, "api_key": key},
        )
        assert payload["profile"]["available"]
        assert "api_key" not in payload["profile"]
    slots = {"author_profile_id": "author", "reviewer_profile_id": "reviewer"}
    same = workbench.api("PUT", "/models/slots", {**slots, "reviewer_profile_id": "author"})
    assert same["reviewer_selection"] == "explicit_same_identity"
    assert same["reviewer_same_identity"] is True
    return workbench.api("PUT", "/models/slots", slots)["slots"]


def test_dual_slot_config_reaches_core_reviewer(workbench):
    slots = _configure_slots(workbench)
    assert slots["review_mode"] == "auto_fix"
    store = workbench.store
    assert store.get_setting("reviewer_model") == "deepseek-v4.1-flash"
    assert store.get_setting("auto_review_enabled") == "1"

    session = store.new_frame(project_id="default", kind="session")
    runner = workbench.server.runner
    state = runner.reviews.ports.state_for(session, "default")
    reviewer = runner.reviews.llm_config(state)
    assert reviewer.provider == "chatgpt"
    assert reviewer.model == "deepseek-v4.1-flash"
    assert reviewer.base_url == "https://api.deepseek.com/v1"
    assert reviewer.api_key == "test-review-key"
    assert reviewer.timeout_s == min(runner.reviews.ports.llm_config_for(state).timeout_s, 45)

    workbench.api("PUT", "/models/slots", {"review_mode": "off", "reviewer_profile_id": ""})
    assert store.get_setting("auto_review_enabled") == "0"
    assert store.get_setting("reviewer_model") == ""
    assert runner.reviews.llm_config(state).model == runner.reviews.ports.llm_config_for(state).model


def test_connector_catalog_and_mcp_registry(workbench):
    catalog = workbench.api("GET", "/connectors/catalog")
    identifiers = {row["id"] for row in catalog["databases"]}
    assert catalog["count"] == len(identifiers) == 62
    assert catalog["enabled_count"] == 21
    assert {"pubmed", "pmc", "crossref", "alphafold", "gtex", "gwas", "reactome"} <= identifiers
    assert set(ScienceSearchTool.parameters["properties"]["database"]["enum"]) == identifiers
    native = ScienceListDatabasesTool().execute(workbench.server.runner, {})
    assert native["count"] == 21
    assert {row["id"] for row in native["databases"]} <= identifiers

    toggled = workbench.api("PUT", "/connectors/preferences", {"id": "pubmed", "enabled": False})
    assert toggled["enabled_count"] == 20
    after_toggle = ScienceListDatabasesTool().execute(workbench.server.runner, {})
    assert "pubmed" not in {row["id"] for row in after_toggle["databases"]}
    reset = workbench.api("PUT", "/connectors/preferences", {"reset": True})
    assert reset["enabled_count"] == 21

    created = workbench.api(
        "POST",
        "/mcp/servers",
        {"name": "E2E Custom Server", "transport": "stdio", "command": "python3", "args": ["-V"]},
        status=201,
    )
    server_id = created["server"]["id"]
    patched = workbench.api("PATCH", f"/mcp/servers/{server_id}", {"enabled": False})
    assert patched["server"]["enabled"] is False
    deleted = workbench.api("DELETE", f"/mcp/servers/{server_id}")
    assert deleted["deleted"] is True
    pubmed = next(row for row in native["databases"] if row["id"] == "pubmed")
    assert pubmed["query_hint"]
    biology = ScienceListDatabasesTool().execute(workbench.server.runner, {"domain": "biology"})
    assert biology["count"] == len(biology["databases"])
    assert "gtex" in {row["id"] for row in biology["databases"]}
    assert all("biology" in row["domains"] for row in biology["databases"])

    presets = workbench.api("GET", "/mcp/presets")["presets"]
    assert "tooluniverse" in {row["id"] for row in presets}
    server = workbench.api("POST", "/mcp/servers", {
        "name": "Example",
        "transport": "streamable_http",
        "url": "https://example.invalid/mcp",
    }, status=201)["server"]
    assert server["name"] == "Example"
    assert server in workbench.api("GET", "/mcp/servers")["servers"]


@pytest.mark.stubbed_backend
def test_native_search_routes_rich_database_and_normalizes_connector_errors(workbench, monkeypatch):
    from openai4s import webtools

    def crossref(url, **options):
        assert urlsplit(url).hostname == "api.crossref.org"
        assert parse_qs(urlsplit(url).query) == {"query": ["cohort design"], "rows": ["1"]}
        assert options["timeout"] == 11
        return {"content": json.dumps({"message": {"items": [
            {"DOI": "10.1234/cohort", "title": ["Cohort design"]}
        ]}}), "truncated": False, "url": url}

    monkeypatch.setattr(webtools, "web_fetch", crossref)
    result = ScienceSearchTool().execute(workbench.server.runner, {
        "database": "crossref", "query": "cohort design", "limit": 1, "timeout": 11,
    })
    assert result["count"] == 1, result
    assert result["results"][0]["id"] == "10.1234/cohort"
    assert ScienceSearchTool().execute(
        workbench.server.runner, {"database": "pmc", "query": " "}
    ) == {"error": "search query must not be empty"}


def test_docx_citation_round_trip_and_science_export(workbench):
    from openscidesk.review.deterministic_gates import run_deterministic_gates

    session = workbench.store.new_frame(project_id="default", kind="session")
    workspace = workbench.server.runner.active_workspace_for(session)
    workspace.mkdir(parents=True, exist_ok=True)
    _docx(
        workspace / "paper.docx",
        '<w:p><w:r><w:t xml:space="preserve">Original </w:t></w:r>'
        + _citation().replace('"citationItems":[]', '"citationItems":[{"id":1}]')
        + "<w:r><w:t>.</w:t></w:r></w:p>",
    )
    source = {"session_id": session, "path": "paper.docx"}
    preview = workbench.api("POST", "/docs/docx/preview-html", source)
    assert 'data-paragraph-index="0"' in preview["html"]
    assert '<span class="osd-citation">[1]</span>' in preview["html"]

    edited = workbench.api("POST", "/docs/docx/edit", {**source, "edits": {"0": "Revised [1]."}})
    assert edited["edited_paragraphs"] == [0]
    inspected = workbench.api(
        "POST", "/docs/docx/inspect", {"session_id": session, "version_id": edited["version_id"]}
    )
    assert inspected["paragraphs"][0]["text"] == "Revised [1]."
    report = run_deterministic_gates("Revised text.", workspace, ["paper.revised.docx"])
    assert report["passed"] and report["docx_checks"][0]["passed"]
    assert report["docx_checks"][0]["parts"][0]["citation_fields"] == 1
    with ZipFile(workspace / "paper.revised.docx") as document:
        xml = document.read("word/document.xml")
        assert b"ZOTERO_IT" in xml and b'EM CSL_CITATION {"citationItems":[{"id":1}]}' in xml

    crate = workbench.api("POST", "/docs/export-rocrate", {"session_id": session})
    assert crate["filename"].endswith(".science.zip")
    status, _, data = workbench.request("GET", crate["download_url"])
    assert status == 200
    assert hashlib.sha256(data).hexdigest() == crate["sha256"]
    with ZipFile(io.BytesIO(data)) as archive:
        assert archive.testzip() is None
        assert json.loads(archive.read("ro-crate-metadata.json"))["@graph"]
        assert json.loads(archive.read("notebook.ipynb"))["nbformat"] == 4
        assert "artifacts/paper.revised.docx" in archive.namelist()


def test_frozen_analysis_plan_and_scientific_style(workbench):
    session = workbench.store.new_frame(project_id="default", kind="session")
    scope = {"project_id": "default", "session_id": session}
    first = workbench.api("POST", "/review/freeze-plan", {
        **scope, "plan": {"outcome": "mean", "n": 2},
    })["record"]
    second = workbench.api("POST", "/review/freeze-plan", {
        **scope, "plan": {"outcome": "mean", "n": 3},
    })["record"]
    plans = workbench.api("GET", "/review/plans?" + urlencode(scope))
    assert plans["verified"] is True
    assert plans["plans"] == [first, second]
    assert plans["head_hash"] == second["plan_hash"]

    lint = workbench.api("POST", "/review/lint-style", {"text": "综上所述，结果如下 🟢"})
    assert lint["passed"] is False
    assert {item["phrase"] for item in lint["violations"]} == {"综上所述", "🟢"}


def test_review_blocks_retraction_and_verifies_repaired_candidate(workbench):
    from openscidesk.dual_slot.routes import load_profiles
    from openscidesk.review.fast_auditor import run_review_and_repair_loop

    _configure_slots(workbench)
    profiles = load_profiles(workbench.store)
    reviewer_candidates = []

    def reviewer(profile, messages, *, max_tokens):
        assert profile.id == "reviewer"
        assert 0 < max_tokens <= 300
        reviewer_candidates.append(json.loads(messages[1]["content"])["candidate_text"])
        return {"verdict": "pass", "findings": []}

    def resolve(kind, ref):
        assert (kind, ref) == ("doi", "10.1234/retracted")
        return {"exists": True, "is_retracted": True}

    def repair(candidate, findings):
        assert "10.1234/retracted" in candidate
        assert {finding["category"] for finding in findings} == {"retracted_citation"}
        return "The observed mean was 3."

    def audit(**options):
        return run_review_and_repair_loop(
            "Summarize the observed mean with its evidence",
            "The observed mean was 3 (10.1234/retracted).",
            author_profile=profiles["author"],
            reviewer_profile=profiles["reviewer"],
            author_tokens=2000,
            reviewer_fn=reviewer,
            citation_resolver=resolve,
            **options,
        )

    blocked = audit(review_mode="review_only")
    assert blocked["status"] == "completed_with_issues"
    assert blocked["reviewer_calls"] == 0
    assert blocked["gate_receipt"]["tokens_used"] == 0
    assert blocked["gate_receipt"]["citation_checks"][0]["status"] == "retracted_citation"

    repaired = audit(repair_fn=repair)
    assert repaired["status"] == "verified"
    assert repaired["repair_rounds"] == 1
    assert repaired["reviewer_calls"] == 1
    assert reviewer_candidates == ["The observed mean was 3."]
    assert repaired["reviewed_candidate_sha256"] == hashlib.sha256(
        b"The observed mean was 3."
    ).hexdigest()


def test_operon_archive_search_domain_packs_and_bionemo(workbench, tmp_path):
    source = tmp_path / "operon-cli.db"
    _build_operon_db(source)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    result = workbench.api("POST", "/migration/import-operon", {"db_path": str(source)})["result"]
    assert result["source_sha256"] == result["source_sha256_after"] == digest
    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest
    assert result["skipped_secret_tables"] == ["user_secrets"]
    assert result["memories_imported"] == 5
    assert result["compaction_slices_imported"] == 1
    assert result["artifacts_imported"] == result["artifact_versions_imported"] == 1
    hits = workbench.api("GET", "/migration/search?" + urlencode({"q": "COMPACTION-SUMMARY-MARKER"}))
    assert hits["results"]
    assert hits["results"][0]["kind"] == "compaction"
    assert "COMPACTION-SUMMARY-MARKER" in hits["results"][0]["snippet"].replace("[", "").replace("]", "")

    listed = workbench.api("GET", "/packs/list")
    assert len(listed["packs"]) == 1
    assert listed["active"]["id"] == "general_science"
    workbench.api("POST", "/packs/custom", {"id": "test_pack", "name_en": "Fixture pack"})
    workbench.api("PUT", "/packs/active", {"pack_id": "test_pack"})
    assert workbench.api("GET", "/packs/list")["active"]["id"] == "test_pack"

    models = workbench.api("GET", "/compute/bionemo/catalog")["models"]
    assert len(models) == 10


def test_product_update_refusal_uses_numeric_http_status(workbench, tmp_path, monkeypatch):
    from openscidesk import product_updates

    monkeypatch.setattr(product_updates, "CONFIG_PATH", tmp_path / "unconfigured-update.json")
    result = workbench.api("POST", "/updates/apply", {}, status=409)
    assert result["status"] == 409
    assert result["update_status"] == "failed"
    assert result["error_code"] == "update_not_available"
    assert result["request_id"]


def test_companion_cli_public_url_and_doctor(workbench, tmp_path):
    _configure_slots(workbench)
    local = workbench.cli("url")
    public = workbench.cli("url", "--public-url", "https://sci.example.org")
    assert local.returncode == public.returncode == 0, (local.stderr, public.stderr)
    local_url, public_url = (urlsplit(result.stdout.strip()) for result in (local, public))
    assert (public_url.scheme, public_url.netloc) == ("https", "sci.example.org")
    assert (public_url.path, public_url.query) == (local_url.path, local_url.query)
    assert parse_qs(public_url.query) == {"token": [workbench.token]}

    invalid = workbench.cli("url", "--public-url", "file:///tmp")
    assert invalid.returncode == 2 and not invalid.stdout
    assert "--public-url" in invalid.stderr

    diagnostic = workbench.cli("doctor", "--json")
    report = json.loads(diagnostic.stdout)
    assert diagnostic.returncode == {"ok": 0, "warn": 1, "fail": 2}[report["status"]]
    assert report["checks"]
    product = report["openscidesk"]
    assert product["product"] == "OpenSciDesk"
    assert product["version"] == OSD_VERSION
    assert product["telemetry_disabled"] is True
    assert product["cookie_max_age_days"] == 30
    assert product["connectors_count"] == 62
    assert product["bionemo_models_count"] == 10
    assert product["domain_packs_count"] == 1
    assert product["dual_slot"]["slots"]["reviewer_profile_id"] == "reviewer"
    assert product["dual_slot"]["anti_self_review"]["ok"] is True
    assert "test-review-key" not in diagnostic.stdout

    fresh = workbench.cli("doctor", "--json", "--data-dir", str(tmp_path / "fresh"), "--osd-only")
    assert fresh.returncode == 0, fresh.stderr
    fresh_report = json.loads(fresh.stdout)
    assert fresh_report["openscidesk"]["dual_slot"]["slots"]["reviewer_profile_id"] == ""

    source = tmp_path / "operon-cli.db"
    _build_operon_db(source)
    imported = workbench.cli(
        "import-claude-science", "--db", str(source), "--data-dir", str(tmp_path / "imported"), "--json"
    )
    assert imported.returncode == 0, imported.stderr
    assert json.loads(imported.stdout)["memories_imported"] == 5


def test_trusted_proxy_origin_admits_preserved_public_host_and_blocks_unknown_host(tmp_path):
    cfg = Config(
        data_dir=tmp_path / "proxy-wb",
        host="127.0.0.1",
        port=0,
        team_mode=False,
        trusted_proxy_origins=("https://sci.example.org",),
    )
    with gateway.build_app_server(cfg) as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        try:
            wb = Workbench(cfg, server)
            # Unknown forged Host is still blocked with 403
            status, _, raw = wb.request("GET", "/", headers={"Host": "evil.example.org"})
            assert status == 403
            assert json.loads(raw)["error"] == "host not allowed"

            # Preserved public Host from Cloudflare Tunnel / Nginx succeeds
            status, headers, _ = wb.request(
                "GET",
                "/?" + urlencode({"token": wb.token}),
                headers={"Host": "sci.example.org"},
            )
            assert status == 303
            cookie = SimpleCookie(headers["Set-Cookie"])["os_token"].value

            status, _, html = wb.request(
                "GET",
                "/",
                headers={"Host": "sci.example.org", "Cookie": f"os_token={cookie}"},
            )
            assert status == 200
            assert b"<title>OpenSciDesk</title>" in html

            status, _, payload = wb.request(
                "PUT",
                "/api/v1/osd/packs/active",
                {"pack_id": "general_science"},
                headers={
                    "Host": "sci.example.org",
                    "Origin": "https://sci.example.org",
                    "Cookie": f"os_token={cookie}",
                },
            )
            assert status == 200, payload
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_v12_science_workbench_flow(workbench):
    pd = pytest.importorskip("pandas")
    pytest.importorskip("openpyxl")
    from pathlib import Path
    from openai4s.host_dispatch import build_dispatcher

    project_id = workbench.store.create_project(name="v12 Flow")["project_id"]
    session_id = workbench.store.new_frame(project_id=project_id, kind="session")
    workspace = Path(workbench.server.runner.active_workspace_for(session_id))
    workspace.mkdir(parents=True, exist_ok=True)

    with pd.ExcelWriter(workspace / "plate.xlsx", engine="openpyxl") as writer:
        pd.DataFrame([{"metric": "QC", "value": 1}]).to_excel(
            writer, sheet_name="Summary", index=False
        )
        pd.DataFrame(
            [
                {
                    "well": "A1",
                    "type": "standard",
                    "sample": "S1",
                    "conc": 0.0,
                    "od": 0.05,
                },
                {
                    "well": "A2",
                    "type": "standard",
                    "sample": "S2",
                    "conc": 10.0,
                    "od": 0.85,
                },
                {
                    "well": "B1",
                    "type": "sample",
                    "sample": "UNK1",
                    "conc": None,
                    "od": 0.45,
                },
            ]
        ).to_excel(writer, sheet_name="ELISA", index=False)

    (workspace / "paired.csv").write_text(
        "subject,arm,score\ns1,pre,1.0\ns1,post,2.0\ns2,pre,1.2\ns2,post,2.4\n",
        encoding="utf-8",
    )
    (workspace / "ligand.sdf").write_text(
        "\n  OpenSciDesk\n\n  2  1  0  0  0  0            999 V2000\n"
        "    0.0000    0.0000    0.0000 C   0  0  0  0  0  0  0  0  0  0  0  0\n"
        "    1.2000    0.0000    0.0000 O   0  0  0  0  0  0  0  0  0  0  0  0\n"
        "  1  2  2  0  0  0  0\nM  END\n$$$$\n",
        encoding="utf-8",
    )

    dispatcher = build_dispatcher(
        workbench.cfg, frame_id=session_id, workspace=workspace
    )
    frozen = dispatcher(
        "osd_freeze_analysis_plan",
        [{"plan": {"hypothesis": "Treatment alters biomarker", "endpoints": ["EC50"]}}],
    )
    assert frozen["record"]["plan_hash"]
    written = dispatcher(
        "osd_memory_write",
        [
            {
                "scope": "project",
                "body": "Use EC50 for biomarker curve readout.",
                "evidence_tier": "observed",
                "evidence_refs": ["file:paired.csv"],
            }
        ],
    )
    assert written["memory"]["id"]
    found = dispatcher("osd_memory_search", [{"query": "biomarker"}])
    assert any("EC50" in row["body"] for row in found["memories"])
    sanity = dispatcher(
        "stat_sanity",
        [
            {
                "path": "paired.csv",
                "check_type": "paired_design",
                "spec": {
                    "subject_column": "subject",
                    "group_column": "arm",
                    "independent": True,
                },
            }
        ],
    )
    assert sanity["findings"]

    meta = workbench.api(
        "GET",
        "/preview/table-meta?" + urlencode({"session_id": session_id, "path": "plate.xlsx"}),
    )
    assert len(meta["sheets"]) == 2
    sheet = workbench.api(
        "GET",
        "/preview/table?"
        + urlencode({"session_id": session_id, "path": "plate.xlsx", "sheet": "ELISA"}),
    )
    assert sheet["sheet_name"] == "ELISA" and sheet["rows"]
    assert sheet["plate"]["standard_curve"]["monotonicity"] == "increasing"
    chem = workbench.api(
        "GET",
        "/preview/chemistry?"
        + urlencode({"session_id": session_id, "path": "ligand.sdf"}),
    )
    assert chem["ok"] and "<svg" in chem["records"][0]["svg"]

    aside = workbench.api(
        "POST",
        "/aside/threads",
        {"session_id": session_id, "anchor_key": "fig-1", "title": "Check plate"},
    )
    assert aside["thread"]["aside_id"]

    latest = workbench.api(
        "GET", "/review/session-latest?" + urlencode({"session_id": session_id})
    )
    assert "status" in latest

    exported = workbench.api(
        "POST",
        "/docs/export-rocrate",
        {
            "session_id": session_id,
            "project_id": project_id,
            "include": {
                "notebook": True,
                "artifacts": False,
                "provenance": True,
                "frozen_plan": True,
                "review_receipt": False,
                "aside": True,
            },
        },
    )
    with ZipFile(workspace / exported["path"]) as archive:
        names = set(archive.namelist())
    assert {
        "REPORT.md",
        "notebook.ipynb",
        "FROZEN_PLAN.json",
        "PROVENANCE.json",
        "ASIDE.json",
        "ro-crate-metadata.json",
    } <= names
    assert "REVIEW_RECEIPT.json" not in names


def test_provider_batch_can_be_retried_through_the_settings_api(workbench):
    endpoint = "/api/v1/model-profiles/batch"
    selection = {
        "provider": "chatgpt",
        "base_url": "https://models.example.test/v1",
        "name_prefix": "Lab service",
        "api_key": "fixture-batch-key",
        "models": ["lab-small", "lab-large"],
    }
    for created, skipped in [(2, 0), (0, 2)]:
        status, _, payload = workbench.request("POST", endpoint, selection)
        assert status == 201
        result = json.loads(payload)
        assert result["created_count"] == created
        assert result["skipped_count"] == skipped
        assert selection["api_key"].encode() not in payload
    status, _, payload = workbench.request("POST", endpoint, {**selection, "models": []})
    assert status == 400


def test_product_settings_check_local_update_status_without_applying(workbench, tmp_path, monkeypatch):
    from openscidesk import __version__, product_updates

    monkeypatch.setattr(product_updates, "CONFIG_PATH", tmp_path / "no-release-source.json")
    status, _, body = workbench.request("GET", "/api/v1/osd/updates/status")
    assert status == 200
    result = json.loads(body)
    assert result["running_version"] == __version__
    assert result["status"] == "unconfigured"
    assert not result["can_apply"]
    status, _, _ = workbench.request("POST", "/api/v1/osd/updates/apply", {})
    assert status == 409
