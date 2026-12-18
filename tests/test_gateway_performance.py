"""Transport and endpoint performance contracts: TCP_NODELAY, JSON gzip, project summary, and thumbnails."""

from __future__ import annotations

import gzip
import hashlib
import http.client
import io
import json
import os
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

from openai4s.config import Config, LLMConfig
from openai4s.server import gateway as gateway_mod
from openai4s.server import local_auth


@pytest.fixture()
def perf_daemon(tmp_path: Path):
    cfg = Config(
        data_dir=tmp_path / "data",
        llm=LLMConfig(provider="deepseek", api_key="test-key"),
        max_turns=3,
        host="127.0.0.1",
        port=0,
    )
    cfg.ensure_dirs()
    with gateway_mod.build_app_server(cfg) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        token = local_auth.load_or_mint(cfg.data_dir)
        try:
            yield {
                "httpd": httpd,
                "handler_cls": httpd.RequestHandlerClass,
                "port": httpd.server_port,
                "token": token,
                "store": httpd.runner.store,
                "tmp_path": tmp_path,
            }
        finally:
            httpd.shutdown()
            thread.join(timeout=5)


def _request(
    port: int,
    method: str,
    path: str,
    token: str | None,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    hdrs: dict[str, str] = {}
    if token:
        hdrs[local_auth.TOKEN_HEADER] = token
    if headers:
        hdrs.update(headers)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        out_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, out_hdrs, raw
    finally:
        conn.close()


def test_http_server_disables_nagle_and_raises_queue(perf_daemon):
    assert perf_daemon["handler_cls"].disable_nagle_algorithm is True
    assert perf_daemon["httpd"].request_queue_size >= 64

    conn = http.client.HTTPConnection("127.0.0.1", perf_daemon["port"], timeout=5)
    try:
        durations_ms: list[float] = []
        headers = {local_auth.TOKEN_HEADER: perf_daemon["token"]}
        for _ in range(5):
            t0 = time.perf_counter()
            conn.request("GET", "/api/v1/osd/health", headers=headers)
            resp = conn.getresponse()
            resp.read()
            durations_ms.append((time.perf_counter() - t0) * 1000.0)
            assert resp.status == 200
            assert resp.will_close is False
        # Without TCP_NODELAY, reused HTTP/1.1 Keep-Alive stalls ~40ms per call on Linux.
        assert max(durations_ms[1:]) < 25.0, f"unexpected keep-alive stall: {durations_ms}"
    finally:
        conn.close()


def test_projects_summary_and_json_gzip(perf_daemon):
    long_context = "Scientific system instruction. " * 120
    store = perf_daemon["store"]
    created = store.create_project(name="Perf Lab", description="Desc", context=long_context)
    pid = created["project_id"]

    status, _, raw_full = _request(
        perf_daemon["port"], "GET", "/api/v1/projects?limit=100", perf_daemon["token"]
    )
    assert status == 200
    full_data = json.loads(raw_full)
    matched = [row for row in full_data["projects"] if row["project_id"] == pid]
    assert matched and matched[0]["context"] == long_context

    status_gz, hdrs_gz, body_gz = _request(
        perf_daemon["port"],
        "GET",
        "/api/v1/projects?limit=100",
        perf_daemon["token"],
        {"Accept-Encoding": "gzip"},
    )
    assert status_gz == 200
    assert hdrs_gz.get("content-encoding") == "gzip"
    assert hdrs_gz.get("vary") == "Accept-Encoding"
    assert len(body_gz) < len(raw_full)
    assert json.loads(gzip.decompress(body_gz)) == full_data

    status_sum, _, raw_sum = _request(
        perf_daemon["port"],
        "GET",
        "/api/v1/projects?limit=100&summary=1",
        perf_daemon["token"],
    )
    assert status_sum == 200
    summary_data = json.loads(raw_sum)
    sum_row = [row for row in summary_data["projects"] if row["project_id"] == pid][0]
    assert "context" not in sum_row
    assert sum_row.get("context_omitted") is True
    assert sum_row["name"] == "Perf Lab"
    assert "latest_frame_id" in sum_row
    assert "latest_frame_name" in sum_row

    # Also verify SQLite RAM tuning leaves durability intact
    with store._lock:
        cache_size = store._conn.execute("PRAGMA cache_size").fetchone()[0]
        temp_store = store._conn.execute("PRAGMA temp_store").fetchone()[0]
        jmode = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert cache_size == -65536
    assert temp_store == 2
    assert jmode == "delete"

    # Full project listing without summary omits summary-only latest_frame fields
    assert "latest_frame_id" not in matched[0]

    # When a root frame exists on the project, summary=1 surfaces it
    fid = store.new_frame(kind="turn", project_id=pid, name="Perf Root Session")
    _, _, raw_sum2 = _request(
        perf_daemon["port"],
        "GET",
        "/api/v1/projects?limit=100&summary=1",
        perf_daemon["token"],
    )
    sum2 = [row for row in json.loads(raw_sum2)["projects"] if row["project_id"] == pid][0]
    assert sum2["latest_frame_id"] == fid
    assert sum2["latest_frame_name"] == "Perf Root Session"


def test_raster_thumbnail_resize_etag_and_auth(perf_daemon):
    tmp_path: Path = perf_daemon["tmp_path"]
    store = perf_daemon["store"]
    proj = store.create_project(name="Thumb Lab", description="", context="")
    fid = store.new_frame(kind="turn", project_id=proj["project_id"])

    # Deterministic noisy image > 32KB so server thumbnail compression activates.
    raw_pixels = bytearray(os.urandom(1200 * 600 * 3))
    img = Image.frombytes("RGB", (1200, 600), bytes(raw_pixels))
    png_buf = io.BytesIO()
    img.save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()
    assert len(png_bytes) > 32 * 1024

    png_path = tmp_path / "plot.png"
    png_path.write_bytes(png_bytes)
    png_rec = store.save_artifact(
        path=str(png_path),
        filename="plot.png",
        content_type="image/png",
        size_bytes=len(png_bytes),
        checksum=hashlib.sha256(png_bytes).hexdigest(),
        frame_id=fid,
    )

    svg_bytes = (b"<svg xmlns='http://www.w3.org/2000/svg' width='100' height='100'>" + b"<!--x-->" * 5000 + b"</svg>")
    svg_path = tmp_path / "diagram.svg"
    svg_path.write_bytes(svg_bytes)
    svg_rec = store.save_artifact(
        path=str(svg_path),
        filename="diagram.svg",
        content_type="image/svg+xml",
        size_bytes=len(svg_bytes),
        checksum=hashlib.sha256(svg_bytes).hexdigest(),
        frame_id=fid,
    )

    # Requires authentication
    unauth_status, _, _ = _request(
        perf_daemon["port"], "GET", f"/api/v1/artifacts/{png_rec['artifact_id']}?thumb=240", None
    )
    assert unauth_status == 401

    # Resizes raster PNG cleanly and emits ETag + Cache-Control
    status, hdrs, thumb_bytes = _request(
        perf_daemon["port"],
        "GET",
        f"/api/v1/artifacts/{png_rec['artifact_id']}?thumb=240",
        perf_daemon["token"],
    )
    assert status == 200
    assert len(thumb_bytes) < len(png_bytes) / 4
    assert "private" in hdrs.get("cache-control", "")
    assert "max-age=86400" in hdrs.get("cache-control", "")
    etag = hdrs.get("etag", "")
    # PreviewKey etags: a weak tag over (kind, source, stamp, size, params).
    assert etag.startswith('W/"pv-')
    with Image.open(io.BytesIO(thumb_bytes)) as out_im:
        assert max(out_im.size) <= 240

    # Conditional 304 on repeat read
    status_304, _, body_304 = _request(
        perf_daemon["port"],
        "GET",
        f"/api/v1/artifacts/{png_rec['artifact_id']}?thumb=240",
        perf_daemon["token"],
        {"If-None-Match": etag},
    )
    assert status_304 == 304
    assert body_304 == b""

    # SVG is served untouched even with ?thumb=240 when client does not ask for gzip
    svg_status, svg_hdrs, got_svg = _request(
        perf_daemon["port"],
        "GET",
        f"/api/v1/artifacts/{svg_rec['artifact_id']}?thumb=240",
        perf_daemon["token"],
    )
    assert svg_status == 200
    assert "image/svg+xml" in svg_hdrs.get("content-type", "")
    assert got_svg == svg_bytes

    # A direct loopback peer skips the dynamic recompression: local bandwidth
    # is not the bottleneck, so the bytes arrive identity-encoded.
    svg_local_status, svg_local_hdrs, got_svg_local = _request(
        perf_daemon["port"],
        "GET",
        f"/api/v1/artifacts/{svg_rec['artifact_id']}?thumb=240",
        perf_daemon["token"],
        {"Accept-Encoding": "gzip"},
    )
    assert svg_local_status == 200
    assert "content-encoding" not in svg_local_hdrs
    assert "Accept-Encoding" in svg_local_hdrs.get("vary", "")
    assert got_svg_local == svg_bytes

    # A forwarded peer (Via / X-Forwarded-For marks a proxy hop) does pay
    # real bandwidth, so compressible artifact bytes arrive gzip-encoded.
    svg_gz_status, svg_gz_hdrs, got_svg_gz = _request(
        perf_daemon["port"],
        "GET",
        f"/api/v1/artifacts/{svg_rec['artifact_id']}?thumb=240",
        perf_daemon["token"],
        {"Accept-Encoding": "gzip", "Via": "1.1 proxy", "X-Forwarded-For": "10.0.0.9"},
    )
    assert svg_gz_status == 200
    assert svg_gz_hdrs.get("content-encoding") == "gzip"
    assert "Accept-Encoding" in svg_gz_hdrs.get("vary", "")
    assert len(got_svg_gz) < len(svg_bytes) / 5
    assert gzip.decompress(got_svg_gz) == svg_bytes

    png_gz_status, png_gz_hdrs, _ = _request(
        perf_daemon["port"],
        "GET",
        f"/api/v1/artifacts/{png_rec['artifact_id']}",
        perf_daemon["token"],
        {"Accept-Encoding": "gzip"},
    )
    assert png_gz_status == 200
    assert "content-encoding" not in png_gz_hdrs


def test_windowed_steps_newest_first_and_timestamp_slice(perf_daemon):
    store = perf_daemon["store"]
    fid = store.new_frame(kind="turn", name="Steps Frame")
    with store._lock:
        for i in range(12):
            ts = (i + 1) * 1000
            store._conn.execute(
                "INSERT INTO frame_steps(step_id,frame_id,seq,kind,title,summary,"
                "input,output,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (f"st-{i:02d}", fid, i, "code", f"step {i}", None, "{}", "{}", "done", ts, ts),
            )
        store._conn.commit()

    # Legacy route without query params keeps exact legacy envelope
    status_all, _, raw_all = _request(
        perf_daemon["port"], "GET", f"/api/v1/frames/{fid}/steps", perf_daemon["token"]
    )
    assert status_all == 200
    legacy = json.loads(raw_all)
    assert [s["seq"] for s in legacy["steps"]] == list(range(12))
    assert "has_earlier" not in legacy

    # Newest-first window returns newest 5 steps in chronological reading order
    status_tail, _, raw_tail = _request(
        perf_daemon["port"],
        "GET",
        f"/api/v1/frames/{fid}/steps?newest_first=1&limit=5",
        perf_daemon["token"],
    )
    assert status_tail == 200
    tail = json.loads(raw_tail)
    assert [s["seq"] for s in tail["steps"]] == [7, 8, 9, 10, 11]
    assert tail["has_earlier"] is True
    assert tail["next_before_seq"] == 7

    # Timestamp-windowed read aligns older steps cleanly
    status_win, _, raw_win = _request(
        perf_daemon["port"],
        "GET",
        f"/api/v1/frames/{fid}/steps?newest_first=1&since_ts=3000&before_ts=8000&limit=20",
        perf_daemon["token"],
    )
    assert status_win == 200
    win = json.loads(raw_win)
    assert [s["seq"] for s in win["steps"]] == [2, 3, 4, 5, 6]
    assert win["has_earlier"] is False
