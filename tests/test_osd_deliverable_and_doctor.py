"""Tests for the v0.6.0 deliverable bundle exporter and 4-light env doctor."""

from __future__ import annotations

import binascii
import hashlib
import json
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from openscidesk import env_doctor
from openscidesk.documents import deliverable_bundle as bundle


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = binascii.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def make_png(
    path: Path, *, width: int = 120, height: int = 80, dpi: float | None = None
) -> Path:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    parts = [b"\x89PNG\r\n\x1a\n", _png_chunk(b"IHDR", ihdr)]
    if dpi is not None:
        ppm = int(round(dpi / 0.0254))
        parts.append(_png_chunk(b"pHYs", struct.pack(">IIB", ppm, ppm, 1)))
    parts.append(_png_chunk(b"IEND", b""))
    path.write_bytes(b"".join(parts))
    return path


class MockStore:
    def __init__(self, settings=None, secrets=None, profiles=None):
        self.settings = dict(settings or {})
        self.secrets = dict(secrets or {})
        self._profiles = list(profiles or [])

    def get_setting(self, key, default=None):
        return self.settings.get(key, default)

    def get_secret_setting(self, key, scope=None):
        return self.secrets.get(key, "")

    def list_profiles(self):
        return list(self._profiles)


class Handler:
    _team_identity = None

    def __init__(self, body=None):
        self.payload = body
        self.status = None
        self.response = None

    def _body(self):
        if self.payload is None:
            raise AssertionError("body should not be read")
        return self.payload

    def _json(self, body, status=200):
        self.status = status
        self.response = body


# ---------------------------------------------------------------------------
# PNG DPI
# ---------------------------------------------------------------------------


def test_inspect_png_dpi_72_300_missing_and_invalid(tmp_path):
    low = make_png(tmp_path / "low.png", width=640, height=480, dpi=72)
    info = bundle.inspect_png_dpi(low)
    assert info["width_px"] == 640 and info["height_px"] == 480
    assert info["dpi_x"] == pytest.approx(72, abs=0.05)
    assert info["dpi_y"] == pytest.approx(72, abs=0.05)
    assert info["dpi"] == pytest.approx(72, abs=0.05)
    assert info["is_print_ready"] is False

    high = make_png(tmp_path / "high.png", width=1000, height=800, dpi=300)
    info = bundle.inspect_png_dpi(high)
    assert info["dpi"] == pytest.approx(300, abs=0.05)
    assert info["is_print_ready"] is True

    missing = make_png(tmp_path / "missing.png", dpi=None)
    info = bundle.inspect_png_dpi(str(missing))
    assert info["width_px"] == 120
    assert info["dpi_x"] is None and info["dpi_y"] is None and info["dpi"] is None
    assert info["is_print_ready"] is False

    invalid = tmp_path / "not.png"
    invalid.write_bytes(b"GIF89a not a png")
    info = bundle.inspect_png_dpi(invalid)
    assert info == {
        "width_px": None,
        "height_px": None,
        "dpi_x": None,
        "dpi_y": None,
        "dpi": None,
        "is_print_ready": False,
    }
    assert bundle.inspect_png_dpi(tmp_path / "nope.png")["width_px"] is None

    truncated = tmp_path / "truncated.png"
    truncated.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + b"x")
    assert bundle.inspect_png_dpi(truncated)["width_px"] is None


# ---------------------------------------------------------------------------
# Three-line DOCX
# ---------------------------------------------------------------------------


def test_write_three_line_table_docx_borders_and_escaping(tmp_path):
    out = tmp_path / "nested" / "table.docx"
    headers = ["Gene", "Log2FC & <p>"]
    rows = [["TP53", "1.2 < 3"], ["A&B", None]]
    result = bundle.write_three_line_table_docx(
        headers,
        rows,
        out,
        title="Table <1> & friends",
        footnote="Note & <ok>",
    )
    assert result == out
    assert out.is_file()
    with zipfile.ZipFile(out) as archive:
        names = set(archive.namelist())
        assert {
            "[Content_Types].xml",
            "_rels/.rels",
            "word/document.xml",
            "word/styles.xml",
            "word/_rels/document.xml.rels",
        } <= names
        raw = archive.read("word/document.xml").decode("utf-8")

    assert "&amp;" in raw and "&lt;" in raw
    assert "Log2FC &amp; &lt;p&gt;" in raw

    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    root = ET.fromstring(raw)
    tbl_borders = root.find(f".//{w}tblPr/{w}tblBorders")
    assert tbl_borders is not None
    children = {child.tag.removeprefix(w): child for child in tbl_borders}
    assert set(children) == {"top", "bottom"}
    assert children["top"].get(f"{w}sz") == "12"
    assert children["bottom"].get(f"{w}sz") == "12"
    assert children["top"].get(f"{w}val") == "single"
    assert children["bottom"].get(f"{w}val") == "single"

    # The header row cells carry exactly the 0.75pt (sz=6) bottom rule.
    first_row = root.find(f".//{w}tbl/{w}tr")
    assert first_row is not None
    header_bottoms = first_row.findall(f"{w}tc/{w}tcPr/{w}tcBorders/{w}bottom")
    assert len(header_bottoms) == 2
    assert all(bottom.get(f"{w}sz") == "6" for bottom in header_bottoms)

    # No vertical, inside, left, or right borders anywhere in the document.
    forbidden = {
        f"{w}left",
        f"{w}right",
        f"{w}insideV",
        f"{w}insideH",
        f"{w}start",
        f"{w}end",
    }
    assert not any(node.tag in forbidden for node in root.iter())
    all_border_elements = [
        node
        for node in root.iter()
        if node.tag
        in {
            f"{w}top",
            f"{w}bottom",
            f"{w}left",
            f"{w}right",
            f"{w}insideV",
            f"{w}insideH",
        }
    ]
    assert len(all_border_elements) == 4  # 2 table rules + 2 header cells

    texts = [node.text or "" for node in root.iter(f"{w}t")]
    assert "Table <1> & friends" in texts
    assert "Log2FC & <p>" in texts
    assert "1.2 < 3" in texts
    assert "A&B" in texts
    assert "Note & <ok>" in texts

    # Styling hints Arial + CJK fallback are present.
    styles = zipfile.ZipFile(out).read("word/styles.xml").decode("utf-8")
    assert 'w:ascii="Arial"' in styles
    assert 'w:eastAsia="SimSun"' in styles


# ---------------------------------------------------------------------------
# Methods extraction
# ---------------------------------------------------------------------------


def test_extract_statistical_methods_draft_python_and_r_no_invented_numbers():
    cells = [
        {
            "language": "python",
            "code": (
                "import numpy as np\n"
                "from scipy import stats\n"
                "from statsmodels.stats.multitest import multipletests\n"
                "t = stats.ttest_ind(a, b)\n"
                "u = stats.mannwhitneyu(a, b)\n"
                "r = stats.pearsonr(x, y)\n"
                "m = multipletests(p, method='fdr_bh')\n"
            ),
        },
        {
            "language": "r",
            "code": (
                "library(DESeq2)\n"
                "library(survival)\n"
                "w <- wilcox.test(x, y)\n"
                "fit <- coxph(Surv(time, event) ~ group)\n"
                "padj <- p.adjust(p, method = 'BH')\n"
            ),
        },
        {"language": "python", "code": "print('no tests here')"},
    ]
    draft = bundle.extract_statistical_methods_draft(cells, title="My <Study>")
    assert draft["languages"] == ["Python", "R"]
    assert {
        "scipy.stats",
        "statsmodels",
        "DESeq2",
        "survival",
    } <= set(draft["packages"])
    assert {
        "ttest_ind",
        "mannwhitneyu",
        "pearsonr",
        "multipletests",
        "fdr_bh",
        "wilcox.test",
        "coxph",
        "p.adjust",
    } <= set(draft["tests"])
    markdown = draft["markdown"]
    assert "[TODO: confirm sample size, inclusion criteria, and significance threshold]" in markdown
    assert "scipy.stats" in markdown and "DESeq2" in markdown and "wilcox.test" in markdown
    # No invented statistical numbers/thresholds/sample sizes.
    assert not re.search(r"\bp\s*[<=]\s*0?\.\d+", markdown)
    assert "0.05" not in markdown
    assert "95%" not in markdown
    assert not re.search(r"\bn\s*=\s*\d+", markdown)
    assert "TODO" in markdown
    # Deterministic output.
    assert bundle.extract_statistical_methods_draft(cells, title="My <Study>") == draft

    empty = bundle.extract_statistical_methods_draft(None)
    assert empty["packages"] == [] and empty["tests"] == [] and empty["languages"] == []
    assert "[TODO: confirm sample size, inclusion criteria, and significance threshold]" in empty["markdown"]


# ---------------------------------------------------------------------------
# Bundle export
# ---------------------------------------------------------------------------


def test_export_deliverable_bundle_end_to_end_and_deterministic(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    make_png(workspace / "fig_low.png", dpi=72)
    make_png(workspace / "fig_ok.png", dpi=300)
    (workspace / "fig_ok.pdf").write_bytes(b"%PDF-1.4\nfake\n")

    csv_lines = ["Gene,Score,Note"]
    for index in range(205):
        csv_lines.append(f"G{index},{index + 0.5},x&y<{index}>")
    (workspace / "table.csv").write_text("\n".join(csv_lines) + "\n", encoding="utf-8")
    (workspace / "legacy.xlsx").write_bytes(b"fake-xlsx-bytes")

    out = tmp_path / "bundle"
    cells = [
        {
            "language": "python",
            "code": "from scipy import stats\nstats.ttest_ind(a, b)\n",
        }
    ]
    result = bundle.export_deliverable_bundle(
        workspace,
        out,
        title="Study Bundle",
        cells=cells,
        table_csv_paths=["table.csv"],
        make_zip=True,
    )
    assert Path(result["out_dir"]) == out.resolve()
    assert Path(result["zip_path"]) == (tmp_path / "bundle.zip").resolve()
    assert Path(result["manifest_path"]) == out / "MANIFEST.json"
    assert Path(result["zip_path"]).is_file()

    manifest = json.loads((out / "MANIFEST.json").read_text(encoding="utf-8"))
    assert manifest["title"] == "Study Bundle"
    assert result["file_count"] == len(manifest["files"])
    by_rel = {item["rel_path"]: item for item in manifest["files"]}
    expected_rels = {
        "01_figures/fig_low.png",
        "01_figures/fig_ok.png",
        "01_figures/fig_ok.pdf",
        "02_tables/table.csv",
        "02_tables/table_three_line.docx",
        "02_tables/legacy.xlsx",
        "03_methods/STATISTICAL_METHODS_DRAFT.md",
    }
    assert expected_rels <= set(by_rel)
    for rel, item in by_rel.items():
        on_disk = out / rel
        assert on_disk.is_file()
        data = on_disk.read_bytes()
        assert item["size_bytes"] == len(data)
        assert item["sha256"] == hashlib.sha256(data).hexdigest()
    assert by_rel["01_figures/fig_low.png"]["category"] == "figure"
    assert by_rel["02_tables/table_three_line.docx"]["category"] == "table"
    assert by_rel["03_methods/STATISTICAL_METHODS_DRAFT.md"]["category"] == "methods"

    warnings = manifest["warnings"]
    assert any("fig_low.png" in w and "DPI" in w and "300" in w for w in warnings)
    assert any("fig_low.png" in w and "vector" in w.lower() for w in warnings)
    assert not any("fig_ok.png" in w for w in warnings)
    assert any("200 rows" in w and "table.csv" in w for w in warnings)

    assert manifest["methods_detected"]["tests"] == ["ttest_ind"]
    assert "scipy.stats" in manifest["methods_detected"]["packages"]
    methods_md = (out / "03_methods" / "STATISTICAL_METHODS_DRAFT.md").read_text(
        encoding="utf-8"
    )
    assert methods_md == manifest["methods_detected"]["markdown"]

    # Generated three-line docx has 200 data rows + 1 header row (capped).
    generated = out / "02_tables" / "table_three_line.docx"
    with zipfile.ZipFile(generated) as archive:
        doc_xml = archive.read("word/document.xml").decode("utf-8")
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    root = ET.fromstring(doc_xml)
    assert len(root.findall(f".//{w}tbl/{w}tr")) == 201
    assert "&amp;" in doc_xml and "&lt;" in doc_xml

    # Deterministic ZIP: fixed timestamps, sorted entries, reproducible bytes.
    zip_path = Path(result["zip_path"])
    first_hash = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    with zipfile.ZipFile(zip_path) as archive:
        names = archive.namelist()
        assert names == sorted(names)
        assert "MANIFEST.json" in names
        assert all(info.date_time == (1980, 1, 1, 0, 0, 0) for info in archive.infolist())

    rerun = bundle.export_deliverable_bundle(
        workspace,
        out,
        title="Study Bundle",
        cells=cells,
        table_csv_paths=["table.csv"],
        make_zip=True,
    )
    second_hash = hashlib.sha256(Path(rerun["zip_path"]).read_bytes()).hexdigest()
    assert second_hash == first_hash
    assert rerun["warnings"] == result["warnings"]


def test_export_deliverable_bundle_rejects_traversal_and_symlink_escape(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    make_png(workspace / "inside.png", dpi=300)
    outside_png = make_png(tmp_path / "outside.png", dpi=300)
    (workspace / "escape.png").symlink_to(outside_png)
    (tmp_path / "secret.csv").write_text("a,b\n1,2\n", encoding="utf-8")

    out = tmp_path / "should_not_exist"
    with pytest.raises(ValueError):
        bundle.export_deliverable_bundle(workspace, out, files=["../secret.csv"])
    with pytest.raises(ValueError):
        bundle.export_deliverable_bundle(workspace, out, files=[str(tmp_path / "secret.csv")])
    with pytest.raises(ValueError):
        bundle.export_deliverable_bundle(workspace, out, files=["escape.png"])
    with pytest.raises(ValueError):
        bundle.export_deliverable_bundle(workspace, out, files=["inside.png\x00.png"])
    with pytest.raises(ValueError):
        bundle.export_deliverable_bundle(
            workspace, out, files=["inside.png"], table_csv_paths=["../secret.csv"]
        )
    with pytest.raises(FileNotFoundError):
        bundle.export_deliverable_bundle(workspace, out, files=["missing.png"])
    assert not out.exists()

    # A valid explicit selection works and does not follow escaping symlinks
    # during discovery.
    ok_out = tmp_path / "ok_bundle"
    result = bundle.export_deliverable_bundle(workspace, ok_out, files=["inside.png"])
    on_disk = sorted(
        p.relative_to(ok_out).as_posix() for p in ok_out.rglob("*") if p.is_file()
    )
    assert "01_figures/inside.png" in on_disk
    assert all("escape.png" not in rel for rel in on_disk)
    assert result["zip_path"] is not None


# ---------------------------------------------------------------------------
# Env doctor
# ---------------------------------------------------------------------------


def _doctor_env(monkeypatch, tmp_path, *, repo_ready=True):
    for name in env_doctor._MODEL_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    for name in ("OPENSCIDESK_PUBMED_ENABLED", "OPENAI4S_PUBMED_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("OPENSCIDESK_DATA_DIR", raising=False)
    monkeypatch.delenv("OPENAI4S_DATA_DIR", raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    repo = tmp_path / "repo"
    if repo_ready:
        (repo / "skills" / "cn-academic-writing").mkdir(parents=True)
        (repo / "skills" / "cn-academic-writing" / "SKILL.md").write_text(
            "# skill\n", encoding="utf-8"
        )
        (repo / "openscidesk" / "documents").mkdir(parents=True)
        (repo / "openscidesk" / "documents" / "zotero_docx_core.py").write_text(
            "# core\n", encoding="utf-8"
        )
    else:
        repo.mkdir()
    monkeypatch.setattr(env_doctor, "REPO_ROOT", repo)
    cfg = SimpleNamespace(data_dir=data_dir)
    return cfg, data_dir


def _mock_good_runtime(monkeypatch):
    monkeypatch.setattr(
        env_doctor, "discover_conda_exe", lambda data_dir: ("/opt/conda/bin/conda", "conda")
    )
    monkeypatch.setattr(env_doctor.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(env_doctor, "_module_available", lambda name: True)
    monkeypatch.setattr(env_doctor.shutil, "disk_usage", lambda path: SimpleNamespace(free=10 * 1024**3))
    monkeypatch.setattr(env_doctor.os, "access", lambda path, mode: True)


def test_run_env_doctor_green(tmp_path, monkeypatch):
    cfg, data_dir = _doctor_env(monkeypatch, tmp_path)
    _mock_good_runtime(monkeypatch)
    store = MockStore(settings={"pubmed": "true"}, secrets={"llm_api_key": "sk-live-test"})
    result = env_doctor.run_env_doctor(cfg, store)
    assert result["overall"] == "green"
    assert [light["id"] for light in result["lights"]] == [
        "model",
        "runtime",
        "scholarly",
        "storage",
    ]
    for light in result["lights"]:
        assert light["status"] == "green"
        assert light["fix_action"] is None
        assert set(light) == {
            "id",
            "status",
            "title_zh",
            "title_en",
            "detail_zh",
            "detail_en",
            "fix_action",
        }
        assert light["title_zh"] and light["title_en"]
        assert light["detail_zh"] and light["detail_en"]

    # ChatGPT web-auth flag or profiles also count as model readiness.
    for store_variant in (
        MockStore(settings={"chatgpt_plan_connected": "true"}),
        MockStore(profiles=[{"id": "p1", "provider": "openai"}]),
    ):
        result = env_doctor.run_env_doctor(cfg, store_variant)
        model = result["lights"][0]
        assert model["id"] == "model" and model["status"] == "green"


def test_run_env_doctor_yellow(tmp_path, monkeypatch):
    cfg, data_dir = _doctor_env(monkeypatch, tmp_path, repo_ready=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-test-key")
    monkeypatch.setattr(
        env_doctor, "discover_conda_exe", lambda data_dir: (None, "")
    )
    monkeypatch.setattr(env_doctor.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        env_doctor, "_module_available", lambda name: name == "numpy"
    )
    monkeypatch.setattr(
        env_doctor.shutil, "disk_usage", lambda path: SimpleNamespace(free=3 * 1024**3)
    )
    monkeypatch.setattr(env_doctor.os, "access", lambda path, mode: True)
    # Partial scholarly: zotero core exists in a fresh fake repo, pubmed ready.
    (cfg.data_dir.parent / "repo" / "openscidesk" / "documents").mkdir(parents=True)
    (cfg.data_dir.parent / "repo" / "openscidesk" / "documents" / "zotero_docx_core.py").write_text(
        "# core\n", encoding="utf-8"
    )
    store = MockStore(settings={"pubmed_enabled": "1"})
    result = env_doctor.run_env_doctor(cfg, store)
    assert result["overall"] == "yellow"
    by_id = {light["id"]: light for light in result["lights"]}
    assert by_id["model"]["status"] == "green"
    assert by_id["runtime"]["status"] == "yellow"
    assert by_id["runtime"]["fix_action"] == "open_env_wizard"
    assert by_id["scholarly"]["status"] == "yellow"
    assert by_id["scholarly"]["fix_action"] == "open_mcp_settings"
    assert by_id["storage"]["status"] == "yellow"
    assert by_id["storage"]["fix_action"] == "free_disk_space"


def test_run_env_doctor_red(tmp_path, monkeypatch):
    cfg, data_dir = _doctor_env(monkeypatch, tmp_path, repo_ready=False)
    monkeypatch.setattr(
        env_doctor, "discover_conda_exe", lambda data_dir: (None, "")
    )
    monkeypatch.setattr(env_doctor.shutil, "which", lambda name: None)
    monkeypatch.setattr(env_doctor, "_module_available", lambda name: False)
    monkeypatch.setattr(
        env_doctor.shutil, "disk_usage", lambda path: SimpleNamespace(free=500_000_000)
    )
    monkeypatch.setattr(env_doctor.os, "access", lambda path, mode: True)
    result = env_doctor.run_env_doctor(
        cfg, MockStore(), check_python_modules=("numpy", "pandas")
    )
    assert result["overall"] == "red"
    by_id = {light["id"]: light for light in result["lights"]}
    assert by_id["model"]["status"] == "red"
    assert by_id["model"]["fix_action"] == "open_model_settings"
    assert by_id["runtime"]["status"] == "red"
    assert by_id["runtime"]["fix_action"] == "open_env_wizard"
    assert by_id["scholarly"]["status"] == "red"
    assert by_id["scholarly"]["fix_action"] == "open_mcp_settings"
    assert by_id["storage"]["status"] == "red"
    assert by_id["storage"]["fix_action"] == "free_disk_space"


def test_storage_unwritable_is_red_even_with_free_space(tmp_path, monkeypatch):
    cfg, data_dir = _doctor_env(monkeypatch, tmp_path)
    _mock_good_runtime(monkeypatch)
    monkeypatch.setattr(env_doctor.os, "access", lambda path, mode: False)
    result = env_doctor.run_env_doctor(cfg, MockStore())
    storage = [light for light in result["lights"] if light["id"] == "storage"][0]
    assert storage["status"] == "red"
    assert storage["fix_action"] == "free_disk_space"


# ---------------------------------------------------------------------------
# Error translator
# ---------------------------------------------------------------------------


def test_translate_error_all_major_categories(tmp_path):
    cases = [
        ("HTTP 401 Unauthorized: invalid_api_key", "auth_401"),
        ("403 Forbidden", "forbidden_403"),
        ("Error 429: rate limit exceeded; insufficient_quota", "rate_limit_429"),
        ("ConnectionRefusedError: connection refused", "network_timeout"),
        ("requests.exceptions.ProxyError: proxyerror", "network_timeout"),
        ("ModuleNotFoundError: No module named 'pandas'", "missing_python_module"),
        ("Error in library(ggplot2): there is no package called ‘ggplot2’", "missing_r_package"),
        ("UnicodeDecodeError: 'utf-8' codec can't decode byte 0xff", "encoding_error"),
        ("MemoryError: cannot allocate memory", "out_of_memory"),
        ("bash: line 1: process Killed", "out_of_memory"),
        ("scp: Permission denied (publickey).", "ssh_auth"),
        ("Host key verification failed.", "ssh_auth"),
        ("OSError: [Errno 28] No space left on device", "disk_full"),
        ("FileNotFoundError: No such file or directory: 'data.csv'", "file_not_found"),
        ("something entirely unexpected happened", "unknown"),
    ]
    for raw, expected in cases:
        result = env_doctor.translate_error(raw)
        assert result["code"] == expected, (raw, result["code"])
        assert {
            "code",
            "title_zh",
            "title_en",
            "explanation_zh",
            "explanation_en",
            "message",
            "actions",
            "raw_excerpt",
        } <= set(result)
        assert result["message"] == result["explanation_zh"]
        assert result["actions"]
        for action in result["actions"]:
            assert set(action) == {"id", "label_zh", "label_en", "payload"}
            assert action["id"] and action["label_zh"] and action["label_en"]

    py = env_doctor.translate_error("ModuleNotFoundError: No module named 'pandas'")
    assert py["actions"][0]["payload"] == "pandas"
    assert py["actions"][0]["id"] == "install_python_module"

    r = env_doctor.translate_error(
        "Error in library(ggplot2) : there is no package called ‘ggplot2’"
    )
    assert r["actions"][0]["payload"] == "ggplot2"
    assert r["actions"][0]["id"] == "install_r_package"

    # Unsafe module-ish names must not become action payloads.
    unsafe = env_doctor.translate_error("ModuleNotFoundError: No module named '../evil'")
    assert unsafe["actions"][0]["payload"] is None

    english = env_doctor.translate_error("ModuleNotFoundError: No module named 'numpy'", lang="en")
    assert english["message"] == english["explanation_en"]
    assert english["actions"][0]["payload"] == "numpy"

    long_error = "x" * 5000
    excerpt = env_doctor.translate_error(long_error)["raw_excerpt"]
    assert len(excerpt) <= 500
    assert excerpt.endswith("...")


# ---------------------------------------------------------------------------
# HTTP route dispatch
# ---------------------------------------------------------------------------


def test_handle_doctor_and_translate_error_dispatch(tmp_path, monkeypatch):
    monkeypatch.setattr(
        env_doctor,
        "run_env_doctor",
        lambda cfg, store: {
            "overall": "green",
            "lights": [{"id": "model", "status": "green"}],
        },
    )
    cfg = SimpleNamespace(data_dir=tmp_path)
    store = MockStore()

    doctor_handler = Handler(body=None)
    assert env_doctor.handle(
        doctor_handler, "GET", "/doctor", {}, cfg, store, None
    ) is True
    assert doctor_handler.status == 200
    assert doctor_handler.response["ok"] is True
    assert doctor_handler.response["overall"] == "green"
    assert doctor_handler.response["lights"][0]["id"] == "model"

    translate_handler = Handler(
        {"error": "ModuleNotFoundError: No module named 'numpy'", "lang": "en"}
    )
    assert env_doctor.handle(
        translate_handler, "POST", "/translate-error", {}, cfg, store, None
    ) is True
    assert translate_handler.status == 200
    assert translate_handler.response["ok"] is True
    assert translate_handler.response["code"] == "missing_python_module"
    assert translate_handler.response["actions"][0]["payload"] == "numpy"
    assert translate_handler.response["message"] == translate_handler.response["explanation_en"]

    bad = Handler({"error": "   "})
    assert env_doctor.handle(bad, "POST", "/translate-error", {}, cfg, store, None) is True
    assert bad.status == 400
    assert bad.response["ok"] is False

    unmatched = Handler(body=None)
    assert env_doctor.handle(unmatched, "POST", "/doctor", {}, cfg, store, None) is False
    assert env_doctor.handle(unmatched, "GET", "/translate-error", {}, cfg, store, None) is False
    assert env_doctor.handle(unmatched, "GET", "/elsewhere", {}, cfg, store, None) is False
    assert env_doctor.handle(unmatched, "PUT", "/doctor", {}, cfg, store, None) is False


# ---------------------------------------------------------------------------
# Regressions: bundle export safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("link_at", [".x_bundle", "out/nested"])
def test_export_never_empties_a_folder_behind_a_symlink(tmp_path, link_at):
    from openscidesk.documents.deliverable_bundle import export_deliverable_bundle

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    victim = tmp_path / "victim"
    precious = victim / "01_figures" / "original.tif"
    precious.parent.mkdir(parents=True)
    precious.write_bytes(b"only copy")
    first = workspace / Path(link_at).parts[0]
    first.symlink_to(victim, target_is_directory=True)

    with pytest.raises(ValueError, match="symbolic link"):
        export_deliverable_bundle(workspace, workspace / link_at)

    assert precious.read_bytes() == b"only copy"
    assert sorted(path.name for path in victim.iterdir()) == ["01_figures"]


def _exported_table_text(tmp_path, payload: bytes) -> tuple[list[str], list[str]]:
    from xml.etree import ElementTree

    from openscidesk.documents.deliverable_bundle import export_deliverable_bundle

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "t.csv").write_bytes(payload)
    out = tmp_path / "out"
    result = export_deliverable_bundle(workspace, out, table_csv_paths=["t.csv"])
    docx = out / "02_tables" / "t_three_line.docx"
    if not docx.exists():
        return [], result["warnings"]
    with zipfile.ZipFile(docx) as archive:
        root = ElementTree.fromstring(archive.read("word/document.xml"))
    word = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    for properties in root.iter(f"{word}pPr"):
        order = [child.tag.removeprefix(word) for child in properties]
        assert order == sorted(order, key=["pStyle", "spacing", "jc"].index)
    cells = ["".join(cell.itertext()) for cell in root.iter(f"{word}tc")]
    return cells, result["warnings"]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "gb18030", "utf-16"])
def test_word_tables_keep_non_ascii_text(tmp_path, encoding):
    text = "\u59d3\u540d,\u503c\n\u5f20\u4e09,5 \u00b5g\n"
    cells, _ = _exported_table_text(tmp_path, text.encode(encoding))
    assert cells == ["\u59d3\u540d", "\u503c", "\u5f20\u4e09", "5 \u00b5g"]


def test_undecodable_table_is_reported_instead_of_garbled(tmp_path):
    cells, warnings = _exported_table_text(tmp_path, b"name,v\n\xff\xff\xff,1\n")
    assert cells == []
    assert any("Could not parse table t.csv" in warning for warning in warnings)


def test_noncharacters_do_not_corrupt_the_word_file(tmp_path):
    cells, _ = _exported_table_text(tmp_path, "a\ufffe,b\uffff\n1,2\n".encode())
    assert cells == ["a", "b", "1", "2"]


def test_vector_sibling_check_lists_each_folder_once(tmp_path, monkeypatch):
    from openscidesk.documents import deliverable_bundle

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for index in range(50):
        (workspace / f"f{index}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (workspace / "f7.PDF").write_bytes(b"%PDF-1.7\n")
    listed: list[Path] = []
    original = deliverable_bundle._vector_stems
    monkeypatch.setattr(
        deliverable_bundle, "_vector_stems", lambda folder: listed.append(folder) or original(folder)
    )
    result = deliverable_bundle.export_deliverable_bundle(workspace, tmp_path / "out", make_zip=False)
    assert listed == [workspace.resolve()]
    missing = [warning for warning in result["warnings"] if "no vector sibling" in warning]
    assert len(missing) == 49 and not any("f7.png" in warning for warning in missing)
