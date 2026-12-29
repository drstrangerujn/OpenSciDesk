"""Regression tests for the 2026-12-29 Wave 1 P2 security/integrity and Wave 3 L3/B1-a fixes."""

from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s.config import Config, LLMConfig
from openai4s.host.bash import redact_shell_text
from openai4s.host.endpoints import EndpointService, probe_ready
from openai4s.server import gateway as g
from openai4s.server import local_auth
from openai4s.store import Store
from openai4s.tools.contexts import ControlToolContext
from openai4s.tools.science import ScienceSearchTool
from openai4s import webtools
from openscidesk import env_doctor
from openscidesk.migration.evidence_memory import EvidenceMemory


def test_l3_legacy_memories_survive_when_knowledge_db_exists(tmp_path: Path):
    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="k", model="deepseek-chat"),
    )
    runner = g.SessionRunner(
        cfg, SimpleNamespace(emitter=lambda _f: lambda _e: None), start_idle_sweeper=False
    )
    try:
        runner.store.set_setting("memory_enabled", "1")
        pid = runner.store.create_project(name="P")["project_id"]
        runner.store.add_memory(content="LEGACY-UNIQUE", project_id=pid, block="general")
        runner.store.add_memory(content="DUP-BODY", project_id=pid, block="general")
        EvidenceMemory(tmp_path).add_memory(
            project_id=pid, body="DUP-BODY", evidence_tier="observed"
        )
        sid = runner.create_session(pid)
        st = runner._state(sid, pid)
        runner._seed_messages(st)
        sys_txt = st.messages[0]["content"]
        assert "LEGACY-UNIQUE" in sys_txt
        assert "DUP-BODY" not in sys_txt
    finally:
        runner.close()


def test_b1a_gzip_eligible_caps_at_static_stream_bytes():
    assert g._gzip_eligible("app.js", g._STATIC_STREAM_BYTES) is True
    assert g._gzip_eligible("main.js", g._STATIC_STREAM_BYTES + 1) is False
    assert g._gzip_eligible("tiny.js", g._GZIP_MIN_BYTES) is False


def test_bash_credential_redaction_covers_underscore_tokens():
    for tok in (
        "ghp_1234567890abcdef",
        "github_pat_1234567890abcdef",
        "hf_1234567890abcdef",
        "sk-1234567890abcdef",
    ):
        out = redact_shell_text(f"curl -H {tok} https://example.com")
        assert tok not in out


def test_local_auth_handles_non_ascii_without_crashing(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OPENSCIDESK_PASSWORD", "密码-secret")
    assert local_auth.matches("令牌", "secret") is False
    assert local_auth.matches("令牌", "令牌") is True
    assert local_auth.verify_local_password(tmp_path, "密码-secret") is True
    assert local_auth.verify_local_password(tmp_path, "wrong-密码") is False


def test_webtools_blocks_off_and_cgnat(monkeypatch):
    monkeypatch.setenv("OPENAI4S_ALLOW_NETWORK", "off")
    assert webtools.network_allowed() is False
    monkeypatch.setenv("OPENAI4S_ALLOW_NETWORK", "OFF")
    assert webtools.network_allowed() is False
    monkeypatch.setenv("OPENAI4S_ALLOW_NETWORK", "1")
    assert webtools.network_allowed() is True
    assert webtools._host_is_private("100.64.0.1") is True
    assert webtools._host_is_private("100.127.255.254") is True


def test_governance_quota_rejects_non_finite_and_negative(tmp_path: Path):
    store = Store(tmp_path / "openai4s.db")
    try:
        store.create_project(name="P", project_id="p1")
        for bad in (math.inf, -math.inf, math.nan, -1.0):
            with pytest.raises(ValueError):
                store.governance.set_quota(
                    scope="project",
                    scope_id="p1",
                    kind="llm_input_tokens",
                    limit_amount=bad,
                    window="day",
                )
        # Connection must not be left in an open failed transaction.
        store.governance.set_quota(
            scope="project",
            scope_id="p1",
            kind="llm_input_tokens",
            limit_amount=10.0,
            window="day",
        )
    finally:
        store.close()


def test_project_deletion_cascades_members_invites_and_quotas(tmp_path: Path):
    store = Store(tmp_path / "openai4s.db")
    try:
        store.create_project(name="P", project_id="p1")
        user = store.team.create_user(username="alice", password="pw-long-enough-123", role="member")
        uid = user["id"]
        store._conn.execute(
            "INSERT INTO project_members(project_id, user_id, role) VALUES(?,?,?)",
            ("p1", uid, "member"),
        )
        store._conn.execute(
            "INSERT INTO invites(token_hash, project_id, created_by, expires_at) "
            "VALUES(?,?,?,?)",
            ("th", "p1", uid, 9999999999999),
        )
        store.governance.set_quota(
            scope="project", scope_id="p1", kind="llm_input_tokens", limit_amount=5.0, window="day"
        )
        store._conn.commit()
        store.delete_project("p1")
        assert store._conn.execute("SELECT COUNT(*) FROM project_members WHERE project_id='p1'").fetchone()[0] == 0
        assert store._conn.execute("SELECT COUNT(*) FROM invites WHERE project_id='p1'").fetchone()[0] == 0
        assert store._conn.execute("SELECT COUNT(*) FROM quotas WHERE scope='project' AND scope_id='p1'").fetchone()[0] == 0
    finally:
        store.close()


def test_create_auth_session_purges_expired_rows(tmp_path: Path):
    store = Store(tmp_path / "openai4s.db")
    try:
        user = store.team.create_user(username="bob", password="pw-long-enough-123", role="member")
        uid = user["id"]
        store._conn.execute(
            "INSERT INTO auth_sessions(token_hash, user_id, created_at, expires_at, last_seen_at) "
            "VALUES(?,?,?,?,?)",
            ("expired-hash", uid, 1, 2, 1),
        )
        store._conn.commit()
        store.team.create_auth_session(uid)
        rows = store._conn.execute(
            "SELECT token_hash FROM auth_sessions WHERE token_hash='expired-hash'"
        ).fetchall()
        assert rows == []
    finally:
        store.close()


def test_bash_allow_glob_blocks_shell_metacharacters(tmp_path: Path):
    store = Store(tmp_path / "openai4s.db")
    try:
        store.create_project(name="P", project_id="p1")
        store.set_permission_rule(
            scope="global", scope_id="", tool="bash", pattern="pytest*", decision="allow"
        )
        assert store.resolve_permission(tool="bash", pattern_input="pytest -q") == "allow"
        for dangerous in ("pytest -q; id", "pytest | cat /etc/passwd", "pytest $(whoami)", "pytest > /tmp/x"):
            assert store.resolve_permission(tool="bash", pattern_input=dangerous) != "allow"
    finally:
        store.close()


def test_endpoint_dispatch_strips_agent_supplied_port(tmp_path: Path):
    from openai4s.host_dispatch import HostDispatcher

    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = Config(host="127.0.0.1", port=0, data_dir=tmp_path)
    store = Store(tmp_path / "openai4s.db")
    try:
        store.create_project(name="P", project_id="default")
        fid = store.new_frame(project_id="default", kind="turn", status="ready")
        disp = HostDispatcher(cfg=cfg, frame_id=fid, workspace=ws)
        res = disp._m_endpoints_register({"name": "svc", "url": "http://127.0.0.1:22", "port": 22})
        assert res["port"] != 22
        assert disp._tool_context.store is disp.store
    finally:
        store.close()


def test_endpoint_probe_does_not_follow_redirects(monkeypatch):
    import urllib.request

    assert probe_ready("http://127.0.0.1:1", "/health", timeout=0.05, own_port=99999) is False
    seen_handlers = []

    class _DummyOpener:
        def open(self, *_a, **_kw):
            raise OSError("stop")

    def capture_build(*handlers):
        seen_handlers.extend(handlers)
        return _DummyOpener()

    monkeypatch.setattr(urllib.request, "build_opener", capture_build)
    assert probe_ready("http://127.0.0.1:8000", "/health", own_port=8000) is False
    assert any(getattr(h, "redirect_request", None) is not None for h in seen_handlers)


def test_science_search_honors_disabled_connector_via_context_store(tmp_path: Path):
    from openscidesk.connectors.state import ConnectorPreferences

    store = Store(tmp_path / "openai4s.db")
    try:
        ConnectorPreferences(store).set_enabled("pubmed", False)
        ctx = SimpleNamespace(store=store, stage10_enabled=lambda: True)
        res = ScienceSearchTool().execute(ctx, {"database": "pubmed", "query": "cancer"})
        assert "disabled" in res.get("error", "").lower()
    finally:
        store.close()


def test_env_doctor_pubmed_and_http_error_context(tmp_path: Path):
    from openscidesk.connectors.state import ConnectorPreferences

    store = Store(tmp_path / "openai4s.db")
    try:
        assert env_doctor._pubmed_ready(store) is False
        ConnectorPreferences(store).set_enabled("pubmed", True)
        assert env_doctor._pubmed_ready(store) is True
        ConnectorPreferences(store).set_enabled("pubmed", False)
        assert env_doctor._pubmed_ready(store) is False
        specs = {name: pat for name, pat, _meta in env_doctor._error_specs()}
        assert specs["auth_401"].search("processed 401 genes") is None
        assert specs["auth_401"].search("HTTP 401 Unauthorized") is not None
        assert specs["rate_limit_429"].search("sample 429 completed") is None
        assert specs["rate_limit_429"].search("HTTP 429 Too Many Requests") is not None
        assert specs["forbidden_403"].search("row 403 invalid") is None
        assert specs["forbidden_403"].search("HTTP 403 Forbidden") is not None
    finally:
        store.close()
