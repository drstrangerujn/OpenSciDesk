"""Tests for OpenSciDesk v1.0 Cutover Lane C3-A.

Verifies:
- Zero ``openai4s`` imports (AST + runtime ``sys.modules["openai4s"] = None``)
  across ``connectors``, ``preview``, ``documents``, ``compute``, and ``mcp_registry``.
- Deletion of superseded ``openscidesk/documents/handoff_export.py``.
- O21 §2.4 bug regressions: High #2, Low #12, High #3, High #4, Medium #5,
  Medium #6, Medium #9, Medium #10.
- O21 §2.2 adapter safety: ``project_id`` ownership, required ``session_id`` in
  documents routes, ``<data_dir>/osd-cache`` allowed root, sensitive path blocking,
  and v1 ``OsdStore`` compatibility across ``web_pool``, ``host_runbook``, and
  ``mcp_registry``.
"""

from __future__ import annotations

import ast
import importlib
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openscidesk.api.routes.artifacts import persist_project_artifact
from openscidesk.compute import bionemo_nim
from openscidesk.compute import host_runbook
from openscidesk.compute import routes as compute_routes
from openscidesk.connectors import routes as connector_routes
from openscidesk.connectors import web_pool
from openscidesk.documents import routes as doc_routes
from openscidesk.mcp_registry._client import (
    is_ref,
    parse_ref,
    redact_reflected_secret,
)
from openscidesk.mcp_registry.manager import MCPRegistryManager
from openscidesk.osd.accelerators import LocalAcceleratorService
from openscidesk.osd.adapter import OsdConfig, OsdRunner, OsdStore
from openscidesk.preview import routes as preview_routes
from openscidesk.runtime.credentials import FileCredentialStore
from openscidesk.store import StoreDB

REPO_ROOT = Path(__file__).resolve().parents[1]
TARGET_PACKAGES = (
    "connectors",
    "preview",
    "documents",
    "compute",
    "mcp_registry",
)


class _DummyHandler:
    """Minimal synchronous /osd handler test double."""

    _team_identity = None

    def __init__(self, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> None:
        self._payload = body or {}
        self.headers = headers or {}
        self.status: int | None = None
        self.data: Any = None
        self.sent: tuple[int, bytes, str, dict[str, str]] | None = None

    def _body(self) -> dict[str, Any]:
        return dict(self._payload)

    def _json(self, payload: Any, status: int = 200) -> None:
        self.status = int(status)
        self.data = payload

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra: dict[str, str] | None = None,
    ) -> None:
        self.status = int(status)
        self.sent = (int(status), bytes(body), str(content_type), dict(extra or {}))


def _make_minimal_docx(path: Path, paragraphs: list[str]) -> Path:
    """Create a valid minimal transitional OOXML ``.docx`` without external deps."""
    body_xml = "".join(
        f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body_xml}<w:sectPr/></w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", doc_xml)
    return path


def _make_v1_env(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    ws1 = tmp_path / "proj1"
    ws2 = tmp_path / "proj2"
    ws1.mkdir(parents=True, exist_ok=True)
    ws2.mkdir(parents=True, exist_ok=True)

    db = StoreDB(data_dir / "openscidesk.db", blobs_dir=data_dir / "blobs")
    creds = FileCredentialStore(data_dir / "credentials.json")
    now = 1_700_000_000_000
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO project (id, name, root_path, data_class, created_at) VALUES (?, ?, ?, 'normal', ?)",
            ("proj-1", "Project One", str(ws1), now),
        )
        conn.execute(
            "INSERT INTO project (id, name, root_path, data_class, created_at) VALUES (?, ?, ?, 'normal', ?)",
            ("proj-2", "Project Two", str(ws2), now),
        )
        conn.execute(
            "INSERT INTO session (id, project_id, kind, origin, readonly, title, last_seq, created_at, updated_at) "
            "VALUES (?, ?, 'chat', 'v1', 0, 'S1', 0, ?, ?)",
            ("sess-1", "proj-1", now, now),
        )
        conn.execute(
            "INSERT INTO session (id, project_id, kind, origin, readonly, title, last_seq, created_at, updated_at) "
            "VALUES (?, ?, 'chat', 'v1', 0, 'S2', 0, ?, ?)",
            ("sess-2", "proj-1", now, now),
        )
        conn.execute(
            "INSERT INTO session (id, project_id, kind, origin, readonly, title, last_seq, created_at, updated_at) "
            "VALUES (?, ?, 'chat', 'v1', 0, 'S3', 0, ?, ?)",
            ("sess-3", "proj-2", now, now),
        )

    ctx: Any = SimpleNamespace(
        store=db,
        ws_hub=SimpleNamespace(notify=lambda _sid: None),
        credentials=creds,
    )
    cfg = OsdConfig(data_dir=data_dir)
    osd_store = OsdStore(db, data_dir=data_dir, credentials=creds)
    osd_runner = OsdRunner(ctx, data_dir=data_dir)
    return SimpleNamespace(
        db=db,
        ctx=ctx,
        cfg=cfg,
        store=osd_store,
        runner=osd_runner,
        ws1=ws1,
        ws2=ws2,
        data_dir=data_dir,
        creds=creds,
    )


def _iter_target_modules() -> list[tuple[Path, str]]:
    out: list[tuple[Path, str]] = []
    for pkg in TARGET_PACKAGES:
        pkg_dir = REPO_ROOT / "openscidesk" / pkg
        for py_file in sorted(pkg_dir.rglob("*.py")):
            rel = py_file.relative_to(REPO_ROOT).with_suffix("")
            parts = list(rel.parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            out.append((py_file, ".".join(parts)))
    return out


# ---------------------------------------------------------------------------
# 1. Zero openai4s imports (AST + fresh subprocess with sys.modules block)
# ---------------------------------------------------------------------------


def test_zero_openai4s_ast_imports_in_five_packages() -> None:
    modules = _iter_target_modules()
    assert len(modules) >= 35
    violations: list[str] = []
    for py_file, _mod in modules:
        tree = ast.parse(py_file.read_text("utf-8"), filename=str(py_file))
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "openai4s" or alias.name.startswith("openai4s."):
                        violations.append(f"{rel}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "openai4s" or mod.startswith("openai4s."):
                    violations.append(f"{rel}:{node.lineno}: from {mod} import ...")
    assert violations == [], f"Forbidden openai4s imports: {violations}"


def test_runtime_import_all_five_packages_with_openai4s_blocked() -> None:
    mod_names = [mod for _path, mod in _iter_target_modules()]
    probe = (
        "import importlib, json, sys\n"
        "sys.modules['openai4s'] = None\n"
        f"mods = {json.dumps(mod_names)}\n"
        "for name in mods:\n"
        "    importlib.import_module(name)\n"
        "assert 'openai4s' not in sys.modules or sys.modules['openai4s'] is None\n"
        "assert not any(k.startswith('openai4s.') for k in sys.modules)\n"
        "print('OK', len(mods))\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"Import check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert f"OK {len(mod_names)}" in proc.stdout


# ---------------------------------------------------------------------------
# 2. handoff_export.py deletion
# ---------------------------------------------------------------------------


def test_handoff_export_deleted_and_route_removed(tmp_path: Path) -> None:
    assert not (REPO_ROOT / "openscidesk" / "documents" / "handoff_export.py").exists()
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("openscidesk.documents.handoff_export")
    env = _make_v1_env(tmp_path)
    try:
        handler = _DummyHandler({"session_id": "sess-1"})
        handled = doc_routes.handle(
            handler, "POST", "/export-rocrate", {}, env.cfg, env.store, env.runner
        )
        assert handled is False
    finally:
        env.db.close()


# ---------------------------------------------------------------------------
# 3. High #2 & Low #12 (preview/routes.py): anonymize overwrite + deanonymize output_path
# ---------------------------------------------------------------------------


def test_high2_anonymize_blocks_source_overwrite_even_with_overwrite_true(tmp_path: Path) -> None:
    env = _make_v1_env(tmp_path)
    try:
        csv_file = env.ws1 / "patients.csv"
        original_text = "name,email,score\nAlice Smith,alice@example.org,42\nBob Jones,bob@example.org,55\n"
        csv_file.write_text(original_text, encoding="utf-8")

        handler = _DummyHandler(
            {
                "session_id": "sess-1",
                "path": "patients.csv",
                "out_filename": "patients.csv",
                "overwrite": True,
            }
        )
        handled = preview_routes.handle(
            handler, "POST", "/anonymize", {}, env.cfg, env.store, env.runner
        )
        assert handled is True
        assert handler.status == 400
        assert "overwrite" in str(handler.data.get("error", "")).lower()
        assert csv_file.read_text(encoding="utf-8") == original_text
    finally:
        env.db.close()


def test_low12_deanonymize_returns_output_path_not_source_path(tmp_path: Path) -> None:
    env = _make_v1_env(tmp_path)
    try:
        src = env.ws1 / "cohort.csv"
        src.write_text(
            "patient_name,email,value\nAlice Chen,alice@example.org,10\nBob Li,bob@example.org,20\n",
            encoding="utf-8",
        )
        h_anon = _DummyHandler(
            {
                "session_id": "sess-1",
                "path": "cohort.csv",
                "out_filename": "cohort_anon.csv",
            }
        )
        assert preview_routes.handle(
            h_anon, "POST", "/anonymize", {}, env.cfg, env.store, env.runner
        )
        assert h_anon.status == 200, h_anon.data

        h_de = _DummyHandler(
            {
                "session_id": "sess-1",
                "path": "cohort_anon.csv",
                "out_filename": "cohort_restored.csv",
            }
        )
        assert preview_routes.handle(
            h_de, "POST", "/deanonymize", {}, env.cfg, env.store, env.runner
        )
        assert h_de.status == 200, h_de.data
        expected_out = str((env.ws1 / "cohort_restored.csv").resolve())
        expected_src = str((env.ws1 / "cohort_anon.csv").resolve())
        assert h_de.data["output_path"] == expected_out
        assert h_de.data["output_path"] != expected_src
        assert h_de.data["out_path"] == "cohort_restored.csv"
    finally:
        env.db.close()


# ---------------------------------------------------------------------------
# 4. High #3 (documents/routes.py): expected_version_id 409 conflict checks
# ---------------------------------------------------------------------------


def test_high3_docx_edit_rejects_unknown_and_cross_artifact_expected_version_id(
    tmp_path: Path,
) -> None:
    env = _make_v1_env(tmp_path)
    try:
        doc_a = _make_minimal_docx(env.ws1 / "paper_a.docx", ["Intro A", "Methods A"])
        doc_b = _make_minimal_docx(env.ws1 / "paper_b.docx", ["Intro B", "Methods B"])
        bytes_b_before = doc_b.read_bytes()

        art_a = persist_project_artifact(
            env.ctx,
            project_id="proj-1",
            rel_path="paper_a.docx",
            raw=doc_a.read_bytes(),
            kind="document",
            title="paper_a.docx",
            mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        art_b = persist_project_artifact(
            env.ctx,
            project_id="proj-1",
            rel_path="paper_b.docx",
            raw=bytes_b_before,
            kind="document",
            title="paper_b.docx",
            mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        ver_a = art_a["version"]["id"]
        ver_b = art_b["version"]["id"]

        # Case 1: unknown expected_version_id with workspace path must return 409
        h1 = _DummyHandler(
            {
                "session_id": "sess-1",
                "path": "paper_a.docx",
                "edits": {"0": "Updated Intro A"},
                "expected_version_id": "nonexistent-version-id",
            }
        )
        assert doc_routes.handle(h1, "POST", "/docx/edit", {}, env.cfg, env.store, env.runner)
        assert h1.status == 409
        assert h1.data["code"] == "artifact_version_conflict"

        # Case 2: expected_version_id belonging to artifact B while editing paper_a.docx in-place
        # must return 409 and MUST NOT overwrite paper_b.docx!
        h2 = _DummyHandler(
            {
                "session_id": "sess-1",
                "path": "paper_a.docx",
                "in_place": True,
                "edits": {"0": "Hijack attempt"},
                "expected_version_id": ver_b,
            }
        )
        assert doc_routes.handle(h2, "POST", "/docx/edit", {}, env.cfg, env.store, env.runner)
        assert h2.status == 409
        assert h2.data["code"] == "artifact_version_conflict"
        assert doc_b.read_bytes() == bytes_b_before

        # Case 3: artifact_id=A with expected_version_id=ver_b must return 409
        h3 = _DummyHandler(
            {
                "session_id": "sess-1",
                "artifact_id": art_a["id"],
                "edits": {"0": "Mismatch"},
                "expected_version_id": ver_b,
            }
        )
        assert doc_routes.handle(h3, "POST", "/docx/edit", {}, env.cfg, env.store, env.runner)
        assert h3.status == 409

        # Case 4: valid matching expected_version_id succeeds and publishes /v2/blobs/{sha}
        h4 = _DummyHandler(
            {
                "session_id": "sess-1",
                "artifact_id": art_a["id"],
                "edits": {"0": "Clean Intro A"},
                "expected_version_id": ver_a,
            }
        )
        assert doc_routes.handle(h4, "POST", "/docx/edit", {}, env.cfg, env.store, env.runner)
        assert h4.status == 200, h4.data
        assert h4.data["download_url"].startswith("/v2/blobs/")
    finally:
        env.db.close()


# ---------------------------------------------------------------------------
# 5. High #4 & Medium #9 (compute/routes.py)
# ---------------------------------------------------------------------------


def test_high4_compute_routes_top_level_accelerator_import_and_no_swallow(
    tmp_path: Path,
) -> None:
    assert compute_routes.LocalAcceleratorService is LocalAcceleratorService

    src = (REPO_ROOT / "openscidesk" / "compute" / "routes.py").read_text("utf-8")
    tree = ast.parse(src)
    top_level_imported = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "openscidesk.osd.accelerators"
        and any(a.name == "LocalAcceleratorService" for a in node.names)
        for node in tree.body
    )
    assert top_level_imported, "LocalAcceleratorService must be imported at top of compute/routes.py"

    # Confirm _local_host has no bare `except Exception: pass` swallowing missing modules
    local_host_fn = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_local_host"
    )
    for node in ast.walk(local_host_fn):
        if isinstance(node, ast.ExceptHandler):
            if (
                isinstance(node.type, ast.Name)
                and node.type.id == "Exception"
                and len(node.body) == 1
                and isinstance(node.body[0], ast.Pass)
            ):
                pytest.fail("_local_host must not swallow Exception with pass")

    env = _make_v1_env(tmp_path)
    try:
        handler = _DummyHandler()
        assert compute_routes.handle(
            handler, "GET", "/local-host", {}, env.cfg, env.store, env.runner
        )
        assert handler.status == 200
        assert "gpu" in handler.data
        assert handler.data["environments"] == []
    finally:
        env.db.close()


def test_medium9_compute_distinguishes_missing_ssh_from_missing_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _make_v1_env(tmp_path)
    try:
        # Missing session on /bionemo/invoke -> 404 session not found
        monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-demo-placeholder")
        h_sess = _DummyHandler({"session_id": "no-such-session", "model": "boltz2"})
        assert compute_routes.handle(
            h_sess, "POST", "/bionemo/invoke", {}, env.cfg, env.store, env.runner
        )
        assert h_sess.status == 404
        assert h_sess.data["code"] == "session_not_found"

        # Missing ssh binary on SSH route -> 503 ssh_unavailable (never 404 session not found!)
        def _raise_missing_ssh(*_args, **_kwargs):
            raise FileNotFoundError(2, "No such file or directory", "ssh")

        monkeypatch.setattr(compute_routes, "test_ssh_host", _raise_missing_ssh)
        h_ssh = _DummyHandler({"alias": "gpu-box"})
        assert compute_routes.handle(
            h_ssh, "POST", "/ssh-hosts/test", {}, env.cfg, env.store, env.runner
        )
        assert h_ssh.status == 503
        assert h_ssh.data["code"] == "ssh_unavailable"
        assert "session not found" not in h_ssh.data["error"].lower()
    finally:
        env.db.close()


# ---------------------------------------------------------------------------
# 6. Medium #5 & Medium #6 (documents/routes.py): PDF cache SHA-256 & LaTeX .tex suffix
# ---------------------------------------------------------------------------


def test_medium5_pdf_page_cache_keyed_by_resolved_version_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _make_v1_env(tmp_path)
    try:
        pdf_v1 = b"%PDF-1.4\n% version 1 payload\n%%EOF\n"
        pdf_v2 = b"%PDF-1.4\n% version 2 different payload\n%%EOF\n"

        art = persist_project_artifact(
            env.ctx,
            project_id="proj-1",
            rel_path="report.pdf",
            raw=pdf_v1,
            kind="document",
            title="report.pdf",
            mime="application/pdf",
        )
        art_id = art["id"]

        monkeypatch.setattr(doc_routes, "pdf_render_available", lambda: True)
        monkeypatch.setattr(
            doc_routes,
            "render_pdf_page_png",
            lambda raw, page, dpi: b"\x89PNG\r\n" + raw[:24],
        )

        h1 = _DummyHandler()
        assert doc_routes.handle(
            h1,
            "GET",
            "/pdf/page-image",
            {"session_id": ["sess-1"], "artifact_id": [art_id], "page": ["1"]},
            env.cfg,
            env.store,
            env.runner,
        )
        assert h1.status == 200
        assert h1.sent is not None
        etag1 = h1.sent[3]["ETag"]
        body1 = h1.sent[1]

        # Persist version 2 under the same artifact_id
        persist_project_artifact(
            env.ctx,
            project_id="proj-1",
            rel_path="report.pdf",
            raw=pdf_v2,
            kind="document",
            title="report.pdf",
            mime="application/pdf",
        )
        h2 = _DummyHandler()
        assert doc_routes.handle(
            h2,
            "GET",
            "/pdf/page-image",
            {"session_id": ["sess-1"], "artifact_id": [art_id], "page": ["1"]},
            env.cfg,
            env.store,
            env.runner,
        )
        assert h2.status == 200
        assert h2.sent is not None
        etag2 = h2.sent[3]["ETag"]
        body2 = h2.sent[1]

        assert etag1 != etag2
        assert body1 != body2
        assert body2 == b"\x89PNG\r\n" + pdf_v2[:24]
    finally:
        env.db.close()


def test_medium6_latex_compile_enforces_tex_suffix_from_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _make_v1_env(tmp_path)
    try:
        tex_bytes = b"\\documentclass{article}\\begin{document}Hi\\end{document}\n"
        art = persist_project_artifact(
            env.ctx,
            project_id="proj-1",
            rel_path="manuscript.tex",
            raw=tex_bytes,
            kind="document",
            title="manuscript.tex",
            mime="application/x-tex",
        )
        unrelated_pdf = env.ws1 / "important.pdf"
        unrelated_pdf.write_bytes(b"%PDF-1.4\nKEEP ME\n%%EOF\n")

        monkeypatch.setattr(doc_routes, "tex_compile_available", lambda: True)
        monkeypatch.setattr(
            doc_routes,
            "compile_latex_sandboxed",
            lambda src, name, asset_dir: (True, b"%PDF-1.4\nOVERWRITTEN\n", "ok"),
        )

        # Supplying non-.tex path alongside artifact_id must fail 400 and not overwrite important.pdf
        h = _DummyHandler(
            {
                "session_id": "sess-1",
                "artifact_id": art["id"],
                "path": "important.pdf",
            }
        )
        assert doc_routes.handle(
            h, "POST", "/latex/compile", {}, env.cfg, env.store, env.runner
        )
        assert h.status == 400
        assert ".tex" in str(h.data.get("error", ""))
        assert unrelated_pdf.read_bytes() == b"%PDF-1.4\nKEEP ME\n%%EOF\n"
    finally:
        env.db.close()


# ---------------------------------------------------------------------------
# 7. Medium #10 (connectors/routes.py): /literature-review catches ValueError
# ---------------------------------------------------------------------------


def test_medium10_literature_review_catches_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FailingConnector:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def search(self, database: str, query: str, limit: int = 10) -> dict[str, Any]:
            raise ValueError(f"bad parameter for {database}")

    monkeypatch.setattr(connector_routes, "UnifiedScienceConnector", _FailingConnector)
    h = _DummyHandler(
        {
            "query": "crispr delivery",
            "databases": ["pubmed"],
            "limit": 5,
        }
    )
    assert connector_routes.handle(h, "POST", "/literature-review", {}, None, None, None)
    assert h.status == 200
    assert h.data["databases"]["pubmed"]["count"] == 0
    assert "bad parameter for pubmed" in h.data["databases"]["pubmed"]["error"]


# ---------------------------------------------------------------------------
# 8. O21 §2.2 safety: project_id ownership, required session_id, osd-cache, sensitive paths
# ---------------------------------------------------------------------------


def test_o21_22_project_id_ownership_and_osd_cache_and_sensitive_blocks(
    tmp_path: Path,
) -> None:
    env = _make_v1_env(tmp_path)
    try:
        csv_bytes = b"gene,fc\nTP53,2.5\nBRCA1,-1.4\n"
        art = persist_project_artifact(
            env.ctx,
            project_id="proj-1",
            rel_path="results.csv",
            raw=csv_bytes,
            kind="table",
            title="results.csv",
            mime="text/csv",
        )
        # Session 2 belongs to same project (proj-1) -> preview via osd-cache succeeds!
        h_same = _DummyHandler()
        assert preview_routes.handle(
            h_same,
            "GET",
            "/table",
            {"session_id": ["sess-2"], "artifact_id": [art["id"]]},
            env.cfg,
            env.store,
            env.runner,
        )
        assert h_same.status == 200, h_same.data

        # Session 3 belongs to different project (proj-2) -> blocked 404!
        h_other = _DummyHandler()
        assert preview_routes.handle(
            h_other,
            "GET",
            "/table",
            {"session_id": ["sess-3"], "artifact_id": [art["id"]]},
            env.cfg,
            env.store,
            env.runner,
        )
        assert h_other.status == 404

        # documents/routes requires session_id
        h_nosess = _DummyHandler({"path": "paper.docx"})
        assert doc_routes.handle(
            h_nosess, "POST", "/docx/inspect", {}, env.cfg, env.store, env.runner
        )
        assert h_nosess.status == 400
        assert h_nosess.data["code"] == "session_id_required"

        # Sensitive workspace files blocked with 403 in both preview & documents routes
        (env.ws1 / ".env").write_text("SECRET=1\n", encoding="utf-8")
        h_sens_prev = _DummyHandler()
        assert preview_routes.handle(
            h_sens_prev,
            "GET",
            "/table",
            {"session_id": ["sess-1"], "path": [".env"]},
            env.cfg,
            env.store,
            env.runner,
        )
        assert h_sens_prev.status == 403

        h_sens_doc = _DummyHandler({"session_id": "sess-1", "path": ".env"})
        assert doc_routes.handle(
            h_sens_doc, "POST", "/docx/inspect", {}, env.cfg, env.store, env.runner
        )
        assert h_sens_doc.status == 403
    finally:
        env.db.close()


# ---------------------------------------------------------------------------
# 9. v1 OsdStore integration: web_pool, host_runbook, bionemo biosecurity, mcp_registry
# ---------------------------------------------------------------------------


def test_v1_osd_store_integration_web_pool_runbook_biosecurity_mcp(
    tmp_path: Path,
) -> None:
    env = _make_v1_env(tmp_path)
    try:
        # 1) web_pool save + load round-trip via OsdStore + FileCredentialStore
        saved_pool = web_pool.save_pool(
            env.store,
            {
                "providers": [
                    {"name": "tavily", "keys": ["tvly-demo-12345"], "enabled": True}
                ],
                "keyless_fallback": True,
            },
        )
        assert saved_pool.status()["providers"][0]["key_count"] == 1
        env.store._osd_web_pool_cache = None
        reloaded = web_pool.configured_pool(env.store)
        assert reloaded is not None
        assert reloaded.to_config()["providers"][0]["keys"] == ["tvly-demo-12345"]

        # 2) host_runbook update + read + delete via OsdStore.raw_store.tx()
        rb = host_runbook.compute_details(
            env.store, "ssh:cluster1", mode="update", memory_md="A100 node"
        )
        assert rb["memory_rev"] == 1
        assert host_runbook.compute_details(env.store, "ssh:cluster1")["memory_md"] == "A100 node"
        assert host_runbook.delete_runbook(env.store, "ssh:cluster1") is True

        # 3) bionemo_nim biosecurity gate still enforced
        client = bionemo_nim.BioNemoNimClient(
            "nvapi-demo-token", transport=lambda *a, **k: (200, {}, {})
        )
        with pytest.raises(ValueError, match="biosecurity"):
            client.invoke(
                "rfdiffusion",
                {"contigs": "select agent gain-of-function"},
                env.ws1,
            )

        # 4) mcp_registry CRUD + secrets + redaction + sys.executable preset
        mgr = MCPRegistryManager(env.store)
        created = mgr.create_server(
            {
                "name": "Local Bio",
                "transport": "stdio",
                "command": [sys.executable, "-c", "print(1)"],
                "env": {"API_TOKEN": "tok-demo-secret-val"},
            }
        )
        assert created["has_secrets"] is True
        assert created["env"]["API_TOKEN"] == "***"
        exported = mgr.export_mcp_config(include_secrets=True)
        assert exported["mcpServers"]["Local Bio"]["env"]["API_TOKEN"] == "tok-demo-secret-val"
        assert is_ref("secret://v2/" + ("a" * 32) + "/mcp-registry/" + ("b" * 32))
        ver, ns, scope, name = parse_ref("secret://v2/" + ("a" * 32) + "/mcp-registry/" + ("b" * 32))
        assert (ver, ns, scope, name) == (2, "a" * 32, "mcp-registry", "b" * 32)
        assert redact_reflected_secret({"a": "val-secret"}, "secret") == {"a": "val-[REDACTED]"}
        assert mgr.delete_server(created["id"]) is True
    finally:
        env.db.close()
