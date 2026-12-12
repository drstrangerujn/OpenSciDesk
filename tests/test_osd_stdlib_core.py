"""Smoke-test 18 listed core entrypoints under ``python -I -S``.

CI installs optional extras and test dependencies into the active environment,
which would otherwise hide an accidental top-level third-party import in core
modules. Running ``python -I -S`` disables site-packages completely so only the
Python standard library and the repository tree are importable.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

CORE_MODULES = (
    "openscidesk",
    "openscidesk.cli",
    "openscidesk.router",
    "openscidesk.prompt_synthesis",
    "openscidesk.conda_isolation",
    "openscidesk.dual_slot.profiles",
    "openscidesk.review.bridge",
    "openscidesk.review.fast_auditor",
    "openscidesk.review.turn_loop",
    "openscidesk.connectors.extended_catalog",
    "openai4s",
    "openai4s.agent.engine",
    "openai4s.kernel.manager",
    "openai4s.host_dispatch",
    "openai4s.store",
    "openai4s.server.gateway",
    "openai4s.llm",
    "openai4s.tools.registry",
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
        f"The {len(CORE_MODULES)} listed core entrypoints must import cleanly "
        "under python -I -S without third-party packages.\n"
        + result.stdout
        + result.stderr
    )
