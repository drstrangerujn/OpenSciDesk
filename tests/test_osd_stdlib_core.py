"""Smoke-test pure-stdlib OpenSciDesk toolkit modules under ``python -I -S``.

Running ``python -I -S`` disables site-packages completely so only the Python
standard library and the repository tree are importable.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

CORE_MODULES = (
    "openscidesk",
    "openscidesk.osd.conda",
    "openscidesk.env_doctor",
    "openscidesk.lab_profile",
    "openscidesk.usage_stats",
    "openscidesk.repro_audit",
    "openscidesk.sample_size",
    "openscidesk.stat_advisor",
    "openscidesk.research_templates",
    "openscidesk.documents.bib_audit",
    "openscidesk.documents.journal_specs",
    "openscidesk.documents.deliverable_bundle",
    "openscidesk.preview.data_health",
    "openscidesk.compute.mirror_presets",
    "openscidesk.compute.ssh_bootstrap",
    "openscidesk.review.writing_profile",
    "openscidesk.review.reporting_checklists",
    "openscidesk.review.style_lint",
    "openscidesk.connectors.extended_catalog",
    "openscidesk.mcp_registry.lab_templates",
)


def test_core_modules_import_without_third_party_packages() -> None:
    script = (
        "import importlib, sys\n"
        "try:\n"
        "    importlib.import_module('pytest')\n"
        "except ModuleNotFoundError:\n"
        "    pass\n"
        "else:\n"
        "    raise SystemExit('isolation check failed: third-party pytest is importable under -I -S')\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        f"for mod in {CORE_MODULES!r}:\n"
        "    importlib.import_module(mod)\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", script],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (
        f"The {len(CORE_MODULES)} listed pure-stdlib OpenSciDesk modules must import "
        "cleanly under python -I -S without third-party packages.\n"
        + result.stdout
        + result.stderr
    )
