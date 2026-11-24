"""Notification results come only from receipts of visible sessions."""
from types import SimpleNamespace

from openai4s.server.attention import AttentionService


def test_result_notifications_require_terminal_jobs_and_versioned_artifacts(monkeypatch):
    frame = {"frame_id": "visible", "project_id": "project", "name": "Research"}
    store = SimpleNamespace(
        compute_jobs_for_owner=lambda owner, limit: [
            {"job_id": "finished", "status": "succeeded", "updated_at": 100},
            {"job_id": "pending", "status": "running", "updated_at": 101},
        ],
        browse_artifacts=lambda **kwargs: [
            {"artifact_id": "file", "root_frame_id": "visible", "latest_version_id": "version", "filename": "table.csv", "created_at": 102},
            {"artifact_id": "other", "root_frame_id": "hidden", "latest_version_id": "version", "created_at": 103},
            {"artifact_id": "unfinished", "root_frame_id": "visible", "created_at": 104},
        ],
    )
    monkeypatch.setattr("openscidesk.review.bridge.latest_review", lambda *_: {"status": "completed_with_issues", "review_run_id": "review-1"})
    service = AttentionService(store, workbench=None, recovery_status=lambda **_: {}, recovery_actions=lambda **_: {}, execution_snapshot=lambda _: {}, workspace_key=lambda _: "owner")
    rows = service._result_items(frame)
    assert {row["id"] for row in rows} == {"result-job:finished", "result-artifact:file:version", "result-review:review-1"}
    assert all(row["frame_id"] == "visible" for row in rows)
    assert all(row["target"]["frame_id"] == "visible" for row in rows)


def test_result_collection_only_visits_the_authorized_session_projection(monkeypatch):
    service = AttentionService(None, workbench=None, recovery_status=lambda **_: {}, recovery_actions=lambda **_: {}, execution_snapshot=lambda _: {}, workspace_key=lambda _: "owner")
    monkeypatch.setattr(service, "_visible_sessions", lambda user: [{"frame_id": "allowed"}] if user == "member" else [])
    monkeypatch.setattr(service, "_collect", lambda _: [])
    seen = []
    monkeypatch.setattr(service, "_result_items", lambda frame: seen.append(frame["frame_id"]) or [])
    service.list(visible_to_user_id="member", include_results=True)
    assert seen == ["allowed"]
    seen.clear()
    service.list(visible_to_user_id="other", include_results=True)
    assert seen == []
