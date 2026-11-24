"""Tests for mid-session in-place specialist switching (`switch_specialist`)."""

from __future__ import annotations

import json
from pathlib import Path

from openai4s.config import Config
from openai4s.host_dispatch import HostDispatcher
from openai4s.tools.osd_science_suite import (
    SwitchSpecialistTool,
    execute_science_suite_host,
)
from openai4s.store import get_store
from openscidesk.prompt_synthesis import build_session_context_addendum


def test_switch_specialist_valid_custom_and_reset(tmp_path: Path):
    cfg = Config(host="127.0.0.1", port=0, data_dir=tmp_path)
    store = get_store(cfg.db_path)
    project = store.create_project(name="Specialist Project")
    pid = project["project_id"]
    fid = store.new_frame(project_id=pid, kind="session", name="Session 1")
    store.upsert_agent(
        name="SC_ANALYST",
        description="Single-cell pseudobulk specialist",
        system_prompt="Always enforce donor-level pseudobulk testing.",
        unrestricted=True,
    )

    # HostDispatcher exposes _m_switch_specialist cleanly
    dispatcher = HostDispatcher(cfg=cfg, frame_id=fid, workspace=tmp_path)
    assert hasattr(dispatcher, "_m_switch_specialist")

    ctx = {
        "store": store,
        "cfg": cfg,
        "frame_id": fid,
        "project_id": pid,
        "workspace": tmp_path,
    }

    # Unknown specialist rejects cleanly without mutating state
    bad = execute_science_suite_host(
        SwitchSpecialistTool.host_method,
        {"name": "nonexistent_role", "reason": "test"},
        runtime_context=ctx,
    )
    assert "error" in bad and "unknown specialist" in bad["error"]
    assert not store.get_setting(f"osd.session_specialist.{fid}")

    # Built-in specialist resolves case-insensitively and injects prompt addendum
    switched = execute_science_suite_host(
        SwitchSpecialistTool.host_method,
        {"name": "reviewer", "reason": "Audit completed draft"},
        runtime_context=ctx,
    )
    assert switched["ok"] is True
    assert switched["active_specialist"] == "REVIEWER"
    assert switched["kernel_preserved"] is True

    addendum = build_session_context_addendum(
        cfg=cfg, store=store, project_id=pid, session_id=fid
    )
    assert "# Active Specialist Persona: REVIEWER" in addendum

    # Custom specialist overrides / binds cleanly
    custom = execute_science_suite_host(
        SwitchSpecialistTool.host_method,
        {"name": "sc_analyst", "reason": "scRNA downstream"},
        runtime_context=ctx,
    )
    assert custom["active_specialist"] == "SC_ANALYST"
    addendum2 = build_session_context_addendum(
        cfg=cfg, store=store, project_id=pid, session_id=fid
    )
    assert "Always enforce donor-level pseudobulk testing." in addendum2

    # Reset back to default
    reset = execute_science_suite_host(
        SwitchSpecialistTool.host_method,
        {"name": "default", "reason": "Return to general mode"},
        runtime_context=ctx,
    )
    assert reset["ok"] is True and reset["active_specialist"] is None
    assert "Active Specialist Persona" not in build_session_context_addendum(
        cfg=cfg, store=store, project_id=pid, session_id=fid
    )


def test_conversational_specialist_lifecycle_writing_profile_and_session_api(tmp_path: Path):
    import json
    from openai4s.config import Config
    from openai4s.host_dispatch import HostDispatcher
    from openai4s.server import gateway, local_auth
    from openai4s.store import get_store
    from openai4s.tools.osd_science_suite import execute_science_suite_host
    from openscidesk.prompt_synthesis import build_session_context_addendum

    cfg = Config(host="127.0.0.1", port=0, data_dir=tmp_path)
    store = get_store(cfg.db_path)
    fid = store.new_frame(project_id="default", kind="session")
    dispatcher = HostDispatcher(cfg=cfg, frame_id=fid, workspace=tmp_path)
    assert hasattr(dispatcher, "_m_manage_specialist")
    assert hasattr(dispatcher, "_m_update_writing_profile")

    ctx = {
        "store": store,
        "cfg": cfg,
        "frame_id": fid,
        "project_id": "default",
        "workspace": tmp_path,
        "is_admin": True,
    }

    created = execute_science_suite_host(
        "manage_specialist",
        {
            "op": "create",
            "name": "PROTEIN_REVIEWER",
            "description": "Critical structural reviewer",
            "instructions": "Verify docking box parameters and RMSD < 2.0 A.",
            "activate": True,
        },
        runtime_context=ctx,
    )
    assert created["ok"] is True and created["activated"] is True

    addendum = build_session_context_addendum(
        cfg=cfg, store=store, project_id="default", session_id=fid
    )
    assert "# Active Specialist Persona: PROTEIN_REVIEWER" in addendum
    assert "Verify docking box parameters and RMSD < 2.0 A." in addendum

    # Live edit without re-calling switch_specialist immediately reflects in prompt synthesis
    updated = execute_science_suite_host(
        "manage_specialist",
        {
            "op": "update",
            "name": "PROTEIN_REVIEWER",
            "system_prompt": "Enforce redocking RMSD <= 1.5 A and water-bridge check.",
        },
        runtime_context=ctx,
    )
    assert updated["ok"] is True
    addendum2 = build_session_context_addendum(
        cfg=cfg, store=store, project_id="default", session_id=fid
    )
    assert "Enforce redocking RMSD <= 1.5 A and water-bridge check." in addendum2

    listed = execute_science_suite_host(
        "manage_specialist", {"op": "list"}, runtime_context=ctx
    )
    assert listed["active_specialist"] == "PROTEIN_REVIEWER"
    assert any(row["name"] == "PROTEIN_REVIEWER" and not row["builtin"] for row in listed["specialists"])

    # Built-in protection and team-mode non-admin guard
    builtin_err = execute_science_suite_host(
        "manage_specialist",
        {"op": "update", "name": "REVIEWER", "system_prompt": "hijack"},
        runtime_context=ctx,
    )
    assert "error" in builtin_err and "built-in" in builtin_err["error"]

    non_admin_ctx = {**ctx, "is_admin": False}
    denied_spec = execute_science_suite_host(
        "manage_specialist",
        {"op": "delete", "name": "PROTEIN_REVIEWER"},
        runtime_context=non_admin_ctx,
    )
    assert "error" in denied_spec and "administrator" in denied_spec["error"]

    denied_wp = execute_science_suite_host(
        "update_writing_profile",
        {"learn_dont_use": ["unprecedented breakthrough"]},
        runtime_context=non_admin_ctx,
    )
    assert "error" in denied_wp and "administrator" in denied_wp["error"]

    # Admin updates writing profile conversationally
    wp = execute_science_suite_host(
        "update_writing_profile",
        {
            "default_tone": "academic",
            "voice_rules": "State confidence intervals before interpretations.",
            "learn_dont_use": ["groundbreaking discovery"],
        },
        runtime_context=ctx,
    )
    assert wp["ok"] is True
    addendum3 = build_session_context_addendum(
        cfg=cfg, store=store, project_id="default", session_id=fid
    )
    assert "State confidence intervals before interpretations." in addendum3
    assert "groundbreaking discovery" in addendum3

    # HTTP GET/PUT /api/v1/osd/specialists/session
    import http.client
    import threading

    with gateway.build_app_server(cfg) as server:
        token = local_auth.load_or_mint(cfg.data_dir)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            headers = {"X-OpenAI4S-Token": token, "Content-Type": "application/json"}
            conn.request("GET", f"/api/v1/osd/specialists/session?session_id={fid}", None, headers)
            res = json.load(conn.getresponse())
            assert res["ok"] is True and res["active"]["name"] == "PROTEIN_REVIEWER"

            conn.request(
                "PUT",
                "/api/v1/osd/specialists/session",
                json.dumps({"session_id": fid, "name": "SCIENTIST"}),
                headers,
            )
            res2 = json.load(conn.getresponse())
            assert res2["active"]["name"] == "SCIENTIST"

            conn.request(
                "PUT",
                "/api/v1/osd/specialists/session",
                json.dumps({"session_id": fid, "name": ""}),
                headers,
            )
            res3 = json.load(conn.getresponse())
            assert res3["active"] is None
        finally:
            conn.close()
            server.shutdown()
            thread.join(timeout=5)

    # Deleting active specialist cleanly clears and falls back
    execute_science_suite_host(
        "switch_specialist", {"name": "PROTEIN_REVIEWER"}, runtime_context=ctx
    )
    deleted = execute_science_suite_host(
        "manage_specialist",
        {"op": "delete", "name": "PROTEIN_REVIEWER"},
        runtime_context=ctx,
    )
    assert deleted["ok"] is True and deleted["session_cleared"] is True
    assert "Active Specialist Persona" not in build_session_context_addendum(
        cfg=cfg, store=store, project_id="default", session_id=fid
    )
