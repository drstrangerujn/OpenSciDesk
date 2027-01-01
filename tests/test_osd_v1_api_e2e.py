"""End-to-end Starlette TestClient tests for OpenSciDesk v1.0 /v2/* HTTP & /v2/ws API."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import zipfile
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import msgspec
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from openscidesk.api.app import create_app
from openscidesk.api.security import SESSION_COOKIE_NAME, SecurityConfig
from openscidesk.api.ws import (
    CLOSE_BAD_FRAME,
    CLOSE_FORBIDDEN_ORIGIN,
    CLOSE_TIMEOUT,
    CLOSE_UNAUTHORIZED,
    SERVER_FRAME_DECODER,
    CaughtUp,
    Cursor,
    Event,
    Hello,
    Sub,
    Unsub,
    Welcome,
)
from openscidesk.api.ws_pump import apply_client_event
from openscidesk.control.events import AssistantMsg
from openscidesk.control.ledger import append_item, now_ms, record_run_start
from openscidesk.review.gates import Reported, numbers, run_stage1
from openscidesk.runtime.ports import LlmEvent, LlmRequest, Price
from openscidesk.store import StoreDB

# Minimal valid 1x1 PNG (67 bytes).
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)

BASE_URL = "http://127.0.0.1:8765"
WS_URL = "ws://127.0.0.1:8765/v2/ws"
ORIGIN = "http://127.0.0.1:8765"


class GatedLlmPort:
    """Controllable LlmPort for testing concurrent turn_active, steer, and cancel."""

    def __init__(self, reply_text: str = "HR = 0.72, p = 0.012.") -> None:
        self.reply_text = reply_text
        self.hold = False
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def stream(self, req: LlmRequest) -> AsyncIterator[LlmEvent]:
        self.started.set()
        if self.hold:
            await self.release.wait()
        yield LlmEvent(kind="text", text=self.reply_text)
        yield LlmEvent(kind="end", usage=(24, 12, 0), stop="end")

    async def json(
        self, req: LlmRequest, schema: Mapping[str, Any]
    ) -> tuple[bytes, LlmEvent]:
        return b"{}", LlmEvent(kind="end", usage=(10, 5, 0), stop="end")

    def count(self, req: LlmRequest) -> int:
        return 24

    def price(self, model: str) -> Price | None:
        return Price(1_000_000, 3_000_000, 100_000)

    async def models(self, provider: str) -> list[str]:
        return ["gated-stub"]


def _make_security() -> SecurityConfig:
    return SecurityConfig(
        auth_token="test-session-token-osd-v1",
        launch_token="test-launch-token-once-osd-v1",
    )


def _auth_headers(sec: SecurityConfig, *, mutate: bool = False) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {sec.auth_token}",
        "Origin": ORIGIN,
    }
    if mutate:
        headers["X-OSD"] = "1"
    return headers


# ---------------------------------------------------------------------------
# 1. Security rejections: Host, Origin, auth cookie/bearer, X-OSD, WS close codes
# ---------------------------------------------------------------------------


def test_http_security_rejections_and_launch_cookie(tmp_path: Path) -> None:
    store = StoreDB(tmp_path / "sec.sqlite")
    sec = _make_security()
    app = create_app(store, security=sec)

    with TestClient(app, base_url=BASE_URL) as client:
        # Bad Host (DNS rebinding) -> 403 forbidden_host
        r_host = client.get("/v2/health", headers={"Host": "evil.example.com"})
        assert r_host.status_code == 403
        assert r_host.json()["error"]["code"] == "forbidden_host"

        # Bad Origin -> 403 forbidden_origin
        r_orig = client.get("/v2/health", headers={"Origin": "https://evil.example"})
        assert r_orig.status_code == 403
        assert r_orig.json()["error"]["code"] == "forbidden_origin"

        # Null Origin -> 403 forbidden_origin
        r_null = client.get("/v2/health", headers={"Origin": "null"})
        assert r_null.status_code == 403
        assert r_null.json()["error"]["code"] == "forbidden_origin"

        # Health succeeds on allowed Host + Origin without auth
        r_ok = client.get("/v2/health", headers={"Origin": ORIGIN})
        assert r_ok.status_code == 200
        assert r_ok.json()["schema"] == 1
        assert r_ok.headers["x-content-type-options"] == "nosniff"

        # Protected GET without auth -> 401 unauthorized
        r_unauth = client.get("/v2/projects")
        assert r_unauth.status_code == 401
        assert r_unauth.json()["error"]["code"] == "unauthorized"

        # Protected GET with wrong Bearer token -> 401 unauthorized
        r_wrong = client.get(
            "/v2/projects", headers={"Authorization": "Bearer wrong-token"}
        )
        assert r_wrong.status_code == 401
        assert r_wrong.json()["error"]["code"] == "unauthorized"

        # Mutating route without X-OSD: 1 -> 403 missing_osd_header
        r_no_osd = client.post(
            "/v2/projects",
            headers={"Authorization": f"Bearer {sec.auth_token}", "Origin": ORIGIN},
            json={"name": "P", "root_path": str(tmp_path / "p")},
        )
        assert r_no_osd.status_code == 403
        assert r_no_osd.json()["error"]["code"] == "missing_osd_header"

        # Launch token exchange without X-OSD: 1 -> 403
        r_auth_no_hdr = client.post(
            "/v2/auth/session", json={"token": sec.launch_token}
        )
        assert r_auth_no_hdr.status_code == 403

        # Launch token exchange sets HttpOnly; SameSite=Strict cookie
        r_auth = client.post(
            "/v2/auth/session",
            headers={"X-OSD": "1", "Origin": ORIGIN},
            json={"token": sec.launch_token},
        )
        assert r_auth.status_code == 200
        set_cookie = r_auth.headers.get("set-cookie", "")
        assert SESSION_COOKIE_NAME in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=strict" in set_cookie or "SameSite=Strict" in set_cookie

        # Cookie authenticates subsequent requests without Bearer header
        r_cookie_ok = client.get("/v2/projects")
        assert r_cookie_ok.status_code == 200

        # Launch token is strictly one-time: second use returns 401
        r_replay = client.post(
            "/v2/auth/session",
            headers={"X-OSD": "1", "Origin": ORIGIN},
            json={"token": sec.launch_token},
        )
        assert r_replay.status_code == 401
        assert r_replay.json()["error"]["code"] == "invalid_launch_token"

        # Unknown request body fields are rejected (422), never silently ignored
        r_unknown = client.post(
            "/v2/projects",
            headers={"X-OSD": "1", "Origin": ORIGIN},
            json={"name": "P", "root_path": str(tmp_path / "p2"), "extra_field": 123},
        )
        assert r_unknown.status_code == 422
        assert r_unknown.json()["error"]["code"] == "validation_error"

    store.close()


def _ws_cookie_header(sec: SecurityConfig, port: int = 8765) -> str:
    return f"{sec.effective_cookie_name(port)}={sec.session_cookie_value(port=port)}"


def test_ws_security_and_protocol_close_codes(tmp_path: Path) -> None:
    store = StoreDB(tmp_path / "ws_sec.sqlite")
    sec = _make_security()
    app = create_app(store, security=sec, ws_hello_timeout_s=0.1)
    ws_cookie = _ws_cookie_header(sec)

    with TestClient(app, base_url=BASE_URL) as client:
        # 0. Bad Host (DNS rebinding on WS) -> 4403
        with client.websocket_connect(
            "ws://evil.example.com/v2/ws",
            headers={
                "Origin": ORIGIN,
                "Cookie": ws_cookie,
            },
        ) as ws:
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_text()
            assert exc_info.value.code == CLOSE_FORBIDDEN_ORIGIN == 4403

        # 1. Missing auth -> 4401
        with client.websocket_connect(WS_URL, headers={"Origin": ORIGIN}) as ws:
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_text()
            assert exc_info.value.code == CLOSE_UNAUTHORIZED == 4401

        # 2. Bad Origin (with valid auth cookie) -> 4403
        with client.websocket_connect(
            WS_URL,
            headers={
                "Origin": "https://evil.example",
                "Cookie": ws_cookie,
            },
        ) as ws:
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_text()
            assert exc_info.value.code == CLOSE_FORBIDDEN_ORIGIN == 4403

        # 3. Missing Origin with cookie auth (CSWSH defense) -> 4403
        with client.websocket_connect(
            WS_URL,
            headers={"Cookie": ws_cookie},
        ) as ws:
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_text()
            assert exc_info.value.code == CLOSE_FORBIDDEN_ORIGIN == 4403

        # 4. Bad frame (non-Hello) -> 4400
        with client.websocket_connect(
            WS_URL,
            headers={
                "Origin": ORIGIN,
                "Cookie": ws_cookie,
            },
        ) as ws:
            ws.send_text("not-valid-json")
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_text()
            assert exc_info.value.code == CLOSE_BAD_FRAME == 4400

        # 5. Hello timeout -> 4408
        with client.websocket_connect(
            WS_URL,
            headers={
                "Origin": ORIGIN,
                "Cookie": ws_cookie,
            },
        ) as ws:
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_text()
            assert exc_info.value.code == CLOSE_TIMEOUT == 4408

    store.close()


# ---------------------------------------------------------------------------
# 2. Lifespan boot recovery before serving traffic
# ---------------------------------------------------------------------------


def test_lifespan_recovers_orphans_on_boot(tmp_path: Path) -> None:
    store = StoreDB(tmp_path / "recover.sqlite")
    ts = now_ms()
    with store.tx() as db:
        db.execute(
            "INSERT INTO project (id, name, root_path, created_at) VALUES ('p1', 'P1', ?, ?)",
            (str(tmp_path / "p1"), ts),
        )
        db.execute(
            "INSERT INTO session (id, project_id, title, created_at, updated_at) VALUES ('s1', 'p1', 'S1', ?, ?)",
            (ts, ts),
        )
        db.execute(
            """INSERT INTO auto_run
               (id, session_id, goal, done_when, state, max_steps, max_tokens,
                max_active_ms, max_spend_uusd, reserved_uusd, heartbeat_at, created_at)
               VALUES ('ar1', 's1', 'g', 'd', 'running', 10, 100000, 60000, 1000000, 500, ?, ?)""",
            (ts, ts),
        )
        db.execute(
            """INSERT INTO turn
               (id, session_id, ordinal, origin, auto_run_id, step_no, status, model, started_at)
               VALUES ('t1', 's1', 1, 'auto', 'ar1', 1, 'running', 'm1', ?)""",
            (ts,),
        )
    record_run_start(
        store.conn,
        run_id="r1",
        project_id="p1",
        session_id="s1",
        turn_id="t1",
        title="orphan cell",
        lang="python",
        code="x = 1\n",
        status="running",
        blob_dir=store.blobs_dir,
    )

    sec = _make_security()
    app = create_app(store, security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        r_ready = client.get("/v2/ready")
        assert r_ready.status_code == 200
        rec = r_ready.json()["recovery"]
        assert rec["auto_runs"] == 1
        assert rec["turns"] == 1
        assert rec["runs"] == 1

        r_auto = client.get("/v2/auto/ar1", headers=_auth_headers(sec))
        assert r_auto.status_code == 200
        assert r_auto.json()["state"] == "paused"
        assert r_auto.json()["reason"] == "recovered"
        assert r_auto.json()["spent_uusd"] == 500
        assert r_auto.json()["reserved_uusd"] == 0

        r_turn = client.get("/v2/turns/t1", headers=_auth_headers(sec))
        assert r_turn.status_code == 200
        assert r_turn.json()["status"] == "interrupted"

    store.close()


# ---------------------------------------------------------------------------
# 3. If-Match precondition enforcement (428 missing / 412 mismatch / 200 ok)
# ---------------------------------------------------------------------------


def test_if_match_428_and_412_on_workspace_files(tmp_path: Path) -> None:
    proj_dir = tmp_path / "proj_files"
    proj_dir.mkdir()
    store = StoreDB(tmp_path / "ifmatch.sqlite")
    sec = _make_security()
    app = create_app(store, security=sec)

    with TestClient(app, base_url=BASE_URL) as client:
        hdr_w = _auth_headers(sec, mutate=True)
        hdr_r = _auth_headers(sec)

        pid = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "FileProj", "root_path": str(proj_dir)},
        ).json()["id"]

        # Create initial file (no existing file yet -> succeeds and returns ETag/sha256)
        r_create = client.put(
            f"/v2/projects/{pid}/file",
            params={"path": "notes.txt"},
            headers=hdr_w,
            content=b"version 1\n",
        )
        assert r_create.status_code == 200
        sha1 = r_create.json()["sha256"]
        assert sha1 == hashlib.sha256(b"version 1\n").hexdigest()

        # Overwrite existing file WITHOUT If-Match -> 428 Precondition Required
        r_428 = client.put(
            f"/v2/projects/{pid}/file",
            params={"path": "notes.txt"},
            headers=hdr_w,
            content=b"version 2\n",
        )
        assert r_428.status_code == 428
        assert r_428.json()["error"]["code"] == "precondition_required"

        # Overwrite existing file WITH wrong If-Match -> 412 Precondition Failed
        r_412 = client.put(
            f"/v2/projects/{pid}/file",
            params={"path": "notes.txt"},
            headers={**hdr_w, "If-Match": "0" * 64},
            content=b"version 2\n",
        )
        assert r_412.status_code == 412
        assert r_412.json()["error"]["code"] == "precondition_failed"

        # Overwrite WITH matching If-Match -> 200
        r_ok = client.put(
            f"/v2/projects/{pid}/file",
            params={"path": "notes.txt"},
            headers={**hdr_w, "If-Match": sha1},
            content=b"version 2\n",
        )
        assert r_ok.status_code == 200
        sha2 = r_ok.json()["sha256"]
        assert sha2 != sha1

        # GET returns updated bytes + ETag
        r_get = client.get(
            f"/v2/projects/{pid}/file",
            params={"path": "notes.txt"},
            headers=hdr_r,
        )
        assert r_get.status_code == 200
        assert r_get.content == b"version 2\n"
        assert r_get.headers["etag"] == f'"{sha2}"'

        # DELETE without If-Match -> 428; with stale sha1 -> 412; with sha2 -> 200
        assert (
            client.delete(
                f"/v2/projects/{pid}/file",
                params={"path": "notes.txt"},
                headers=hdr_w,
            ).status_code
            == 428
        )
        assert (
            client.delete(
                f"/v2/projects/{pid}/file",
                params={"path": "notes.txt"},
                headers={**hdr_w, "If-Match": sha1},
            ).status_code
            == 412
        )
        assert (
            client.delete(
                f"/v2/projects/{pid}/file",
                params={"path": "notes.txt"},
                headers={**hdr_w, "If-Match": sha2},
            ).status_code
            == 200
        )

    store.close()


# ---------------------------------------------------------------------------
# 4. Complete Workflow E2E: Project -> Session -> Turn (Idempotency/409/Steer/Cancel)
#    -> Run + Reported Value + Artifact -> Stage 1 & Stage 2 Review -> Auto Mode
#    -> Approval + action_changed 409 -> Fork -> Export HTML (CSP+XSS) & RO-Crate ZIP
#    -> /v2/ws replay + reconnect cursor resume with zero duplicates/gaps
# ---------------------------------------------------------------------------


def test_complete_v2_workflow_and_ws_e2e(tmp_path: Path) -> None:
    proj_dir = tmp_path / "study_root"
    proj_dir.mkdir()
    store = StoreDB(tmp_path / "workflow.sqlite")
    sec = _make_security()
    llm = GatedLlmPort(
        reply_text=(
            "Observed HR = 0.72 and p = 0.012. "
            "Attempted XSS <script>alert(1)</script> and [bad](javascript:alert(1)). "
            "Synthetic secret sk-fake-1234567890abcdefghij1234."
        )
    )

    # Wire real openscidesk.review.gates.run_stage1 via DI seam + stub Stage 2 reviewer
    def _stage1_adapter(payload: dict[str, Any]) -> dict[str, Any]:
        reported = [
            Reported(
                name=r["name"],
                raw=r["raw"],
                value=r["value"],
                run_id=r["run_id"],
                latest=r["latest"],
            )
            for r in payload["reported"]
        ]
        arrays = [numbers(t) for t in payload["source_texts"]]
        res = run_stage1(
            payload["text"],
            reported=reported,
            source_arrays=arrays,
            any_ok_run=payload["any_ok_run"],
        )
        return {
            "gate_status": res.gate_status,
            "elapsed_ms": res.elapsed_ms,
            "failures": [
                {
                    "gate": f.gate,
                    "severity": f.severity,
                    "quote": f.quote,
                    "problem": f.problem,
                    "fix": f.fix,
                }
                for f in res.failures
            ],
        }

    async def _stage2_stub(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "llm_status": "done",
            "model": "fast-reviewer-stub",
            "findings": [],
            "dropped": [],
            "latency_ms": 12,
            "cost_uusd": 150,
        }

    app = create_app(
        store,
        security=sec,
        llm=llm,
        stage1_reviewer=_stage1_adapter,
        stage2_reviewer=_stage2_stub,
    )

    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r = _auth_headers(sec)
        hdr_w = _auth_headers(sec, mutate=True)

        # Settings & Boot
        assert (
            client.patch(
                "/v2/settings", headers=hdr_w, json={"theme": "light", "review_on": True}
            ).status_code
            == 200
        )
        boot_data = client.get("/v2/boot", headers=hdr_r).json()
        assert boot_data["settings"]["theme"] == "light"
        assert boot_data["ready"] is True

        # Create project + memory
        r_proj = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "Cohort Survival", "root_path": str(proj_dir)},
        )
        assert r_proj.status_code == 201
        pid = r_proj.json()["id"]

        r_mem = client.post(
            f"/v2/projects/{pid}/memories",
            headers=hdr_w,
            json={"text": "Primary endpoint is overall survival at 24 months."},
        )
        assert r_mem.status_code == 201

        # Create session
        r_sess = client.post(
            f"/v2/projects/{pid}/sessions",
            headers=hdr_w,
            json={"title": "Primary Analysis"},
        )
        assert r_sess.status_code == 201
        sid = r_sess.json()["id"]

        # Read-only session rejects turns with 409 read_only_chat
        ro_sid = client.post(
            f"/v2/projects/{pid}/sessions",
            headers=hdr_w,
            json={"title": "Archived v063", "readonly": True},
        ).json()["id"]
        r_ro = client.post(
            f"/v2/sessions/{ro_sid}/turns",
            headers=hdr_w,
            json={"text": "cannot write here"},
        )
        assert r_ro.status_code == 409
        assert r_ro.json()["error"]["code"] == "read_only_chat"

        # 1) Turn with Idempotency-Key + concurrent 409 turn_active + steer + cancel
        llm.hold = True
        r_t1 = client.post(
            f"/v2/sessions/{sid}/turns",
            headers={**hdr_w, "Idempotency-Key": "idem-turn-1"},
            json={"text": "Run survival model"},
        )
        assert r_t1.status_code == 202
        t1_id = r_t1.json()["id"]

        # Same Idempotency-Key returns the exact same turn
        r_t1_dup = client.post(
            f"/v2/sessions/{sid}/turns",
            headers={**hdr_w, "Idempotency-Key": "idem-turn-1"},
            json={"text": "Run survival model"},
        )
        assert r_t1_dup.status_code == 200
        assert r_t1_dup.json()["id"] == t1_id

        # Concurrent different turn returns 409 turn_active
        r_t_conflict = client.post(
            f"/v2/sessions/{sid}/turns",
            headers={**hdr_w, "Idempotency-Key": "idem-turn-other"},
            json={"text": "Concurrent request"},
        )
        assert r_t_conflict.status_code == 409
        assert r_t_conflict.json()["error"]["code"] == "turn_active"

        # Steer active turn
        r_steer = client.post(
            f"/v2/turns/{t1_id}/steer",
            headers=hdr_w,
            json={"text": "Include 95% CI too"},
        )
        assert r_steer.status_code == 200
        assert r_steer.json()["steered"] is True

        # Cancel active turn cleanly
        r_cancel = client.post(f"/v2/turns/{t1_id}/cancel", headers=hdr_w)
        assert r_cancel.status_code == 200
        assert r_cancel.json()["status"] == "cancelled"

        # 2) Record code run + reported value (via StubKernelPort AST osd.report bridge)
        r_run = client.post(
            f"/v2/sessions/{sid}/runs",
            headers=hdr_w,
            json={
                "lang": "python",
                "title": "Fit Cox model",
                "code": (
                    "hr = 0.72\n"
                    "p_val = 0.012\n"
                    "osd.report('hr_treatment', 0.72, n=120)\n"
                    "osd.report('p_treatment', 0.012)\n"
                ),
            },
        )
        assert r_run.status_code == 201
        run_data = r_run.json()
        run_id = run_data["id"]
        assert run_data["status"] == "ok"
        assert run_data["env_sha256"] is not None
        assert run_data["result_digest"] is not None
        assert {rv["name"] for rv in run_data["reported_values"]} == {
            "hr_treatment",
            "p_treatment",
        }

        vals = client.get(f"/v2/sessions/{sid}/values", headers=hdr_r).json()["items"]
        assert {v["name"] for v in vals} == {"hr_treatment", "p_treatment"}

        # 3) Record figure artifact + verify versions, restore, and immutable blob fetch
        r_art = client.post(
            f"/v2/projects/{pid}/artifacts",
            headers=hdr_w,
            json={
                "path": "figures/km_curve.png",
                "kind": "figure",
                "title": "Kaplan-Meier Survival Curve",
                "mime": "image/png",
                "content_b64": base64.b64encode(_TINY_PNG).decode("ascii"),
                "run_id": run_id,
                "session_id": sid,
            },
        )
        assert r_art.status_code == 201
        art_id = r_art.json()["id"]
        blob_sha = r_art.json()["version"]["sha256"]

        vers = client.get(f"/v2/artifacts/{art_id}/versions", headers=hdr_r).json()["items"]
        assert len(vers) == 1 and vers[0]["version_no"] == 1

        r_blob = client.get(f"/v2/blobs/{blob_sha}", headers=hdr_r)
        assert r_blob.status_code == 200
        assert r_blob.content == _TINY_PNG
        assert r_blob.headers["cache-control"] == "private, no-cache"
        assert r_blob.headers["x-content-type-options"] == "nosniff"

        # 4) Run normal completed turn -> produces AssistantMsg with grounded numbers + XSS + synthetic key
        llm.hold = False
        r_t2 = client.post(
            f"/v2/sessions/{sid}/turns",
            headers={**hdr_w, "Idempotency-Key": "idem-turn-2"},
            json={"text": "Summarize findings"},
        )
        assert r_t2.status_code == 202
        t2_id = r_t2.json()["id"]

        # Verify FTS search finds the assistant summary
        r_search = client.get(
            "/v2/search", params={"q": "Observed", "pid": pid}, headers=hdr_r
        )
        assert r_search.status_code == 200
        assert len(r_search.json()["items"]) >= 1

        # 5) Stage 1 deterministic + pluggable Stage 2 review on clean grounded turn -> pass
        r_rev_ok = client.post(
            f"/v2/sessions/{sid}/reviews",
            headers=hdr_w,
            json={"turn_id": t2_id},
        )
        assert r_rev_ok.status_code == 201
        rev_ok = r_rev_ok.json()
        assert rev_ok["gate_status"] == "pass"
        assert rev_ok["llm_status"] == "done"
        assert rev_ok["badge"] == "checks_passed"
        assert client.get(f"/v2/reviews/{rev_ok['id']}", headers=hdr_r).status_code == 200

        # Also verify Stage 1 catches an impossible p-value (G4 blocker) & fix_limit 409
        append_item(
            store.conn,
            sid,
            "assistant",
            AssistantMsg(),
            text="Bad claim: HR = 0.72, p = 1.45.",
        )
        r_rev_bad = client.post(f"/v2/sessions/{sid}/reviews", headers=hdr_w, json={})
        assert r_rev_bad.status_code == 201
        rev_bad = r_rev_bad.json()
        assert rev_bad["gate_status"] == "fail"
        assert rev_bad["badge"] == "needs_attention"
        assert any(f["rule"] == "G4" for f in rev_bad["findings"])

        # Fix attempts: 1 ok, 2 ok, 3 -> 409 fix_limit
        assert (
            client.post(f"/v2/reviews/{rev_bad['id']}/fix", headers=hdr_w).status_code
            == 202
        )
        assert (
            client.post(f"/v2/reviews/{rev_bad['id']}/fix", headers=hdr_w).status_code
            == 202
        )
        r_fix_limit = client.post(f"/v2/reviews/{rev_bad['id']}/fix", headers=hdr_w)
        assert r_fix_limit.status_code == 409
        assert r_fix_limit.json()["error"]["code"] == "fix_limit"

        # 6) Auto Mode: fail-closed without sandbox -> accept_no_sandbox -> pause -> resume -> budget_exhausted -> cancel
        r_auto_nosb = client.post(
            f"/v2/sessions/{sid}/auto",
            headers=hdr_w,
            json={
                "goal": "Validate survival cohort robustness",
                "done_when": "Sensitivity analysis passes checks",
                "caps": {"max_steps": 5, "max_tokens": 50000, "max_active_min": 30, "max_spend_usd": 2.0},
            },
        )
        assert r_auto_nosb.status_code == 409
        assert r_auto_nosb.json()["error"]["code"] == "sandbox_required"

        r_auto = client.post(
            f"/v2/sessions/{sid}/auto",
            headers=hdr_w,
            json={
                "goal": "Validate survival cohort robustness",
                "done_when": "Sensitivity analysis passes checks",
                "caps": {"max_steps": 5, "max_tokens": 50000, "max_active_min": 30, "max_spend_usd": 2.0},
                "accept_no_sandbox": True,
            },
        )
        assert r_auto.status_code == 202
        aid = r_auto.json()["id"]
        assert r_auto.json()["state"] == "running"

        r_pause = client.post(f"/v2/auto/{aid}/pause", headers=hdr_w)
        assert r_pause.status_code == 200
        assert r_pause.json()["state"] == "paused"

        r_resume = client.post(f"/v2/auto/{aid}/resume", headers=hdr_w, json={"max_steps": 8})
        assert r_resume.status_code == 200
        assert r_resume.json()["state"] == "running"
        assert r_resume.json()["max_steps"] == 8

        # Pause and exhaust steps -> resume returns 409 budget_exhausted
        assert client.post(f"/v2/auto/{aid}/pause", headers=hdr_w).status_code == 200
        with store.tx() as db:
            db.execute("UPDATE auto_run SET steps = max_steps WHERE id = ?", (aid,))
        r_exhaust = client.post(f"/v2/auto/{aid}/resume", headers=hdr_w)
        assert r_exhaust.status_code == 409
        assert r_exhaust.json()["error"]["code"] == "budget_exhausted"

        r_auto_cancel = client.post(f"/v2/auto/{aid}/cancel", headers=hdr_w)
        assert r_auto_cancel.status_code == 200
        assert r_auto_cancel.json()["state"] == "cancelled"

        # 7) Approvals: create -> tampered action_sha256 (409 action_changed) -> approve session grant -> revoke
        r_ap = client.post(
            "/v2/approvals",
            headers=hdr_w,
            json={
                "session_id": sid,
                "trigger": "network",
                "rule": "network:api.crossref.org",
                "summary": "Fetch DOI metadata from Crossref",
                "action": {"host": "api.crossref.org", "method": "GET"},
            },
        )
        assert r_ap.status_code == 201
        apid = r_ap.json()["id"]
        action_sha = r_ap.json()["action_sha256"]

        assert len(client.get("/v2/approvals", params={"status": "pending"}, headers=hdr_r).json()["items"]) == 1

        r_tamper = client.post(
            f"/v2/approvals/{apid}/decide",
            headers=hdr_w,
            json={
                "decision": "approved",
                "action_sha256": "f" * 64,
                "scope": "session",
            },
        )
        assert r_tamper.status_code == 409
        assert r_tamper.json()["error"]["code"] == "action_changed"

        r_approve = client.post(
            f"/v2/approvals/{apid}/decide",
            headers=hdr_w,
            json={
                "decision": "approved",
                "action_sha256": action_sha,
                "scope": "session",
            },
        )
        assert r_approve.status_code == 200
        assert r_approve.json()["status"] == "approved"
        assert r_approve.json()["scope"] == "session"

        r_revoke = client.delete(f"/v2/grants/{apid}", headers=hdr_w)
        assert r_revoke.status_code == 200
        assert r_revoke.json()["revoked"] is True

        # 8) Fork session -> copies items <= through_seq and preserves project memories & artifacts
        sess_info = client.get(f"/v2/sessions/{sid}", headers=hdr_r).json()
        fork_seq = min(4, sess_info["last_seq"])
        r_fork = client.post(
            f"/v2/sessions/{sid}/fork",
            headers=hdr_w,
            json={"through_seq": fork_seq},
        )
        assert r_fork.status_code == 201
        fork_data = r_fork.json()
        assert fork_data["parent_id"] == sid
        assert fork_data["fork_seq"] == fork_seq
        assert fork_data["last_seq"] == fork_seq
        assert fork_data["memories_preserved"] >= 1
        assert fork_data["artifacts_preserved"] >= 1
        fork_items = client.get(
            f"/v2/sessions/{fork_data['id']}/items", headers=hdr_r
        ).json()["items"]
        assert [it["seq"] for it in fork_items] == list(range(1, fork_seq + 1))
        assert all(it.get("turn_id") is None for it in fork_items)

        # 9) Export: unresolved block secret returns 409 export_blocked; after redaction HTML & RO-Crate ZIP succeed
        r_html_blocked = client.post(f"/v2/sessions/{sid}/export/html", headers=hdr_w)
        assert r_html_blocked.status_code == 409
        assert r_html_blocked.json()["error"]["code"] == "export_blocked"

        # Redact the synthetic provider key from all session items before exporting
        all_items = client.get(f"/v2/sessions/{sid}/items", headers=hdr_r).json()["items"]
        secret_seqs = [
            it["seq"]
            for it in all_items
            if "sk-fake-1234567890abcdefghij1234" in str(it.get("text") or "")
        ]
        assert secret_seqs
        r_red_sec = client.post(
            f"/v2/sessions/{sid}/redact",
            headers=hdr_w,
            json={"seqs": secret_seqs, "text": "sk-fake-1234567890abcdefghij1234", "replacement": "[removed:provider_key]"},
        )
        assert r_red_sec.status_code == 200

        r_repro = client.post(
            f"/v2/sessions/{sid}/export/repro",
            headers=hdr_w,
            json={"format": "py"},
        )
        assert r_repro.status_code == 200
        assert "osd.report" in r_repro.text

        r_html = client.post(f"/v2/sessions/{sid}/export/html", headers=hdr_w)
        assert r_html.status_code == 200
        html_doc = r_html.text
        assert 'http-equiv="Content-Security-Policy"' in html_doc
        assert "default-src &#x27;none&#x27;" in html_doc or "default-src 'none'" in html_doc
        assert "<script>alert(1)</script>" not in html_doc
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_doc
        assert "javascript:alert(1)" not in html_doc
        assert "sk-fake-1234567890abcdefghij1234" not in html_doc
        assert "[removed:provider_key]" in html_doc

        # Preflight + stale preflight 409 + valid RO-Crate ZIP with checksums.sha256
        r_pf = client.post(
            "/v2/exports/preflight",
            headers=hdr_w,
            json={"formats": ["zip"], "session_id": sid},
        )
        assert r_pf.status_code == 200
        pf_sha = r_pf.json()["preflight_sha256"]

        r_stale = client.post(
            f"/v2/sessions/{sid}/export/bundle",
            headers=hdr_w,
            json={"preflight_sha256": "a" * 64},
        )
        assert r_stale.status_code == 409
        assert r_stale.json()["error"]["code"] == "preflight_stale"

        r_zip = client.post(
            f"/v2/sessions/{sid}/export/bundle",
            headers=hdr_w,
            json={"preflight_sha256": pf_sha, "license": "CC-BY-4.0"},
        )
        assert r_zip.status_code == 200
        assert r_zip.headers["content-type"] == "application/zip"

        with zipfile.ZipFile(io.BytesIO(r_zip.content)) as zf:
            names_in_zip = zf.namelist()
            root_prefix = names_in_zip[0].split("/", 1)[0] + "/"
            assert f"{root_prefix}ro-crate-metadata.json" in names_in_zip
            assert f"{root_prefix}checksums.sha256" in names_in_zip
            assert f"{root_prefix}report.html" in names_in_zip
            crate = json.loads(zf.read(f"{root_prefix}ro-crate-metadata.json").decode("utf-8"))
            assert crate["@context"] == "https://w3id.org/ro/crate/1.2/context"

            checksum_lines = [
                ln.strip()
                for ln in zf.read(f"{root_prefix}checksums.sha256").decode("utf-8").splitlines()
                if ln.strip()
            ]
            assert len(checksum_lines) >= 5
            for line in checksum_lines:
                expected_hex, rel_path = line.split("  ", 1)
                actual_hex = hashlib.sha256(zf.read(f"{root_prefix}{rel_path}")).hexdigest()
                assert actual_hex == expected_hex, f"checksum mismatch for {rel_path}"

            # Secret must never appear in report.html inside the bundle
            bundled_html = zf.read(f"{root_prefix}report.html").decode("utf-8")
            assert "sk-fake-1234567890abcdefghij1234" not in bundled_html

        # 10) /v2/ws Hello -> Welcome -> Event replay -> CaughtUp -> reconnect cursor resume (zero gaps/dups)
        total_before = client.get(f"/v2/sessions/{sid}", headers=hdr_r).json()["last_seq"]
        assert total_before >= 6
        cursors: dict[str, int] = {}
        seen_seqs: list[int] = []

        ws_headers = {
            "Origin": ORIGIN,
            "Cookie": _ws_cookie_header(sec),
        }
        with client.websocket_connect(WS_URL, headers=ws_headers) as ws:
            ws.send_text(
                msgspec.json.encode(Hello(proto=2, subs=[Cursor(sid, 0)])).decode("utf-8")
            )
            welcome = SERVER_FRAME_DECODER.decode(ws.receive_text())
            assert isinstance(welcome, Welcome)
            assert welcome.proto == 2
            while True:
                frame = SERVER_FRAME_DECODER.decode(ws.receive_text())
                if isinstance(frame, Event):
                    assert apply_client_event(cursors, frame) == "applied"
                    seen_seqs.append(frame.seq)
                elif isinstance(frame, CaughtUp):
                    assert frame.session_id == sid
                    assert frame.seq == total_before
                    break

        assert seen_seqs == list(range(1, total_before + 1))

        # Append two new durable items while disconnected
        append_item(store.conn, sid, "assistant", AssistantMsg(), text="Post-reconnect item 1")
        append_item(store.conn, sid, "assistant", AssistantMsg(), text="Post-reconnect item 2")
        total_after = total_before + 2

        # Reconnect using saved cursor: only new seqs delivered, zero duplicates or gaps
        with client.websocket_connect(WS_URL, headers=ws_headers) as ws:
            ws.send_text(
                msgspec.json.encode(
                    Hello(proto=2, subs=[Cursor(sid, cursors[sid])])
                ).decode("utf-8")
            )
            welcome2 = SERVER_FRAME_DECODER.decode(ws.receive_text())
            assert isinstance(welcome2, Welcome)
            resumed_seqs: list[int] = []
            while True:
                frame = SERVER_FRAME_DECODER.decode(ws.receive_text())
                if isinstance(frame, Event):
                    assert apply_client_event(cursors, frame) == "applied"
                    resumed_seqs.append(frame.seq)
                elif isinstance(frame, CaughtUp):
                    assert frame.seq == total_after
                    break

            # Exercise dynamic Sub + Unsub on live socket
            ws.send_text(
                msgspec.json.encode(Sub(session_id=fork_data["id"], after=0)).decode("utf-8")
            )
            fork_ws_seqs: list[int] = []
            while True:
                frame = SERVER_FRAME_DECODER.decode(ws.receive_text())
                if isinstance(frame, Event) and frame.session_id == fork_data["id"]:
                    fork_ws_seqs.append(frame.seq)
                elif isinstance(frame, CaughtUp) and frame.session_id == fork_data["id"]:
                    break
            assert fork_ws_seqs == list(range(1, fork_seq + 1))
            ws.send_text(
                msgspec.json.encode(Unsub(session_id=fork_data["id"])).decode("utf-8")
            )

        assert resumed_seqs == [total_before + 1, total_before + 2]
        assert seen_seqs + resumed_seqs == list(range(1, total_after + 1))

        # 11) Session redaction removes sensitive string from transcript & FTS search
        append_item(
            store.conn,
            sid,
            "assistant",
            AssistantMsg(),
            text="Temporary sensitive marker CANARY_TOKEN_998123.",
        )
        last_seq_now = client.get(f"/v2/sessions/{sid}", headers=hdr_r).json()["last_seq"]
        assert (
            len(
                client.get(
                    "/v2/search", params={"q": "CANARY_TOKEN_998123"}, headers=hdr_r
                ).json()["items"]
            )
            == 1
        )
        r_red = client.post(
            f"/v2/sessions/{sid}/redact",
            headers=hdr_w,
            json={"seqs": [last_seq_now], "text": "CANARY_TOKEN_998123"},
        )
        assert r_red.status_code == 200
        assert r_red.json()["items_redacted"] == 1
        assert (
            client.get(
                "/v2/search", params={"q": "CANARY_TOKEN_998123"}, headers=hdr_r
            ).json()["items"]
            == []
        )

    store.close()


def test_bare_create_app_requires_injected_stage1_reviewer(tmp_path: Path) -> None:
    """Bare create_app(store) without stage1_reviewer returns 503 (no duplicate fallback)."""
    store = StoreDB(tmp_path / "default_rev.sqlite")
    sec = _make_security()
    app = create_app(store, security=sec)

    with TestClient(app, base_url=BASE_URL) as client:
        hdr_w = _auth_headers(sec, mutate=True)
        pid = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "DefaultRev", "root_path": str(tmp_path / "dr")},
        ).json()["id"]
        sid = client.post(
            f"/v2/projects/{pid}/sessions",
            headers=hdr_w,
            json={"title": "Gate Check"},
        ).json()["id"]

        append_item(
            store.conn,
            sid,
            "assistant",
            AssistantMsg(),
            text="Unresolved {{missing_metric:.2f}} and impossible p = 1.85.",
        )
        r_rev = client.post(f"/v2/sessions/{sid}/reviews", headers=hdr_w, json={})
        assert r_rev.status_code == 503
        assert r_rev.json()["error"]["code"] == "reviewer_unavailable"

    store.close()
