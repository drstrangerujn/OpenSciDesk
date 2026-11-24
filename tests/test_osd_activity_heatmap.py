"""Tests for /api/v1/osd/activity/heatmap and /api/v1/osd/activity/day."""

from __future__ import annotations

import http.client
import json
import threading
from datetime import datetime

from openai4s.config import Config, LLMConfig
from openai4s.server import gateway, local_auth
from openai4s.store import get_store


def _start_server(cfg: Config):
    server = gateway.build_app_server(cfg)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return server, thread


def _get_json(port: int, token: str, path: str):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path, headers={"X-OpenAI4S-Token": token})
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        return resp.status, data
    finally:
        conn.close()


def _ms(year: int, month: int, day: int, hour: int = 10) -> int:
    return int(datetime(year, month, day, hour, 15, 0).timestamp() * 1000)


def test_activity_heatmap_aggregates_all_projects_and_filters_by_project(tmp_path):
    cfg = Config(
        data_dir=tmp_path,
        host="127.0.0.1",
        port=0,
        llm=LLMConfig(provider="deepseek", api_key="k"),
    )
    store = get_store(cfg.db_path)
    p1 = store.create_project(name="Alpha Cohort")
    p2 = store.create_project(name="Beta Docking")
    f1 = store.new_frame(kind="turn", name="Alpha Run", project_id=p1["project_id"])
    f2 = store.new_frame(kind="turn", name="Beta Run", project_id=p2["project_id"])

    day_a = "2026-10-12"
    day_b = "2026-10-13"
    ts_a = _ms(2026, 10, 12, 9)
    ts_b = _ms(2026, 10, 13, 14)

    with store._lock, store._conn:
        store._conn.execute(
            "INSERT INTO messages(message_id, root_frame_id, branch_id, frame_id, seq, role, content, created_at) "
            "VALUES (?, ?, ?, ?, 0, 'user', 'hi', ?)",
            ("m1", f1, f1, f1, ts_a),
        )
        store._conn.execute(
            "INSERT INTO messages(message_id, root_frame_id, branch_id, frame_id, seq, role, content, created_at) "
            "VALUES (?, ?, ?, ?, 1, 'assistant', 'ok', ?)",
            ("m2", f1, f1, f1, ts_b),
        )
        store._conn.execute(
            "INSERT INTO frame_steps(step_id, frame_id, seq, kind, title, status, created_at, updated_at) "
            "VALUES (?, ?, 0, 'python', 'QC step', 'done', ?, ?)",
            ("s1", f1, ts_a, ts_a),
        )
        store._conn.execute(
            "INSERT INTO frame_steps(step_id, frame_id, seq, kind, title, status, created_at, updated_at) "
            "VALUES (?, ?, 0, 'python', 'Docking step', 'done', ?, ?)",
            ("s2", f2, ts_b, ts_b),
        )
        store._conn.execute(
            "INSERT INTO artifacts(artifact_id, project_id, root_frame_id, filename, content_type, latest_version_id, created_at, updated_at) "
            "VALUES (?, ?, ?, 'volcano.png', 'image/png', 'v1', ?, ?)",
            ("a1", p1["project_id"], f1, ts_a, ts_a),
        )
        store._conn.execute(
            "INSERT INTO artifact_versions(version_id, artifact_id, filename, content_type, size_bytes, checksum, path, created_at) "
            "VALUES ('v1', 'a1', 'volcano.png', 'image/png', 2048, 'chk1', '/tmp/v1.png', ?)",
            (ts_a,),
        )

    token = local_auth.load_or_mint(cfg.data_dir)
    server, thread = _start_server(cfg)
    try:
        port = server.server_port
        status, payload = _get_json(port, token, "/api/v1/osd/activity/heatmap?project_id=all&weeks=52")
        assert status == 200
        assert payload["ok"] is True
        assert payload["scope"] == "all"
        assert payload["weeks"] == 52
        assert payload["summary"]["total_count"] == 5
        assert payload["summary"]["total_messages"] == 2
        assert payload["summary"]["total_steps"] == 2
        assert payload["summary"]["total_artifacts"] == 1
        assert payload["summary"]["active_days"] == 2
        assert payload["summary"]["longest_streak"] == 2
        assert payload["days"][day_a]["total"] == 3
        assert payload["days"][day_b]["total"] == 2
        assert [p["name"] for p in payload["top_projects"]] == ["Alpha Cohort", "Beta Docking"]
        assert payload["top_projects"][0]["pct"] == 100

        status, scoped = _get_json(
            port, token, f"/api/v1/osd/activity/heatmap?project_id={p2['project_id']}&weeks=52"
        )
        assert status == 200
        assert scoped["scope"] == p2["project_id"]
        assert scoped["summary"]["total_count"] == 1
        assert scoped["summary"]["active_days"] == 1
        assert len(scoped["top_projects"]) == 2

        status, day_resp = _get_json(port, token, f"/api/v1/osd/activity/day?date={day_a}&project_id=all")
        assert status == 200
        assert day_resp["date"] == day_a
        assert len(day_resp["sessions"]) == 1
        assert day_resp["sessions"][0]["root_frame_id"] == f1
        assert day_resp["sessions"][0]["session_name"] == "Alpha Run"
        assert day_resp["sessions"][0]["project_name"] == "Alpha Cohort"
        assert day_resp["sessions"][0]["total"] == 2
        assert len(day_resp["files"]) == 1
        assert day_resp["files"][0]["filename"] == "volcano.png"
        assert day_resp["files"][0]["size_bytes"] == 2048

        status, bad = _get_json(port, token, "/api/v1/osd/activity/day?date=not-a-date")
        assert status == 400
        assert bad["code"] == "invalid_date"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
