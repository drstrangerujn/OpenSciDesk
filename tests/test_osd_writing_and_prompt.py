"""Tests for Voice x Tone x Surface writing profile and rich collaborator prompt."""

from __future__ import annotations

import http.client
import json
import threading

from openai4s.config import Config
from openai4s.server import gateway, local_auth
from openai4s.store import get_store
from openscidesk.prompt_synthesis import build_session_context_addendum
from openscidesk.review.deterministic_gates import run_deterministic_gates
from openscidesk.review.writing_profile import (
    DEFAULT_WRITING_PROFILE,
    learn_banned_phrase,
    load_writing_profile,
    render_writing_profile_prompt,
    save_writing_profile,
)


def test_writing_profile_persistence_and_learn_phrase():
    cfg = Config(host="127.0.0.1", port=0)
    store = get_store(cfg.db_path)

    assert load_writing_profile(store) == DEFAULT_WRITING_PROFILE

    saved = save_writing_profile(
        store,
        {
            "default_tone": "academic",
            "default_surface": "manuscript",
            "voice_rules": "Lead every section with effect sizes.",
            "dont_use_words": ["paradigm shift", "landmark"],
            "preferred_terms": ["pseudobulk"],
        },
    )
    assert saved["default_tone"] == "academic"
    assert saved["dont_use_words"] == ["paradigm shift", "landmark"]

    learned = learn_banned_phrase(store, "game changer")
    assert learned["dont_use_words"] == ["paradigm shift", "landmark", "game changer"]

    rendered = render_writing_profile_prompt(learned)
    assert "Academic Manuscript" in rendered
    assert "game changer" in rendered
    assert "pseudobulk" in rendered


def test_partner_protocol_prompt_and_active_specialist_injection():
    cfg = Config(host="127.0.0.1", port=0)
    store = get_store(cfg.db_path)
    save_writing_profile(
        store,
        {"dont_use_words": ["synergistically empowers"], "voice_rules": "State sample sizes."},
    )
    store.set_setting(
        "osd.session_specialist.frame-1",
        json.dumps(
            {
                "name": "bioinformatician",
                "description": "Single-cell statistician",
                "instructions": "Always validate donor pseudobulk counts.",
            }
        ),
    )

    addendum = build_session_context_addendum(
        cfg=cfg, store=store, project_id="proj-1", session_id="frame-1"
    )
    assert "Silent Context Grounding" in addendum
    assert "Upfront Feasibility Gate" in addendum
    assert "Write-on-Confirm Discipline" in addendum
    assert "Scripted Wide Tables" in addendum
    assert "Lab-Notebook Prose, BLUF & Signpost Headers" in addendum
    assert "# Active Specialist Persona: bioinformatician" in addendum
    assert "Always validate donor pseudobulk counts." in addendum
    assert "synergistically empowers" in addendum


def test_writing_profile_routes_and_style_lint_enforcement():
    cfg = Config(host="127.0.0.1", port=0)
    with gateway.build_app_server(cfg) as server:
        token = local_auth.load_or_mint(cfg.data_dir)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        headers = {"X-OpenAI4S-Token": token, "Content-Type": "application/json"}
        try:
            conn.request("PUT", "/api/v1/osd/review/writing-profile", json.dumps({
                "default_tone": "grant",
                "default_surface": "grant_proposal",
                "dont_use_words": ["革命性突破"],
            }), headers)
            resp = conn.getresponse()
            assert resp.status == 200
            body = json.load(resp)
            assert body["profile"]["default_tone"] == "grant"
            assert body["profile"]["dont_use_words"] == ["革命性突破"]

            conn.request("POST", "/api/v1/osd/review/lint-style", json.dumps({
                "text": "该方案实现了革命性突破，效果显著。",
            }), headers)
            lint_resp = conn.getresponse()
            assert lint_resp.status == 200
            lint_body = json.load(lint_resp)
            assert lint_body["passed"] is False
            assert any(v["phrase"] == "革命性突破" for v in lint_body["violations"])
        finally:
            conn.close()

    store = get_store(cfg.db_path)
    gate = run_deterministic_gates(
        "本工作取得革命性突破。",
        None,
        [],
        None,
        "general_science",
        custom_banned=load_writing_profile(store)["dont_use_words"],
    )
    assert gate["passed"] is False
    assert any(f["claim_ref"] == "革命性突破" for f in gate["findings"])


def test_style_lint_masks_code_and_verbatim_quotes():
    from openscidesk.review.style_lint import lint_scientific_style

    sample = (
        'Quoted: "综上所述" and “综上所述”.\n'
        "Inline code: `综上所述`.\n"
        "```python\n"
        'banner = "综上所述"\n'
        "```\n"
        "Prose hit: 综上所述。\n"
    )
    hits = lint_scientific_style(sample)
    assert len(hits) == 1
    assert hits[0]["line"] == 6
    assert hits[0]["phrase"] == "综上所述"


def test_ask_user_sole_call_enforcement_and_pause():
    import json
    from openai4s.agent.actions import NativeToolBatch, NativeToolCall
    from openai4s.agent.control import execute_native_batch
    from openai4s.agent.ledger import _SUCCESSFUL_TERMINAL_REASONS
    from openai4s.agent.loop import _frame_status_for_stop_reason

    invoked: list[str] = []

    def invoke(call: NativeToolCall):
        invoked.append(call.name)
        if call.name == "ask_user":
            payload = {
                "status": "awaiting_user_choice",
                "question": "Choose route",
                "options": ["A", "B"],
            }
            return f"[Tool: ask_user]\n{json.dumps(payload)}", True
        return "[Tool: list_dir]\nok", True

    bundled = NativeToolBatch(
        (
            NativeToolCall(
                id="c1",
                wire_id="c1",
                name="list_dir",
                arguments={},
                raw_arguments="{}",
                ordinal=0,
            ),
            NativeToolCall(
                id="c2",
                wire_id="c2",
                name="ask_user",
                arguments={"question": "Q"},
                raw_arguments='{"question": "Q"}',
                ordinal=1,
            ),
        )
    )
    bundled_outcome = execute_native_batch(
        bundled,
        invoke,
        validate=lambda _name, _args: None,
    )
    assert invoked == ["list_dir"]
    assert bundled_outcome.stop_reason is None
    assert bundled_outcome.history_messages[1]["is_error"] is True
    assert "must be the sole tool call" in bundled_outcome.history_messages[1]["content"]

    solo = NativeToolBatch(
        (
            NativeToolCall(
                id="c3",
                wire_id="c3",
                name="ask_user",
                arguments={"question": "Choose route"},
                raw_arguments='{"question": "Choose route"}',
                ordinal=0,
            ),
        )
    )
    solo_outcome = execute_native_batch(
        solo,
        invoke,
        validate=lambda _name, _args: None,
    )
    assert invoked == ["list_dir", "ask_user"]
    assert solo_outcome.stop_reason == "awaiting_user_choice"
    assert "awaiting_user_choice" in _SUCCESSFUL_TERMINAL_REASONS
    assert _frame_status_for_stop_reason("awaiting_user_choice") == "done"


def test_artifact_resolve_route_and_audit_examples():
    from types import SimpleNamespace
    from openscidesk import router as osd_router
    from openscidesk.review.fast_auditor import build_audit_instructions

    audit_prompt = build_audit_instructions()
    assert "Example A" in audit_prompt and "Example B" in audit_prompt

    class _Handler:
        def _json(self, obj, code=200):
            self.code, self.payload = code, obj

    store = SimpleNamespace(
        version_meta=lambda ref: (
            {
                "version_id": "v-old",
                "artifact_id": "art-1",
                "filename": "summary.csv",
            }
            if ref == "v-old"
            else None
        ),
        get_artifact=lambda ref: (
            {
                "artifact_id": "art-1",
                "latest_version_id": "v-new",
                "filename": "summary.csv",
                "root_frame_id": "sess-1",
            }
            if ref == "art-1"
            else None
        ),
    )

    handler = _Handler()
    assert osd_router.handle(
        handler, "GET", "/osd/artifacts/resolve", {"ref": ["v-old"]}, None, store, None
    )
    assert handler.code == 200
    assert handler.payload == {
        "ok": True,
        "matched_by": "version",
        "artifact_id": "art-1",
        "version_id": "v-old",
        "filename": "summary.csv",
    }

    missing = _Handler()
    assert osd_router.handle(
        missing, "GET", "/osd/artifacts/resolve", {"ref": ["v-none"]}, None, store, None
    )
    assert missing.code == 404
