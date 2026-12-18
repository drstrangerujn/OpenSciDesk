"""Wave 2A backend performance contracts: Range/206, gzip skip, ETag 304s.

Each test pins one behavior the preview-engine promotion introduced:

* single-range ``Range`` streaming with ``sendfile`` fallback semantics,
* the direct-loopback gzip skip (and its proxy-hop counterpart),
* thumbnail ``ETag``-before-build revalidation that never reads a snapshot,
* preview-route ``ETag``/304 plus the columnar ``/matrix`` wire format,
* a Windows-safe ``product_updates`` posture (``fcntl`` unavailable),
* shared parse caches that never change a response payload, and
* the broadcast/hub byte-budget hardening.
"""

from __future__ import annotations

import gzip
import http.client
import io
import json
import os
import threading
from types import SimpleNamespace

import pytest

from openai4s.config import Config, LLMConfig, RoadmapFeatureFlags
from openai4s.server import gateway as gateway_mod
from openai4s.server import local_auth
from openai4s.server.preview_engine import (
    PreviewCache,
    PreviewExecutor,
    PreviewKey,
    TableMaterializationCache,
)
from openscidesk import product_updates
from openscidesk.preview import routes as preview_routes


# ---------------------------------------------------------------------------
# harness
# ---------------------------------------------------------------------------


class _Hub:
    def emitter(self, root_frame_id):
        return lambda event: None

    def broadcast(self, root_frame_id, event):
        return None

    def has_subscriber(self, root_frame_id):
        return False

    def drop_frame(self, root_frame_id):
        return None


def _cfg(tmp_path, *, trusted: bool = False) -> Config:
    return Config(
        data_dir=tmp_path / "data",
        host="127.0.0.1",
        port=0,
        llm=LLMConfig(provider="deepseek", api_key="test-key"),
        roadmap_features=RoadmapFeatureFlags(stage1_trusted_delivery=trusted),
    )


def _start(cfg):
    server = gateway_mod.build_app_server(cfg)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return server, thread


def _stop(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _get(port, path, token, headers=None):
    hdrs = {local_auth.TOKEN_HEADER: token}
    if headers:
        hdrs.update(headers)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", path, headers=hdrs)
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
    finally:
        conn.close()


def _save(store, fid, path, data, *, content_type="text/plain"):
    import hashlib

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return store.save_artifact(
        path=str(path),
        filename=path.name,
        content_type=content_type,
        size_bytes=len(data),
        checksum=hashlib.sha256(data).hexdigest(),
        frame_id=fid,
        project_id="default",
    )


# ---------------------------------------------------------------------------
# A-1 / A-4: Range / 206 streaming
# ---------------------------------------------------------------------------


def test_range_requests_stream_partial_content(tmp_path):
    # Larger than _STATIC_STREAM_BYTES so the plain GET also takes the
    # streaming writer, which is where Accept-Ranges is advertised.
    payload = (b"0123456789abcdef" * 589825)[: 9 * 1024 * 1024]
    cfg = _cfg(tmp_path)
    server, thread = _start(cfg)
    try:
        token = local_auth.load_or_mint(cfg.data_dir)
        store = server.runner.store
        fid = store.new_frame(kind="turn", project_id="default", status="ready")
        record = _save(store, fid, tmp_path / "blob.bin", payload)
        base = f"/api/v1/artifacts/{record['artifact_id']}"

        status, hdrs, body = _get(port := server.server_port, base, token)
        assert status == 200
        assert hdrs.get("accept-ranges") == "bytes"
        assert body == payload

        status, hdrs, body = _get(port, base, token, {"Range": "bytes=0-99"})
        assert status == 206
        assert body == payload[:100]
        assert hdrs.get("content-range") == f"bytes 0-99/{len(payload)}"
        assert hdrs.get("accept-ranges") == "bytes"
        assert hdrs.get("content-length") == "100"

        status, hdrs, body = _get(port, base, token, {"Range": "bytes=199000-"})
        assert status == 206
        assert body == payload[199000:]
        assert hdrs.get("content-range") == (
            f"bytes 199000-{len(payload) - 1}/{len(payload)}"
        )

        status, hdrs, body = _get(port, base, token, {"Range": "bytes=-64"})
        assert status == 206
        assert body == payload[-64:]
        assert hdrs.get("content-range") == (
            f"bytes {len(payload) - 64}-{len(payload) - 1}/{len(payload)}"
        )

        # Unsatisfiable: named and answered in one round trip.
        status, hdrs, body = _get(
            port, base, token, {"Range": f"bytes={len(payload) + 10}-"}
        )
        assert status == 416
        assert hdrs.get("content-range") == f"bytes */{len(payload)}"
        assert body == b""

        # Multi-range and malformed ranges degrade to the full 200 body.
        status, _, body = _get(port, base, token, {"Range": "bytes=0-9,20-29"})
        assert status == 200 and body == payload
        status, _, body = _get(port, base, token, {"Range": "bytes=zz-top"})
        assert status == 200 and body == payload
    finally:
        _stop(server, thread)


# ---------------------------------------------------------------------------
# A-2: loopback gzip skip
# ---------------------------------------------------------------------------


def _make_handler(cfg, runner):
    return gateway_mod.make_handler(cfg, _Hub(), runner)


def test_serve_file_skips_dynamic_gzip_for_direct_loopback_only(tmp_path):
    """The transport fact, pinned without a daemon: direct loopback peers
    get identity bytes; a marked proxy hop gets cheap compression."""

    cfg = _cfg(tmp_path)
    runner = gateway_mod.SessionRunner(cfg, _Hub(), start_idle_sweeper=False)
    handler_cls = _make_handler(cfg, runner)
    try:
        handler = object.__new__(handler_cls)
        svg = b"<svg xmlns='http://www.w3.org/2000/svg'><!--x-->" + b"y" * 4096
        path = tmp_path / "diagram.svg"
        path.write_bytes(svg)

        def serve(client, headers):
            handler.client_address = client
            handler.headers = headers
            replies = []
            handler._send = (
                lambda code, data, ctype, extra=None, security=None: replies.append(
                    (code, data, extra or {})
                )
            )
            handler._serve_file(path, "image/svg+xml")
            return replies[0]

        code, body, extra = serve(
            ("127.0.0.1", 51234), {"Accept-Encoding": "gzip"}
        )
        assert (code, body) == (200, svg)
        assert "Content-Encoding" not in extra
        assert extra.get("Vary") == "Accept-Encoding"

        # A forwarding hop: the same loopback peer is no longer "direct".
        code, body, extra = serve(
            ("127.0.0.1", 51234),
            {"Accept-Encoding": "gzip", "X-Forwarded-For": "203.0.113.9"},
        )
        assert code == 200 and extra.get("Content-Encoding") == "gzip"
        assert gzip.decompress(body) == svg

        # A trusted proxy Host is a proxy even without forwarding headers,
        # so its requests are NOT direct-loopback and are compressed.
        proxy_cfg = _cfg(tmp_path / "proxy-data")
        proxy_cfg.trusted_proxy_origins = ("https://proxy.example",)
        proxy_runner = gateway_mod.SessionRunner(
            proxy_cfg, _Hub(), start_idle_sweeper=False
        )
        try:
            proxy_handler = object.__new__(_make_handler(proxy_cfg, proxy_runner))
            proxy_handler.client_address = ("127.0.0.1", 51234)
            proxy_handler.headers = {
                "Accept-Encoding": "gzip",
                "Host": "proxy.example:443",
            }
            proxy_replies = []
            proxy_handler._send = (
                lambda code, data, ctype, extra=None, security=None: (
                    proxy_replies.append((code, data, extra or {}))
                )
            )
            proxy_handler._serve_file(path, "image/svg+xml")
            assert proxy_replies[0][2].get("Content-Encoding") == "gzip"
        finally:
            proxy_runner.close()

        # A non-loopback peer never qualified for the skip in the first place.
        code, _body, extra = serve(("10.1.2.3", 40000), {"Accept-Encoding": "gzip"})
        assert extra.get("Content-Encoding") == "gzip"
    finally:
        runner.close()


# ---------------------------------------------------------------------------
# T-1..T-3: thumbnails answer 304 before reading or building
# ---------------------------------------------------------------------------


def test_thumbnail_etag_304_never_reads_the_snapshot(tmp_path):
    pytest.importorskip("PIL.Image")
    from PIL import Image

    cfg = _cfg(tmp_path, trusted=True)
    server, thread = _start(cfg)
    try:
        token = local_auth.load_or_mint(cfg.data_dir)
        store = server.runner.store
        fid = store.new_frame(kind="turn", project_id="default", status="ready")
        buf = io.BytesIO()
        # Deterministic noise: a flat image compresses below the thumbnail
        # threshold, and the resize path must actually be exercised.
        raw = bytearray(os.urandom(900 * 900 * 3))
        Image.frombytes("RGB", (900, 900), bytes(raw)).save(buf, format="PNG")
        png = buf.getvalue()
        assert len(png) > gateway_mod._THUMB_MIN_BYTES
        record = _save(
            store, fid, tmp_path / "plate.png", png, content_type="image/png"
        )
        server.runner.artifacts.write_version_snapshot(
            record["version_id"], "plate.png", src_path=tmp_path / "plate.png"
        )

        delivery = server.runner.completion_delivery
        reads = {"n": 0}
        original = delivery.read_verified_snapshot

        def counting(meta):
            reads["n"] += 1
            return original(meta)

        delivery.read_verified_snapshot = counting
        route = f"/api/v1/artifacts/versions/{record['version_id']}?thumb=240"
        port = server.server_port

        status, hdrs, body = _get(port, route, token)
        assert status == 200
        assert len(body) < len(png)
        etag = hdrs.get("etag", "")
        assert etag.startswith('W/"pv-')
        assert reads["n"] == 1  # built once, through the lazy loader

        status_304, _, body_304 = _get(
            port, route, token, {"If-None-Match": etag}
        )
        assert status_304 == 304 and body_304 == b""
        # The revalidation answered before any snapshot read or re-hash.
        assert reads["n"] == 1

        # A cache hit serves bytes without touching the snapshot again.
        status_hit, _, body_hit = _get(port, route, token)
        assert status_hit == 200 and body_hit == body
        assert reads["n"] == 1
    finally:
        _stop(server, thread)


def test_thumbnail_failure_falls_back_to_original_bytes(tmp_path):
    pytest.importorskip("PIL.Image")

    cfg = _cfg(tmp_path, trusted=True)
    server, thread = _start(cfg)
    try:
        token = local_auth.load_or_mint(cfg.data_dir)
        store = server.runner.store
        fid = store.new_frame(kind="turn", project_id="default", status="ready")
        # A "png" that PIL cannot decode: the thumbnail step must fail
        # cleanly and the original bytes must still be served.
        fake = b"\x89PNG\r\n\x1a\n" + b"not really a png" * 4096
        assert len(fake) > gateway_mod._THUMB_MIN_BYTES
        record = _save(
            store, fid, tmp_path / "broken.png", fake, content_type="image/png"
        )
        server.runner.artifacts.write_version_snapshot(
            record["version_id"], "broken.png", src_path=tmp_path / "broken.png"
        )
        status, hdrs, body = _get(
            server.server_port,
            f"/api/v1/artifacts/versions/{record['version_id']}?thumb=240",
            token,
        )
        assert status == 200
        assert body == fake
        assert "image/png" in hdrs.get("content-type", "")
    finally:
        _stop(server, thread)


# ---------------------------------------------------------------------------
# Task 2: preview route ETag/304 + columnar matrix
# ---------------------------------------------------------------------------


class _RecordingHandler:
    """A handler double with real HTTP-ish header and byte transport."""

    def __init__(self, headers=None):
        self.headers = dict(headers or {})
        self.sent = []
        self.code = None
        self.payload = None

    def _body(self):
        return {}

    def _json(self, obj, code=200):
        self.code, self.payload = code, obj

    def _send(self, code, body, content_type, extra=None, security=None):
        self.sent.append((code, body, content_type, extra or {}))


def _preview_session(tmp_path):
    from openai4s.store import Store

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = Store(tmp_path / "openai4s.db")
    fid = store.new_frame(kind="turn", project_id="p")
    cfg = SimpleNamespace(
        data_dir=tmp_path, artifacts_dir=workspace, team_mode=False
    )
    runner = SimpleNamespace(active_workspace_for=lambda _: workspace)
    return store, cfg, fid, workspace, runner


def test_preview_route_serves_etag_and_answers_304(tmp_path):
    store, cfg, fid, workspace, runner = _preview_session(tmp_path)
    (workspace / "notes.csv").write_text("gene,score\nTP53,10\n", encoding="utf-8")
    handler = _RecordingHandler()
    assert preview_routes.handle(
        handler,
        "GET",
        "/table",
        {"session_id": [fid], "path": ["notes.csv"]},
        cfg,
        store,
        runner,
    )
    assert handler.sent, "a byte-capable handler must get raw JSON bytes"
    code, body, ctype, extra = handler.sent[0]
    assert code == 200 and ctype.startswith("application/json")
    assert json.loads(body.decode("utf-8"))["ok"] is True
    etag = extra.get("ETag", "")
    assert etag.startswith('W/"pv-')
    assert extra["Cache-Control"] == "private, no-cache"

    # The body is cached; a revalidation answers 304 before rebuilding.
    handler304 = _RecordingHandler({"If-None-Match": etag})
    assert preview_routes.handle(
        handler304,
        "GET",
        "/table",
        {"session_id": [fid], "path": ["notes.csv"]},
        cfg,
        store,
        runner,
    )
    assert handler304.sent[0][0] == 304
    assert handler304.sent[0][1] == b""
    assert handler304.sent[0][3].get("ETag") == etag

    # The stub-only path (no _send, no headers) keeps the JSON contract.
    class _JsonOnly:
        def __init__(self):
            self.code = None
            self.payload = None

        def _body(self):
            return {}

        def _json(self, obj, code=200):
            self.code, self.payload = code, obj

    plain = _JsonOnly()
    assert preview_routes.handle(
        plain,
        "GET",
        "/table",
        {"session_id": [fid], "path": ["notes.csv"]},
        cfg,
        store,
        runner,
    )
    assert plain.code == 200
    assert plain.payload["plate"] is None
    assert plain.payload["rows"] == [["TP53", "10"]]


def test_preview_table_parse_is_cached_per_identity(tmp_path, monkeypatch):
    from openscidesk.preview import tabular

    store, cfg, fid, workspace, runner = _preview_session(tmp_path)
    (workspace / "metrics.csv").write_text(
        "gene,score\nTP53,10\nEGFR,50\nBRCA1,30\n", encoding="utf-8"
    )
    calls = {"n": 0}
    real_read = tabular.read_table

    def counting(*args, **kwargs):
        calls["n"] += 1
        return real_read(*args, **kwargs)

    monkeypatch.setattr(tabular, "read_table", counting)
    for offset in (0, 1, 2):
        handler = _RecordingHandler()
        assert preview_routes.handle(
            handler,
            "GET",
            "/table",
            {
                "session_id": [fid],
                "path": ["metrics.csv"],
                "offset": [str(offset)],
                "limit": ["1"],
                "sort": ["score"],
                "dir": ["desc"],
            },
            cfg,
            store,
            runner,
        )
        code, body, _ctype, _extra = handler.sent[0]
        page = json.loads(body.decode("utf-8"))
        assert code == 200
        assert [row[0] for row in page["rows"]] == ["EGFR", "BRCA1", "TP53"][
            offset : offset + 1
        ]
        assert page["total_rows"] == 3
    # Three pages, one parse: repeats must not re-read the CSV.
    assert calls["n"] == 1

    # A changed file is a different identity and reparses.
    (workspace / "metrics.csv").write_text(
        "gene,score\nTP53,11\nEGFR,50\nBRCA1,30\n", encoding="utf-8"
    )
    handler = _RecordingHandler()
    assert preview_routes.handle(
        handler,
        "GET",
        "/table",
        {"session_id": [fid], "path": ["metrics.csv"]},
        cfg,
        store,
        runner,
    )
    page = json.loads(handler.sent[0][1].decode("utf-8"))
    assert page["rows"][0][1] == "11"
    assert calls["n"] == 2


def test_matrix_columnar_format_and_legacy_points(tmp_path):
    h5py = pytest.importorskip("h5py")
    np = pytest.importorskip("numpy")
    store, cfg, fid, workspace, runner = _preview_session(tmp_path)
    path = workspace / "matrix.h5ad"
    with h5py.File(path, "w") as f:
        f.create_group("X").attrs["shape"] = [500, 40]
        obs = f.create_group("obs")
        obs.create_dataset("group", data=np.arange(500) % 3)
        f.create_group("obsm").create_dataset(
            "X_umap", data=np.arange(1000).reshape(500, 2)
        )

    def fetch(**extra):
        query = {"session_id": [fid], "path": ["matrix.h5ad"], "color": ["group"]}
        query.update(extra)
        handler = _RecordingHandler()
        assert preview_routes.handle(
            handler, "GET", "/matrix", query, cfg, store, runner
        )
        code, body, _ctype, _extra = handler.sent[0]
        assert code == 200
        return json.loads(body.decode("utf-8"))

    legacy = fetch()
    assert "points" in legacy["embedding"]
    assert "columnar" not in legacy["embedding"]
    assert legacy["embedding"]["points"][0] == {"x": 0.0, "y": 1.0, "color": 0}

    columnar = fetch(format=["columnar"])
    emb = columnar["embedding"]
    assert "points" not in emb
    wire = emb["columnar"]
    assert wire["format"] == "columnar_v1"
    assert wire["count"] == 500
    assert wire["x"][0] == 0.0 and wire["y"][0] == 1.0
    assert wire["color_mode"] == "numeric"
    assert wire["color_values"][0] == 0
    # The compact encoding is materially smaller on the wire.
    legacy_bytes = len(json.dumps(legacy).encode("utf-8"))
    columnar_bytes = len(json.dumps(columnar).encode("utf-8"))
    assert columnar_bytes < legacy_bytes * 0.75
    # The two spellings describe the same points.
    assert [p["x"] for p in legacy["embedding"]["points"]] == wire["x"]
    assert emb["sampled"] == len(legacy["embedding"]["points"])


# ---------------------------------------------------------------------------
# Task 5: Windows-safe product updates
# ---------------------------------------------------------------------------


def test_product_updates_is_windows_safe_without_fcntl(tmp_path, monkeypatch):
    monkeypatch.setattr(product_updates, "fcntl", None)
    cfg = SimpleNamespace(data_dir=tmp_path)

    answer = product_updates.status(cfg)
    assert answer == product_updates._base()
    assert answer["can_apply"] is False

    class _Handler:
        def __init__(self):
            self.code = None
            self.payload = None
            self._body = lambda: {}

        def _json(self, obj, code=200):
            self.code, self.payload = code, obj

    handler = _Handler()
    assert product_updates.handle(
        handler, "GET", "/status", {}, cfg, None, None
    )
    assert handler.code == 200
    assert handler.payload["status"] == "unconfigured"
    assert handler.payload["can_apply"] is False

    assert product_updates.handle(
        handler, "POST", "/apply", {}, cfg, None, None
    )
    assert handler.code == 409
    assert handler.payload["error_code"] == "update_service_unavailable"


# ---------------------------------------------------------------------------
# Task 3 support: bounded caches keep their contracts
# ---------------------------------------------------------------------------


def test_parsed_entry_loads_once_and_never_caches_failures():
    cache = TableMaterializationCache(max_entries=4, max_bytes=64 << 20)
    calls = {"n": 0}

    def loader():
        calls["n"] += 1
        return {"rows": [["a"]], "plate": None}

    first = cache.parsed_entry(("s", "0"), loader, measure=lambda v: 128)
    second = cache.parsed_entry(("s", "0"), loader, measure=lambda v: 128)
    assert first is second and calls["n"] == 1

    def boom():
        raise OSError("disk")

    with pytest.raises(OSError):
        cache.parsed_entry(("s", "bad"), boom, measure=lambda v: 128)
    recovered = cache.parsed_entry(("s", "bad"), loader, measure=lambda v: 128)
    assert recovered == first
    assert calls["n"] == 2

    # Oversized values are refused admission but never evict a healthy entry.
    big = cache.parsed_entry(
        ("s", "big"), lambda: {"huge": "x" * 1024}, measure=lambda v: 1 << 30
    )
    assert big is not None  # returned to the caller even when not retained
    assert cache.parsed_entry(("s", "0"), loader, measure=lambda v: 128) is first


def test_thumbnail_executor_sheds_and_falls_back():
    from openai4s.server.preview_engine import Saturated

    cache = PreviewCache(max_entries=4, max_bytes=64 << 20)
    executor = PreviewExecutor(cache, workers=1, max_pending=0)
    gate = threading.Event()
    key = PreviewKey("thumb", "ver:v-occupied", 0, 100, (240,))
    other = PreviewKey("thumb", "ver:v-refused", 0, 100, (240,))

    def slow_build():
        gate.wait(10)
        return b"thumb", "image/webp"

    result_box = {}

    def leader():
        result_box["r"] = executor.get_or_build(key, slow_build, timeout=10)

    leader_thread = threading.Thread(target=leader)
    leader_thread.start()
    deadline = __import__("time").monotonic() + 5
    while executor.stats()["inflight"] < 1:
        if __import__("time").monotonic() > deadline:
            raise AssertionError("leader build never started")
        __import__("time").sleep(0.005)

    # The single admission slot is occupied: a NEW key is refused
    # immediately (shed, not queued).
    with pytest.raises(Saturated):
        executor.get_or_build(other, lambda: (b"x", "image/webp"), timeout=0.5)

    gate.set()
    leader_thread.join(10)
    executor.close()
    assert result_box["r"].body == b"thumb"
    assert cache.get(key).body == b"thumb"


# ---------------------------------------------------------------------------
# W-2 / W-5: broadcast encodes once; the live buffer respects its byte cap
# ---------------------------------------------------------------------------


class _FrameDouble:
    """Records raw frames; stands in for a WSConnection."""

    def __init__(self):
        self.subs = set()
        self.alive = True
        self.frames = []
        self.visibility_check = None
        self.json_calls = []

    def send_frame(self, frame):
        self.frames.append(frame)

    def send_json(self, obj):
        self.json_calls.append(obj)

    def refresh_visibility(self, root_frame_id):
        return True

    def may_receive(self, root_frame_id):
        return True

    def note_delivered(self, root_frame_id, seq):
        pass


class _LegacyDouble:
    """A double predating ``send_frame``: must keep working via ``send_json``."""

    def __init__(self):
        self.subs = set()
        self.alive = True
        self.visibility_check = None
        self.json_calls = []

    def send_json(self, obj):
        self.json_calls.append(obj)

    def refresh_visibility(self, root_frame_id):
        return True

    def may_receive(self, root_frame_id):
        return True

    def note_delivered(self, root_frame_id, seq):
        pass


def test_broadcast_encodes_once_per_fanout():
    hub = gateway_mod.WSHub()
    modern, legacy = _FrameDouble(), _LegacyDouble()
    root = "f-encode-once"
    modern.subs.add(root)
    legacy.subs.add(root)
    hub.add(modern)
    hub.add(legacy)

    hub.broadcast(root, {"type": "text_chunk", "chunk": "hello"})

    assert len(modern.frames) == 1
    frame = modern.frames[0]
    # The legacy double got the same event through send_json.
    assert legacy.json_calls and legacy.json_calls[0]["chunk"] == "hello"
    # And that call would have produced byte-identical wire frames.
    legacy_frame = gateway_mod._ws_encode(
        json.dumps(legacy.json_calls[0], ensure_ascii=False).encode("utf-8")
    )
    assert frame == legacy_frame


def test_live_buffer_byte_cap_evicts_completed_first():
    hub = gateway_mod.WSHub()
    hub._TOTAL_LIVE_BYTE_CAP = 64 * 1024
    big = "x" * 1024

    root_a, root_b = "f-byte-a", "f-byte-b"
    hub.broadcast(root_a, {"type": "text_reset", "frame_id": root_a})
    hub.broadcast(root_b, {"type": "text_reset", "frame_id": root_b})
    hub._live[root_b]["running"] = False  # completed window
    for _ in range(40):
        hub.broadcast(root_a, {"type": "text_chunk", "chunk": big})
        hub.broadcast(root_b, {"type": "text_chunk", "chunk": big})
    total = sum(hub._buffer_resident_bytes(b) for b in hub._live.values())
    assert total <= hub._TOTAL_LIVE_BYTE_CAP
    # The completed window was sacrificed before the running one.
    assert root_a in hub._live and root_b not in hub._live


def test_ws_handler_timeout_is_bounded_and_pool_is_owned(tmp_path):
    cfg = _cfg(tmp_path)
    runner = gateway_mod.SessionRunner(cfg, _Hub(), start_idle_sweeper=False)
    try:
        handler_cls = _make_handler(cfg, runner)
        # H-1: one request socket may not hold a worker thread forever.
        assert handler_cls.timeout == 60
        # T-1: the thumbnail pool hangs off the handler class so the
        # server's close tears it down with the socket.
        executor = handler_cls.thumb_executor
        assert hasattr(executor, "get_or_build")
        assert callable(getattr(executor, "close"))
    finally:
        runner.close()
