"""Regression tests for first-class Conda isolation and non-Doubao model defaults."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from openai4s.config import provider_env_api_key
from openai4s.kernel import environments as envmod
from openai4s.tools.env_create import EnvCreateTool
from openscidesk.cli import _LAUNCH_DEFAULTS, _apply_product_llm_defaults
from openscidesk.conda_isolation import discover_conda_exe, install_isolated


def test_conda_discovery_orders_conda_before_base_and_isolates_installs(tmp_path, monkeypatch):
    data_dir = tmp_path / "osd-data"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(data_dir))
    monkeypatch.delenv("OPENAI4S_ENV_ROOTS", raising=False)

    # Simulate a Claude Science conda root under ~/.claude-science/conda/
    cs_conda = fake_home / ".claude-science" / "conda"
    mamba_bin = cs_conda / "bin" / "micromamba"
    mamba_bin.parent.mkdir(parents=True)
    mamba_bin.write_text(
        "#!/bin/sh\n"
        "# Fake micromamba creating an isolated conda prefix\n"
        "while [ $# -gt 0 ]; do\n"
        "  if [ \"$1\" = \"-p\" ]; then PREFIX=\"$2\"; shift 2; else shift; fi\n"
        "done\n"
        "mkdir -p \"$PREFIX/bin\" \"$PREFIX/conda-meta\"\n"
        f"ln -sf {sys.executable} \"$PREFIX/bin/python\"\n"
        "echo '{\"name\":\"scvelo\"}' > \"$PREFIX/conda-meta/scvelo-1.0.json\"\n",
        encoding="utf-8",
    )
    os.chmod(mamba_bin, 0o755)

    # Prebuilt `python` and hidden `operon-mcp` under ~/.claude-science/conda/envs
    for ename in ("python", "dock", "operon-mcp"):
        ep = cs_conda / "envs" / ename
        (ep / "bin").mkdir(parents=True)
        (ep / "bin" / "python").symlink_to(sys.executable)
        (ep / "conda-meta").mkdir()

    exe, flavor = discover_conda_exe(data_dir)
    assert exe == str(mamba_bin) and flavor == "micromamba"

    discovered = envmod.discover_environments(force=True)
    names = [e.name for e in discovered]
    assert names[0] == "python"
    assert "dock" in names
    assert "operon-mcp" not in names
    assert names[-1] == "base"

    # EnvCreateTool creates an isolated Conda env under <data_dir>/conda/envs/<name>
    # and switches the session kernel instead of mutating sys.executable!
    switched = []
    runtime = SimpleNamespace(
        active_env="python",
        root_frame_id="sess-12345678",
        on_env_switch=lambda target: switched.append(target),
    )
    res = EnvCreateTool().execute(runtime, {"name": "scvelo_env", "packages": ["scvelo"]})
    assert res["ok"] is True
    assert res["isolated"] is True
    assert res["name"] == "scvelo_env"
    assert switched == ["scvelo_env"]
    assert (data_dir / "conda" / "envs" / "scvelo_env" / "conda-meta").is_dir()


def test_product_default_ignores_old_codex_credentials(tmp_path, monkeypatch):
    home = tmp_path / "home"
    auth_file = home / ".codex" / "auth.json"
    auth_file.parent.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    auth_file.write_text('{"tokens":{"access_token":"old-test-credential"}}')
    monkeypatch.setenv("OPENAI4S_CODEX_AUTH_PATH", str(auth_file))
    for name in (*_LAUNCH_DEFAULTS, "OPENAI4S_LLM_PROVIDER", "OPENAI4S_LLM_MODEL"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name, raising=False)
    _apply_product_llm_defaults()
    assert os.environ["OPENAI4S_LLM_PROVIDER"] == "chatgpt"
    assert os.environ["OPENAI4S_LLM_MODEL"] == "gpt-5"
    assert provider_env_api_key("codex_oauth") == ""


def test_gemini_withheld_and_cell_file_normalization():
    from openscidesk.dual_slot.profiles import VENDOR_PRESETS
    from openscidesk.migration.operon_importer import _normalize_cell_file_list

    assert "gemini" not in VENDOR_PRESETS
    assert "ark" not in VENDOR_PRESETS

    # Operon cell file metadata normalization (fixes `n.map is not a function`)
    assert json.loads(
        _normalize_cell_file_list('{"files":[{"path":"/tmp/org/table1.csv"}]}')
    ) == ["table1.csv"]
    assert json.loads(
        _normalize_cell_file_list('[{"path":"/tmp/org/fig1.pdf"},{"name":"fig1.pdf"}]')
    ) == ["fig1.pdf"]
