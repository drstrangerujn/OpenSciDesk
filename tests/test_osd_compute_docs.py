from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from openai4s.server.errors import public_failure
from openai4s.store import Store

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path / "store" / "openai4s.db")
    yield db
    db.close()


def test_runbook_persists_atomic_revisions(store):
    from openscidesk.compute.host_runbook import compute_details

    provider = "ssh:cluster"
    assert compute_details(store, provider)["memory_rev"] == 0
    row = compute_details(
        store,
        provider,
        "update",
        "Initial",
        ["bio_env"],
        ["/research"],
        "slurm",
        125,
    )
    assert row["memory_rev"] == 1
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(
            pool.map(
                lambda i: compute_details(store, provider, "append", f"Entry {i}"),
                range(8),
            )
        )
    assert {row["memory_rev"] for row in rows} == set(range(2, 10))
    reopened = Store(store.db_path)
    try:
        row = compute_details(reopened, provider)
        assert row["memory_rev"] == 9
        assert set(row["memory_md"].splitlines()) - {""} == {
            "Initial",
            *(f"Entry {i}" for i in range(8)),
        }
        assert row["environments"] == ["bio_env"]
        assert row["data_roots"] == ["/research"]
        assert row["scheduler"] == "slurm"
        assert row["remote_residency_threshold_mb"] == 125
    finally:
        reopened.close()


def test_ssh_discovery_and_remote_residency(tmp_path):
    from openscidesk.compute.host_runbook import (
        classify_remote_outputs,
        discover_ssh_hosts,
    )

    config = tmp_path / "config"
    config.write_text(
        'Host cluster alias\n HostName "server.example"\n User=analyst\n'
        " Port = 2202 # comment\n ProxyJump hop\n IdentityFile never-read\n"
        "Host * !blocked\n Port 22\nHost other\n HostName other.example\n"
    )
    hosts = discover_ssh_hosts(config)
    assert [row["alias"] for row in hosts] == ["cluster", "alias", "other"]
    assert hosts[0] == {
        "alias": "cluster",
        "provider": "ssh:cluster",
        "hostname": "server.example",
        "user": "analyst",
        "port": 2202,
        "proxy_jump": "hop",
    }
    assert hosts[2]["port"] == 22

    mb = 1024 * 1024
    files = [
        {
            "path": "/jobs/cells.h5ad",
            "size_bytes": 250 * mb,
            "remote_uri": "ssh://cluster/jobs/cells.h5ad",
        },
        {"path": "summary.csv", "size_bytes": 2 * mb},
        {"path": "exact.bin", "size_bytes": 100 * mb},
        {"path": "tiny.H5AD", "size_bytes": 10},
        {"path": "raw/keep.csv", "size_bytes": 100},
        {"path": "large.bin", "size_bytes": 100 * mb + 1},
    ]
    classified = classify_remote_outputs(files, explicit_remote_globs=["raw/*"])
    assert classified["harvest_files"] == files[1:3]
    assert [item["path"] for item in classified["left_on_remote_files"]] == [
        files[i]["path"] for i in (0, 3, 4, 5)
    ]
    assert classified["left_on_remote_files"][0] == files[0]


@pytest.mark.parametrize(
    "scheduler,executable",
    [
        ("ssh_detached", "nohup"),
        ("at", "at"),
        ("slurm", "sbatch"),
        ("pbs", "qsub"),
    ],
)
def test_scheduler_script_has_valid_shell_and_receipts(tmp_path, scheduler, executable):
    from openscidesk.compute.host_runbook import build_detached_ssh_script

    workdir = tmp_path / "job with a space"
    workdir.mkdir()
    script = build_detached_ssh_script("exit 17", str(workdir), scheduler)
    assert executable in script
    assert ".exit_code" in script and ".pid" in script
    subprocess.run(["sh", "-n"], input=script, text=True, check=True)
    env = dict(os.environ)
    if scheduler != "ssh_detached":
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        fake = bin_dir / executable
        run_job = {
            "at": "sh",
            "slurm": 'sh "$@"',
            "pbs": 'PBS_O_WORKDIR="$(pwd -P)" sh "$1"',
        }[scheduler]
        fake.write_text(f"#!/bin/sh\n{run_job} || true\nprintf 'accepted\\n'\n")
        fake.chmod(0o700)
        env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    subprocess.run(["sh"], input=script, text=True, env=env, check=True, timeout=3)
    deadline = time.monotonic() + 3
    while not (workdir / ".exit_code").is_file() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert (workdir / ".exit_code").read_text().strip() == "17"
    assert int((workdir / ".pid").read_text()) > 0
    if scheduler != "ssh_detached":
        assert (workdir / ".osd-job/submission").read_text().strip() == "accepted"


@pytest.mark.stubbed_backend
def test_nim_catalog_extracts_and_hashes_model_artifacts(tmp_path):
    from openscidesk.compute.bionemo_nim import BioNemoNimClient, catalog

    capabilities = catalog()
    assert {item["id"] for item in capabilities} == {
        "boltz2",
        "diffdock",
        "evo2",
        "genmol",
        "molmim",
        "msa-search",
        "openfold2",
        "openfold3",
        "proteinmpnn",
        "rfdiffusion",
    }
    assert all(item["schema"]["type"] == "object" for item in capabilities)
    structures = [
        "data_test\n_atom_site.id\n",
        "HEADER\nATOM      1\n",
        "test\n$$$$\n",
        ">alignment\nACDE\n",
        "# STOCKHOLM 1.0\n//\n",
    ]

    def transport(method, url, headers, payload):
        assert method == "POST"
        assert url == "https://health.api.nvidia.com/v1/biology/mit/boltz2/predict"
        assert headers == {
            "Authorization": "Bearer test-key",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        assert payload["polymers"][0]["sequence"] == "ACDE"
        return 200, {}, {"structures": [{"structure": item} for item in structures]}

    client = BioNemoNimClient("test-key", transport=transport)
    result = client.invoke(
        "boltz2",
        {"polymers": [{"polymer_type": "protein", "sequence": "ACDE"}]},
        tmp_path,
    )
    assert result["status"] == "completed"
    assert len(result["artifacts"]) == len(structures)
    assert {Path(item["path"]).suffix for item in result["artifacts"]} == {
        ".cif",
        ".pdb",
        ".sdf",
        ".fasta",
        ".sto",
    }
    for item in result["artifacts"]:
        content = (tmp_path / item["path"]).read_bytes()
        assert content.decode() in structures
        assert hashlib.sha256(content).hexdigest() == item["sha256"]


@pytest.mark.stubbed_backend
def test_nim_polls_and_can_resume(tmp_path):
    from openscidesk.compute.bionemo_nim import BioNemoNimClient

    calls = []

    def transport(method, url, headers, payload):
        calls.append((method, url))
        if len(calls) == 1:
            return 202, {"nvcf-reqid": "request-1"}, {}
        if len(calls) == 2:
            return 202, {}, {}
        return 200, {}, {"output": "data_result\n"}

    client = BioNemoNimClient("test-key", transport=transport, poll_interval=0)
    pending = client.invoke("msa-search", {"sequence": "ACDE"}, tmp_path, max_polls=1)
    assert pending["status"] == "pending"
    assert pending["request_id"] == "request-1"
    done = client.poll("msa-search", "request-1", tmp_path)
    assert done["status"] == "completed"
    assert (
        calls[1:]
        == [
            ("GET", "https://api.nvcf.nvidia.com/v2/nvcf/pexec/status/request-1"),
        ]
        * 2
    )


@pytest.mark.stubbed_backend
def test_nim_errors_and_validation_do_not_leak_key(tmp_path):
    from openscidesk.compute.bionemo_nim import BioNemoNimClient, NimError

    secret = "private-test-key"
    calls = []

    def transport(method, url, headers, payload):
        calls.append(url)
        return 401, {"debug": secret}, {"error": f"invalid {secret}"}

    client = BioNemoNimClient(secret, transport=transport)
    with pytest.raises(ValueError, match="sequence"):
        client.invoke("msa-search", {"sequence": "ACD3"}, tmp_path)
    assert not calls
    with pytest.raises(NimError, match="401") as caught:
        client.invoke("msa-search", {"sequence": "ACDE"}, tmp_path)
    assert secret not in str(caught.value)
    assert not list(tmp_path.iterdir())


def _docx(path, paragraphs, *, ignorable=False):
    extra = (
        (
            ' xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
            ' xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml"'
            ' mc:Ignorable="w14"'
        )
        if ignorable
        else ""
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="{W}"{extra}><w:body>{paragraphs}</w:body></w:document>',
        )
    return path


def _paragraph(text):
    return f'<w:p><w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def _citation(*, closed=True):
    close = '<w:r><w:fldChar w:fldCharType="end"/></w:r>' if closed else ""
    return (
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        "<w:r><w:instrText> ADDIN ZOTERO_IT</w:instrText></w:r>"
        '<w:r><w:instrText>EM CSL_CITATION {"citationItems":[]}</w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        "<w:r><w:t>[1]</w:t></w:r>" + close
    )


def test_zotero_inspect_preview_and_paragraph_edit(tmp_path):
    from openscidesk.documents import docx_service, zotero_docx_core

    source = _docx(
        tmp_path / "source.docx",
        _paragraph("Repeated prose")
        + '<w:p><w:r><w:t xml:space="preserve">Repeated prose </w:t></w:r>'
        + _citation()
        + '<w:r><w:t xml:space="preserve"> finishes.</w:t></w:r></w:p>',
        ignorable=True,
    )
    paragraphs = docx_service.inspect_docx(source)["paragraphs"]
    assert paragraphs[1]["text"] == "Repeated prose [1] finishes."
    assert paragraphs[1]["citation_count"] == 1
    assert paragraphs[1]["citations"][0]["text"] == "[1]"
    html = docx_service.render_docx_preview_html(source)
    assert (
        '<p data-paragraph-index="1">Repeated prose <span class="osd-citation">[1]</span>'
        in html
    )

    target = tmp_path / "updated.docx"
    result = docx_service.edit_docx_paragraphs(
        source, target, {1: "Revised prose [1] concludes."}
    )
    assert result["edited_paragraphs"] == [1]
    with zipfile.ZipFile(source) as before, zipfile.ZipFile(target) as after:
        assert zotero_docx_core._field_inventory(
            before, W
        ) == zotero_docx_core._field_inventory(after, W)
        assert b"xmlns:w14=" in after.read("word/document.xml")
    updated = docx_service.inspect_docx(target)["paragraphs"]
    assert updated[0]["text"] == paragraphs[0]["text"]
    assert updated[1]["text"] == "Revised prose [1] concludes."


def test_plain_docx_preserves_styles_and_sanitizes_preview(tmp_path):
    from openscidesk.documents import docx_service

    source = _docx(
        tmp_path / "source.docx",
        '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
        "<w:r><w:rPr><w:b/></w:rPr><w:t>Policy</w:t></w:r>"
        '<w:r><w:t xml:space="preserve"> &lt;script&gt;</w:t></w:r></w:p>',
    )
    assert docx_service.inspect_docx(source)["paragraphs"][0]["citation_count"] == 0
    assert '<h1 data-paragraph-index="0">Policy &lt;script&gt;</h1>' in (
        docx_service.render_docx_preview_html(source)
    )
    target = tmp_path / "updated.docx"
    docx_service.edit_docx_paragraphs(source, target, {0: "Policy brief"})
    assert docx_service.inspect_docx(target)["paragraphs"][0]["text"] == "Policy brief"
    with zipfile.ZipFile(target) as archive:
        assert archive.testzip() is None
        root = ET.fromstring(archive.read("word/document.xml"))
        assert root.find(f".//{{{W}}}pStyle").get(f"{{{W}}}val") == "Heading1"
        assert root.find(f".//{{{W}}}b") is not None
        assert len(list(root.iter(f"{{{W}}}r"))) == 2


def test_damaged_zotero_fields_refuse_without_output(tmp_path):
    from openscidesk.documents import docx_service, zotero_docx_core

    source = _docx(
        tmp_path / "broken.docx", "<w:p>" + _citation(closed=False) + "</w:p>"
    )
    target = tmp_path / "output.docx"
    with pytest.raises(zotero_docx_core.Refused):
        docx_service.edit_docx_paragraphs(source, target, {0: "Change"})
    assert not target.exists()


def _pdf(path):
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [5 0 R 3 0 R] /Count 2 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Resources "
        b"<< /Font << /F1 7 0 R >> >> /Contents 4 0 R >>",
        b"stream-two",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Resources "
        b"<< /Font << /F1 7 0 R >> >> /Contents 6 0 R >>",
        b"stream-one",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    import zlib

    for index, content in {
        3: rb"BT /F1 12 Tf 30 90 Td [(Second ) 0 (quote \(test\))] TJ ET",
        5: b"BT /F1 12 Tf 30 90 Td (First page) Tj ET",
    }.items():
        compressed = zlib.compress(content)
        objects[index] = (
            f"<< /Length {len(compressed)} /Filter /FlateDecode >>\nstream\n".encode()
            + compressed
            + b"\nendstream"
        )
    blob = b"%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(blob))
        blob += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(blob)
    blob += b"xref\n0 8\n0000000000 65535 f \n"
    blob += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    blob += f"trailer\n<< /Size 8 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(blob)
    return path


@pytest.mark.parametrize("backend", ["preferred", "poppler", "fallback"])
def test_pdf_page_order_and_quote_anchor(tmp_path, monkeypatch, backend):
    from openscidesk.documents import pdf_anchor

    if backend != "preferred":
        monkeypatch.setitem(sys.modules, "pypdf", None)
    if backend == "poppler" and not pdf_anchor.shutil.which("pdftotext"):
        pytest.skip("pdftotext is unavailable")
    if backend == "fallback":
        monkeypatch.setattr(pdf_anchor.shutil, "which", lambda _: None)
    source = _pdf(tmp_path / "example.pdf")
    pages = pdf_anchor.extract_pdf_pages(source)
    assert [page["page_number"] for page in pages] == [1, 2]
    assert "First page" in pages[0]["text"]
    result = pdf_anchor.search_pdf_quote(source, "Second quote (test)")
    assert result["found"] is True
    assert result["matches"][0]["page_number"] == 2
    match = result["matches"][0]
    assert pages[1]["text"][match["start"] : match["end"]] == "Second quote (test)"


def test_rocrate_is_deterministic_and_hashes_actual_artifacts(tmp_path):
    from openscidesk.documents.handoff_export import export_rocrate_package

    artifact = tmp_path / "table.csv"
    artifact.write_bytes(b"x,y\n1,2\n")
    args = (
        {"name": "Project", "datePublished": "2026-11-21", "license": "MIT"},
        {"id": "session", "title": "Analysis"},
        [
            {"language": "python", "code": "print(1)", "stdout": "1\n"},
            {"language": "r", "code": "print(2)"},
        ],
        [{"name": "table.csv", "path": artifact}],
        {"status": "verified"},
        {"sha256": "frozen-plan"},
    )
    first = tmp_path / "first.science.zip"
    second = tmp_path / "second.science.zip"
    receipt = export_rocrate_package(*args, first)
    export_rocrate_package(*args, second)
    assert first.read_bytes() == second.read_bytes()
    assert receipt["sha256"] == hashlib.sha256(first.read_bytes()).hexdigest()
    with zipfile.ZipFile(first) as archive:
        assert archive.testzip() is None
        assert set(archive.namelist()) == {
            "ro-crate-metadata.json",
            "notebook.ipynb",
            "REPORT.md",
            "PROVENANCE.json",
            "artifacts/table.csv",
        }
        crate = json.loads(archive.read("ro-crate-metadata.json"))
        assert crate["@context"] == "https://w3id.org/ro/crate/1.1/context"
        root = next(row for row in crate["@graph"] if row["@id"] == "./")
        assert {"@id": "artifacts/table.csv"} in root["hasPart"]
        notebook = json.loads(archive.read("notebook.ipynb"))
        assert notebook["nbformat"] == 4
        assert notebook["cells"][1]["metadata"]["language"] == "r"
        assert notebook["cells"][0]["outputs"][0]["text"] == ["1\n"]
        provenance = json.loads(archive.read("PROVENANCE.json"))
        assert provenance["review_receipt"]["status"] == "verified"
        assert provenance["frozen_plan"]["sha256"] == "frozen-plan"
        assert (
            provenance["files"]["artifacts/table.csv"]["sha256"]
            == hashlib.sha256(archive.read("artifacts/table.csv")).hexdigest()
        )


class Handler:
    _team_identity = None

    def __init__(self, body=None):
        self.payload = body or {}

    def _body(self):
        return self.payload

    def _json(self, body, status=200):
        self.status = status
        self.response = public_failure(body, status, "request-123")


@pytest.mark.stubbed_backend
def test_router_compute_and_document_contracts(store, tmp_path, monkeypatch):
    from openscidesk import router

    monkeypatch.setenv("OPENAI4S_SECRET_STORE", "plaintext")
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    cfg = SimpleNamespace(data_dir=tmp_path, artifacts_dir=tmp_path / "artifacts")
    workspace = tmp_path / "agent-workspaces" / "test"
    workspace.mkdir(parents=True)
    _docx(workspace / "source.docx", _paragraph("Initial"))
    outside = _docx(tmp_path / "outside.docx", _paragraph("Outside"))
    runner = SimpleNamespace(active_workspace_for=lambda _: workspace)

    def request(method, path, body=None, query=None):
        handler = Handler(body)
        assert router.handle(
            handler, method, "/osd" + path, query or {}, cfg, store, runner
        )
        return handler.status, handler.response

    query = {"provider": ["ssh:cluster"]}
    status, result = request(
        "PUT", "/compute/runbook", {"memory_md": "Research"}, query
    )
    assert status == 200 and result["memory_rev"] == 1
    assert request("GET", "/compute/runbook", query=query)[1]["memory_md"] == "Research"
    assert len(request("GET", "/compute/bionemo/catalog")[1]["capabilities"]) == 10
    status, result = request(
        "PUT", "/compute/bionemo/key", {"api_key": "offline-test-key"}
    )
    assert status == 200 and result["has_api_key"] is True
    assert "offline-test-key" not in json.dumps(result)
    status, result = request(
        "POST",
        "/docs/docx/edit",
        {
            "path": str(workspace / "source.docx"),
            "edits": {"0": "Updated"},
            "dst_path": str(workspace / "result.docx"),
        },
    )
    assert status == 200 and result["edited_paragraphs"] == [0]
    status, result = request(
        "POST", "/docs/docx/preview-html", {"path": str(workspace / "result.docx")}
    )
    assert status == 200 and "Updated" in result["html"]
    status, result = request("POST", "/docs/docx/inspect", {"path": str(outside)})
    assert status == 400 and result["request_id"] == "request-123"
    assert result["status"] == 400 and result["code"]


def test_zotero_style_and_citation_revision_wrapper_are_preserved(tmp_path):
    from openscidesk.documents import docx_service, zotero_docx_core as core

    source = _docx(
        tmp_path / "source.docx",
        '<w:p><w:r><w:t xml:space="preserve">Before </w:t></w:r>'
        '<w:ins w:id="2" w:author="Reviewer">' + _citation() + "</w:ins></w:p>",
    )
    properties = core.CUSTOM_NS
    value_types = core.VT_NS
    with zipfile.ZipFile(source, "a") as archive:
        archive.writestr(
            "docProps/custom.xml",
            f'<Properties xmlns="{properties}" xmlns:vt="{value_types}">'
            '<property name="ZOTERO_PREF_1" pid="2"><vt:lpwstr>'
            '&lt;data&gt;&lt;style id="http://www.zotero.org/styles/nature"/&gt;'
            '&lt;pref name="fieldType" value="Field"/&gt;&lt;/data&gt;'
            "</vt:lpwstr></property></Properties>",
        )
    output = tmp_path / "updated.docx"
    style = "http://www.zotero.org/styles/vancouver"
    result = docx_service.edit_docx_paragraphs(source, output, {0: "After [1]"}, style)
    assert result["citations"] == 1
    assert docx_service.inspect_docx(output)["style"] == style
    with zipfile.ZipFile(source) as before, zipfile.ZipFile(output) as after:
        assert core._field_inventory(before, W) == core._field_inventory(after, W)
        root = ET.fromstring(after.read("word/document.xml"))
        revision = root.find(f".//{{{W}}}ins")
        assert revision.get(f"{{{W}}}id") == "2"
        assert len(list(revision.iter(f"{{{W}}}fldChar"))) == 3


def test_plain_docx_edits_blank_paragraph_and_keeps_word_page_field(tmp_path):
    from openscidesk.documents import docx_service

    source = _docx(
        tmp_path / "source.docx",
        '<w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr></w:p>'
        '<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        "<w:r><w:instrText> PAGE </w:instrText></w:r>"
        '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>',
    )
    output = tmp_path / "filled.docx"
    result = docx_service.edit_docx_paragraphs(source, output, {0: "Heading"})
    assert result["all_fields"] == 1
    assert docx_service.inspect_docx(output)["paragraphs"][0]["text"] == "Heading"
    assert (
        '<h2 data-paragraph-index="0">Heading</h2>'
        in docx_service.render_docx_preview_html(output)
    )


def test_rocrate_rejects_wrong_artifact_digest_atomically(tmp_path):
    from openscidesk.documents.handoff_export import export_rocrate_package

    data = tmp_path / "source.csv"
    data.write_bytes(b"data")
    output = tmp_path / "old.science.zip"
    output.write_bytes(b"existing package")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        export_rocrate_package(
            {},
            {},
            [],
            [{"path": data, "sha256": "wrong"}],
            None,
            None,
            output,
        )
    assert output.read_bytes() == b"existing package"


@pytest.mark.stubbed_backend
def test_session_routes_publish_exact_artifact_versions(store, tmp_path, monkeypatch):
    from openai4s.server.artifacts import ArtifactManager
    from openscidesk import router
    from openscidesk.compute import bionemo_nim

    session = store.new_frame(kind="session", name="Test handoff")
    workspace = tmp_path / "agent-workspaces" / session
    workspace.mkdir(parents=True)
    _docx(workspace / "initial.docx", _paragraph("Initial"))
    store.log_cell(
        frame_id=session,
        root_frame_id=session,
        code="print(1)",
        cell_index=1,
        result={"status": "completed", "stdout": "1\n"},
    )
    cfg = SimpleNamespace(data_dir=tmp_path, artifacts_dir=tmp_path / "artifacts")
    events = []
    manager = ArtifactManager(
        data_dir=cfg.data_dir,
        store=store,
        workspace_for=lambda _: workspace,
        broadcast=lambda _, event: events.append(event),
        recover_uploads=False,
        guess_content_type=lambda _: "application/octet-stream",
        checksum=lambda path: hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    runner = SimpleNamespace(
        active_workspace_for=lambda ident: workspace,
        artifacts=manager,
        hub=SimpleNamespace(emitter=lambda ident: events.append),
    )

    def request(route, **body):
        handler = Handler({"session_id": session, **body})
        assert router.handle(handler, "POST", "/osd" + route, {}, cfg, store, runner)
        assert handler.status == 200, handler.response
        return handler.response

    monkeypatch.setenv("NVIDIA_API_KEY", "test-key")
    monkeypatch.setattr(
        bionemo_nim,
        "_http",
        lambda *_: (200, {}, {"structure": "data_mock\n"}),
    )
    nim = request(
        "/compute/bionemo/invoke", model="msa-search", inputs={"sequence": "ACDE"}
    )
    assert (
        store.version_meta(nim["artifacts"][0]["version_id"])["checksum"]
        == (nim["artifacts"][0]["sha256"])
    )
    edit = request("/docs/docx/edit", path="initial.docx", edits={"0": "Edited"})
    assert (
        request("/docs/docx/inspect", version_id=edit["version_id"])["paragraphs"][0][
            "text"
        ]
        == "Edited"
    )

    handoff = request("/docs/export-rocrate")
    assert handoff["download_url"].endswith("/" + handoff["version_id"])
    assert len(events) == 3
    path = store.resolve_artifact_path(handoff["version_id"])
    with zipfile.ZipFile(path) as archive:
        assert "artifacts/initial.revised.docx" in archive.namelist()
        assert any(name.endswith(".cif") for name in archive.namelist())
        notebook = json.loads(archive.read("notebook.ipynb"))
        assert notebook["cells"][0]["source"] == ["print(1)"]


def test_local_host_route_reports_resources_without_host_paths(store, tmp_path):
    from openscidesk import router

    cfg = SimpleNamespace(data_dir=tmp_path, artifacts_dir=tmp_path / "artifacts")
    slot = SimpleNamespace(kernel=SimpleNamespace(is_alive=lambda: True))
    session = SimpleNamespace(kernels=SimpleNamespace(_slots={"python": slot}))
    runner = SimpleNamespace(_sessions={"s-1": session})
    handler = Handler({})
    assert router.handle(handler, "GET", "/osd/compute/local-host", {}, cfg, store, runner)
    assert handler.status == 200
    body = handler.response
    assert body["cpu"]["cores"] >= 1
    assert body["disk"]["total_gb"] > 0
    assert body["memory"]["total_gb"] is None or body["memory"]["total_gb"] > 0
    assert body["active_kernels"] == 1
    assert isinstance(body["environments"], list)
    assert all("root" not in row for row in body["environments"])

