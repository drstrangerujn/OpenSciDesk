"""Tests for OpenSciDesk v1.0 Wave 1D export pipeline."""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import sqlite3
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from openscidesk.export import (
    PreflightStaleError,
    build_bundle,
    export_formats_for,
    href,
    load_export_data,
    names,
    preflight,
    redact_text,
    redaction_summary,
    render_ipynb,
    render_python,
    render_qmd,
    render_r,
    render_report_html,
    scan_text,
    select,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_SQL = REPO_ROOT / "openscidesk" / "store" / "schema.sql"
EXPORT_DIR = REPO_ROOT / "openscidesk" / "export"

# Minimal valid 1x1 PNG (67 bytes).
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _put_blob(conn: sqlite3.Connection, raw: bytes, ts: int = 1_767_000_000_000) -> str:
    sha = _sha256(raw)
    conn.execute(
        "INSERT OR IGNORE INTO blob(sha256, size, inline, created_at) VALUES (?, ?, ?, ?)",
        (sha, len(raw), raw if len(raw) <= 16384 else None, ts),
    )
    return sha


def _make_db(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "osd_v1.sqlite"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA_SQL.read_text("utf-8"))
    return conn


def _seed_sample_db(conn: sqlite3.Connection) -> dict[str, str]:
    ts = 1_767_086_000_000
    conn.execute(
        "INSERT INTO project(id, name, root_path, data_class, created_at) VALUES (?, ?, ?, 'normal', ?)",
        ("p_1", "Survival Study", "/workspace/survival", ts),
    )
    conn.execute(
        "INSERT INTO session(id, project_id, title, last_seq, created_at, updated_at) VALUES (?, ?, ?, 0, ?, ?)",
        ("s_1", "p_1", "Cohort Summary", ts, ts),
    )

    env_json = json.dumps(
        {
            "v": 1,
            "lang": "python",
            "version": "3.14.7",
            "platform": "linux",
            "packages": [["numpy", "2.2.1"], ["pandas", "2.2.3"]],
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    env_sha = _put_blob(conn, env_json, ts)

    code1 = b"cohort = [12, 18, 25, 30, 35]\nmean_val = sum(cohort) / len(cohort)\nosd.report('n_patients', len(cohort))\n"
    code1_sha = _put_blob(conn, code1, ts)
    out1 = b"loaded 5 patients\n"
    out1_sha = _put_blob(conn, out1, ts)
    conn.execute(
        """INSERT INTO run(id, project_id, ledger_no, session_id, title, lang, target,
                           kernel_id, kernel_epoch, code_sha256, env_sha256, inputs,
                           status, output_sha256, result_digest, created_at, ended_at)
           VALUES (?, 'p_1', 1, 's_1', 'Load cohort', 'python', 'local',
                   'k1', 0, ?, ?, ?, 'running', ?, ?, ?, NULL)""",
        (
            "r_1",
            code1_sha,
            env_sha,
            json.dumps([{"path": "data/cohort.csv", "sha256": "a" * 64, "size": 42}]),
            out1_sha,
            "d" * 64,
            ts,
        ),
    )
    conn.execute(
        "INSERT INTO reported_value(run_id, name, raw, value, n) VALUES ('r_1', 'n_patients', '5', 5.0, 5)"
    )
    conn.execute(
        "UPDATE run SET status='ok', ended_at=? WHERE id='r_1'",
        (ts + 1000,),
    )

    code2 = (
        b"import pathlib\n"
        b"osd.report('mean_score', mean_val)\n"
        b"pathlib.Path('out').mkdir(exist_ok=True)\n"
        b"pathlib.Path('out/summary.csv').write_text('metric,value\\nmean,' + str(mean_val) + '\\n', 'utf-8')\n"
        b"print(f'mean={mean_val:.2f}')\n"
    )
    code2_sha = _put_blob(conn, code2, ts)
    out2 = b"mean=24.00\n"
    out2_sha = _put_blob(conn, out2, ts)
    conn.execute(
        """INSERT INTO run(id, project_id, ledger_no, session_id, title, lang, target,
                           kernel_id, kernel_epoch, code_sha256, env_sha256, inputs,
                           status, output_sha256, result_digest, created_at, ended_at)
           VALUES (?, 'p_1', 2, 's_1', 'Compute mean', 'python', 'local',
                   'k1', 0, ?, ?, '[]', 'running', ?, ?, ?, NULL)""",
        ("r_2", code2_sha, env_sha, out2_sha, "e" * 64, ts + 2000),
    )
    conn.execute(
        "INSERT INTO reported_value(run_id, name, raw, value, n) VALUES ('r_2', 'mean_score', '24.0', 24.0, 5)"
    )
    conn.execute(
        "UPDATE run SET status='ok', ended_at=? WHERE id='r_2'",
        (ts + 3000,),
    )

    # Add a figure artifact and a CSV table artifact matching run 2 output.
    fig_sha = _put_blob(conn, _TINY_PNG, ts)
    conn.execute(
        "INSERT INTO artifact(id, project_id, path, kind, title, created_at) VALUES ('a_fig', 'p_1', 'fig/km.png', 'figure', 'KM Curve', ?)",
        (ts + 3000,),
    )
    conn.execute(
        "INSERT INTO artifact_version(id, artifact_id, version_no, sha256, mime, run_id, meta, created_at) VALUES ('av_fig1', 'a_fig', 1, ?, 'image/png', 'r_2', '{}', ?)",
        (fig_sha, ts + 3000),
    )

    csv_bytes = b"metric,value\nmean,24.0\n"
    csv_sha = _put_blob(conn, csv_bytes, ts)
    conn.execute(
        "INSERT INTO artifact(id, project_id, path, kind, title, created_at) VALUES ('a_tbl', 'p_1', 'out/summary.csv', 'table', 'Summary table', ?)",
        (ts + 3000,),
    )
    conn.execute(
        "INSERT INTO artifact_version(id, artifact_id, version_no, sha256, mime, run_id, meta, created_at) VALUES ('av_tbl1', 'a_tbl', 1, ?, 'text/csv', 'r_2', '{\"rows\":1,\"cols\":2}', ?)",
        (csv_sha, ts + 3000),
    )

    # Add an assistant message item, a review row, a finding, and a citation.
    msg_text = (
        "## Key findings\n\n"
        "Mean score was **24.0** across n = 5 patients.\n\n"
        "![KM Curve](fig/km.png)\n\n"
        "| metric | value |\n| --- | --- |\n| mean | 24.0 |\n"
    )
    item_data = json.dumps({"kind": "assistant_msg"})
    conn.execute(
        """INSERT INTO item(session_id, seq, ts, actor, kind, text, data)
           VALUES ('s_1', 1, ?, 'assistant', 'assistant_msg', ?, ?)""",
        (ts + 4000, msg_text, item_data),
    )
    item_id = conn.execute("SELECT id FROM item WHERE session_id='s_1' AND seq=1").fetchone()[0]
    conn.execute(
        """INSERT INTO review(id, session_id, subject_sha256, cause, gate_status, gates, llm_status, created_at)
           VALUES ('rev_1', 's_1', ?, 'export', 'fail', '[]', 'done', ?)""",
        ("f" * 64, ts + 5000),
    )
    conn.execute(
        """INSERT INTO finding(id, review_id, source, rule, severity, item_id, quote, evidence, problem, fix, fingerprint, status)
           VALUES ('find_1', 'rev_1', 'gate', 'G3', 'major_methodological', ?, 'n = 5', '[]', 'Check sample size source.', 'Report n via osd.report().', 'fp_1', 'open')""",
        (item_id,),
    )
    conn.execute(
        """INSERT INTO citation(key, lookup, notice, source, checked_at)
           VALUES ('doi:10.1000/test', 'found', 'none', 'crossref', ?)""",
        (ts + 5000,),
    )
    conn.commit()
    return {"project_id": "p_1", "session_id": "s_1", "env_sha": env_sha}


def test_end_to_end_export_extract_checksums_and_rerun(tmp_path: Path) -> None:
    conn = _make_db(tmp_path)
    try:
        ids = _seed_sample_db(conn)
        data = load_export_data(conn, session_id=ids["session_id"])
    finally:
        conn.close()

    assert export_formats_for(data.runs) == ("py", "ipynb", "qmd")
    py_src = render_python(data)
    assert "# %% [1] Load cohort" in py_src
    assert "# %% [2] Compute mean" in py_src

    r_src = render_r(data)
    assert 'source(file.path(script_dir, "osd.R"))' in r_src

    nb_raw = render_ipynb(data)
    nb = json.loads(nb_raw)
    assert nb["nbformat"] == 4
    assert nb["nbformat_minor"] == 5
    code_cells = [c for c in nb["cells"] if c["cell_type"] == "code"]
    assert len(code_cells) == 2
    for cell in code_cells:
        assert cell["id"]
        assert "openscidesk" in cell["metadata"]
        assert cell["metadata"]["openscidesk"]["env_sha256"] == ids["env_sha"]

    qmd_src = render_qmd(data)
    assert "embed-resources: true" in qmd_src
    assert "jupyter: python3" in qmd_src

    html_doc = render_report_html(data)
    assert 'http-equiv="Content-Security-Policy"' in html_doc
    assert "data:image/png;base64," in html_doc
    assert 'id="checks"' in html_doc
    assert 'id="repro"' in html_doc
    assert "Check sample size source." in html_doc

    bundle1 = build_bundle(data)
    bundle2 = build_bundle(data)
    assert bundle1.archive_bytes == bundle2.archive_bytes  # deterministic byte-identical ZIP

    zip_path = tmp_path / "bundle.zip"
    zip_path.write_bytes(bundle1.archive_bytes)

    extract_dir = tmp_path / "empty_extract"
    extract_dir.mkdir()
    with zipfile.ZipFile(zip_path, "r") as zf:
        z_names = zf.namelist()
        assert z_names[0].endswith("/ro-crate-metadata.json")
        zf.extractall(extract_dir)

    root = extract_dir / bundle1.root_dir
    crate = json.loads((root / "ro-crate-metadata.json").read_text("utf-8"))
    assert crate["@context"] == "https://w3id.org/ro/crate/1.2/context"
    graph_ids = {n["@id"] for n in crate["@graph"]}
    assert "ro-crate-metadata.json" in graph_ids
    assert "./" in graph_ids
    assert "#license" in graph_ids
    assert "#run-1" in graph_ids
    assert "#run-2" in graph_ids
    assert "artifacts/fig/km.png" in graph_ids

    # Verify checksums.sha256 100% match.
    checksum_lines = (root / "checksums.sha256").read_text("utf-8").splitlines()
    assert len(checksum_lines) >= 8
    for line in checksum_lines:
        expected_sha, rel = line.split("  ", 1)
        actual_sha = _sha256((root / rel).read_bytes())
        assert actual_sha == expected_sha, f"checksum mismatch for {rel}"

    # Actually execute the exported Python script in an empty working dir and verify results.
    run_res = subprocess.run(
        [sys.executable, str(root / "code" / "run.py")],
        cwd=extract_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "mean=24.00" in run_res.stdout
    verify_res = subprocess.run(
        [sys.executable, str(root / "code" / "verify.py")],
        cwd=extract_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "OK: reproduced within tolerance" in verify_res.stdout


def test_ast_names_and_failed_dependency_selection() -> None:
    need, bind = names("import math\nx = y + math.sqrt(z)\nfor i in items:\n    print(i)\ndef f(a):\n    return a + ext\n")
    assert "x" in bind
    assert "f" in bind
    assert "math" in bind
    assert "i" in bind
    assert {"y", "z", "items", "ext"} <= need
    assert "a" not in need
    assert "print" not in need
    assert "osd" not in need

    from openscidesk.export.repro import RunRec

    r_fail = RunRec(
        id="r1", project_id="p1", ledger_no=1, title="Partial init", lang="python",
        target="local", status="error", kernel_id="k1", kernel_epoch=0,
        code_sha256="1" * 64, env_sha256="2" * 64, output_sha256=None, result_digest=None,
        code="base_val = 42\n1 / 0\n", output="ZeroDivisionError", env_lock=None,
    )
    r_ok = RunRec(
        id="r2", project_id="p1", ledger_no=2, title="Use base_val", lang="python",
        target="local", status="ok", kernel_id="k1", kernel_epoch=0,
        code_sha256="3" * 64, env_sha256="2" * 64, output_sha256=None, result_digest="4" * 64,
        code="result = base_val * 2\n", output="", env_lock=None,
    )
    r_bash_noop = RunRec(
        id="r3", project_id="p1", ledger_no=3, title="ls", lang="bash",
        target="local", status="ok", kernel_id=None, kernel_epoch=0,
        code_sha256="5" * 64, env_sha256="2" * 64, output_sha256=None, result_digest="6" * 64,
        code="ls -la", output="", env_lock=None,
    )
    kept, missing = select([r_fail, r_ok, r_bash_noop])
    assert missing == []
    assert [r.id for r in kept] == ["r1", "r2"]
    assert kept[0].guarded is True


def test_html_strict_csp_and_xss_escaping(tmp_path: Path) -> None:
    conn = _make_db(tmp_path)
    try:
        ids = _seed_sample_db(conn)
        data = load_export_data(conn, session_id=ids["session_id"])
    finally:
        conn.close()

    evil_md = (
        "</script><img src=x onerror=alert(1)>\n\n"
        "[bad js](javascript:alert(1)) "
        "[bad entity](&#106;avascript:alert(2)) "
        "[bad data](data:text/html,<script>alert(3)</script>) "
        "[good](https://example.org/paper) "
        "[anchor](#checks)\n\n"
        "![tracker](https://evil.example/pixel.png)\n\n"
        'Quote " attr \' test \u202e hidden\n'
    )
    html_out = render_report_html(data, body_override=evil_md)
    from html.parser import HTMLParser

    class _Inspector(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.tags: list[tuple[str, list[tuple[str, str | None]]]] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            self.tags.append((tag.lower(), attrs))

    inspector = _Inspector()
    inspector.feed(html_out)
    allowed_tags = {
        "html", "head", "meta", "title", "style", "body", "header", "h1", "h2", "h3",
        "p", "span", "article", "section", "details", "summary", "pre", "code",
        "ul", "li", "blockquote", "a", "strong", "em", "b", "figure", "figcaption",
        "img", "table", "thead", "tbody", "tr", "th", "td",
    }
    for tag, attrs in inspector.tags:
        assert tag in allowed_tags, f"unexpected tag: {tag}"
        for k, v in attrs:
            kl = k.lower()
            assert not kl.startswith("on"), f"event handler attr: {k}"
            if kl == "href" and v is not None:
                assert v.startswith(("https://", "http://", "mailto:", "#")), f"bad href: {v}"
            if kl == "src" and v is not None:
                assert v.startswith("data:image/"), f"bad src: {v}"

    assert "<script" not in html_out.lower()
    assert "&lt;/script&gt;&lt;img src=x onerror=alert(1)&gt;" in html_out
    assert "javascript:" not in html_out.lower()
    assert "data:text/html" not in html_out.lower()
    assert '<img alt="tracker"' not in html_out
    assert "External or unexported image omitted: tracker" in html_out
    assert "https://evil.example/pixel.png" not in html_out
    assert 'href="https://example.org/paper"' in html_out
    assert 'href="#checks"' in html_out
    assert "[U+202E]" in html_out
    assert "default-src &#x27;none&#x27;; img-src data:; style-src &#x27;sha256-" in html_out
    assert href("&#106;avascript:alert(1)") is None
    assert href("data:image/svg+xml,<svg onload=alert(1)>") is None


def test_linear_redaction_gate_and_adversarial_speed() -> None:
    # Build synthetic secret strings via concatenation so scripts/source_secret_scan.py stays clean.
    fake_sk = "sk-" + "proj-" + "AbCdEfGhIjKlMnOpQrStUvWxYz012345"
    fake_gh = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    fake_pem = "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIE\n-----END " + "RSA PRIVATE KEY-----"
    fake_jwt = "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0" + "." + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    fake_url = "https://" + "alice:" + "s3cr3tPass" + "@db.internal/app"
    fake_env = "MY_API_" + "KEY=" + "AbCd1234EfGh5678"
    sample = "\n".join([
        fake_sk,
        fake_gh,
        fake_pem,
        fake_jwt,
        fake_url,
        fake_env,
        "patient_id: P-12345",
        "contact: user@example.org",
        "path: /home/researcher/data.csv",
    ])
    res = redact_text(sample, file="notes.md")
    for leaked in (fake_sk, fake_gh, "MIIE", "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c", "s3cr3tPass", "AbCd1234EfGh5678", "/home/researcher"):
        assert leaked not in res.text
    assert "user@example.org" not in res.text
    assert "[removed:provider_key]" in res.text
    assert "[removed:private_key]" in res.text
    assert "[removed:jwt]" in res.text
    assert "[removed:url_password]" in res.text
    assert "[removed:env_secret]" in res.text
    assert "[removed:home_path]" in res.text

    # Preflight summary must never leak raw values.
    pf = preflight({"notes.md": sample}, binary_files=("fig/km.png",))
    summary = redaction_summary(pf)
    assert fake_sk not in json.dumps(summary)
    assert "fig/km.png" in summary["not_scanned"]

    # Preflight stale guard.
    from openscidesk.export.repro import ExportData
    empty_data = ExportData("p", "Proj", "Title", (), ())
    with pytest.raises(PreflightStaleError):
        build_bundle(empty_data, expected_preflight_sha256="0" * 64)

    # Strictly linear O(n) check on multiple 100 KB adversarial inputs (< 0.1s each).
    adversarial_cases = [
        ("-----BEGIN " + "PRIVATE KEY-----") + "A" * 100_000,
        "-----BEGIN " * 9_100,
        "://" + "a:bbb" * 20_000,
        "api_key_" * 12_500 + " = 'x'",
        "a." * 50_000,
        "@" * 100_000,
        "eyJ" + "a" * 100_000,
        ("eyJ" + "a" * 15 + ".") * 5_200,
        "+" + "12 " * 33_000,
    ]
    for payload in adversarial_cases:
        t0 = time.perf_counter()
        scan_text(payload)
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.1, f"slow redaction ({elapsed:.3f}s) on payload starting {payload[:40]!r}"


def test_zero_openai4s_and_layer_isolation() -> None:
    forbidden = ("openai4s", "openscidesk.store", "openscidesk.control", "openscidesk.review", "openscidesk.runtime")
    for py_file in sorted(EXPORT_DIR.glob("*.py")):
        tree = ast.parse(py_file.read_text("utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(forbidden), f"{py_file.name} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(forbidden), f"{py_file.name} imports from {node.module}"
