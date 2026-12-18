"""Wave 3C backend tests: /health identity, /osd/capabilities, and M5 doc routes."""

from __future__ import annotations

import hashlib
import http.client
import json
import threading
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s.server.artifacts import ArtifactManager, PromotionTarget
from openai4s.server.errors import public_failure
from openai4s.store import Store

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class _DummyHandler:
    _team_identity = None

    def __init__(self, body=None, headers=None):
        self.payload = body or {}
        self.headers = headers or {}
        self.status = 0
        self.response = None
        self.sent_body = b""
        self.sent_ctype = ""
        self.sent_headers = {}

    def _body(self):
        return self.payload

    def _json(self, body, status=200):
        self.status = status
        self.response = public_failure(body, status, "req-wave3c")

    def _send(self, code, body, ctype, extra=None, security=None):
        self.status = code
        self.sent_body = body
        self.sent_ctype = ctype
        self.sent_headers = dict(extra or {})


def _make_docx(path: Path, text: str) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="{W}"><w:body>'
            f'<w:p><w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'
            "</w:body></w:document>",
        )
    return path


def _make_minimal_pdf(path: Path) -> Path:
    content = zlib.compress(b"BT /F1 12 Tf 30 90 Td (Hello Page 1) Tj ET")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        f"<< /Length {len(content)} /Filter /FlateDecode >>\nstream\n".encode()
        + content
        + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    blob = b"%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(blob))
        blob += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(blob)
    blob += b"xref\n0 6\n0000000000 65535 f \n"
    blob += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    blob += f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(blob)
    return path


@pytest.fixture
def env(tmp_path):
    db = Store(tmp_path / "store" / "openai4s.db")
    session_id = db.new_frame(kind="session", name="Wave 3C Docs")
    workspace = tmp_path / "agent-workspaces" / session_id
    workspace.mkdir(parents=True)
    events: list[dict] = []
    manager = ArtifactManager(
        data_dir=tmp_path,
        store=db,
        workspace_for=lambda _: workspace,
        broadcast=lambda _, event: events.append(event),
        recover_uploads=False,
        guess_content_type=lambda name: (
            "application/pdf" if name.endswith(".pdf") else "application/octet-stream"
        ),
        checksum=lambda path: hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    runner = SimpleNamespace(
        active_workspace_for=lambda _: workspace,
        artifacts=manager,
        hub=SimpleNamespace(emitter=lambda _sid: events.append),
    )
    cfg = SimpleNamespace(data_dir=tmp_path, artifacts_dir=tmp_path / "artifacts")
    try:
        yield SimpleNamespace(
            store=db,
            session_id=session_id,
            workspace=workspace,
            events=events,
            manager=manager,
            runner=runner,
            cfg=cfg,
        )
    finally:
        db.close()


def test_health_identity_and_capabilities(monkeypatch, tmp_path):
    from openai4s.config import Config
    from openai4s.server import gateway, local_auth
    from openscidesk import __version__

    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("OPENSCIDESK_LAUNCH_NONCE", raising=False)
    cfg = Config(host="127.0.0.1", port=0, data_dir=tmp_path)
    with gateway.build_app_server(cfg) as server:
        token = local_auth.load_or_mint(cfg.data_dir)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            conn.request("GET", "/health")
            resp = conn.getresponse()
            assert resp.status == 200
            body = json.load(resp)
            assert body["status"] == "ok"
            assert body["app"] == "openscidesk"
            assert body["version"] == __version__
            assert "nonce" not in body
            assert "data_dir" not in body

            monkeypatch.setenv("OPENSCIDESK_LAUNCH_NONCE", "nonce-wave3c")
            conn.request("GET", "/health")
            resp2 = conn.getresponse()
            assert resp2.status == 200
            body2 = json.load(resp2)
            assert body2["nonce"] == "nonce-wave3c"
            assert body2["app"] == "openscidesk"

            conn.request(
                "GET", "/api/v1/osd/capabilities", headers={"X-OpenAI4S-Token": token}
            )
            cap_resp = conn.getresponse()
            assert cap_resp.status == 200
            caps = json.load(cap_resp)
            assert caps["ok"] is True
            assert isinstance(caps["tex_compile_available"], bool)
            assert isinstance(caps["pdf_render_available"], bool)
        finally:
            conn.close()
            server.shutdown()
            thread.join(timeout=5)


def test_docx_edit_in_place_conflict_and_legacy_copy(env):
    from openscidesk import router
    from openscidesk.documents import docx_service

    paper = _make_docx(env.workspace / "paper.docx", "Original prose")
    target = PromotionTarget(env.session_id, "default", env.workspace)
    art_v1 = env.manager.register_file(
        target, paper, None, env.events.append
    )
    snap_v1_path = Path(env.store.resolve_artifact_path(art_v1["version_id"]))
    snap_v1_bytes = snap_v1_path.read_bytes()

    # In-place save with matching expected_version_id preserves artifact_id, advances version_id
    handler = _DummyHandler(
        {
            "session_id": env.session_id,
            "artifact_id": art_v1["artifact_id"],
            "version_id": art_v1["version_id"],
            "path": "paper.docx",
            "edits": {"0": "Edited in place"},
            "in_place": True,
            "expected_version_id": art_v1["version_id"],
        }
    )
    assert router.handle(
        handler, "POST", "/osd/docs/docx/edit", {}, env.cfg, env.store, env.runner
    )
    assert handler.status == 200, handler.response
    res = handler.response
    assert res["artifact_id"] == art_v1["artifact_id"]
    assert res["version_id"] != art_v1["version_id"]
    assert res["path"] == str(paper.resolve())
    assert res["output_path"] == str(paper.resolve())
    assert docx_service.inspect_docx(paper)["paragraphs"][0]["text"] == "Edited in place"
    # Immutable snapshot of v1 must never be mutated
    assert snap_v1_path.read_bytes() == snap_v1_bytes

    # Stale expected_version_id must return 409 artifact_version_conflict
    stale = _DummyHandler(
        {
            "session_id": env.session_id,
            "artifact_id": art_v1["artifact_id"],
            "version_id": art_v1["version_id"],
            "edits": {"0": "Should conflict"},
            "in_place": True,
            "expected_version_id": art_v1["version_id"],
        }
    )
    assert router.handle(
        stale, "POST", "/osd/docs/docx/edit", {}, env.cfg, env.store, env.runner
    )
    assert stale.status == 409
    assert stale.response["code"] == "artifact_version_conflict"
    assert docx_service.inspect_docx(paper)["paragraphs"][0]["text"] == "Edited in place"

    # Legacy omitted in_place creates .revised.docx
    copy_h = _DummyHandler(
        {
            "session_id": env.session_id,
            "path": "paper.docx",
            "edits": {"0": "Copy revision"},
        }
    )
    assert router.handle(
        copy_h, "POST", "/osd/docs/docx/edit", {}, env.cfg, env.store, env.runner
    )
    assert copy_h.status == 200
    assert (env.workspace / "paper.revised.docx").is_file()
    assert (
        docx_service.inspect_docx(env.workspace / "paper.revised.docx")["paragraphs"][0][
            "text"
        ]
        == "Copy revision"
    )


def test_pdf_page_image_render_cache_and_errors(env, monkeypatch):
    from openscidesk import router
    from openscidesk.documents import render_tools, routes as doc_routes

    doc_routes.PDF_PAGE_CACHE.clear()
    pdf_path = _make_minimal_pdf(env.workspace / "sample.pdf")

    if not render_tools.pdf_render_available():
        pytest.skip("sandboxed pdftoppm unavailable in test environment")

    query = {"session_id": [env.session_id], "path": ["sample.pdf"], "page": ["1"], "scale": ["1.5"]}
    h1 = _DummyHandler()
    assert router.handle(
        h1, "GET", "/osd/docs/pdf/page-image", query, env.cfg, env.store, env.runner
    )
    assert h1.status == 200
    assert h1.sent_ctype == "image/png"
    assert h1.sent_body.startswith(PNG_MAGIC)
    etag = h1.sent_headers.get("ETag")
    assert etag

    # Matching If-None-Match returns 304 without body
    h304 = _DummyHandler(headers={"If-None-Match": etag})
    assert router.handle(
        h304, "GET", "/osd/docs/pdf/page-image", query, env.cfg, env.store, env.runner
    )
    assert h304.status == 304
    assert h304.sent_body == b""

    # Invalid page / scale -> 400
    for bad_q in (
        {"session_id": [env.session_id], "path": ["sample.pdf"], "page": ["0"]},
        {"session_id": [env.session_id], "path": ["sample.pdf"], "page": ["abc"]},
        {"session_id": [env.session_id], "path": ["sample.pdf"], "page": ["1"], "scale": ["0.1"]},
        {"session_id": [env.session_id], "path": ["sample.pdf"], "page": ["1"], "scale": ["nan"]},
    ):
        bad = _DummyHandler()
        assert router.handle(
            bad, "GET", "/osd/docs/pdf/page-image", bad_q, env.cfg, env.store, env.runner
        )
        assert bad.status == 400

    # Out-of-range page -> 404
    oob = _DummyHandler()
    assert router.handle(
        oob,
        "GET",
        "/osd/docs/pdf/page-image",
        {"session_id": [env.session_id], "path": ["sample.pdf"], "page": ["99"]},
        env.cfg,
        env.store,
        env.runner,
    )
    assert oob.status == 404

    # Unavailable binary -> 503
    monkeypatch.setattr(doc_routes, "pdf_render_available", lambda: False)
    unavail = _DummyHandler()
    assert router.handle(
        unavail, "GET", "/osd/docs/pdf/page-image", query, env.cfg, env.store, env.runner
    )
    assert unavail.status == 503
    assert unavail.response["code"] == "pdf_render_unavailable"
    assert pdf_path.is_file()


def test_latex_compile_unavailable_success_and_failure(env, monkeypatch):
    from openscidesk import router
    from openscidesk.documents import routes as doc_routes

    monkeypatch.setattr(doc_routes, "tex_compile_available", lambda: False)
    h_unavail = _DummyHandler(
        {"session_id": env.session_id, "path": "paper.tex", "source": "\\section{A}"}
    )
    assert router.handle(
        h_unavail, "POST", "/osd/docs/latex/compile", {}, env.cfg, env.store, env.runner
    )
    assert h_unavail.status == 503
    assert h_unavail.response["code"] == "tex_compile_unavailable"

    pdf_stub = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"
    monkeypatch.setattr(doc_routes, "tex_compile_available", lambda: True)
    monkeypatch.setattr(
        doc_routes,
        "compile_latex_sandboxed",
        lambda source_text, tex_name, asset_dir: (True, pdf_stub, "Output written on paper.pdf"),
    )

    h_ok = _DummyHandler(
        {
            "session_id": env.session_id,
            "path": "paper.tex",
            "source": "\\documentclass{article}\\begin{document}Hi\\end{document}",
        }
    )
    assert router.handle(
        h_ok, "POST", "/osd/docs/latex/compile", {}, env.cfg, env.store, env.runner
    )
    assert h_ok.status == 200
    assert h_ok.response["ok"] is True
    assert h_ok.response["pdf_artifact"]["filename"] == "paper.pdf"
    assert h_ok.response["pdf_artifact"]["artifact_id"]
    assert (env.workspace / "paper.pdf").read_bytes() == pdf_stub
    assert any(ev.get("type") == "latex_compile" for ev in env.events)

    monkeypatch.setattr(
        doc_routes,
        "compile_latex_sandboxed",
        lambda source_text, tex_name, asset_dir: (False, None, "! Undefined control sequence.\nl.3 \\bad"),
    )
    h_fail = _DummyHandler(
        {"session_id": env.session_id, "path": "paper.tex", "source": "\\bad"}
    )
    assert router.handle(
        h_fail, "POST", "/osd/docs/latex/compile", {}, env.cfg, env.store, env.runner
    )
    assert h_fail.status == 200
    assert h_fail.response["ok"] is False
    assert "Undefined control sequence" in h_fail.response["log"]
