"""openscidesk/api/routes/__init__.py - complete /v2/* HTTP & /v2/ws route table."""

from __future__ import annotations

from starlette.routing import BaseRoute, Route, WebSocketRoute

from openscidesk.api.routes.approvals import (
    create_approval_route,
    decide_approval_route,
    list_approvals_route,
    revoke_grant_route,
)
from openscidesk.api.routes.artifacts import (
    create_project_artifact,
    get_artifact,
    get_artifact_diff,
    get_artifact_environment,
    get_artifact_lineage,
    get_blob_route,
    list_artifact_versions,
    list_project_artifacts,
    patch_artifact,
    restore_artifact_version,
)
from openscidesk.api.routes.auto import (
    cancel_auto,
    get_auto,
    get_session_auto,
    pause_auto,
    resume_auto,
    set_auto_state,
    start_auto,
)
from openscidesk.api.routes.exports import (
    create_export_route,
    export_bundle_route,
    export_html_route,
    export_preflight_route,
    export_repro_route,
    get_export_file_route,
    list_project_exports,
)
from openscidesk.api.routes.files import (
    delete_project_file,
    get_project_file,
    list_project_files,
    put_project_file,
)
from openscidesk.api.routes.projects import (
    create_project,
    create_project_memory,
    delete_memory,
    delete_project,
    get_project,
    list_project_memories,
    list_project_runs,
    list_projects,
    patch_memory,
    patch_project,
)
from openscidesk.api.routes.reviews import (
    create_review,
    fix_review,
    get_review,
    list_session_reviews,
    patch_finding,
)
from openscidesk.api.routes.runs import (
    create_session_run,
    get_run,
    interrupt_kernel_route,
    list_session_runs,
    restart_kernel_route,
)
from openscidesk.api.routes.sessions import (
    create_session,
    delete_session_route,
    fork_session_route,
    get_session,
    list_all_sessions,
    list_session_items,
    list_session_values,
    list_sessions,
    patch_session,
    redact_session_route,
)
from openscidesk.api.routes.system import (
    auth_session,
    boot,
    chatgpt_plan_disconnect_route,
    chatgpt_plan_login_cancel_route,
    chatgpt_plan_login_complete_route,
    chatgpt_plan_login_start_route,
    chatgpt_plan_login_status_route,
    chatgpt_plan_status_route,
    delete_credential,
    get_settings,
    health,
    list_credentials,
    list_providers_route,
    mint_launch_token_route,
    patch_settings,
    probe_provider_route,
    put_credential,
    ready,
    search_items,
)
from openscidesk.api.routes.turns import (
    cancel_turn,
    create_turn,
    get_turn,
    list_session_turns,
    steer_turn,
)
from openscidesk.api.routes.ws import ws_endpoint

__all__ = ["build_v2_routes"]


def build_v2_routes() -> list[BaseRoute]:
    """Return the complete /v2/* HTTP route table plus GET /v2/ws."""
    return [
        # System
        Route("/v2/health", health, methods=["GET"]),
        Route("/v2/ready", ready, methods=["GET"]),
        Route("/v2/boot", boot, methods=["GET"]),
        Route("/v2/auth/session", auth_session, methods=["POST"]),
        Route("/v2/auth/launch-token", mint_launch_token_route, methods=["POST"]),
        Route("/v2/auth/chatgpt-plan", chatgpt_plan_status_route, methods=["GET"]),
        Route(
            "/v2/auth/chatgpt-plan/login/start",
            chatgpt_plan_login_start_route,
            methods=["POST"],
        ),
        Route(
            "/v2/auth/chatgpt-plan/login/status",
            chatgpt_plan_login_status_route,
            methods=["GET"],
        ),
        Route(
            "/v2/auth/chatgpt-plan/login/complete",
            chatgpt_plan_login_complete_route,
            methods=["POST"],
        ),
        Route(
            "/v2/auth/chatgpt-plan/login/cancel",
            chatgpt_plan_login_cancel_route,
            methods=["POST"],
        ),
        Route(
            "/v2/auth/chatgpt-plan/disconnect",
            chatgpt_plan_disconnect_route,
            methods=["POST"],
        ),
        Route("/v2/providers", list_providers_route, methods=["GET"]),
        Route("/v2/providers/probe", probe_provider_route, methods=["POST"]),
        Route("/v2/settings", get_settings, methods=["GET"]),
        Route("/v2/settings", patch_settings, methods=["PATCH"]),
        Route("/v2/credentials", list_credentials, methods=["GET"]),
        Route("/v2/credentials/{name}", put_credential, methods=["PUT"]),
        Route("/v2/credentials/{name}", delete_credential, methods=["DELETE"]),
        Route("/v2/search", search_items, methods=["GET"]),
        # Projects, workspace files, ledger & memories
        Route("/v2/projects", list_projects, methods=["GET"]),
        Route("/v2/projects", create_project, methods=["POST"]),
        Route("/v2/projects/{pid}", get_project, methods=["GET"]),
        Route("/v2/projects/{pid}", patch_project, methods=["PATCH"]),
        Route("/v2/projects/{pid}", delete_project, methods=["DELETE"]),
        Route("/v2/projects/{pid}/files", list_project_files, methods=["GET"]),
        Route("/v2/projects/{pid}/file", get_project_file, methods=["GET"]),
        Route("/v2/projects/{pid}/file", put_project_file, methods=["PUT"]),
        Route("/v2/projects/{pid}/file", delete_project_file, methods=["DELETE"]),
        Route("/v2/projects/{pid}/runs", list_project_runs, methods=["GET"]),
        Route("/v2/projects/{pid}/memories", list_project_memories, methods=["GET"]),
        Route("/v2/projects/{pid}/memories", create_project_memory, methods=["POST"]),
        Route("/v2/memories/{mid}", patch_memory, methods=["PATCH"]),
        Route("/v2/memories/{mid}", delete_memory, methods=["DELETE"]),
        # Sessions / Chats & Kernel Runs
        Route("/v2/sessions", list_all_sessions, methods=["GET"]),
        Route("/v2/projects/{pid}/sessions", list_sessions, methods=["GET"]),
        Route("/v2/projects/{pid}/sessions", create_session, methods=["POST"]),
        Route("/v2/sessions/{sid}", get_session, methods=["GET"]),
        Route("/v2/sessions/{sid}", patch_session, methods=["PATCH"]),
        Route("/v2/sessions/{sid}", delete_session_route, methods=["DELETE"]),
        Route("/v2/sessions/{sid}/items", list_session_items, methods=["GET"]),
        Route("/v2/sessions/{sid}/fork", fork_session_route, methods=["POST"]),
        Route("/v2/sessions/{sid}/runs", list_session_runs, methods=["GET"]),
        Route("/v2/sessions/{sid}/runs", create_session_run, methods=["POST"]),
        Route("/v2/sessions/{sid}/kernel/restart", restart_kernel_route, methods=["POST"]),
        Route("/v2/sessions/{sid}/kernel/interrupt", interrupt_kernel_route, methods=["POST"]),
        Route("/v2/sessions/{sid}/values", list_session_values, methods=["GET"]),
        Route("/v2/sessions/{sid}/redact", redact_session_route, methods=["POST"]),
        Route("/v2/runs/{rid}", get_run, methods=["GET"]),
        # Turns & Steering
        Route("/v2/sessions/{sid}/turns", list_session_turns, methods=["GET"]),
        Route("/v2/sessions/{sid}/turns", create_turn, methods=["POST"]),
        Route("/v2/turns/{tid}", get_turn, methods=["GET"]),
        Route("/v2/turns/{tid}/cancel", cancel_turn, methods=["POST"]),
        Route("/v2/turns/{tid}/steer", steer_turn, methods=["POST"]),
        # Auto Mode
        Route("/v2/sessions/{sid}/auto", get_session_auto, methods=["GET"]),
        Route("/v2/sessions/{sid}/auto", start_auto, methods=["POST"]),
        Route("/v2/auto/{aid}", get_auto, methods=["GET"]),
        Route("/v2/auto/{aid}/pause", pause_auto, methods=["POST"]),
        Route("/v2/auto/{aid}/resume", resume_auto, methods=["POST"]),
        Route("/v2/auto/{aid}/cancel", cancel_auto, methods=["POST"]),
        Route("/v2/auto/{aid}/state", set_auto_state, methods=["POST"]),
        # Approvals & Standing Grants
        Route("/v2/approvals", list_approvals_route, methods=["GET"]),
        Route("/v2/approvals", create_approval_route, methods=["POST"]),
        Route("/v2/approvals/{apid}/decide", decide_approval_route, methods=["POST"]),
        Route("/v2/approvals/{apid}", revoke_grant_route, methods=["DELETE"]),
        Route("/v2/grants/{gid}", revoke_grant_route, methods=["DELETE"]),
        # Artifacts & Blobs
        Route("/v2/projects/{pid}/artifacts", list_project_artifacts, methods=["GET"]),
        Route("/v2/projects/{pid}/artifacts", create_project_artifact, methods=["POST"]),
        Route("/v2/artifacts/{aid}", get_artifact, methods=["GET"]),
        Route("/v2/artifacts/{aid}", patch_artifact, methods=["PATCH"]),
        Route("/v2/artifacts/{aid}/versions", list_artifact_versions, methods=["GET"]),
        Route("/v2/artifacts/{aid}/lineage", get_artifact_lineage, methods=["GET"]),
        Route("/v2/artifacts/{aid}/environment", get_artifact_environment, methods=["GET"]),
        Route("/v2/artifacts/{aid}/diff", get_artifact_diff, methods=["GET"]),
        Route("/v2/artifacts/{aid}/restore", restore_artifact_version, methods=["POST"]),
        Route("/v2/blobs/{sha}", get_blob_route, methods=["GET"]),
        # Review
        Route("/v2/sessions/{sid}/reviews", create_review, methods=["POST"]),
        Route("/v2/sessions/{sid}/reviews", list_session_reviews, methods=["GET"]),
        Route("/v2/reviews/{rid}", get_review, methods=["GET"]),
        Route("/v2/reviews/{rid}/fix", fix_review, methods=["POST"]),
        Route("/v2/findings/{fid}", patch_finding, methods=["PATCH"]),
        # Export & Share
        Route("/v2/sessions/{sid}/export/repro", export_repro_route, methods=["POST"]),
        Route("/v2/sessions/{sid}/export/html", export_html_route, methods=["POST"]),
        Route("/v2/sessions/{sid}/export/bundle", export_bundle_route, methods=["POST"]),
        Route("/v2/exports/preflight", export_preflight_route, methods=["POST"]),
        Route("/v2/exports", create_export_route, methods=["POST"]),
        Route("/v2/exports/{eid}/file", get_export_file_route, methods=["GET"]),
        Route("/v2/projects/{pid}/exports", list_project_exports, methods=["GET"]),
        # Multiplexed WebSocket
        WebSocketRoute("/v2/ws", ws_endpoint),
    ]
