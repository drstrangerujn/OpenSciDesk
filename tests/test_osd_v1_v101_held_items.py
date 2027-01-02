"""Regression tests for OpenSciDesk v1.0.1 held UI/API/runtime/schema fixes."""

from __future__ import annotations

import asyncio
import json
import pathlib
import sqlite3
from collections.abc import AsyncIterator, Mapping
from typing import Any

import pytest
from starlette.testclient import TestClient

from openscidesk.api.security import SecurityConfig
from openscidesk.control.events import AssistantMsg
from openscidesk.control.ledger import append_item
from openscidesk.runtime.llm import (
    ANTHROPIC_CACHE_1H,
    ANTHROPIC_CACHE_5M,
    build_anthropic_request,
    chatgpt_plan as plan_mod,
)
from openscidesk.runtime.llm.client import MultiProviderLlm, ProviderConfig
from openscidesk.runtime.llm._cache import ANTHROPIC_EXTENDED_CACHE_BETA
from openscidesk.runtime.ports import HttpReply, LlmRequest
from openscidesk.store.db import StoreDB
from openscidesk.v1_app import build_v1_app

NOW = 1_760_000_000_000
BASE_URL = "http://127.0.0.1:8765"
_ADDITIVE_INDEX_NAMES = (
    "artifact_project_live",
    "artifact_version_blob_created",
    "review_session_created",
    "share_export_project_created",
)


def _auth_headers(sec: SecurityConfig) -> dict[str, str]:
    tok = sec.mint_launch_token()
    return {"Authorization": f"Bearer {tok}", "X-OSD": "1"}


def _seed_project_and_session(
    store: StoreDB, project_id: str = "p1", session_id: str = "s1", title: str = "Main chat"
) -> None:
    with store.tx() as db:
        db.execute(
            "INSERT OR IGNORE INTO project(id, name, root_path, created_at) "
            "VALUES (?, ?, ?, ?)",
            (project_id, "OA Study", f"/tmp/{project_id}", NOW),
        )
        db.execute(
            "INSERT INTO session(id, project_id, origin, readonly, title, last_seq, created_at, updated_at) "
            "VALUES (?, ?, 'v1', 0, ?, 0, ?, ?)",
            (session_id, project_id, title, NOW, NOW),
        )


def test_anthropic_cache_1h_opt_in_and_rolling_breakpoints_skip_thinking() -> None:
    req = LlmRequest(
        model="claude-sonnet-4-5",
        system="Rigorous research rules.",
        messages=[
            {"role": "user", "content": "First"},
            {"role": "assistant", "content": ""},
            {"role": "user", "content": "Second"},
        ],
        max_output_tokens=4096,
        tools=[{"name": "run_cell", "description": "Execute Python", "parameters": {"type": "object", "properties": {"code": {"type": "string"}}}}],
        effort="medium",
        thinking=True,
    )
    anth_1h = build_anthropic_request(
        req,
        base_url="https://api.anthropic.com/v1",
        api_key="sk-test-anthropic-key-1234567890",
        model="claude-sonnet-4-5",
        extra_headers={"anthropic-beta": "foo-beta-1"},
        cache_ttl="1h",
    )
    assert anth_1h.headers["anthropic-beta"] == f"foo-beta-1,{ANTHROPIC_EXTENDED_CACHE_BETA}"
    anth_1h_body = json.loads(anth_1h.body.decode("utf-8"))
    assert anth_1h_body["system"][0]["cache_control"] == ANTHROPIC_CACHE_1H
    assert anth_1h_body["tools"][-1]["cache_control"] == ANTHROPIC_CACHE_1H
    assert anth_1h_body["messages"][-1]["content"][-1]["cache_control"] == ANTHROPIC_CACHE_1H

    multi_req = LlmRequest(
        model="claude-sonnet-4-5",
        system="Rules.",
        tools=[{"name": "t", "description": "d", "parameters": {"type": "object", "properties": {}}}],
        messages=[
            {"role": "user", "content": "u0"},
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "t0", "signature": "s0"}, {"type": "text", "text": "a0"}]},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": [{"type": "redacted_thinking", "data": "r1"}]},
            {"role": "user", "content": "u2"},
        ],
        max_output_tokens=4096,
    )
    multi_body = json.loads(
        build_anthropic_request(
            multi_req,
            base_url="https://api.anthropic.com/v1",
            api_key="sk-test-anthropic-key-1234567890",
            model="claude-sonnet-4-5",
        ).body.decode("utf-8")
    )
    bp_count = sum(
        1 for blk in (multi_body["system"] + multi_body["tools"]) if "cache_control" in blk
    )
    for m in multi_body["messages"]:
        for blk in m["content"]:
            if "cache_control" in blk:
                assert blk["type"] not in ("thinking", "redacted_thinking")
                bp_count += 1
    assert bp_count == 4
    assert multi_body["messages"][2]["content"][-1]["cache_control"] == ANTHROPIC_CACHE_5M
    assert multi_body["messages"][4]["content"][-1]["cache_control"] == ANTHROPIC_CACHE_5M


def test_chatgpt_plan_catalog_5m_ttl_coalescing_shield_and_epoch_guard() -> None:
    assert plan_mod._CATALOG_TTL_S == 300.0
    plan_mod.clear_plan_catalog()
    token = "tok-coalesce-1234567890"
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    class _CoalescingEgress:
        async def fetch(
            self,
            method: str,
            url: str,
            *,
            purpose: str = "",
            headers: Mapping[str, str] | None = None,
            max_bytes: int = 0,
            timeout_s: float = 5.0,
        ) -> HttpReply:
            nonlocal calls
            del method, purpose, headers, max_bytes, timeout_s
            calls += 1
            started.set()
            await release.wait()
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
                            }
                        ]
                    }
                ).encode("utf-8"),
                url=url,
            )

    async def _run() -> None:
        egress = _CoalescingEgress()
        # 1) 5 concurrent requests coalesce to 1 upstream fetch; cancelling one waiter does not abort others.
        tasks = [
            asyncio.create_task(
                plan_mod.plan_catalog_full_async(token, egress=egress)
            )
            for _ in range(5)
        ]
        await asyncio.wait_for(started.wait(), timeout=2.0)
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        release.set()
        results = await asyncio.gather(*tasks[1:])
        assert calls == 1
        for pairs, _meta in results:
            assert pairs == (("gpt-5.4", "GPT-5.4"),)

        # 2) Cached hit does not trigger another fetch.
        pairs_cached, _ = await plan_mod.plan_catalog_full_async(token, egress=egress)
        assert pairs_cached == (("gpt-5.4", "GPT-5.4"),)
        assert calls == 1

        # 3) refresh=True bypasses cache.
        pairs_ref, _ = await plan_mod.plan_catalog_full_async(
            token, refresh=True, egress=egress
        )
        assert pairs_ref == (("gpt-5.4", "GPT-5.4"),)
        assert calls == 2

        # 4) clear_plan_catalog() mid-flight bumps epoch so stale result is NOT cached.
        started.clear()
        release.clear()
        mid_task = asyncio.create_task(
            plan_mod.plan_catalog_full_async(
                token, refresh=True, egress=egress
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        plan_mod.clear_plan_catalog()
        release.set()
        await mid_task
        assert calls == 3
        assert plan_mod._catalog_cache == {}

    asyncio.run(_run())
    plan_mod.clear_plan_catalog()


def test_multiprovider_chatgpt_plan_resolves_async_without_sync_fetch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan_mod.clear_plan_catalog()
    live_tok = "tok-async-route-99887766"
    async_calls: list[str] = []

    monkeypatch.setattr(plan_mod, "plan_token", lambda _dd: live_tok)

    def _forbid_sync(_token: str) -> Any:
        raise AssertionError("sync _fetch_catalog must not be called in async stream")

    monkeypatch.setattr(plan_mod, "_fetch_catalog", _forbid_sync)

    async def _fake_async(
        token: str, *, refresh: bool = False, egress: Any = None, timeout_s: float = 5.0
    ) -> Any:
        del refresh, egress, timeout_s
        async_calls.append(token)
        return (("gpt-5.4", "GPT-5.4"),), {}

    monkeypatch.setattr(plan_mod, "plan_catalog_full_async", _fake_async)

    class _StreamTransport:
        _egress = object()

        async def stream_bytes(
            self,
            method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes,
            timeout_s: float,
        ) -> AsyncIterator[bytes]:
            del method, url, headers, body, timeout_s
            yield (
                b'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
                b'data: {"type":"response.completed","response":{"usage":{"input_tokens":3,"output_tokens":1}}}\n\n'
            )

    cfg = ProviderConfig(
        name="chatgpt_plan",
        kind="chatgpt_plan",
        base_url=plan_mod.PLAN_BASE,
        data_dir=tmp_path,
        models=("gpt-5.4",),
    )
    llm = MultiProviderLlm(_StreamTransport(), {"chatgpt_plan": cfg})

    async def _run() -> list[Any]:
        req = LlmRequest(
            model="chatgpt_plan/gpt-5.4",
            system="sys",
            messages=[{"role": "user", "content": "hi"}],
            max_output_tokens=32,
        )
        return [ev async for ev in llm.stream(req)]

    events = asyncio.run(_run())
    assert async_calls == [live_tok]
    assert any(e.kind == "text" and e.text == "ok" for e in events)


def test_additive_indexes_fresh_upgrade_and_query_plans(tmp_path: pathlib.Path) -> None:
    db_path = tmp_path / "osd_idx.db"
    with StoreDB(db_path) as store:
        indexes = {
            r[0]
            for r in store.fetchall(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        assert set(_ADDITIVE_INDEX_NAMES).issubset(indexes)

    # Simulate an existing v1.0.0 DB missing the 4 additive indexes.
    raw = sqlite3.connect(db_path)
    for name in _ADDITIVE_INDEX_NAMES:
        raw.execute(f"DROP INDEX IF EXISTS {name}")
    raw.commit()
    uv_before = raw.execute("PRAGMA user_version").fetchone()[0]
    raw.close()
    assert uv_before == 1

    with StoreDB(db_path) as store:
        assert store.fetchone("PRAGMA user_version")[0] == 1
        indexes = {
            r[0]
            for r in store.fetchall(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        assert set(_ADDITIVE_INDEX_NAMES).issubset(indexes)

        def _plan(sql: str, params: tuple[Any, ...]) -> str:
            rows = store.fetchall(f"EXPLAIN QUERY PLAN {sql}", params)
            return " | ".join(str(r[3]) for r in rows)

        assert "review_session_created" in _plan(
            "SELECT * FROM review WHERE session_id = ? ORDER BY created_at DESC",
            ("s1",),
        )
        assert "artifact_project_live" in _plan(
            "SELECT * FROM artifact WHERE project_id = ? AND deleted_at IS NULL",
            ("p1",),
        )
        assert "share_export_project_created" in _plan(
            "SELECT * FROM share_export WHERE project_id = ? ORDER BY created_at DESC",
            ("p1",),
        )
        assert "artifact_version_blob_created" in _plan(
            "SELECT * FROM artifact_version WHERE sha256 = ? ORDER BY created_at DESC",
            ("a" * 64,),
        )


def test_v2_search_sessions_artifacts_items_and_redaction(tmp_path: pathlib.Path) -> None:
    app = build_v1_app(
        data_dir=tmp_path / "data",
        workspace=tmp_path / "ws",
        auto_drive=False,
    )
    sec: SecurityConfig = app.state.security
    store: StoreDB = app.state.store
    with TestClient(app, base_url=BASE_URL) as client:
        hdr = _auth_headers(sec)
        sess_cookie = client.post(
            "/v2/auth/session",
            headers={"X-OSD": "1"},
            json={"token": sec.mint_launch_token()},
        )
        assert sess_cookie.status_code == 200
        _ = hdr

        _seed_project_and_session(store, "p1", "s1", title="Volcano Cohort Analysis")
        digest = store.put_blob(b"gene,log2fc\nIL6,2.1\n")
        with store.tx() as db:
            db.execute(
                "INSERT INTO artifact(id, project_id, path, kind, title, created_at) "
                "VALUES ('a1', 'p1', 'figures/volcano_plot.png', 'figure', 'Volcano Plot', ?)",
                (NOW,),
            )
            db.execute(
                "INSERT INTO artifact_version(id, artifact_id, version_no, sha256, mime, created_at) "
                "VALUES ('v1', 'a1', 1, ?, 'image/png', ?)",
                (digest, NOW),
            )
        append_item(
            store.conn,
            "s1",
            "assistant",
            AssistantMsg(),
            text="Generated volcano summary with SECRET_CANARY_4242.",
        )

        r = client.get("/v2/search", params={"q": "volcano", "pid": "p1"})
        assert r.status_code == 200
        body = r.json()
        assert len(body["items"]) == 1
        assert len(body["sessions"]) == 1 and body["sessions"][0]["id"] == "s1"
        assert len(body["artifacts"]) == 1 and body["artifacts"][0]["id"] == "a1"
        assert body["artifacts"][0]["latest_version_id"] == "v1"
        assert body["next"] is None

        # Redacted canary vanishes across items, sessions, and artifacts.
        seq = store.fetchone("SELECT last_seq FROM session WHERE id = 's1'")[0]
        red = client.post(
            "/v2/sessions/s1/redact",
            headers={"X-OSD": "1"},
            json={"seqs": [seq], "text": "SECRET_CANARY_4242"},
        )
        assert red.status_code == 200
        after = client.get("/v2/search", params={"q": "SECRET_CANARY_4242"}).json()
        assert after["items"] == []
        assert after["sessions"] == []
        assert after["artifacts"] == []


def test_osd_review_routes_prompt_writing_profile_and_lint_style(
    tmp_path: pathlib.Path,
) -> None:
    app = build_v1_app(
        data_dir=tmp_path / "data",
        workspace=tmp_path / "ws",
        auto_drive=False,
    )
    sec: SecurityConfig = app.state.security
    with TestClient(app, base_url=BASE_URL) as client:
        auth = client.post(
            "/v2/auth/session",
            headers={"X-OSD": "1"},
            json={"token": sec.mint_launch_token()},
        )
        assert auth.status_code == 200
        hdr = {"X-OSD": "1"}

        gp = client.get("/osd/review/prompt", params={"domain_pack": "general_science"})
        assert gp.status_code == 200
        pbody = gp.json()
        assert pbody["ok"] is True
        assert pbody["active_domain_pack"]["id"] == "general_science"
        assert pbody["effective_system_prompt"]

        # Unknown domain pack returns 404.
        assert (
            client.get("/osd/review/prompt", params={"domain_pack": "no_such_pack"}).status_code
            == 404
        )

        pp = client.put(
            "/osd/review/prompt",
            headers=hdr,
            json={
                "rigor_profile": "strict_submission",
                "project_redlines": "Check pseudobulk donor-level aggregation",
                "enable_pushback_protocol": False,
            },
        )
        assert pp.status_code == 200
        assert pp.json()["config"]["rigor_profile"] == "strict_submission"
        assert "pseudobulk" in pp.json()["effective_system_prompt"]

        gw = client.get("/osd/review/writing-profile")
        assert gw.status_code == 200
        assert gw.json()["profile"]["default_tone"] == "lab_notebook"

        pw = client.put(
            "/osd/review/writing-profile",
            headers=hdr,
            json={"default_tone": "academic", "dont_use_words": ["game-changer"]},
        )
        assert pw.status_code == 200
        assert pw.json()["profile"]["default_tone"] == "academic"
        assert "game-changer" in pw.json()["profile"]["dont_use_words"]

        lint_bad = client.post(
            "/osd/review/lint-style",
            headers=hdr,
            json={"text": "This assay is a game-changer and worth checking."},
        )
        assert lint_bad.status_code == 200
        assert lint_bad.json()["passed"] is False
        assert any(v["phrase"].lower() == "game-changer" for v in lint_bad.json()["violations"])

        lint_ok = client.post(
            "/osd/review/lint-style",
            headers=hdr,
            json={"text": "Median fold change was 1.8 (IQR 1.4-2.3, n = 24)."},
        )
        assert lint_ok.status_code == 200
        assert lint_ok.json()["passed"] is True
        assert lint_ok.json()["violations"] == []

        # Confirm payload is pure JSON with no leaked internal state.
        assert json.loads(lint_ok.text)["ok"] is True
