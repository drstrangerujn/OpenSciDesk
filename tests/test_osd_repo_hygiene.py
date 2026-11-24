"""Repository boundaries for the OpenSciDesk foundation."""

from __future__ import annotations

import ast
import importlib
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
REMOVED_MODULES = {"mhs_lab", "mhs_lab_routes", "rl", "rl_runs", "judgment", "typesafe"}


@pytest.mark.parametrize("module", ["mhs_lab", "rl", "judgment"])
def test_removed_modules_are_not_importable(module):
    with pytest.raises(ModuleNotFoundError, match=rf"openai4s\.{module}"):
        importlib.import_module(f"openai4s.{module}")


def test_source_does_not_import_removed_modules():
    failures = []
    for path in (ROOT / "openai4s").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or "", *(alias.name for alias in node.names)]
            else:
                continue
            if any(REMOVED_MODULES.intersection(name.split(".")) for name in names):
                failures.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    frontend_import = re.compile(
        r"""(?:\bfrom\s*|\bimport\s*\(?\s*)["'][^"']*(?:/|^)(?:lab|judgment|typesafe|ExperimentsTab)(?:[/."'])"""
    )
    for path in (ROOT / "frontend/src").rglob("*"):
        if path.suffix in {".ts", ".tsx", ".css"} and frontend_import.search(
            path.read_text(encoding="utf-8")
        ):
            failures.append(str(path.relative_to(ROOT)))
    assert failures == []


def test_licenses_and_tracked_files_have_no_credentials():
    assert (ROOT / "LICENSE").is_file()
    assert (ROOT / "NOTICE").is_file()
    pattern = (
        r"(sk-ant-[A-Za-z0-9_-]{20,}|nvapi-[A-Za-z0-9_-]{20,}"
        r"|-----BEGIN ((OPENSSH|RSA|EC|DSA) )?PRIVATE KEY-----)"
    )
    result = subprocess.run(
        ["git", "grep", "-IlE", pattern, "--", "."],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode in (0, 1), result.stderr
    assert result.stdout.splitlines() == []


def test_retired_legacy_ui_and_experiments_are_absent():
    for rel in (
        "experiments",
        "openai4s/server/webui/app.js",
        "openai4s/server/webui/index.html",
        "frontend/src/components/customize/UpdateCheck.tsx",
        "frontend/src/i18n/extract-i18n.mjs",
        "scripts/extract_webui_contract.mjs",
        "tests/webui-contract.md",
    ):
        assert not (ROOT / rel).exists(), f"{rel} should have been removed"
