"""Comprehensive O17a Branch C regression & full E2E boot/login/2-turn/tool/approval/WS/restart suite."""

from __future__ import annotations

import asyncio
import io
import json
import os
import stat
import time
import zipfile
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import msgspec
import pytest
from starlette.testclient import TestClient

import openscidesk.v1_app as v1_app
from openscidesk.api.app import StubIsolationPort, create_app, emit_launch_credentials
from openscidesk.api.cell_exec import _RunCellHost
from openscidesk.api.security import (
    ApiHttpError,
    SecurityConfig,
    check_optional_if_match,
    require_if_match,
)
from openscidesk.api.ws import (
    SERVER_FRAME_DECODER,
    CaughtUp,
    Cursor,
    Event,
    Hello,
    Live,
    Welcome,
)
from openscidesk.api.ws_pump import LIVE_MAX_BYTES, WsPump
from openscidesk.control.events import AssistantMsg, Code, TurnEnd, UserMsg
from openscidesk.control.ledger import (
    append_item,
    finish_run,
    now_ms,
    record_reported_value,
    record_run_start,
)
from openscidesk.review.lookups import CitationRecord, SqliteCitationCache
from openscidesk.runtime.build import RuntimeConfig, build_runtime
from openscidesk.runtime.ports import (
    JobSpec,
    JobState,
    LlmEvent,
    LlmRequest,
    Price,
    Runtime,
)
from openscidesk.store import DEFAULT_DB_FILENAME, InstanceLockedError, StoreDB

BASE_URL = "http://127.0.0.1:8765"
WS_URL = "ws://127.0.0.1:8765/v2/ws"
ORIGIN = "http://127.0.0.1:8765"


def _sec(port: int | None = 8765) -> SecurityConfig:
    return SecurityConfig(
        auth_token="o17a-test-bearer-token-v1",
        launch_token="o17a-test-launch-token-v1",
        server_port=port,
    )


def _hdr(sec: SecurityConfig, *, mutate: bool = False) -> dict[str, str]:
    h = {"Authorization": f"Bearer {sec.auth_token}", "Origin": ORIGIN}
    if mutate:
        h["X-OSD"] = "1"
    return h


class _ScriptedLlm:
    """Deterministic multi-round LlmPort recording every LlmRequest for assertions."""

    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.requests: list[LlmRequest] = []

    async def stream(self, req: LlmRequest) -> AsyncIterator[LlmEvent]:
        self.requests.append(req)
        events = self._handler(len(self.requests), req)
        if asyncio.iscoroutine(events):
            events = await events
        for ev in events:
            yield ev

    async def json(
        self, req: LlmRequest, schema: Mapping[str, Any]
    ) -> tuple[bytes, LlmEvent]:
        self.requests.append(req)
        return b'{"findings": []}', LlmEvent(kind="end", usage=(120, 40, 0), stop="end")

    def count(self, req: LlmRequest) -> int:
        return 32

    def price(self, model: str) -> Price | None:
        return Price(1_000_000, 3_000_000, 100_000)

    async def models(self, provider: str) -> list[str]:
        return ["scripted-model"]


def _with_llm_runtime(ws: Path, data_dir: Path, llm: Any) -> Runtime:
    base = build_runtime(RuntimeConfig(workspace=ws, data_dir=data_dir, probe_isolation=False))
    return Runtime(
        kernels=base.kernels,
        host=base.host,
        llm=llm,
        isolation=base.isolation,
        credentials=base.credentials,
        compute=base.compute,
        mcp=base.mcp,
        egress=base.egress,
    )


# ---------------------------------------------------------------------------
# 1. FULL E2E: build_v1_app boot -> emitted token login -> Turn 1 run_python
#    with approval over /v2/ws -> answer -> Turn 2 history -> shutdown -> restart
#    + DataDirLock contention rejection (P0 #3, #5, #7, #8; P1 #10, #14, #20)
# ---------------------------------------------------------------------------


def test_full_e2e_boot_login_two_turns_tool_approval_ws_restart_and_lock(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "state"
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()
    token_file = tmp_path / "launch.url"
    sec = _sec(port=8765)

    # P0 #5: Emit launch URL + 0600 token file.
    buf = io.StringIO()
    url = emit_launch_credentials(
        sec, host="127.0.0.1", port=8765, token_file=token_file, stream=buf
    )
    assert url == f"http://127.0.0.1:8765/#token={sec.launch_token}"
    assert url in buf.getvalue()
    assert token_file.read_text("utf-8").strip() == url
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    parsed_launch_token = url.split("#token=", 1)[1]

    def _script(call_no: int, req: LlmRequest) -> list[LlmEvent]:
        tool_names = {t["name"] for t in req.tools}
        assert {"run_python", "run_bash", "read_file", "write_file", "ls", "grep"}.issubset(
            tool_names
        )
        if call_no == 1:
            return [
                LlmEvent(
                    kind="tool_call",
                    tool={
                        "id": "call_py_1",
                        "name": "run_python",
                        "args": {
                            "code": "print('E2E_PY_OK')\nosd.report('hr_e2e', 0.68, n=50)\n",
                            "title": "Primary HR calculation",
                        },
                    },
                ),
                LlmEvent(kind="end", usage=(40, 20, 0), stop="tool_use"),
            ]
        if call_no == 2:
            # Round 2 of Turn 1 MUST contain assistant tool_calls before tool result.
            roles = [m["role"] for m in req.messages]
            assert roles[-2:] == ["assistant", "tool"], req.messages
            assert "E2E_PY_OK" in str(req.messages[-1]["content"])
            return [
                LlmEvent(kind="text", text="Computed HR = 0.68 (n = 50)."),
                LlmEvent(kind="end", usage=(60, 18, 0), stop="end"),
            ]
        # Turn 2 MUST include Turn 1's history!
        joined = json.dumps(req.messages)
        assert "Compute primary HR" in joined
        assert "Computed HR = 0.68" in joined
        return [
            LlmEvent(kind="text", text="Turn 2 confirmed HR = 0.68 from Turn 1."),
            LlmEvent(kind="end", usage=(80, 16, 0), stop="end"),
        ]

    llm = _ScriptedLlm(_script)
    rt = _with_llm_runtime(ws_dir, data_dir, llm)
    app = v1_app.build_v1_app(
        data_dir=data_dir, workspace=ws_dir, runtime=rt, security=sec, ws_hello_timeout_s=2.0
    )

    # P0 #7: Must use DEFAULT_DB_FILENAME ("openscidesk.db"), NOT "openscidesk.sqlite".
    assert (data_dir / DEFAULT_DB_FILENAME).is_file()
    assert not (data_dir / "openscidesk.sqlite").exists()

    # P0 #8: Second instance on same data_dir is rejected immediately by DataDirLock.
    with pytest.raises(InstanceLockedError):
        v1_app.build_v1_app(data_dir=data_dir, workspace=ws_dir)

    with TestClient(app, base_url=BASE_URL) as client:
        # Authenticate using the emitted one-time launch token (sets port-scoped HMAC cookie).
        r_login = client.post(
            "/v2/auth/session",
            headers={"Origin": ORIGIN, "X-OSD": "1"},
            json={"token": parsed_launch_token},
        )
        assert r_login.status_code == 200
        set_cookie = r_login.headers.get("set-cookie", "")
        assert "osd_session_8765=" in set_cookie
        assert sec.auth_token not in set_cookie  # Never raw bearer token in cookie!

        hdr_w = {"Origin": ORIGIN, "X-OSD": "1"}
        hdr_r = {"Origin": ORIGIN}

        pid = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "E2E Study", "root_path": str(ws_dir)},
        ).json()["id"]
        sid = client.post(
            f"/v2/projects/{pid}/sessions",
            headers=hdr_w,
            json={"title": "Main Chat"},
        ).json()["id"]

        # Open /v2/ws with the logged-in cookie BEFORE launching Turn 1.
        cookie_val = client.cookies.get("osd_session_8765")
        assert cookie_val and cookie_val != sec.auth_token
        with client.websocket_connect(
            WS_URL,
            headers={"Origin": ORIGIN, "Cookie": f"osd_session_8765={cookie_val}"},
        ) as ws:
            ws.send_text(
                msgspec.json.encode(Hello(proto=2, subs=[Cursor(sid, 0)])).decode("utf-8")
            )
            assert isinstance(SERVER_FRAME_DECODER.decode(ws.receive_text()), Welcome)
            assert isinstance(SERVER_FRAME_DECODER.decode(ws.receive_text()), CaughtUp)

            # Turn 1: calls run_python -> triggers ApprovalGate -> pushed immediately over WS (P1 #10)!
            r_t1 = client.post(
                f"/v2/sessions/{sid}/turns",
                headers=hdr_w,
                json={"text": "Compute primary HR"},
            )
            assert r_t1.status_code == 202
            t1_id = r_t1.json()["id"]

            seen_kinds: list[str] = []
            approval_id: str | None = None
            action_sha: str | None = None
            while approval_id is None:
                frame = SERVER_FRAME_DECODER.decode(ws.receive_text())
                if isinstance(frame, Event):
                    kind = frame.item.data.kind if hasattr(frame.item.data, "kind") else type(frame.item.data).__name__
                    seen_kinds.append(kind)
                    if type(frame.item.data).__name__ == "ApprovalAsk":
                        approval_id = frame.item.data.approval_id
                        action_sha = frame.item.data.action_sha256

            assert approval_id is not None and action_sha is not None
            # Mid-turn items were pushed BEFORE turn completed!
            assert "ApprovalAsk" in seen_kinds

            # Approve the tool call with an answer.
            r_dec = client.post(
                f"/v2/approvals/{approval_id}/decide",
                headers=hdr_w,
                json={
                    "decision": "approved",
                    "action_sha256": action_sha,
                    "scope": "once",
                    "answer": "Proceed on cohort B",
                },
            )
            assert r_dec.status_code == 200

            # Drain WS until TurnEnd arrives for Turn 1.
            turn1_done = False
            while not turn1_done:
                frame = SERVER_FRAME_DECODER.decode(ws.receive_text())
                if isinstance(frame, Event) and isinstance(frame.item.data, TurnEnd):
                    if frame.item.turn_id == t1_id:
                        turn1_done = True

        # Verify Turn 1 ran real Python and recorded hr_e2e = 0.68.
        vals = client.get(f"/v2/sessions/{sid}/values", headers=hdr_r).json()["items"]
        assert any(v["name"] == "hr_e2e" and float(v["value"]) == pytest.approx(0.68) for v in vals)

        # Turn 2: verifies Turn 1 history is present in LlmRequest.messages.
        r_t2 = client.post(
            f"/v2/sessions/{sid}/turns",
            headers=hdr_w,
            json={"text": "Repeat the HR from Turn 1"},
        )
        assert r_t2.status_code == 202
        t2_id = r_t2.json()["id"]
        for _ in range(50):
            st = client.get(f"/v2/turns/{t2_id}", headers=hdr_r).json()["status"]
            if st == "done":
                break
            time.sleep(0.02)
        assert client.get(f"/v2/turns/{t2_id}", headers=hdr_r).json()["status"] == "done"

    # After clean shutdown: DataDirLock is released; restarting sees persisted turns & values!
    sec2 = _sec(port=8765)
    app2 = v1_app.build_v1_app(data_dir=data_dir, workspace=ws_dir, security=sec2)
    with TestClient(app2, base_url=BASE_URL) as client2:
        items = client2.get(f"/v2/sessions/{sid}/items", headers=_hdr(sec2)).json()["items"]
        texts = [str(it.get("text") or "") for it in items]
        assert any("Computed HR = 0.68" in t for t in texts)
        assert any("Turn 2 confirmed HR = 0.68" in t for t in texts)
        vals2 = client2.get(f"/v2/sessions/{sid}/values", headers=_hdr(sec2)).json()["items"]
        assert any(v["name"] == "hr_e2e" for v in vals2)


# ---------------------------------------------------------------------------
# 2. P0 #4, P1 #11, P1 #14, P2 Auto Mode: auto_drive=True default, auto_ask
#    answer forwarding, /state cancel waking waiter, cancelled resume -> 409,
#    int64 cap bounds -> 422, TurnActiveConflictError -> 409
# ---------------------------------------------------------------------------


def test_auto_mode_drive_ask_answer_and_state_cancel_wakes_waiter(tmp_path: Path) -> None:
    data_dir = tmp_path / "auto_state"
    ws_dir = tmp_path / "auto_ws"
    ws_dir.mkdir()
    sec = _sec()

    seen_answers: list[str] = []

    def _script(call_no: int, req: LlmRequest) -> list[LlmEvent]:
        if call_no == 1:
            return [
                LlmEvent(
                    kind="tool_call",
                    tool={
                        "id": "ask_1",
                        "name": "auto_ask",
                        "args": {"question": "Which cohort?", "options": ["A", "B"]},
                    },
                ),
                LlmEvent(kind="end", usage=(20, 10, 0), stop="tool_use"),
            ]
        if call_no == 2:
            # Verify P1 #14: exact answer "Use cohort B" reached the model!
            tool_msg = req.messages[-1]
            seen_answers.append(str(tool_msg.get("content", "")))
            return [
                LlmEvent(
                    kind="tool_call",
                    tool={
                        "id": "fin_1",
                        "name": "auto_finish",
                        "args": {"met": True, "summary": f"Completed with {tool_msg['content']}"},
                    },
                ),
                LlmEvent(kind="end", usage=(25, 12, 0), stop="tool_use"),
            ]
        # Second auto run: ask a question and wait for /state cancelled
        return [
            LlmEvent(
                kind="tool_call",
                tool={"id": "ask_2", "name": "auto_ask", "args": {"question": "Proceed?"}},
            ),
            LlmEvent(kind="end", usage=(20, 10, 0), stop="tool_use"),
        ]

    llm = _ScriptedLlm(_script)
    rt = _with_llm_runtime(ws_dir, data_dir, llm)
    # Default auto_drive in build_v1_app MUST be True (P0 #4).
    app = v1_app.build_v1_app(data_dir=data_dir, workspace=ws_dir, runtime=rt, security=sec)
    assert app.state.ctx.auto_drive is True

    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "AutoP", "root_path": str(ws_dir)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "AutoS"}).json()["id"]

        # Int64 overflow cap -> 422 (NOT 500)
        r_ov = client.post(
            f"/v2/sessions/{sid}/auto",
            headers=hdr_w,
            json={
                "goal": "g",
                "done_when": "d",
                "caps": {"max_tokens": 1 << 64},
                "accept_no_sandbox": True,
            },
        )
        assert r_ov.status_code == 422

        # Start Auto Mode 1 -> auto_drive drives step 1 -> pauses at auto_ask
        r_a1 = client.post(
            f"/v2/sessions/{sid}/auto",
            headers=hdr_w,
            json={"goal": "Choose cohort", "done_when": "Cohort chosen", "accept_no_sandbox": True},
        )
        assert r_a1.status_code == 202
        aid1 = r_a1.json()["id"]

        pending: list[dict[str, Any]] = []
        for _ in range(80):
            pending = client.get(
                "/v2/approvals", params={"sid": sid, "status": "pending"}, headers=hdr_r
            ).json()["items"]
            if pending:
                break
            time.sleep(0.02)
        assert len(pending) == 1

        # Decide with answer="Use cohort B" -> model receives it and calls auto_finish!
        r_dec = client.post(
            f"/v2/approvals/{pending[0]['id']}/decide",
            headers=hdr_w,
            json={
                "decision": "approved",
                "action_sha256": pending[0]["action_sha256"],
                "scope": "once",
                "answer": "Use cohort B",
            },
        )
        assert r_dec.status_code == 200

        # Re-deciding an already-decided approval -> 409 approval_already_decided
        r_dec2 = client.post(
            f"/v2/approvals/{pending[0]['id']}/decide",
            headers=hdr_w,
            json={
                "decision": "denied",
                "action_sha256": pending[0]["action_sha256"],
                "scope": "once",
            },
        )
        assert r_dec2.status_code == 409
        assert r_dec2.json()["error"]["code"] == "approval_already_decided"

        for _ in range(80):
            st = client.get(f"/v2/auto/{aid1}", headers=hdr_r).json()["state"]
            if st == "done":
                break
            time.sleep(0.02)
        assert client.get(f"/v2/auto/{aid1}", headers=hdr_r).json()["state"] == "done"
        assert seen_answers == ["Use cohort B"]

        # Start Auto Mode 2 -> enters auto_ask -> cancel via POST /v2/auto/{aid}/state
        r_a2 = client.post(
            f"/v2/sessions/{sid}/auto",
            headers=hdr_w,
            json={"goal": "Cancel test", "done_when": "Never", "accept_no_sandbox": True},
        )
        assert r_a2.status_code == 202
        aid2 = r_a2.json()["id"]

        for _ in range(80):
            p2 = client.get(
                "/v2/approvals", params={"sid": sid, "status": "pending"}, headers=hdr_r
            ).json()["items"]
            if p2:
                break
            time.sleep(0.02)
        assert len(p2) == 1

        # P1 #11: /state -> cancelled MUST wake the waiter so the turn exits cleanly!
        r_sc = client.post(
            f"/v2/auto/{aid2}/state", headers=hdr_w, json={"to": "cancelled"}
        )
        assert r_sc.status_code == 200
        assert r_sc.json()["state"] == "cancelled"

        # Wait briefly and verify NO turn remains stuck in running/waiting.
        for _ in range(80):
            stuck = app.state.store.fetchall(
                "SELECT id FROM turn WHERE session_id = ? AND status IN ('running', 'waiting')",
                (sid,),
            )
            if not stuck:
                break
            time.sleep(0.02)
        assert stuck == []

        # Resuming a cancelled run MUST return 409!
        r_res_c = client.post(f"/v2/auto/{aid2}/resume", headers=hdr_w, json={})
        assert r_res_c.status_code == 409
        r_res_c2 = client.post(
            f"/v2/auto/{aid2}/state", headers=hdr_w, json={"to": "running"}
        )
        assert r_res_c2.status_code == 409


# ---------------------------------------------------------------------------
# 3. P0 #9 & Export P2s: 409 export_blocked, full redaction, ipynb format,
#    through_seq on runs, session-scoped artifacts, blob persistence across restart
# ---------------------------------------------------------------------------


def test_exports_block_secrets_redact_all_fields_scope_session_and_persist_blobs(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "exp.db"
    ws_dir = tmp_path / "exp_ws"
    ws_dir.mkdir()
    sec = _sec()
    store = StoreDB(db_path)
    app = create_app(store, security=sec)

    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "ExpProj", "root_path": str(ws_dir)}).json()["id"]
        sid_a = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "Session A"}).json()["id"]
        sid_b = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "Session B"}).json()["id"]

        # Session B has its own artifact that MUST NOT leak into Session A export!
        client.post(
            f"/v2/projects/{pid}/artifacts",
            headers=hdr_w,
            json={
                "path": "other_session.txt",
                "kind": "document",
                "title": "Other Session Doc",
                "mime": "text/plain",
                "content_text": "SECRET_FROM_SESSION_B",
                "session_id": sid_b,
            },
        )

        # Session A: Run 1 (clean, with /home/alice path -> action='auto' redaction)
        r1 = client.post(
            f"/v2/sessions/{sid_a}/runs",
            headers=hdr_w,
            json={
                "lang": "python",
                "title": "Run 1 by /home/alice/work",
                "code": "p = '/home/alice/data.csv'\nosd.report('val_one', 1.25)\n",
            },
        )
        assert r1.status_code == 201
        seq_after_run1 = client.get(f"/v2/sessions/{sid_a}", headers=hdr_r).json()["last_seq"]

        # Session A: Run 2 contains a blocked provider key in run code!
        r2 = client.post(
            f"/v2/sessions/{sid_a}/runs",
            headers=hdr_w,
            json={
                "lang": "python",
                "title": "Run 2 with key",
                "code": "key = '" + "sk-" + "proj-1234567890abcdefghij123456'\nosd.report('val_two', 2.5)\n",
            },
        )
        assert r2.status_code == 201

        # All export paths refuse with 409 export_blocked when Run 2 is included!
        for path, body in (
            (f"/v2/sessions/{sid_a}/export/html", {}),
            (f"/v2/sessions/{sid_a}/export/repro", {"format": "py"}),
            (f"/v2/sessions/{sid_a}/export/bundle", {}),
        ):
            resp = client.post(path, headers=hdr_w, json=body)
            assert resp.status_code == 409, (path, resp.text)
            assert resp.json()["error"]["code"] == "export_blocked"

        # With through_seq=seq_after_run1, Run 2 is EXCLUDED -> preflight has 0 blocks!
        r_pf = client.post(
            "/v2/exports/preflight",
            headers=hdr_w,
            json={"formats": ["ipynb"], "session_id": sid_a, "through_seq": seq_after_run1},
        )
        assert r_pf.status_code == 200
        pf_sha = r_pf.json()["preflight_sha256"]
        assert not any(h["action"] == "block" for h in r_pf.json()["hits"])

        # format="ipynb" returns actual .ipynb JSON (NOT HTML), with /home/alice redacted!
        r_ipynb = client.post(
            "/v2/exports",
            headers=hdr_w,
            json={
                "spec": {"formats": ["ipynb"], "session_id": sid_a, "through_seq": seq_after_run1},
                "preflight_sha256": pf_sha,
            },
        )
        assert r_ipynb.status_code == 201, r_ipynb.text
        exp_meta = r_ipynb.json()
        assert exp_meta["format"] == "ipynb"
        eid = exp_meta["id"]

        r_dl = client.get(f"/v2/exports/{eid}/file", headers=hdr_r)
        assert r_dl.status_code == 200
        assert "ipynb" in r_dl.headers["content-type"]
        nb = json.loads(r_dl.text)
        assert nb["nbformat"] == 4
        nb_str = r_dl.text
        assert "/home/alice" not in nb_str
        assert "sk-proj-" not in nb_str
        assert "val_two" not in nb_str

        # Session B artifact must NOT appear in Session A bundle!
        r_zip = client.post(
            f"/v2/sessions/{sid_a}/export/bundle",
            headers=hdr_w,
            json={"through_seq": seq_after_run1},
        )
        assert r_zip.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_zip.content)) as zf:
            all_names = " ".join(zf.namelist())
            assert "other_session.txt" not in all_names
            report_html = zf.read(next(n for n in zf.namelist() if n.endswith("report.html"))).decode("utf-8")
            assert "/home/alice" not in report_html

    store.close()

    # Restart with a fresh StoreDB + app instance: export blob MUST still be downloadable!
    store2 = StoreDB(db_path)
    app2 = create_app(store2, security=sec)
    with TestClient(app2, base_url=BASE_URL) as client2:
        r_after_restart = client2.get(f"/v2/exports/{eid}/file", headers=_hdr(sec))
        assert r_after_restart.status_code == 200
        assert json.loads(r_after_restart.text)["nbformat"] == 4
    store2.close()


# ---------------------------------------------------------------------------
# 4. P1 #17, #18 & Review P2s: all Stage 1 inputs, no user-code evidence,
#    Stage 2 full packet & cost_uusd, real fix turn, N+1 single-IN query
# ---------------------------------------------------------------------------


def test_review_stage1_inputs_no_user_code_stage2_packet_fix_turn_and_no_n_plus_1(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "rev_data"
    ws_dir = tmp_path / "rev_ws"
    ws_dir.mkdir()
    sec = _sec()

    seen_packets: list[str] = []

    async def _stage2_invoke(
        sys_prompt: str, packet_text: str, schema_bytes: bytes, timeout_s: float
    ) -> bytes:
        seen_packets.append(packet_text)
        return b'{"findings": []}'

    _stage2_invoke.last_cost_uusd = 420  # type: ignore[attr-defined]

    llm = _ScriptedLlm(
        lambda _n, _r: [
            LlmEvent(kind="text", text="Repaired response."),
            LlmEvent(kind="end", usage=(20, 10, 0), stop="end"),
        ]
    )
    rt = _with_llm_runtime(ws_dir, data_dir, llm)
    app = v1_app.build_v1_app(
        data_dir=data_dir,
        workspace=ws_dir,
        runtime=rt,
        security=sec,
        reviewer_invoke=_stage2_invoke,
        reviewer_model="fast-s2",
    )

    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "RevP", "root_path": str(ws_dir)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "RevS"}).json()["id"]

        # P1 #18: User-typed code item (NOT an executed run) MUST NOT ground claims!
        with app.state.store.tx() as db:
            append_item(db, sid, "user", Code(lang="python", code_sha256="0" * 64), text="# guess: 0.72")
            append_item(db, sid, "assistant", AssistantMsg(), text="HR = 0.72 in cohort.")
        r_ungrounded = client.post(f"/v2/sessions/{sid}/reviews", headers=hdr_w, json={})
        assert r_ungrounded.status_code == 201
        rules_u = {f["rule"] for f in r_ungrounded.json()["findings"]}
        assert "G15" in rules_u

        # Seed a retracted citation in cache & a NaN reported value & a finite reported value (n=50).
        with app.state.store.tx() as db:
            SqliteCitationCache(db).put(
                CitationRecord(
                    key="doi:10.1000/retracted",
                    lookup="found",
                    notice="retracted",
                    source="crossref",
                    checked_at=now_ms(),
                )
            )
        r_run = client.post(
            f"/v2/sessions/{sid}/runs",
            headers=hdr_w,
            json={
                "lang": "python",
                "code": (
                    "import math\n"
                    "osd.report('hr_ok', 0.72, n=50)\n"
                    "osd.report('bad_nan', float('nan'))\n"
                ),
            },
        )
        assert r_run.status_code == 201

        # Add a table artifact so Stage 2 packet receives runs + tables + sources.
        client.post(
            f"/v2/projects/{pid}/artifacts",
            headers=hdr_w,
            json={
                "path": "results/summary.csv",
                "kind": "table",
                "title": "Summary Table",
                "mime": "text/csv",
                "content_text": "metric,val\nhr,0.72\n",
                "run_id": r_run.json()["id"],
                "session_id": sid,
                "meta": {"rows": 1, "cols": 2},
            },
        )

        # P1 #17: Message with {{missing:.2f}} (G1), {{bad_nan:.2f}} (G9), wrong n=999 for {{hr_ok:.2f}} (G8),
        # missing file [t](nope.csv) (G11), and retracted DOI (G13).
        with app.state.store.tx() as db:
            append_item(
                db,
                sid,
                "assistant",
                AssistantMsg(),
                text=(
                    "Token {{missing:.2f}} and {{bad_nan:.2f}}. "
                    "In n = 999 patients, HR = {{hr_ok:.2f}}. "
                    "See [table](nope.csv) and 10.1000/retracted."
                ),
            )
        r_s1 = client.post(f"/v2/sessions/{sid}/reviews", headers=hdr_w, json={})
        assert r_s1.status_code == 201
        rev_data = r_s1.json()
        assert rev_data["gate_status"] == "fail"
        rules = {f["rule"] for f in rev_data["findings"]}
        assert {"G1", "G8", "G9", "G11", "G13"}.issubset(rules), rules

        # Stage 2 packet MUST include run code, table snippet, and reported value sources + cost_uusd!
        assert rev_data["cost_uusd"] == 420
        assert seen_packets
        pkt = seen_packets[-1]
        assert "osd.report('hr_ok'" in pkt
        assert "results/summary.csv" in pkt
        assert "rv:hr_ok" in pkt

        # Review fix launches a REAL repair turn (not a no-op 202)!
        r_fix = client.post(f"/v2/reviews/{rev_data['id']}/fix", headers=hdr_w)
        assert r_fix.status_code == 202
        fix_tid = r_fix.json()["turn_id"]
        assert fix_tid
        for _ in range(50):
            t_row = client.get(f"/v2/turns/{fix_tid}", headers=hdr_r).json()
            if t_row["status"] == "done":
                break
            time.sleep(0.02)
        assert t_row["origin"] == "review_fix"
        assert t_row["status"] == "done"

        # N+1 fix: create 8 more reviews and trace SQL query count on list_session_reviews.
        for _ in range(8):
            assert client.post(f"/v2/sessions/{sid}/reviews", headers=hdr_w, json={}).status_code == 201
        sql_log: list[str] = []
        app.state.store.conn.set_trace_callback(sql_log.append)
        try:
            r_list = client.get(f"/v2/sessions/{sid}/reviews", headers=hdr_r)
        finally:
            app.state.store.conn.set_trace_callback(None)
        assert r_list.status_code == 200
        assert len(r_list.json()["items"]) >= 10
        finding_queries = [q for q in sql_log if "FROM finding" in q]
        assert len(finding_queries) == 1, f"Expected 1 IN query, got {len(finding_queries)}"


# ---------------------------------------------------------------------------
# 5. P1 #19, #25 & Files P2: sandboxed download, mode preservation, atomic
#    locked PUT race, broken symlinks, RFC If-Match: * and ETag lists
# ---------------------------------------------------------------------------


def test_files_security_headers_mode_preservation_etag_lists_and_broken_symlink(
    tmp_path: Path,
) -> None:
    proj_dir = tmp_path / "fproj"
    proj_dir.mkdir()
    script = proj_dir / "run.sh"
    script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    os.chmod(script, 0o755)
    (proj_dir / "page.html").write_text("<script>alert(1)</script>", encoding="utf-8")
    (proj_dir / "dangling_link").symlink_to(proj_dir / "does_not_exist")

    store = StoreDB(tmp_path / "files.db")
    sec = _sec()
    app = create_app(store, security=sec)

    # RFC 9110 If-Match: * and comma-separated ETag lists (rejecting weak ETags)
    d = "a" * 64
    assert require_if_match({"If-Match": "*"}, d) == d
    assert require_if_match({"If-Match": f'"{"b"*64}", "{d}"'}, d) == d
    assert require_if_match({"If-Match": f'W/"{d}", "{d}"'}, d) == d
    with pytest.raises(ApiHttpError) as e_star:
        check_optional_if_match({"If-Match": "*"}, None)
    assert e_star.value.status_code == 412

    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "FP", "root_path": str(proj_dir)}).json()["id"]

        # Broken symlink in directory listing -> 200 (not 500!)
        r_ls = client.get(f"/v2/projects/{pid}/files", headers=hdr_r)
        assert r_ls.status_code == 200
        by_path = {it["path"]: it for it in r_ls.json()["items"]}
        assert by_path["dangling_link"]["broken_symlink"] is True

        # P1 #19: HTML download served as sandboxed attachment with nosniff!
        r_html = client.get(f"/v2/projects/{pid}/file", params={"path": "page.html"}, headers=hdr_r)
        assert r_html.status_code == 200
        assert r_html.headers["content-disposition"].startswith("attachment;")
        assert r_html.headers["x-content-type-options"] == "nosniff"
        assert r_html.headers["content-security-policy"] == "sandbox"

        # P1 #25: PUT preserves 0o755 executable mode and supports If-Match: *
        r_put = client.put(
            f"/v2/projects/{pid}/file",
            params={"path": "run.sh"},
            headers={**hdr_w, "If-Match": "*"},
            content=b"#!/bin/sh\necho v2\n",
        )
        assert r_put.status_code == 200
        assert stat.S_IMODE(script.stat().st_mode) == 0o755

    store.close()


# ---------------------------------------------------------------------------
# 6. P1 #21, #22, #23, #24 & 12-Method _RunCellHost
# ---------------------------------------------------------------------------


def test_kernel_crash_recovery_lang_routing_project_cwd_env_lock_timeout_and_cell_host(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "kdata"
    cli_ws = tmp_path / "cli_ws"
    proj_ws = tmp_path / "project_ws"
    cli_ws.mkdir()
    proj_ws.mkdir()
    (proj_ws / "data.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    sec = _sec()

    app = v1_app.build_v1_app(data_dir=data_dir, workspace=cli_ws, security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_w = _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "KProj", "root_path": str(proj_ws)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "KSess"}).json()["id"]

        # P1 #23: Kernel cwd MUST be project.root_path (NOT CLI --workspace)!
        r_cwd = client.post(
            f"/v2/sessions/{sid}/runs",
            headers=hdr_w,
            json={"lang": "python", "code": "import os; print(os.getcwd())"},
        )
        assert r_cwd.status_code == 201
        assert r_cwd.json()["status"] == "ok"
        assert str(proj_ws.resolve()) in r_cwd.json()["output"]
        assert r_cwd.json()["kernel_epoch"] == 0

        # P1 #22: bash routes to HostPort.bash() (not Python!) and R without driver -> 422!
        r_bash = client.post(
            f"/v2/sessions/{sid}/runs",
            headers=hdr_w,
            json={"lang": "bash", "code": "echo BASH_WORKS && pwd"},
        )
        assert r_bash.status_code == 201
        assert r_bash.json()["status"] == "ok"
        assert "BASH_WORKS" in r_bash.json()["output"]
        assert str(proj_ws.resolve()) in r_bash.json()["output"]

        r_r = client.post(
            f"/v2/sessions/{sid}/runs",
            headers=hdr_w,
            json={"lang": "r", "code": "cat(1 + 1)"},
        )
        assert r_r.status_code == 422

        # P1 #21: Crash worker with os._exit(3) -> next cell auto-restarts with epoch >= 1!
        r_crash = client.post(
            f"/v2/sessions/{sid}/runs",
            headers=hdr_w,
            json={"lang": "python", "code": "import os; os._exit(3)"},
        )
        assert r_crash.status_code == 201
        assert r_crash.json()["status"] == "error"

        r_after = client.post(
            f"/v2/sessions/{sid}/runs",
            headers=hdr_w,
            json={"lang": "python", "code": "print('RECOVERED_AFTER_CRASH')"},
        )
        assert r_after.status_code == 201
        assert r_after.json()["status"] == "ok"
        assert "RECOVERED_AFTER_CRASH" in r_after.json()["output"]
        assert r_after.json()["kernel_epoch"] >= 1

        # Explicit POST /v2/sessions/{sid}/kernel/restart bumps epoch further!
        prev_epoch = r_after.json()["kernel_epoch"]
        r_rst = client.post(
            f"/v2/sessions/{sid}/kernel/restart", headers=hdr_w, json={"lang": "python"}
        )
        assert r_rst.status_code == 200
        assert r_rst.json()["kernel_epoch"] == prev_epoch + 1

        # P1 #24: Timed-out env_lock does NOT flip an ok cell to error!
        orig_env_lock = app.state.ctx.kernel.env_lock

        async def _slow_env_lock(_kid: str) -> bytes:
            raise asyncio.TimeoutError("simulated lock timeout")

        app.state.ctx.kernel.env_lock = _slow_env_lock  # type: ignore[method-assign]
        try:
            r_lock = client.post(
                f"/v2/sessions/{sid}/runs",
                headers=hdr_w,
                json={"lang": "python", "code": "print('CELL_STILL_OK')"},
            )
        finally:
            app.state.ctx.kernel.env_lock = orig_env_lock  # type: ignore[method-assign]
        assert r_lock.status_code == 201
        assert r_lock.json()["status"] == "ok"
        env_raw = app.state.store.get_blob(r_lock.json()["env_sha256"]).decode("utf-8")
        assert "lock unavailable" in env_raw

        # Exercise _RunCellHost 12 methods cleanly!
        class _FakeCompute:
            async def submit(self, job: JobSpec) -> str:
                return "job_999"

            async def poll(self, host: str, refs: Sequence[str]) -> list[JobState]:
                return [JobState(ref=refs[0], state="running", exit_code=None, core_hours=0.1)]

        app.state.ctx.compute = _FakeCompute()
        run_id = "r_cellhost_test"
        with app.state.store._lock:
            record_run_start(
                app.state.store.conn,
                run_id=run_id,
                project_id=pid,
                session_id=sid,
                turn_id=None,
                title="CellHost12",
                lang="python",
                code="pass",
                status="running",
                blob_dir=app.state.store.blobs_dir,
            )
        bridge = _RunCellHost(
            app.state.ctx, project_id=pid, project_root=str(proj_ws), session_id=sid
        )

        async def _exercise_12() -> None:
            assert (await bridge.call(run_id, "report", {"name": "m1", "value": 3.14}))["name"] == "m1"
            (proj_ws / "fig.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
            (proj_ws / "note.txt").write_text("hello", encoding="utf-8")
            assert await bridge.call(run_id, "save", {"path": "note.txt", "title": "Note"})
            assert await bridge.call(run_id, "figure", {"path": "fig.png", "caption": "Fig 1", "dpi": 150})
            assert await bridge.call(run_id, "table", {"path": "data.csv", "caption": "Tbl 1", "index": False})
            loaded = await bridge.call(run_id, "load", {"ref": "data.csv"})
            assert Path(loaded).is_file()
            inp_p = await bridge.call(run_id, "input", {"path": "data.csv"})
            assert Path(inp_p).is_file() and len(bridge.inputs) == 1
            assert await bridge.call(run_id, "progress", {"done": 0.5, "note": "half"}) is None
            ls_res = await bridge.call(run_id, "tool", {"name": "ls", "args": {}})
            assert "data.csv" in str(ls_res)
            # llm, ask, submit, job
            orig_llm = app.state.ctx.turn_loop.llm
            app.state.ctx.turn_loop.llm = _ScriptedLlm(
                lambda _n, _r: [
                    LlmEvent(kind="text", text="CELL_LLM_OK"),
                    LlmEvent(kind="end", usage=(10, 5, 0), stop="end"),
                ]
            )
            try:
                assert await bridge.call(run_id, "llm", {"prompt": "hi"}) == "CELL_LLM_OK"
            finally:
                app.state.ctx.turn_loop.llm = orig_llm

            async def _answer_soon() -> None:
                for _ in range(50):
                    if app.state.ctx.approval_waiters:
                        aid_k = next(iter(app.state.ctx.approval_waiters))
                        app.state.ctx.resolve_approval_waiter(aid_k, ("approved", "CELL_ASK_ANS"))
                        return
                    await asyncio.sleep(0.01)

            ans_task = asyncio.create_task(_answer_soon())
            try:
                assert await bridge.call(run_id, "ask", {"question": "Pick one", "options": ["X"]}) == "CELL_ASK_ANS"
            finally:
                await ans_task
            async def _approve_remote_job() -> None:
                for _ in range(50):
                    if app.state.ctx.approval_waiters:
                        aid_k = next(iter(app.state.ctx.approval_waiters))
                        ap_row = app.state.store.fetchone(
                            "SELECT action_sha256 FROM approval WHERE id = ?", (aid_k,)
                        )
                        assert ap_row is not None
                        with app.state.store._lock:
                            app.state.ctx.approvals.decide(
                                aid_k,
                                decision="approved",
                                action_sha256=str(ap_row["action_sha256"]),
                                scope="once",
                            )
                        app.state.ctx.resolve_approval_waiter(aid_k, ("approved", None))
                        return
                    await asyncio.sleep(0.01)

            sub_task = asyncio.create_task(_approve_remote_job())
            try:
                assert await bridge.call(run_id, "submit", {"host": "hpc", "script": "echo 1"}) == "job_999"
            finally:
                await sub_task
            jinfo = await bridge.call(run_id, "job", {"job_id": "job_999", "host": "hpc"})
            assert jinfo["state"] == "running"

        asyncio.run(_exercise_12())


# ---------------------------------------------------------------------------
# 7. P1 #28 & WS P2s: generation counter, live 64KB offset, late chunk drop,
#    bounded buffers, missing Origin allowed with Bearer auth
# ---------------------------------------------------------------------------


def test_ws_pump_generation_live_offset_late_drop_bounded_and_bearer_no_origin(
    tmp_path: Path,
) -> None:
    store = StoreDB(tmp_path / "ws_o17a.db")
    ts = now_ms()
    with store.tx() as db:
        db.execute(
            "INSERT INTO project (id, name, root_path, created_at) VALUES ('p1', 'P', ?, ?)",
            (str(tmp_path), ts),
        )
        db.execute(
            "INSERT INTO session (id, project_id, title, created_at, updated_at) VALUES ('s1', 'p1', 'S1', ?, ?)",
            (ts, ts),
        )
    for i in range(5):
        append_item(store.conn, "s1", "user", UserMsg(), text=f"msg-{i}")

    class _HookWs:
        def __init__(self, on_first_ev: Any) -> None:
            self.sent: list[str] = []
            self.on_first_ev = on_first_ev
            self.ev_count = 0

        async def send_text(self, data: str) -> None:
            self.sent.append(data)
            frame = SERVER_FRAME_DECODER.decode(data)
            if isinstance(frame, Event):
                self.ev_count += 1
                if self.ev_count == 1 and self.on_first_ev:
                    self.on_first_ev()

        async def receive_text(self) -> str:
            return msgspec.json.encode(Hello(proto=2, subs=[Cursor("s1", 0)])).decode("utf-8")

        async def close(self, code: int = 1000, reason: str = "") -> None:
            pass

    async def _run_pump_tests() -> None:
        # P1 #28a: Unsub mid-send stops immediately and does NOT resurrect cursor!
        pump_holder: list[WsPump] = []
        ws1 = _HookWs(lambda: pump_holder[0].unsubscribe("s1"))
        p1 = WsPump(ws1, boot_id="b1", db=store.conn)
        pump_holder.append(p1)
        assert await p1.handshake(authenticated=True, origin_allowed=True)
        await p1.flush_once()
        ev_seqs = [
            f.seq for f in (SERVER_FRAME_DECODER.decode(r) for r in ws1.sent) if isinstance(f, Event)
        ]
        assert ev_seqs == [1]
        assert "s1" not in p1.cursors

        # P1 #28b: Re-Sub(after=0) mid-send preserves cursor=0 and replays seq 1..5 cleanly!
        pump_holder2: list[WsPump] = []
        ws2 = _HookWs(lambda: pump_holder2[0].subscribe("s1", 0))
        p2 = WsPump(ws2, boot_id="b1", db=store.conn)
        pump_holder2.append(p2)
        assert await p2.handshake(authenticated=True, origin_allowed=True)
        await p2.flush_once()
        assert p2.cursors["s1"] == 0
        ws2.sent.clear()
        ws2.on_first_ev = None
        await p2.flush_once()
        replayed = [
            f.seq for f in (SERVER_FRAME_DECODER.decode(r) for r in ws2.sent) if isinstance(f, Event)
        ]
        assert replayed == [1, 2, 3, 4, 5]

        # Live offset tracking after 64 KB cap overflow!
        ws3 = _HookWs(None)
        p3 = WsPump(ws3, boot_id="b1", db=store.conn)
        assert await p3.handshake(authenticated=True, origin_allowed=True)
        await p3.flush_once()
        ws3.sent.clear()
        p3.push_live("s1", "t_live", "A" * 40_000)
        p3.push_live("s1", "t_live", "B" * 30_000)
        await p3.flush_once()
        lives1 = [f for f in (SERVER_FRAME_DECODER.decode(r) for r in ws3.sent) if isinstance(f, Live)]
        assert len(lives1) == 1 and lives1[0].off == 0 and len(lives1[0].text) == LIVE_MAX_BYTES
        ws3.sent.clear()
        p3.push_live("s1", "t_live", "TAIL123456")
        await p3.flush_once()
        lives2 = [f for f in (SERVER_FRAME_DECODER.decode(r) for r in ws3.sent) if isinstance(f, Live)]
        assert len(lives2) == 1 and lives2[0].off == 70_000 and lives2[0].text == "TAIL123456"

        # Late live chunks dropped after finish_live, and finished buffers evicted!
        p3.finish_live("s1", "t_live")
        for idx in range(300):
            p3.push_live("s1", f"turn_{idx}", "chunk")
            p3.finish_live("s1", f"turn_{idx}")
        assert len(p3._live) == 0
        ws3.sent.clear()
        p3.push_live("s1", "turn_299", "LATE_CHUNK_MUST_DROP")
        await p3.flush_once()
        assert not [f for f in (SERVER_FRAME_DECODER.decode(r) for r in ws3.sent) if isinstance(f, Live)]

    asyncio.run(_run_pump_tests())

    # WS missing Origin allowed when valid Authorization: Bearer is presented!
    sec = _sec()
    app = create_app(store, security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        with client.websocket_connect(
            WS_URL, headers={"Authorization": f"Bearer {sec.auth_token}"}
        ) as ws:
            ws.send_text(msgspec.json.encode(Hello(proto=2)).decode("utf-8"))
            assert isinstance(SERVER_FRAME_DECODER.decode(ws.receive_text()), Welcome)

    store.close()


# ---------------------------------------------------------------------------
# 8. API & Security P2s: DELETE project w/ live chats, session list filtering
#    + cursor, turn deleted/attachments/idempotency mismatch & concurrency,
#    approval turn_id check, settings secret rejection, tauri origin,
#    allow_non_loopback, fail-closed isolation
# ---------------------------------------------------------------------------


def test_api_and_security_p2_regressions(tmp_path: Path) -> None:
    # Fail-closed isolation
    assert StubIsolationPort().level() == "none"

    # SecurityConfig: tauri://localhost preserved + server's own origin allowed + allow_non_loopback
    sec_tauri = SecurityConfig(
        auth_token="tok-tauri",
        allowed_origins=frozenset({"tauri://localhost"}),
        server_port=8765,
    )
    assert sec_tauri.allowed_origins == frozenset({"tauri://localhost"})
    assert sec_tauri.is_origin_allowed("tauri://localhost", request_host="127.0.0.1:8765", request_scheme="http")
    assert sec_tauri.is_origin_allowed("http://127.0.0.1:8765", request_host="127.0.0.1:8765", request_scheme="http")
    assert not sec_tauri.is_origin_allowed("http://127.0.0.1:9999", request_host="127.0.0.1:8765", request_scheme="http")

    sec_lan = SecurityConfig(auth_token="tok-lan", allow_non_loopback=True, server_port=8765)
    assert sec_lan.is_host_allowed("192.168.1.42:8765")
    assert sec_lan.is_origin_allowed("http://192.168.1.42:8765", request_host="192.168.1.42:8765", request_scheme="http")
    assert sec_lan.cookie_name == "osd_session_8765"

    proj_dir = tmp_path / "p2_proj"
    proj_dir.mkdir()
    (proj_dir / "att.csv").write_text("a,b\n1,2\n", encoding="utf-8")

    store = StoreDB(tmp_path / "p2.db")
    sec = _sec()
    app = create_app(store, security=sec)

    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        assert client.get("/v2/health", headers={"Origin": ORIGIN}).json()["isolation"] == "none"

        # Settings: reject secret keys, allow benign keys
        for bad_payload in (
            {"openai_api_key": "sk-123"},
            {"github_token": "ghp_abc"},
            {"webhook_secret": "shh"},
            {"password": "pw"},
            {"nested": {"api_key": "sk-123"}},
        ):
            r_bad = client.patch("/v2/settings", headers=hdr_w, json=bad_payload)
            assert r_bad.status_code == 422, bad_payload
            assert r_bad.json()["error"]["code"] == "secret_not_allowed"
        assert client.patch("/v2/settings", headers=hdr_w, json={"max_tokens": 50000, "theme": "dark"}).status_code == 200

        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "P2", "root_path": str(proj_dir)}).json()["id"]

        # Session list filters kind='chat' by default, supports include_subagents & cursor pagination
        s1 = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "C1"}).json()["id"]
        s2 = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "C2"}).json()["id"]
        s3 = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "C3"}).json()["id"]
        sub_id = client.post(
            f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "Sub", "kind": "subagent"}
        ).json()["id"]

        page1 = client.get(f"/v2/projects/{pid}/sessions", params={"limit": 2}, headers=hdr_r).json()
        assert len(page1["items"]) == 2 and page1["next"] is not None
        assert all(it["kind"] == "chat" for it in page1["items"])
        page2 = client.get(
            f"/v2/projects/{pid}/sessions", params={"limit": 2, "cursor": page1["next"]}, headers=hdr_r
        ).json()
        all_chat_ids = {it["id"] for it in page1["items"] + page2["items"]}
        assert all_chat_ids == {s1, s2, s3}
        assert sub_id not in all_chat_ids

        with_sub = client.get(
            f"/v2/projects/{pid}/sessions", params={"include_subagents": "true"}, headers=hdr_r
        ).json()["items"]
        assert sub_id in {it["id"] for it in with_sub}

        # Trashed session rejects turns with 409 session_deleted!
        assert client.patch(f"/v2/sessions/{s3}", headers=hdr_w, json={"trash": True}).status_code == 200
        r_del_turn = client.post(f"/v2/sessions/{s3}/turns", headers=hdr_w, json={"text": "hi"})
        assert r_del_turn.status_code == 409
        assert r_del_turn.json()["error"]["code"] == "session_deleted"

        # Attachments honored & Idempotency-Key body mismatch -> 409 idempotency_conflict!
        r_att = client.post(
            f"/v2/sessions/{s1}/turns",
            headers={**hdr_w, "Idempotency-Key": "k-att-1"},
            json={"text": "Inspect attachment", "attachments": ["att.csv"]},
        )
        assert r_att.status_code == 202
        assert r_att.json()["attachments"][0]["path"] == "att.csv"
        r_same = client.post(
            f"/v2/sessions/{s1}/turns",
            headers={**hdr_w, "Idempotency-Key": "k-att-1"},
            json={"text": "Inspect attachment", "attachments": ["att.csv"]},
        )
        assert r_same.status_code == 200 and r_same.json()["id"] == r_att.json()["id"]
        r_diff = client.post(
            f"/v2/sessions/{s1}/turns",
            headers={**hdr_w, "Idempotency-Key": "k-att-1"},
            json={"text": "DIFFERENT PROMPT", "attachments": ["att.csv"]},
        )
        assert r_diff.status_code == 409
        assert r_diff.json()["error"]["code"] == "idempotency_conflict"

        # Bad turn_id on POST /v2/approvals -> 404 (not 500!)
        r_bad_ap = client.post(
            "/v2/approvals",
            headers=hdr_w,
            json={
                "session_id": s1,
                "turn_id": "t_nonexistent",
                "trigger": "tool",
                "rule": "tool:x",
                "summary": "x",
                "action": {"x": 1},
            },
        )
        assert r_bad_ap.status_code == 404

        # DELETE /v2/projects/{pid} with live chats succeeds cleanly (200, not 500!)
        r_del_proj = client.delete(f"/v2/projects/{pid}", headers=hdr_w)
        assert r_del_proj.status_code == 200
        assert r_del_proj.json()["deleted"] is True

    store.close()


# ---------------------------------------------------------------------------
# 9. P1 #20: Lifespan teardown cancels & awaits tasks BEFORE closing store
# ---------------------------------------------------------------------------


def test_lifespan_teardown_cancels_tasks_before_closing_store(tmp_path: Path) -> None:
    data_dir = tmp_path / "tear_data"
    ws_dir = tmp_path / "tear_ws"
    ws_dir.mkdir()
    sec = _sec()

    started = asyncio.Event()

    async def _slow_stream(call_no: int, req: LlmRequest) -> list[LlmEvent]:
        started.set()
        await asyncio.sleep(30.0)
        return [LlmEvent(kind="text", text="late"), LlmEvent(kind="end", usage=(1, 1, 0), stop="end")]

    llm = _ScriptedLlm(_slow_stream)
    rt = _with_llm_runtime(ws_dir, data_dir, llm)
    app = v1_app.build_v1_app(data_dir=data_dir, workspace=ws_dir, runtime=rt, security=sec)

    with TestClient(app, base_url=BASE_URL) as client:
        hdr_w = _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "TearP", "root_path": str(ws_dir)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "TearS"}).json()["id"]
        r_t = client.post(f"/v2/sessions/{sid}/turns", headers=hdr_w, json={"text": "sleep"})
        assert r_t.status_code == 202
        tid = r_t.json()["id"]
        time.sleep(0.05)
    # Exiting TestClient triggers lifespan shutdown: tasks MUST finish saving before store closes!
    check_store = StoreDB(data_dir / DEFAULT_DB_FILENAME)
    try:
        row = check_store.fetchone("SELECT status FROM turn WHERE id = ?", (tid,))
        assert row is not None
        assert row["status"] in ("cancelled", "interrupted"), row["status"]
    finally:
        check_store.close()


# ---------------------------------------------------------------------------
# 10. Concurrency regressions: P1 #25 PUT If-Match race & Idempotency-Key race
# ---------------------------------------------------------------------------


def test_concurrent_put_if_match_and_concurrent_idempotency_key_asgi(
    tmp_path: Path,
) -> None:
    import httpx

    proj_dir = tmp_path / "conc_proj"
    proj_dir.mkdir()
    target = proj_dir / "race.txt"
    target.write_bytes(b"initial")
    store = StoreDB(tmp_path / "conc.db")
    sec = _sec()

    async def _slow_llm(_n: int, _r: LlmRequest) -> list[LlmEvent]:
        await asyncio.sleep(0.05)
        return [
            LlmEvent(kind="text", text="done"),
            LlmEvent(kind="end", usage=(10, 5, 0), stop="end"),
        ]

    app = create_app(store, security=sec, llm=_ScriptedLlm(_slow_llm))

    async def _scenario() -> None:
        transport = httpx.ASGITransport(app=app)
        hdr_w = _hdr(sec, mutate=True)
        hdr_r = _hdr(sec)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as ac:
                pid = (
                    await ac.post("/v2/projects", headers=hdr_w, json={"name": "C", "root_path": str(proj_dir)})
                ).json()["id"]
                sid = (
                    await ac.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "CS"})
                ).json()["id"]

                sha0 = (
                    await ac.get(f"/v2/projects/{pid}/file", params={"path": "race.txt"}, headers=hdr_r)
                ).headers["x-file-sha256"]

                # Two concurrent PUTs with the same If-Match: strictly one 200 and one 412!
                r1, r2 = await asyncio.gather(
                    ac.put(
                        f"/v2/projects/{pid}/file",
                        params={"path": "race.txt"},
                        headers={**hdr_w, "If-Match": sha0},
                        content=b"writer-A",
                    ),
                    ac.put(
                        f"/v2/projects/{pid}/file",
                        params={"path": "race.txt"},
                        headers={**hdr_w, "If-Match": sha0},
                        content=b"writer-B",
                    ),
                )
                assert sorted([r1.status_code, r2.status_code]) == [200, 412]

                # Two concurrent identical POST /turns with the same Idempotency-Key -> {200, 202} same turn!
                t1, t2 = await asyncio.gather(
                    ac.post(
                        f"/v2/sessions/{sid}/turns",
                        headers={**hdr_w, "Idempotency-Key": "same-concurrent-key"},
                        json={"text": "Concurrent identical turn"},
                    ),
                    ac.post(
                        f"/v2/sessions/{sid}/turns",
                        headers={**hdr_w, "Idempotency-Key": "same-concurrent-key"},
                        json={"text": "Concurrent identical turn"},
                    ),
                )
                assert sorted([t1.status_code, t2.status_code]) == [200, 202]
                assert t1.json()["id"] == t2.json()["id"]

    asyncio.run(_scenario())
    store.close()


def test_o17b_tsv_octet_stream_preflight_matches_bundle_and_html(tmp_path: Path) -> None:
    """Cross-layer check: .tsv stored as octet-stream + reported_value yields identical preflight SHA across preflight/bundle/html."""
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    store = StoreDB(tmp_path / DEFAULT_DB_FILENAME)
    sec = SecurityConfig(launch_token="tok-tsv-preflight")
    app = create_app(store, security=sec)
    hdr_w = _hdr(sec, mutate=True)

    with TestClient(app, base_url=BASE_URL) as client:
        pid = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "TsvProj", "root_path": str(proj_dir)},
        ).json()["id"]
        sid = client.post(
            f"/v2/projects/{pid}/sessions",
            headers=hdr_w,
            json={"title": "TSV Session"},
        ).json()["id"]

        stamp = now_ms()
        run_id = "run_tsv_1"
        with store.tx() as db:
            record_run_start(
                db,
                run_id=run_id,
                project_id=pid,
                session_id=sid,
                turn_id=None,
                title="tsv run",
                lang="python",
                code="print('HR=0.72')",
                target="local",
                env_lock={"v": 1, "lang": "python", "packages": [["numpy", "2.0.0"]]},
                blob_dir=store.blobs_dir,
                ts=stamp,
            )
            record_reported_value(
                db,
                run_id=run_id,
                name="hr",
                value=0.72,
                unit="ratio",
                n=120,
            )
            finish_run(
                db,
                run_id=run_id,
                status="ok",
                output_bytes=b"HR=0.72\n",
                blob_dir=store.blobs_dir,
                ts=stamp,
            )
            tsv_bytes = b"gene\tlogFC\tpadj\nCOL1A1\t1.42\t0.003\n"
            tsv_sha = store.put_blob(tsv_bytes, created_at=stamp)
            db.execute(
                """INSERT INTO artifact (id, project_id, path, kind, title, created_at)
                   VALUES ('art_tsv', ?, 'results/de_genes.tsv', 'table', 'DE genes', ?)""",
                (pid, stamp),
            )
            db.execute(
                """INSERT INTO artifact_version (id, artifact_id, version_no, sha256, mime, run_id, meta, created_at)
                   VALUES ('av_tsv', 'art_tsv', 1, ?, 'application/octet-stream', ?, '{}', ?)""",
                (tsv_sha, run_id, stamp),
            )
            append_item(
                db,
                sid,
                "assistant",
                AssistantMsg(),
                text="Observed HR = 0.72 in results/de_genes.tsv.",
                run_id=run_id,
            )

        pf_resp = client.post(
            "/v2/exports/preflight",
            headers=hdr_w,
            json={"session_id": sid, "formats": ["zip"]},
        )
        assert pf_resp.status_code == 200, pf_resp.text
        pf_sha = pf_resp.json()["preflight_sha256"]
        assert pf_resp.json()["hits"] == []
        assert pf_resp.json()["not_scanned"] == []

        zip_resp = client.post(
            f"/v2/sessions/{sid}/export/bundle",
            headers=hdr_w,
            json={"preflight_sha256": pf_sha},
        )
        assert zip_resp.status_code == 200, zip_resp.text
        assert zip_resp.headers["x-preflight-sha256"] == pf_sha
        with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
            assert any(n.endswith("/artifacts/results/de_genes.tsv") for n in zf.namelist())

        html_resp = client.post(
            f"/v2/sessions/{sid}/export/html",
            headers=hdr_w,
            json={"preflight_sha256": pf_sha},
        )
        assert html_resp.status_code == 200, html_resp.text
        assert html_resp.headers["x-preflight-sha256"] == pf_sha

    store.close()
