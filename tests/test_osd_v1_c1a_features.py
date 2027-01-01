"""Tests for OpenSciDesk v1.0 Cutover Lane C1-A.

Covers:
1. Zero-openai4s ChatGPT-plan auth + /v2/auth/chatgpt-plan lifecycle routes.
2. ChatGPT-plan catalog security (no redirects, 1 MiB cap, token-leak guard, 30s cache)
   and MultiProviderLlm + resolve_provider_setup wiring.
3. GET /v2/providers (redaction, presets, effort/speed metadata) & POST /v2/providers/probe
   across Anthropic, OpenAI, Gemini, and ChatGPT-plan via mocked EgressPort.
4. Reasoning effort, thinking, and speed toggles across all 5 provider kinds,
   TurnCreate/settings fallback, and AutoStart hidden/rejected auto_* settings.
5. Missing /v2 routes (memories PATCH/DELETE, sessions/{sid}/turns, sessions/{sid}/auto),
   off-loop Stage 1 review + missing severity/quote fallback, structured UserMsg.attachments,
   and uvicorn timeout_graceful_shutdown=5.
"""

from __future__ import annotations

import ast
import asyncio
import json
import threading
import time
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from openscidesk import chatgpt_plan_auth as plan_auth
from openscidesk.api import app as api_app
from openscidesk.api.security import SecurityConfig
from openscidesk.runtime.egress import EgressClient
from openscidesk.runtime.llm import chatgpt_plan as plan_mod
from openscidesk.runtime.llm.client import MultiProviderLlm
from openscidesk.runtime.llm.discovery import probe_provider_models
from openscidesk.runtime.llm.providers import (
    build_anthropic_request,
    build_gemini_request,
    build_provider_request,
)
from openscidesk.runtime.ports import (
    EFFORT_LEVELS,
    SPEED_TIERS,
    HttpReply,
    LlmEvent,
    LlmRequest,
    Price,
    Runtime,
)
from openscidesk.store import StoreDB
from openscidesk.v1_app import build_v1_app, resolve_provider_setup

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_sec() -> SecurityConfig:
    sec = SecurityConfig()
    sec.bind_server(host="127.0.0.1", port=8765)
    return sec


def _make_client(app: Any) -> TestClient:
    return TestClient(app, base_url="http://127.0.0.1:8765")


def _auth_headers(sec: SecurityConfig, *, mutate: bool = False) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {sec.auth_token}"}
    if mutate:
        headers["X-OSD"] = "1"
    return headers


class _FakeEgress:
    """In-memory EgressPort mock for zero-network discovery & catalog tests."""

    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    async def fetch(
        self,
        method: str,
        url: str,
        *,
        purpose: str,
        headers: Mapping[str, str] = {},
        body: bytes = b"",
        max_bytes: int = 20_000_000,
        timeout_s: float = 30,
        project_id: str = "",
    ) -> HttpReply:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "purpose": purpose,
                "headers": dict(headers),
                "max_bytes": max_bytes,
                "timeout_s": timeout_s,
            }
        )
        return self._handler(method, url, headers)

    def allowed(self, project_id: str, host: str, method: str) -> bool:
        return True

    def proxy_url(self, sandbox_id: str) -> str:
        return ""


class _RecordingLlm:
    """LlmPort spy capturing every LlmRequest sent by TurnLoop / AutoMode."""

    def __init__(self, reply_text: str = "Done.") -> None:
        self.requests: list[LlmRequest] = []
        self.reply_text = reply_text

    async def stream(self, req: LlmRequest) -> AsyncIterator[LlmEvent]:
        self.requests.append(req)
        yield LlmEvent(kind="text", text=self.reply_text)
        yield LlmEvent(kind="end", usage=(12, 6, 0), stop="end")

    async def json(
        self, req: LlmRequest, schema: Mapping[str, Any]
    ) -> tuple[bytes, LlmEvent]:
        self.requests.append(req)
        return b"{}", LlmEvent(kind="end", usage=(10, 4, 0), stop="end")

    def count(self, req: LlmRequest) -> int:
        return 32

    def price(self, model: str) -> Price | None:
        return Price(1_000_000, 3_000_000, 100_000)

    async def models(self, provider: str) -> list[str]:
        return ["stub-model"]


# ---------------------------------------------------------------------------
# 1. Zero-openai4s ChatGPT-plan auth + /v2/auth/chatgpt-plan routes
# ---------------------------------------------------------------------------


def test_chatgpt_plan_auth_zero_openai4s_and_owner_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth_path = REPO_ROOT / "openscidesk" / "chatgpt_plan_auth.py"
    tree = ast.parse(auth_path.read_text("utf-8"), filename=str(auth_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("openai4s")
        elif isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("openai4s")

    monkeypatch.setenv("OPENSCIDESK_HOST", "127.0.0.1")
    monkeypatch.delenv("OPENSCIDESK_TEAM_MODE", raising=False)
    plan_auth._require_owner_installation()

    monkeypatch.setenv("OPENSCIDESK_HOST", "0.0.0.0")
    with pytest.raises(plan_auth.PlanAuthError) as exc_info:
        plan_auth._require_owner_installation()
    assert exc_info.value.code == "unsupported_installation"

    monkeypatch.setenv("OPENSCIDESK_HOST", "127.0.0.1")
    monkeypatch.setenv("OPENSCIDESK_TEAM_MODE", "true")
    with pytest.raises(plan_auth.PlanAuthError) as exc_team:
        plan_auth._require_owner_installation()
    assert exc_team.value.code == "unsupported_installation"


def test_chatgpt_plan_v2_routes_full_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan_mod.clear_plan_catalog()
    data_dir = tmp_path / "data"
    ws_dir = tmp_path / "ws"
    sec = _make_sec()
    connected = {"value": False, "activated": False}
    plan_tok = "tok-" + "chatgpt-" + "plan-" + "0123456789abcdef"

    def _fake_plan_status(_dd: Path) -> dict[str, Any]:
        if connected["value"]:
            return {
                "available": True,
                "requires_authorization": False,
                "status": "connected",
                "account_id": "account-abcdef012345",
                "accounts": [{"id": "account-abcdef012345", "status": "connected"}],
            }
        return {
            "available": False,
            "requires_authorization": True,
            "status": "authorization_required",
            "account_id": None,
            "accounts": [],
        }

    def _fake_token(_dd: Path) -> str:
        return plan_tok if connected["value"] else ""

    def _fake_start(_dd: Path, **kwargs: Any) -> dict[str, Any]:
        return {
            "attempt_id": "att_123",
            "mode": kwargs.get("mode", "loopback"),
            "state": "pending",
            "start_url": "http://127.0.0.1:43210/start/xyz",
            "authorization_url": "https://auth.openai.com/api/accounts/authorize?state=s",
            "redirect_uri": "http://127.0.0.1:43210/auth/callback",
            "expires_in": 300,
        }

    def _fake_login_status(_dd: Path) -> dict[str, Any]:
        return {
            "active": False,
            "attempt_id": "att_123",
            "mode": "loopback",
            "state": "completed" if connected["value"] else "pending",
            "error": None,
            "account_id": "account-abcdef012345" if connected["value"] else None,
        }

    def _fake_claim(_dd: Path) -> bool:
        if connected["value"] and not connected["activated"]:
            connected["activated"] = True
            return True
        return False

    def _fake_complete(_dd: Path, *, attempt_id: str, callback_url: str) -> dict[str, Any]:
        assert attempt_id == "att_123"
        assert "code=" in callback_url
        connected["value"] = True
        connected["activated"] = True
        return _fake_plan_status(_dd)

    def _fake_cancel() -> dict[str, Any]:
        return {
            "active": False,
            "attempt_id": "att_123",
            "mode": "loopback",
            "state": "cancelled",
            "error": None,
            "account_id": None,
        }

    def _fake_disconnect(_dd: Path, *, account: str | None = None) -> dict[str, Any]:
        connected["value"] = False
        connected["activated"] = False
        return {**_fake_plan_status(_dd), "revocation_confirmed": True}

    monkeypatch.setattr(plan_auth, "plan_status", _fake_plan_status)
    monkeypatch.setattr(plan_auth, "plan_access_token", _fake_token)
    monkeypatch.setattr(plan_auth, "start_web_login", _fake_start)
    monkeypatch.setattr(plan_auth, "web_login_status", _fake_login_status)
    monkeypatch.setattr(plan_auth, "claim_web_login_activation", _fake_claim)
    monkeypatch.setattr(plan_auth, "complete_web_login", _fake_complete)
    monkeypatch.setattr(plan_auth, "cancel_web_login", _fake_cancel)
    monkeypatch.setattr(plan_auth, "disconnect_plan", _fake_disconnect)

    catalog_payload = {
        "models": [
            {
                "slug": "gpt-5.4",
                "display_name": "GPT-5.4",
                "visibility": "list",
                "priority": 1,
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [
                    {"effort": "low", "description": "Fast"},
                    {"effort": "high", "description": "Deep"},
                ],
                "service_tiers": [{"id": "priority", "name": "Priority", "description": "Fast"}],
            },
            {
                "slug": f"bad-{plan_tok}",
                "display_name": "Leaked",
                "visibility": "list",
                "priority": 2,
            },
        ]
    }
    fake_egress = _FakeEgress(
        lambda _m, _u, _h: HttpReply(
            status=200,
            headers={"content-type": "application/json"},
            body=json.dumps(catalog_payload).encode("utf-8"),
            url="https://api.openai.com/v1/models",
        )
    )

    app = build_v1_app(data_dir=data_dir, workspace=ws_dir, security=sec)
    app.state.chatgpt_plan_ops._egress = fake_egress

    with _make_client(app) as client:
        # Initially login_required
        r0 = client.get("/v2/auth/chatgpt-plan", headers=_auth_headers(sec))
        assert r0.status_code == 200
        d0 = r0.json()
        assert d0["state"] == "login_required"
        assert d0["available"] is False
        assert d0["models"] == []
        assert d0["message"]

        # Start login
        r_start = client.post(
            "/v2/auth/chatgpt-plan/login/start",
            headers=_auth_headers(sec, mutate=True),
            json={"mode": "manual"},
        )
        assert r_start.status_code == 200
        assert r_start.json()["attempt_id"] == "att_123"
        assert r_start.json()["mode"] == "manual"

        # Cancel login
        r_cancel = client.post(
            "/v2/auth/chatgpt-plan/login/cancel",
            headers=_auth_headers(sec, mutate=True),
        )
        assert r_cancel.status_code == 200
        assert r_cancel.json()["state"] == "cancelled"

        # Simulate loopback completion triggering reload_providers on login/status
        connected["value"] = True
        connected["activated"] = False
        r_st = client.get(
            "/v2/auth/chatgpt-plan/login/status",
            headers=_auth_headers(sec),
        )
        assert r_st.status_code == 200
        assert r_st.json()["state"] == "completed"
        assert r_st.json()["reloaded"] is True
        assert "chatgpt_plan" in app.state.runtime.llm._providers

        # Complete endpoint also reloads providers
        connected["value"] = False
        r_comp = client.post(
            "/v2/auth/chatgpt-plan/login/complete",
            headers=_auth_headers(sec, mutate=True),
            json={
                "attempt_id": "att_123",
                "callback_url": "http://127.0.0.1:1455/auth/callback?code=abc&state=xyz",
            },
        )
        assert r_comp.status_code == 200
        assert r_comp.json()["status"] == "connected"

        # Status now returns catalog models (and token-leaking slug was stripped)
        r_conn = client.get("/v2/auth/chatgpt-plan", headers=_auth_headers(sec))
        assert r_conn.status_code == 200
        dc = r_conn.json()
        assert dc["state"] == "connected"
        assert dc["available"] is True
        assert dc["account_id"] == "account-abcdef012345"
        assert len(dc["models"]) == 1
        assert dc["models"][0]["slug"] == "gpt-5.4"
        assert dc["models"][0]["default_reasoning_level"] == "medium"
        assert dc["models"][0]["supported_reasoning_levels"][0]["effort"] == "low"
        assert dc["models"][0]["service_tiers"][0]["id"] == "priority"
        assert plan_tok not in json.dumps(dc)

        # Disconnect clears catalog & unregisters chatgpt_plan provider
        r_disc = client.post(
            "/v2/auth/chatgpt-plan/disconnect",
            headers=_auth_headers(sec, mutate=True),
        )
        assert r_disc.status_code == 200
        assert r_disc.json()["revocation_confirmed"] is True
        assert "chatgpt_plan" not in app.state.runtime.llm._providers


def test_chatgpt_plan_catalog_guards_and_cache() -> None:
    plan_mod.clear_plan_catalog()
    tok = "tok-" + "guard-" + "9988776655443322"

    # 1. Redirect is refused -> catalog_unavailable
    redir_egress = _FakeEgress(
        lambda _m, _u, _h: HttpReply(
            status=302, headers={"location": "https://evil.example/"}, body=b"", url=plan_mod.PLAN_BASE
        )
    )
    with pytest.raises(plan_mod.PlanAccessError) as exc_redir:
        asyncio.run(plan_mod.plan_catalog_full_async(tok, egress=redir_egress))
    assert exc_redir.value.state == "catalog_unavailable"

    # 2. 401 -> reauthorization_required (not cached)
    unauth_egress = _FakeEgress(
        lambda _m, _u, _h: HttpReply(status=401, headers={}, body=b"{}", url=plan_mod.PLAN_BASE)
    )
    with pytest.raises(plan_mod.PlanAccessError) as exc_401:
        asyncio.run(plan_mod.plan_catalog_full_async(tok, egress=unauth_egress))
    assert exc_401.value.state == "reauthorization_required"

    # 3. > 1 MiB response rejected
    huge_egress = _FakeEgress(
        lambda _m, _u, _h: HttpReply(
            status=200, headers={}, body=b"x" * (1024 * 1024 + 5), url=plan_mod.PLAN_BASE
        )
    )
    with pytest.raises(plan_mod.PlanAccessError) as exc_big:
        asyncio.run(plan_mod.plan_catalog_full_async(tok, egress=huge_egress))
    assert exc_big.value.state == "catalog_unavailable"

    # 4. 30s in-memory cache keyed by SHA-256 hits network only once
    ok_egress = _FakeEgress(
        lambda _m, _u, _h: HttpReply(
            status=200,
            headers={},
            body=json.dumps(
                {
                    "models": [
                        {
                            "slug": "gpt-5.4",
                            "display_name": "GPT-5.4",
                            "visibility": "list",
                            "priority": 1,
                        }
                    ]
                }
            ).encode("utf-8"),
            url=plan_mod.PLAN_BASE,
        )
    )
    p1, _m1 = asyncio.run(plan_mod.plan_catalog_full_async(tok, egress=ok_egress))
    p2, _m2 = asyncio.run(plan_mod.plan_catalog_full_async(tok, egress=ok_egress))
    assert p1 == (("gpt-5.4", "GPT-5.4"),)
    assert p2 == p1
    assert len(ok_egress.calls) == 1
    assert tok not in plan_mod._catalog_cache


# ---------------------------------------------------------------------------
# 2. chatgpt_plan routing in MultiProviderLlm & resolve_provider_setup
# ---------------------------------------------------------------------------


def test_chatgpt_plan_routing_and_resolve_provider_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan_mod.clear_plan_catalog()
    live_tok = "tok-" + "live-" + "1122334455667788"
    monkeypatch.setattr(
        plan_auth,
        "plan_status",
        lambda _dd: {"status": "connected", "account_id": "account-111122223333"},
    )
    monkeypatch.setattr(plan_auth, "plan_access_token", lambda _dd: live_tok)
    monkeypatch.setattr(
        plan_mod,
        "plan_catalog",
        lambda t, refresh=False: (("gpt-5.4", "GPT-5.4"),),
    )

    store = StoreDB(tmp_path / "osd.db")
    try:
        setup = resolve_provider_setup(store=store, environ={}, data_dir=tmp_path)
        assert "chatgpt_plan" in setup.providers
        pcfg = setup.providers["chatgpt_plan"]
        assert pcfg.kind == "chatgpt_plan"
        assert pcfg.base_url == plan_mod.PLAN_BASE
        assert pcfg.data_dir == tmp_path
        assert pcfg.api_key == ""
    finally:
        store.close()

    # Stream transport capturing built request
    seen: list[dict[str, Any]] = []

    class _FakeStreamTransport:
        async def stream_bytes(
            self,
            method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes,
            timeout_s: float,
        ) -> AsyncIterator[bytes]:
            seen.append({"url": url, "headers": dict(headers), "body": json.loads(body)})
            yield (
                b'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
                b'data: {"type":"response.completed","response":{"usage":{"input_tokens":5,"output_tokens":2}}}\n\n'
            )

    llm = MultiProviderLlm(
        _FakeStreamTransport(),
        {"chatgpt_plan": pcfg},
        default_provider="chatgpt_plan",
    )

    async def _run() -> list[LlmEvent]:
        out: list[LlmEvent] = []
        async for ev in llm.stream(
            LlmRequest(
                model="chatgpt_plan/gpt-5.4",
                system="sys",
                messages=[{"role": "user", "content": "hi"}],
                max_output_tokens=256,
                effort="high",
                speed="fast",
            )
        ):
            out.append(ev)
        return out

    events = asyncio.run(_run())
    assert any(ev.kind == "text" and ev.text == "ok" for ev in events)
    assert seen[0]["url"] == "https://api.openai.com/v1/responses"
    assert seen[0]["headers"]["authorization"] == f"Bearer {live_tok}"
    assert seen[0]["body"]["reasoning"] == {"effort": "high"}
    assert seen[0]["body"]["service_tier"] == "priority"

    # Unavailable model fails closed with PlanAccessError("model_unavailable")
    async def _run_bad() -> None:
        async for _ in llm.stream(
            LlmRequest(
                model="chatgpt_plan/not-in-plan",
                system="sys",
                messages=[{"role": "user", "content": "hi"}],
                max_output_tokens=256,
            )
        ):
            pass

    with pytest.raises(plan_mod.PlanAccessError) as exc_bad:
        asyncio.run(_run_bad())
    assert exc_bad.value.state == "model_unavailable"


# ---------------------------------------------------------------------------
# 3. GET /v2/providers & POST /v2/providers/probe
# ---------------------------------------------------------------------------


def test_providers_endpoint_and_live_probe_all_kinds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan_mod.clear_plan_catalog()
    data_dir = tmp_path / "data"
    ws_dir = tmp_path / "ws"
    sec = _make_sec()
    anth_secret = "key-" + "anthropic-" + "probe-" + "abcdef012345"
    oai_secret = "key-" + "openai-" + "probe-" + "9876543210ff"
    gem_secret = "key-" + "gemini-" + "probe-" + "5566778899aa"
    plan_secret = "tok-" + "plan-" + "probe-" + "aabbccddeeff"

    monkeypatch.setattr(
        plan_auth,
        "plan_status",
        lambda _dd: {"status": "authorization_required", "account_id": None, "accounts": []},
    )

    def _mock_handler(method: str, url: str, headers: Mapping[str, str]) -> HttpReply:
        if "api.anthropic.com/v1/models" in url:
            assert headers.get("anthropic-version") == "2023-06-01"
            assert headers.get("x-api-key") == anth_secret
            return HttpReply(
                status=200,
                headers={},
                body=json.dumps(
                    {"data": [{"id": "claude-sonnet-4-6", "display_name": "Claude Sonnet 4.6"}]}
                ).encode(),
                url=url,
            )
        if "api.openai.com/v1/models" in url and headers.get("Authorization") == f"Bearer {plan_secret}":
            return HttpReply(
                status=200,
                headers={},
                body=json.dumps(
                    {
                        "models": [
                            {
                                "slug": "gpt-5.4",
                                "display_name": "GPT-5.4",
                                "visibility": "list",
                                "priority": 1,
                                "default_reasoning_level": "medium",
                                "supported_reasoning_levels": [{"effort": "high", "description": ""}],
                                "service_tiers": [{"id": "priority", "name": "Priority", "description": ""}],
                            }
                        ]
                    }
                ).encode(),
                url=url,
            )
        if "api.openai.com/v1/models" in url:
            if headers.get("authorization") == "Bearer bad-secret-999999":
                return HttpReply(
                    status=401,
                    headers={},
                    body=b'{"error":"invalid token bad-secret-999999"}',
                    url=url,
                )
            assert headers.get("authorization") == f"Bearer {oai_secret}"
            return HttpReply(
                status=200,
                headers={},
                body=json.dumps({"data": [{"id": "gpt-5.4"}, {"id": "gpt-5-mini"}]}).encode(),
                url=url,
            )
        if "generativelanguage.googleapis.com/v1beta/models" in url:
            assert headers.get("x-goog-api-key") == gem_secret
            return HttpReply(
                status=200,
                headers={},
                body=json.dumps(
                    {
                        "models": [
                            {
                                "name": "models/gemini-2.5-pro",
                                "displayName": "Gemini 2.5 Pro",
                                "supportedGenerationMethods": ["generateContent"],
                            },
                            {
                                "name": "models/text-embedding-004",
                                "displayName": "Embed",
                                "supportedGenerationMethods": ["embedContent"],
                            },
                        ]
                    }
                ).encode(),
                url=url,
            )
        return HttpReply(status=404, headers={}, body=b"not found", url=url)

    fake_egress = _FakeEgress(_mock_handler)
    app = build_v1_app(data_dir=data_dir, workspace=ws_dir, security=sec)
    # Replace runtime egress with our offline mock
    orig_rt = app.state.runtime
    patched_rt = Runtime(
        kernels=orig_rt.kernels,
        host=orig_rt.host,
        llm=orig_rt.llm,
        isolation=orig_rt.isolation,
        credentials=orig_rt.credentials,
        compute=orig_rt.compute,
        mcp=orig_rt.mcp,
        egress=fake_egress,
    )
    app.state.runtime = patched_rt

    # Also test probe_provider_models directly against fake_egress
    anth_models = asyncio.run(
        probe_provider_models(
            fake_egress,
            kind="anthropic",
            base_url="https://api.anthropic.com",
            api_key=anth_secret,
        )
    )
    assert anth_models == [{"id": "claude-sonnet-4-6", "display_name": "Claude Sonnet 4.6"}]

    gem_models = asyncio.run(
        probe_provider_models(
            fake_egress,
            kind="gemini",
            base_url="https://generativelanguage.googleapis.com",
            api_key=gem_secret,
        )
    )
    assert gem_models == [{"id": "gemini-2.5-pro", "display_name": "Gemini 2.5 Pro"}]

    plan_models = asyncio.run(
        probe_provider_models(
            fake_egress,
            kind="chatgpt_plan",
            base_url=plan_mod.PLAN_BASE,
            api_key=plan_secret,
        )
    )
    assert plan_models[0]["id"] == "gpt-5.4"
    assert plan_models[0]["default_reasoning_level"] == "medium"

    # Re-bind probe closure to use fake_egress for HTTP endpoint tests
    async def _probe_via_fake(
        *,
        kind: Any,
        base_url: str,
        api_key: str = "",
        extra_headers: Mapping[str, str] | None = None,
        timeout_s: float = 8.0,
    ) -> list[dict[str, Any]]:
        return await probe_provider_models(
            fake_egress,
            kind=kind,
            base_url=base_url,
            api_key=api_key,
            data_dir=data_dir,
            extra_headers=extra_headers,
            timeout_s=timeout_s,
        )

    app.state.probe_provider_fn = _probe_via_fake

    with _make_client(app) as client:
        # Store Anthropic credential via write-only /v2/credentials
        r_put = client.put(
            "/v2/credentials/anthropic_api_key",
            headers=_auth_headers(sec, mutate=True),
            json={"value": anth_secret},
        )
        assert r_put.status_code == 200

        # GET /v2/providers returns redacted provider info, presets, effort/speed options
        r_list = client.get("/v2/providers", headers=_auth_headers(sec))
        assert r_list.status_code == 200
        body = r_list.json()
        assert anth_secret not in json.dumps(body)
        anth_entry = next(p for p in body["providers"] if p["name"] == "anthropic")
        assert anth_entry["kind"] == "anthropic"
        assert anth_entry["has_credential"] is True
        assert anth_entry["credential_name"] == "anthropic_api_key"
        assert anth_entry["is_local"] is False
        assert body["effort_levels"] == list(EFFORT_LEVELS)
        assert body["speed_tiers"] == list(SPEED_TIERS)
        assert any(p["id"] == "ollama" and p["is_local"] is True for p in body["presets"])
        assert "chatgpt_plan" in body

        # POST /v2/providers/probe via stored credential_name
        r_probe_cred = client.post(
            "/v2/providers/probe",
            headers=_auth_headers(sec, mutate=True),
            json={"kind": "anthropic", "credential_name": "anthropic_api_key"},
        )
        assert r_probe_cred.status_code == 200
        pc = r_probe_cred.json()
        assert pc["ok"] is True
        assert pc["models"][0]["id"] == "claude-sonnet-4-6"
        assert isinstance(pc["latency_ms"], int)

        # POST /v2/providers/probe with transient api_key (not persisted)
        r_probe_oai = client.post(
            "/v2/providers/probe",
            headers=_auth_headers(sec, mutate=True),
            json={"kind": "openai_responses", "api_key": oai_secret},
        )
        assert r_probe_oai.status_code == 200
        po = r_probe_oai.json()
        assert po["ok"] is True
        assert [m["id"] for m in po["models"]] == ["gpt-5.4", "gpt-5-mini"]
        assert oai_secret not in json.dumps(po)
        assert "openai_api_key" not in client.get("/v2/credentials", headers=_auth_headers(sec)).json()["names"]

        # POST /v2/providers/probe redacts secret on upstream error
        r_probe_err = client.post(
            "/v2/providers/probe",
            headers=_auth_headers(sec, mutate=True),
            json={"kind": "openai_chat", "api_key": "bad-secret-999999"},
        )
        assert r_probe_err.status_code == 200
        pe = r_probe_err.json()
        assert pe["ok"] is False
        assert "bad-secret-999999" not in pe["error"]
        assert "[REDACTED]" in pe["error"]


# ---------------------------------------------------------------------------
# 4. Reasoning effort, thinking, and speed across all 5 provider kinds + API
# ---------------------------------------------------------------------------


def test_effort_thinking_speed_wire_serialization_all_five_providers() -> None:
    base_msgs = [{"role": "user", "content": "Compute p-value."}]

    # 1. Anthropic adaptive thinking (sonnet-5 + opus-5-6)
    req_anth_none = LlmRequest(
        model="claude-sonnet-5",
        system="sys",
        messages=base_msgs,
        max_output_tokens=4096,
        effort="none",
        speed="fast",
    )
    b_anth_none = json.loads(
        build_anthropic_request(
            req_anth_none, base_url="https://api.anthropic.com", api_key="k", model="claude-sonnet-5"
        ).body
    )
    assert b_anth_none["thinking"] == {"type": "disabled"}
    assert b_anth_none["output_config"]["effort"] == "low"
    assert b_anth_none["speed"] == "fast"

    req_anth_xhigh = LlmRequest(
        model="claude-opus-5-6",
        system="sys",
        messages=base_msgs,
        max_output_tokens=4096,
        effort="xhigh",
        speed="standard",
    )
    b_anth_xhigh = json.loads(
        build_anthropic_request(
            req_anth_xhigh, base_url="https://api.anthropic.com", api_key="k", model="claude-opus-5-6"
        ).body
    )
    assert b_anth_xhigh["thinking"] == {"type": "adaptive"}
    assert b_anth_xhigh["output_config"]["effort"] == "xhigh"
    assert "speed" not in b_anth_xhigh

    # opus-5-6 cannot disable thinking even when effort="none"
    req_opus56_none = LlmRequest(
        model="claude-opus-5-6",
        system="sys",
        messages=base_msgs,
        max_output_tokens=4096,
        effort="none",
    )
    b_opus56_none = json.loads(
        build_anthropic_request(
            req_opus56_none, base_url="https://api.anthropic.com", api_key="k", model="claude-opus-5-6"
        ).body
    )
    assert "thinking" not in b_opus56_none
    assert b_opus56_none["output_config"]["effort"] == "low"

    # 2. Anthropic budget thinking (sonnet-4-5)
    for eff, expected_budget in [
        ("minimal", 1024),
        ("low", 1024),
        ("medium", 4096),
        ("high", 10240),
        ("xhigh", 16384),
        ("max", 24576),
    ]:
        req_b = LlmRequest(
            model="claude-sonnet-4-5",
            system="sys",
            messages=base_msgs,
            max_output_tokens=32768,
            effort=eff,  # type: ignore[arg-type]
        )
        bb = json.loads(
            build_anthropic_request(
                req_b, base_url="https://api.anthropic.com", api_key="k", model="claude-sonnet-4-5"
            ).body
        )
        assert bb["thinking"] == {"type": "enabled", "budget_tokens": expected_budget}

    # 3 & 4. OpenAI Responses + ChatGPT-plan + OpenAI Chat
    for kind in ("openai_responses", "chatgpt_plan", "openai_chat"):
        req_max = LlmRequest(
            model="gpt-5.4",
            system="sys",
            messages=base_msgs,
            max_output_tokens=2048,
            effort="max",
            speed="fast",
        )
        built = build_provider_request(
            kind,  # type: ignore[arg-type]
            req_max,
            base_url="https://api.openai.com",
            api_key="k",
            model="gpt-5.4",
        )
        body = json.loads(built.body)
        assert body["service_tier"] == "priority"
        if kind == "openai_chat":
            assert body["reasoning_effort"] == "xhigh"
        else:
            assert body["reasoning"] == {"effort": "xhigh"}

        req_flex = LlmRequest(
            model="gpt-5.4",
            system="sys",
            messages=base_msgs,
            max_output_tokens=2048,
            effort=None,
            thinking=False,
            speed="flex",
        )
        body_flex = json.loads(
            build_provider_request(
                kind,  # type: ignore[arg-type]
                req_flex,
                base_url="https://api.openai.com",
                api_key="k",
                model="gpt-5.4",
            ).body
        )
        assert body_flex["service_tier"] == "flex"
        if kind == "openai_chat":
            assert body_flex["reasoning_effort"] == "minimal"
        else:
            assert body_flex["reasoning"] == {"effort": "minimal"}

    # 5. Gemini
    for eff, expected_budget in [
        ("none", 0),
        ("minimal", 512),
        ("low", 1024),
        ("medium", 4096),
        ("high", 10240),
        ("xhigh", 16384),
        ("max", 24576),
    ]:
        req_g = LlmRequest(
            model="gemini-2.5-pro",
            system="sys",
            messages=base_msgs,
            max_output_tokens=4096,
            effort=eff,  # type: ignore[arg-type]
        )
        bg = json.loads(
            build_gemini_request(
                req_g,
                base_url="https://generativelanguage.googleapis.com",
                api_key="k",
                model="gemini-2.5-pro",
            ).body
        )
        tc = bg["generationConfig"]["thinkingConfig"]
        assert tc["thinkingBudget"] == expected_budget
        if eff == "none":
            assert "includeThoughts" not in tc
        else:
            assert tc["includeThoughts"] is True


def test_turn_and_auto_effort_speed_threading_and_hidden_settings(
    tmp_path: Path,
) -> None:
    store = StoreDB(tmp_path / "osd.db")
    sec = _make_sec()
    spy_llm = _RecordingLlm()
    app = api_app.create_app(store, security=sec, llm=spy_llm, auto_drive=False)

    with _make_client(app) as client:
        p = client.post(
            "/v2/projects",
            headers=_auth_headers(sec, mutate=True),
            json={"name": "P", "root_path": str(tmp_path)},
        ).json()
        s = client.post(
            f"/v2/projects/{p['id']}/sessions",
            headers=_auth_headers(sec, mutate=True),
            json={"title": "S"},
        ).json()

        # 1. Explicit TurnCreate effort/thinking/speed
        r_t1 = client.post(
            f"/v2/sessions/{s['id']}/turns",
            headers=_auth_headers(sec, mutate=True),
            json={"text": "First", "effort": "xhigh", "thinking": False, "speed": "fast"},
        )
        assert r_t1.status_code == 202
        # Wait briefly for stub turn to settle
        for _ in range(50):
            if spy_llm.requests:
                break
            time.sleep(0.01)
        assert len(spy_llm.requests) == 1
        assert spy_llm.requests[0].effort == "xhigh"
        assert spy_llm.requests[0].thinking is False
        assert spy_llm.requests[0].speed == "fast"

        # 2. Settings fallback (llm.effort / llm.thinking / llm.speed)
        r_patch = client.patch(
            "/v2/settings",
            headers=_auth_headers(sec, mutate=True),
            json={"llm": {"effort": "high", "thinking": True, "speed": "priority"}},
        )
        assert r_patch.status_code == 200
        # Ensure turn 1 finished before turn 2
        for _ in range(50):
            cur = client.get(f"/v2/turns/{r_t1.json()['id']}", headers=_auth_headers(sec)).json()
            if cur["status"] != "running":
                break
            time.sleep(0.01)

        r_t2 = client.post(
            f"/v2/sessions/{s['id']}/turns",
            headers=_auth_headers(sec, mutate=True),
            json={"text": "Second"},
        )
        assert r_t2.status_code == 202
        for _ in range(50):
            if len(spy_llm.requests) >= 2:
                break
            time.sleep(0.01)
        assert spy_llm.requests[1].effort == "high"
        assert spy_llm.requests[1].thinking is True
        assert spy_llm.requests[1].speed == "priority"

        # Ensure turn 2 finished before starting Auto Mode
        for _ in range(50):
            cur = client.get(f"/v2/turns/{r_t2.json()['id']}", headers=_auth_headers(sec)).json()
            if cur["status"] != "running":
                break
            time.sleep(0.01)

        # 3. AutoStart persists auto_effort / auto_thinking / auto_speed hidden from settings
        r_auto = client.post(
            f"/v2/sessions/{s['id']}/auto",
            headers=_auth_headers(sec, mutate=True),
            json={
                "goal": "Analyze",
                "done_when": "Reported",
                "accept_no_sandbox": True,
                "effort": "max",
                "thinking": False,
                "speed": "flex",
            },
        )
        assert r_auto.status_code == 202
        aid = r_auto.json()["id"]
        assert app.state.ctx.auto_mode.options_for(aid) == ("max", False, "flex")

        settings_out = client.get("/v2/settings", headers=_auth_headers(sec)).json()["settings"]
        for pref in ("auto_model:", "auto_effort:", "auto_thinking:", "auto_speed:"):
            assert not any(k.startswith(pref) for k in settings_out)

        # PATCH /v2/settings rejects all reserved auto_* prefixes
        for bad_key in (
            f"auto_effort:{aid}",
            f"auto_thinking:{aid}",
            f"auto_speed:{aid}",
            f"auto_model:{aid}",
        ):
            r_bad = client.patch(
                "/v2/settings",
                headers=_auth_headers(sec, mutate=True),
                json={bad_key: "high"},
            )
            assert r_bad.status_code == 422

    store.close()


# ---------------------------------------------------------------------------
# 5. Missing /v2 routes, off-loop Stage 1, structured attachments, uvicorn shutdown
# ---------------------------------------------------------------------------


def test_memories_turns_auto_routes_and_structured_attachments(tmp_path: Path) -> None:
    store = StoreDB(tmp_path / "osd.db")
    sec = _make_sec()
    ws = tmp_path / "ws"
    ws.mkdir()
    sample = ws / "cohort.csv"
    sample.write_text("id,val\n1,42\n", encoding="utf-8")

    app = api_app.create_app(store, security=sec, llm=_RecordingLlm(), auto_drive=False)
    with _make_client(app) as client:
        p = client.post(
            "/v2/projects",
            headers=_auth_headers(sec, mutate=True),
            json={"name": "P", "root_path": str(ws)},
        ).json()
        s = client.post(
            f"/v2/projects/{p['id']}/sessions",
            headers=_auth_headers(sec, mutate=True),
            json={"title": "S"},
        ).json()

        # Memories: POST -> PATCH -> GET -> DELETE -> 404
        m = client.post(
            f"/v2/projects/{p['id']}/memories",
            headers=_auth_headers(sec, mutate=True),
            json={"text": "Use Welch t-test"},
        ).json()
        mid = m["id"]

        r_mp = client.patch(
            f"/v2/memories/{mid}",
            headers=_auth_headers(sec, mutate=True),
            json={"text": "Use Mann-Whitney U test", "source": "assistant"},
        )
        assert r_mp.status_code == 200
        assert r_mp.json()["text"] == "Use Mann-Whitney U test"
        assert r_mp.json()["source"] == "assistant"

        r_md = client.delete(
            f"/v2/memories/{mid}",
            headers=_auth_headers(sec, mutate=True),
        )
        assert r_md.status_code == 200
        assert r_md.json() == {"deleted": True, "id": mid}
        assert client.get(
            f"/v2/projects/{p['id']}/memories", headers=_auth_headers(sec)
        ).json()["items"] == []
        assert client.patch(
            f"/v2/memories/{mid}",
            headers=_auth_headers(sec, mutate=True),
            json={"text": "nope"},
        ).status_code == 404

        # GET /v2/sessions/{sid}/auto returns null before any run
        r_auto_none = client.get(
            f"/v2/sessions/{s['id']}/auto", headers=_auth_headers(sec)
        )
        assert r_auto_none.status_code == 200
        assert r_auto_none.json() is None

        # Turn with attachment populates structured UserMsg.attachments on the ledger
        r_t = client.post(
            f"/v2/sessions/{s['id']}/turns",
            headers=_auth_headers(sec, mutate=True),
            json={"text": "Inspect cohort", "attachments": ["cohort.csv"]},
        )
        assert r_t.status_code == 202
        tid = r_t.json()["id"]
        for _ in range(50):
            cur = client.get(f"/v2/turns/{tid}", headers=_auth_headers(sec)).json()
            if cur["status"] != "running":
                break
            time.sleep(0.01)

        items = client.get(
            f"/v2/sessions/{s['id']}/items", headers=_auth_headers(sec)
        ).json()["items"]
        user_item = next(it for it in items if it["data"]["kind"] == "user_msg")
        atts = user_item["data"]["attachments"]
        assert len(atts) == 1
        assert atts[0]["path"] == "cohort.csv"
        assert atts[0]["size"] == len(b"id,val\n1,42\n")
        assert len(atts[0]["sha256"]) == 64

        # GET /v2/sessions/{sid}/turns lists turns cleanly
        r_turns = client.get(
            f"/v2/sessions/{s['id']}/turns", headers=_auth_headers(sec)
        )
        assert r_turns.status_code == 200
        assert [t["id"] for t in r_turns.json()["items"]] == [tid]

        # Start Auto Mode -> GET /v2/sessions/{sid}/auto returns the active run
        r_a = client.post(
            f"/v2/sessions/{s['id']}/auto",
            headers=_auth_headers(sec, mutate=True),
            json={"goal": "G", "done_when": "D", "accept_no_sandbox": True},
        )
        assert r_a.status_code == 202
        r_auto_cur = client.get(
            f"/v2/sessions/{s['id']}/auto", headers=_auth_headers(sec)
        )
        assert r_auto_cur.status_code == 200
        assert r_auto_cur.json()["id"] == r_a.json()["id"]

    store.close()


def test_stage1_review_runs_off_event_loop_and_handles_missing_keys(
    tmp_path: Path,
) -> None:
    store = StoreDB(tmp_path / "osd.db")
    sec = _make_sec()
    loop_thread_ids: list[int] = []
    reviewer_thread_ids: list[int] = []

    def _stage1_missing_keys(payload: dict[str, Any]) -> dict[str, Any]:
        reviewer_thread_ids.append(threading.get_ident())
        # Intentionally omit 'severity' and 'quote' to test safe defaulting
        return {
            "failures": [{"gate": "G3", "problem": "Unverified number"}],
            "settled": [],
            "unverified": [],
            "gate_status": "fail",
            "elapsed_ms": 2,
        }

    app = api_app.create_app(
        store,
        security=sec,
        llm=_RecordingLlm("The hazard ratio is 2.5."),
        stage1_reviewer=_stage1_missing_keys,
    )

    with _make_client(app) as client:
        p = client.post(
            "/v2/projects",
            headers=_auth_headers(sec, mutate=True),
            json={"name": "P", "root_path": str(tmp_path)},
        ).json()
        s = client.post(
            f"/v2/projects/{p['id']}/sessions",
            headers=_auth_headers(sec, mutate=True),
            json={"title": "S"},
        ).json()
        t = client.post(
            f"/v2/sessions/{s['id']}/turns",
            headers=_auth_headers(sec, mutate=True),
            json={"text": "Report HR"},
        ).json()
        for _ in range(50):
            cur = client.get(f"/v2/turns/{t['id']}", headers=_auth_headers(sec)).json()
            if cur["status"] != "running":
                break
            time.sleep(0.01)

        # Capture portal event loop thread id via a trivial route
        async def _loop_tid(_req: Any) -> Any:
            loop_thread_ids.append(threading.get_ident())
            return api_app.error_response(200, "ok", "ok")

        app.add_route("/v2/_test_loop_tid", _loop_tid, methods=["GET"])

        client.get("/v2/_test_loop_tid", headers=_auth_headers(sec))
        reviewer_thread_ids.clear()
        r_rev = client.post(
            f"/v2/sessions/{s['id']}/reviews",
            headers=_auth_headers(sec, mutate=True),
            json={},
        )
        assert r_rev.status_code == 201
        rev = r_rev.json()
        assert rev["gate_status"] == "fail"
        assert len(rev["findings"]) == 1
        assert rev["findings"][0]["severity"] == "major_methodological"
        assert rev["findings"][0]["quote"]
        assert reviewer_thread_ids and loop_thread_ids
        assert reviewer_thread_ids[0] != loop_thread_ids[0]

    store.close()


def test_uvicorn_run_uses_graceful_shutdown_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def _fake_uvicorn_run(app: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(api_app.uvicorn, "run", _fake_uvicorn_run)
    store = StoreDB(tmp_path / "osd.db")
    try:
        app = api_app.create_app(store, security=SecurityConfig())
        api_app.run_server(app, host="127.0.0.1", port=8765, emit_token=False)
        assert captured.get("timeout_graceful_shutdown") == 5
    finally:
        store.close()


def test_chatgpt_plan_egress_client_never_follows_redirects() -> None:
    """Verify real EgressClient with max_redirects>0 is still wrapped with max_redirects=0."""
    import httpx

    plan_mod.clear_plan_catalog()
    tok = "tok-" + "redir-" + "0011223344556677"

    def _transport_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://api.openai.com/v1/other"})

    client_with_redirects = EgressClient(
        max_redirects=5,
        transport=httpx.MockTransport(_transport_handler),
        allow_private=True,
    )
    with pytest.raises(plan_mod.PlanAccessError) as exc:
        asyncio.run(
            plan_mod.plan_catalog_full_async(tok, egress=client_with_redirects)
        )
    assert exc.value.state == "catalog_unavailable"
