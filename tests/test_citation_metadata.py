"""Keep OpenSciDesk CITATION.cff, pyproject.toml, and README upstream acknowledgments aligned."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CFF = ROOT / "CITATION.cff"
PYPROJECT = ROOT / "pyproject.toml"
READMES = (ROOT / "README.md", ROOT / "README_zh.md")


def _pyproject(key: str) -> str:
    """One single-line value from `[project]`/`[project.urls]`.

    Read as text rather than with `tomllib`, which is 3.11+ while the suite
    also runs on 3.10.
    """
    match = re.search(rf"^{re.escape(key)} = (.+)$", PYPROJECT.read_text("utf-8"), re.M)
    assert match, f"pyproject.toml has no single-line {key}"
    return match.group(1).strip()


@pytest.fixture(scope="module")
def cff() -> dict:
    return yaml.safe_load(CFF.read_text(encoding="utf-8"))


def test_cff_is_clean_openscidesk_metadata(cff):
    assert cff["cff-version"] == "1.2.0"
    assert cff["title"] == "OpenSciDesk"
    assert cff["authors"] == [{"name": "drstrangerujn"}]
    assert "version" not in cff
    assert "date-released" not in cff
    assert "references" not in cff


def test_cff_software_metadata_matches_pyproject(cff):
    assert cff["license"] == _pyproject("license").strip('"')
    assert cff["abstract"] == _pyproject("description").strip('"')
    keywords = re.findall(r'"([^"]+)"', _pyproject("keywords"))
    assert cff["keywords"] == keywords
    source = _pyproject("Source").strip('"')
    assert cff["repository-code"] == cff["url"] == source


def test_readmes_carry_concise_upstream_attribution():
    for readme in READMES:
        text = readme.read_text(encoding="utf-8")
        assert "https://github.com/PKU-YuanGroup/OpenAI4S" in text, readme.name
        assert "(LICENSE)" in text and "(NOTICE)" in text, readme.name
        assert "@misc{zhang2026openai4scodeactionscience" not in text, readme.name
