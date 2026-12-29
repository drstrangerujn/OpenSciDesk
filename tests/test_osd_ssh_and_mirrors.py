"""Tests for blank SSH one-time key bootstrap and mirror/environment presets."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from openscidesk.compute import mirror_presets, ssh_bootstrap

SECRET = "S3cret!OneTime-Passw0rd"


def test_deploy_ssh_key_onetime_password_success_and_cleanup(tmp_path, monkeypatch):
    ssh_dir = tmp_path / ".ssh"
    captured: dict = {}
    env_ref: dict = {}

    def fake_runner(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["kwargs"] = kwargs
        captured["env"] = dict(kwargs["env"])
        env_ref["env"] = kwargs["env"]
        askpass_path = Path(kwargs["env"]["SSH_ASKPASS"])
        captured["askpass_path"] = askpass_path
        captured["tmp_dir"] = askpass_path.parent
        captured["tmp_mode"] = askpass_path.parent.stat().st_mode & 0o777
        captured["askpass_content"] = askpass_path.read_text("utf-8")
        captured["askpass_mode"] = askpass_path.stat().st_mode & 0o777
        assert kwargs["env"]["OSD_SSH_ONETIME_PASS"] == SECRET
        return SimpleNamespace(
            returncode=0,
            stdout="OSD_SSH_KEY_DEPLOYED\n",
            stderr="",
        )

    monkeypatch.setattr(
        ssh_bootstrap,
        "test_ssh_host",
        lambda alias, **_kwargs: {"ok": True, "alias": alias},
    )

    result = ssh_bootstrap.deploy_ssh_key_with_onetime_password(
        alias="lab-gpu",
        hostname="gpu.example.org",
        user="researcher",
        password=SECRET,
        port=2222,
        proxy_jump="bastion.example.org",
        ssh_dir=ssh_dir,
        timeout=12,
        runner=fake_runner,
    )

    assert result["ok"] is True
    assert result["alias"] == "lab-gpu"
    assert result["hostname"] == "gpu.example.org"
    assert result["user"] == "researcher"
    assert result["port"] == 2222
    assert result["key_deployed"] is True
    assert result["passwordless_verified"] is True
    assert SECRET not in json.dumps(result)
    assert SECRET not in result["detail"]

    # Askpass helper never embeds the password and runs with strict permissions.
    assert SECRET not in captured["askpass_content"]
    assert captured["askpass_content"] == ssh_bootstrap._JUMP_ASKPASS_TEMPLATE
    assert SECRET not in captured["askpass_content"]
    assert captured["askpass_path"].name == "askpass.sh"
    if os.name == "posix":
        assert captured["askpass_mode"] == 0o700
        assert captured["tmp_mode"] == 0o700
    assert captured["env"]["SSH_ASKPASS"] == str(captured["askpass_path"])
    assert captured["env"]["SSH_ASKPASS_REQUIRE"] == "force"
    assert captured["env"]["DISPLAY"] == "none"
    assert captured["env"]["OSD_SSH_ONETIME_PASS"] == SECRET

    # Public key is sent via stdin, never as an argv item, and the remote
    # command reads it from stdin before checking authorized_keys.
    pubkey = (ssh_dir / "id_ed25519.pub").read_text("utf-8").strip()
    assert captured["kwargs"]["input"] == pubkey + "\n"
    cmd = captured["cmd"]
    assert pubkey not in " ".join(cmd)
    remote_cmd = cmd[-1]
    assert "IFS= read -r KEY" in remote_cmd
    assert 'grep -Fqx -- "$KEY" "$HOME/.ssh/authorized_keys"' in remote_cmd
    assert "chmod 700" in remote_cmd
    assert "chmod 600" in remote_cmd
    assert "-o" in cmd
    assert "StrictHostKeyChecking=accept-new" in cmd
    assert "PubkeyAuthentication=no" in cmd
    assert "PreferredAuthentications=keyboard-interactive,password" in cmd
    assert "NumberOfPasswordPrompts=1" in cmd
    assert "ConnectTimeout=12" in cmd
    assert cmd[cmd.index("-p") + 1] == "2222"
    assert cmd[cmd.index("-J") + 1] == "bastion.example.org"
    assert cmd[cmd.index("-l") + 1] == "researcher"
    assert "gpu.example.org" in cmd
    assert SECRET not in " ".join(cmd)
    assert SECRET not in captured["kwargs"].get("input", "")

    # Temp directory is removed after the call and the local env dict is cleared.
    assert captured["tmp_dir"].exists() is False
    assert "OSD_SSH_ONETIME_PASS" not in env_ref["env"]

    # Managed ~/.ssh/config contains a clean passwordless alias block.
    config_text = (ssh_dir / "config").read_text("utf-8")
    assert "# >>> OpenSciDesk managed: lab-gpu" in config_text
    assert "Host lab-gpu" in config_text
    assert "HostName gpu.example.org" in config_text
    assert "User researcher" in config_text
    assert "Port 2222" in config_text
    assert "ProxyJump bastion.example.org" in config_text
    assert SECRET not in config_text
    assert "password" not in config_text.lower()


def test_deploy_ssh_key_scrubs_password_from_nonzero_stderr_and_cleans_up(
    tmp_path,
):
    ssh_dir = tmp_path / ".ssh"
    tmp_dirs: list[Path] = []

    def failing_runner(cmd, **kwargs):
        tmp_dirs.append(Path(kwargs["env"]["SSH_ASKPASS"]).parent)
        return SimpleNamespace(
            returncode=255,
            stdout=f"stdout leak {SECRET}",
            stderr=f"Permission denied for {SECRET} on server",
        )

    result = ssh_bootstrap.deploy_ssh_key_with_onetime_password(
        alias="cpu-node",
        hostname="cpu.example.org",
        user="alice",
        password=SECRET,
        ssh_dir=ssh_dir,
        runner=failing_runner,
    )

    assert result["ok"] is False
    assert result["key_deployed"] is False
    assert result["passwordless_verified"] is False
    assert SECRET not in json.dumps(result)
    assert SECRET not in result["detail"]
    assert "[redacted]" in result["detail"]
    assert "Permission denied" in result["detail"]
    assert tmp_dirs and not tmp_dirs[0].exists()
    assert not (ssh_dir / "config").exists()


def test_deploy_ssh_key_scrubs_password_from_runner_exception_and_cleans_up(
    tmp_path,
):
    ssh_dir = tmp_path / ".ssh"
    tmp_dirs: list[Path] = []

    def raising_runner(cmd, **kwargs):
        tmp_dirs.append(Path(kwargs["env"]["SSH_ASKPASS"]).parent)
        raise RuntimeError(f"transport exploded with {SECRET}")

    with pytest.raises(RuntimeError) as exc_info:
        ssh_bootstrap.deploy_ssh_key_with_onetime_password(
            alias="cpu-node",
            hostname="cpu.example.org",
            user="alice",
            password=SECRET,
            ssh_dir=ssh_dir,
            runner=raising_runner,
        )

    message = str(exc_info.value)
    assert SECRET not in message
    assert "[redacted]" in message
    assert "RuntimeError" not in message
    assert tmp_dirs and not tmp_dirs[0].exists()
    assert not (ssh_dir / "config").exists()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"alias": "bad alias", "hostname": "ok.example", "user": "u", "password": "x"},
        {"alias": "ok", "hostname": "bad host", "user": "u", "password": "x"},
        {"alias": "ok", "hostname": "ok.example", "user": "bad user", "password": "x"},
        {
            "alias": "ok",
            "hostname": "ok.example",
            "user": "u",
            "password": "x",
            "port": 70000,
        },
        {
            "alias": "ok",
            "hostname": "ok.example",
            "user": "u",
            "password": "x",
            "proxy_jump": "-flag",
        },
    ],
)
def test_deploy_ssh_key_rejects_unsafe_fields(tmp_path, kwargs):
    with pytest.raises(ValueError):
        ssh_bootstrap.deploy_ssh_key_with_onetime_password(
            **kwargs,
            ssh_dir=tmp_path / ".ssh",
            runner=lambda *_a, **_k: None,
        )


def test_deploy_ssh_key_rejects_empty_or_multiline_password_without_echo(tmp_path):
    for bad in ("", None, "line1\nline2", "nul\x00byte"):
        with pytest.raises(ValueError) as exc_info:
            ssh_bootstrap.deploy_ssh_key_with_onetime_password(
                alias="ok",
                hostname="ok.example",
                user="u",
                password=bad,
                ssh_dir=tmp_path / ".ssh",
                runner=lambda *_a, **_k: None,
            )
        if isinstance(bad, str) and bad:
            assert bad not in str(exc_info.value)


def test_build_remote_probe_command_contains_expected_sections():
    script = ssh_bootstrap.build_remote_probe_command()
    assert "@@OSD_SECTION@@" in script
    assert "uname -srm" in script
    assert "nproc" in script
    assert "/proc/meminfo" in script
    assert "nvidia-smi --query-gpu=name,memory.total --format=csv,noheader" in script
    assert "python3 --version" in script
    assert "Rscript --version" in script
    assert "$CONDA_EXE" in script
    assert "miniforge3/envs" in script
    assert "miniconda3/envs" in script
    assert "anaconda3/envs" in script
    assert "conda env list" in script
    assert "micromamba" in script


GPU_CONDA_R_OUTPUT = """\
@@OSD_SECTION@@OS
Linux 6.8.0-45-generic x86_64
@@OSD_SECTION@@CPUS
64
@@OSD_SECTION@@MEM
268435456
@@OSD_SECTION@@GPU
NVIDIA A100-SXM4-80GB, 81920 MiB
NVIDIA A100-SXM4-80GB, 81920 MiB
@@OSD_SECTION@@PYTHON
Python 3.11.8
@@OSD_SECTION@@R
R version 4.3.2 (2023-10-31)
@@OSD_SECTION@@ENVS
CONDA_EXE=/opt/miniforge3/bin/conda
CONDA_BIN=/opt/miniforge3/bin/conda
CONDA_ENV=base
CONDA_ENV=scRNA
VENV=lit-review
PYTHON_EXE=/opt/miniforge3/bin/python
@@OSD_SECTION@@END
"""

CPU_ONLY_OUTPUT = """\
@@OSD_SECTION@@OS
Linux 6.1.0 x86_64
@@OSD_SECTION@@CPUS
8
@@OSD_SECTION@@MEM
16777216
@@OSD_SECTION@@GPU
@@OSD_SECTION@@PYTHON
Python 3.10.12
@@OSD_SECTION@@R
@@OSD_SECTION@@ENVS
@@OSD_SECTION@@END
"""


def test_parse_remote_env_probe_gpu_conda_r_host():
    parsed = ssh_bootstrap.parse_remote_env_probe(GPU_CONDA_R_OUTPUT)
    assert parsed["os"].startswith("Linux 6.8")
    assert parsed["cpus"] == 64
    assert parsed["cpu_cores"] == 64
    assert parsed["mem_mb"] == 262144
    assert parsed["ram_gb"] == 256.0
    assert parsed["gpu_count"] == 2
    assert parsed["has_gpu"] is True
    assert parsed["gpus"][0]["name"] == "NVIDIA A100-SXM4-80GB"
    assert parsed["gpus"][0]["memory"] == "81920 MiB"
    assert parsed["gpus"][0]["memory_mb"] == 81920
    assert parsed["gpus"][0]["memory_gb"] == 80.0
    assert parsed["gpu_summary"] == "2× NVIDIA A100-SXM4-80GB"
    assert parsed["python_version"] == "Python 3.11.8"
    assert parsed["python"] == "Python 3.11.8"
    assert parsed["r_version"].startswith("R version 4.3.2")
    assert parsed["has_r"] is True
    assert parsed["conda_exe"] == "/opt/miniforge3/bin/conda"
    assert parsed["has_conda"] is True
    assert parsed["environments"] == ["base", "scRNA", "lit-review"]
    assert parsed["python_exe"] == "/opt/miniforge3/bin/python"


def test_parse_remote_env_probe_cpu_only_without_gpu_r_or_conda():
    parsed = ssh_bootstrap.parse_remote_env_probe(CPU_ONLY_OUTPUT)
    assert parsed["os"].startswith("Linux 6.1")
    assert parsed["cpus"] == 8
    assert parsed["mem_mb"] == 16384
    assert parsed["ram_gb"] == 16.0
    assert parsed["gpus"] == []
    assert parsed["gpu_count"] == 0
    assert parsed["gpu_summary"] is None
    assert parsed["has_gpu"] is False
    assert parsed["python_version"] == "Python 3.10.12"
    assert parsed["r_version"] is None
    assert parsed["has_r"] is False
    assert parsed["conda_exe"] is None
    assert parsed["environments"] == []
    assert parsed["has_conda"] is False
    # Missing sections entirely must still parse without crashing.
    empty = ssh_bootstrap.parse_remote_env_probe("")
    assert empty["cpus"] == 0
    assert empty["gpus"] == []
    assert empty["environments"] == []


def test_parse_remote_env_probe_skips_nvidia_smi_failure_and_parses_gib():
    output = (
        "@@OSD_SECTION@@GPU\n"
        "NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver.\n"
        "NVIDIA GeForce RTX 4090, 24 GiB\n"
        "@@OSD_SECTION@@MEM\n"
        "MemTotal:       16777216 kB\n"
        "@@OSD_SECTION@@END\n"
    )
    parsed = ssh_bootstrap.parse_remote_env_probe(output)
    assert parsed["gpu_count"] == 1
    assert parsed["gpus"][0]["name"] == "NVIDIA GeForce RTX 4090"
    assert parsed["gpus"][0]["memory_mb"] == 24576
    assert parsed["mem_mb"] == 16384


def test_probe_remote_research_env_success_with_mocked_runner(tmp_path, monkeypatch):
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    (ssh_dir / "config").write_text("Host gpu-node\n", encoding="utf-8")
    monkeypatch.setattr(
        ssh_bootstrap.shutil,
        "which",
        lambda name: "/usr/bin/ssh" if name == "ssh" else None,
    )
    captured: dict = {}

    def fake_runner(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["kwargs"] = kwargs
        return SimpleNamespace(
            returncode=0,
            stdout=GPU_CONDA_R_OUTPUT,
            stderr="",
        )

    res = ssh_bootstrap.probe_remote_research_env(
        "gpu-node",
        ssh_dir=ssh_dir,
        timeout=9,
        runner=fake_runner,
    )
    assert res["ok"] is True
    assert res["alias"] == "gpu-node"
    assert res["cpus"] == 64
    assert res["gpu_count"] == 2
    assert res["has_conda"] is True
    assert res["has_r"] is True
    cmd = captured["cmd"]
    assert cmd[0] == "/usr/bin/ssh"
    assert cmd[1:3] == ["-F", str(ssh_dir / "config")]
    assert "BatchMode=yes" in cmd
    assert "ConnectTimeout=9" in cmd
    assert "gpu-node" in cmd
    assert cmd[-1] == ssh_bootstrap.build_remote_probe_command()
    assert captured["kwargs"]["input"] is None if "input" in captured["kwargs"] else True
    assert "env" not in captured["kwargs"] or "OSD_SSH_ONETIME_PASS" not in captured["kwargs"]["env"]


def test_probe_remote_research_env_cpu_only_and_failure(monkeypatch):
    monkeypatch.setattr(
        ssh_bootstrap.shutil,
        "which",
        lambda name: "/usr/bin/ssh" if name == "ssh" else None,
    )
    cpu = ssh_bootstrap.probe_remote_research_env(
        "cpu-node",
        runner=lambda *_a, **_k: SimpleNamespace(
            returncode=0, stdout=CPU_ONLY_OUTPUT, stderr=""
        ),
    )
    assert cpu["ok"] is True
    assert cpu["gpu_count"] == 0
    assert cpu["gpus"] == []
    assert cpu["has_r"] is False
    assert cpu["has_conda"] is False

    failed = ssh_bootstrap.probe_remote_research_env(
        "cpu-node",
        runner=lambda *_a, **_k: SimpleNamespace(
            returncode=255,
            stdout="",
            stderr="alice@cpu-node: Permission denied (publickey).",
        ),
    )
    assert failed["ok"] is False
    assert failed["alias"] == "cpu-node"
    assert failed["error_code"] == "auth_failed"
    assert "Permission denied" in failed["error"]
    assert failed["gpus"] == []
    assert failed["environments"] == []


def test_probe_remote_research_env_handles_timeout_and_missing_ssh(monkeypatch):
    monkeypatch.setattr(
        ssh_bootstrap.shutil,
        "which",
        lambda name: "/usr/bin/ssh" if name == "ssh" else None,
    )

    def timeout_runner(*_a, **_k):
        import subprocess

        raise subprocess.TimeoutExpired(cmd="ssh", timeout=5)

    timed_out = ssh_bootstrap.probe_remote_research_env(
        "gpu-node", timeout=5, runner=timeout_runner
    )
    assert timed_out["ok"] is False
    assert timed_out["error_code"] == "timeout"

    monkeypatch.setattr(ssh_bootstrap.shutil, "which", lambda _name: None)
    missing = ssh_bootstrap.probe_remote_research_env(
        "gpu-node", runner=lambda *_a, **_k: None
    )
    assert missing["ok"] is False
    assert missing["error_code"] == "ssh_missing"


def test_mirror_profiles_and_presets_have_required_endpoints_and_fields():
    assert set(mirror_presets.MIRROR_PROFILES) == {"tsinghua", "ustc", "official"}

    tsinghua = mirror_presets.MIRROR_PROFILES["tsinghua"]
    assert tsinghua["pypi_index_url"] == "https://pypi.tuna.tsinghua.edu.cn/simple"
    assert tsinghua["conda_channels"] == [
        "https://mirrors.tuna.tsinghua.edu.cn/anaconda/cloud/conda-forge",
        "https://mirrors.tuna.tsinghua.edu.cn/anaconda/cloud/bioconda",
    ]
    assert tsinghua["cran_url"] == "https://mirrors.tuna.tsinghua.edu.cn/CRAN/"

    ustc = mirror_presets.MIRROR_PROFILES["ustc"]
    assert ustc["pypi_index_url"] == "https://mirrors.ustc.edu.cn/pypi/simple"
    assert ustc["conda_channels"] == [
        "https://mirrors.ustc.edu.cn/anaconda/cloud/conda-forge",
        "https://mirrors.ustc.edu.cn/anaconda/cloud/bioconda",
    ]
    assert ustc["cran_url"] == "https://mirrors.ustc.edu.cn/CRAN/"

    official = mirror_presets.MIRROR_PROFILES["official"]
    assert official["pypi_index_url"] == "https://pypi.org/simple"
    assert official["conda_channels"] == ["conda-forge", "bioconda"]
    assert official["cran_url"] == "https://cloud.r-project.org/"

    assert set(mirror_presets.RESEARCH_ENV_PRESETS) == {
        "clinical_stats",
        "single_cell_omics",
        "writing_lit_review",
    }
    required = {
        "title_zh",
        "title_en",
        "description_zh",
        "description_en",
        "estimated_disk_gb",
        "python_packages",
        "r_packages",
        "python_version",
        "self_test_python",
    }
    clinical = mirror_presets.RESEARCH_ENV_PRESETS["clinical_stats"]
    assert required <= set(clinical)
    assert set(clinical["python_packages"]) == {
        "numpy",
        "pandas",
        "scipy",
        "statsmodels",
        "lifelines",
        "matplotlib",
        "seaborn",
        "openpyxl",
        "python-docx",
    }
    assert clinical["r_packages"] == ["survival", "ggplot2", "tableone", "dplyr"]
    assert "Agg" in clinical["self_test_python"]
    assert "savefig" in clinical["self_test_python"]
    assert "pdf" in clinical["self_test_python"]
    assert "svg" in clinical["self_test_python"]

    single_cell = mirror_presets.RESEARCH_ENV_PRESETS["single_cell_omics"]
    assert required <= set(single_cell)
    assert set(single_cell["python_packages"]) == {
        "numpy",
        "pandas",
        "scipy",
        "scanpy",
        "anndata",
        "matplotlib",
        "seaborn",
        "leidenalg",
        "umap-learn",
    }
    assert single_cell["r_packages"] == ["Seurat", "DESeq2", "ggplot2", "dplyr"]
    assert "AnnData" in single_cell["self_test_python"]

    writing = mirror_presets.RESEARCH_ENV_PRESETS["writing_lit_review"]
    assert required <= set(writing)
    assert set(writing["python_packages"]) == {
        "python-docx",
        "pypdf",
        "openpyxl",
        "requests",
        "beautifulsoup4",
        "lxml",
        "matplotlib",
    }
    assert writing["r_packages"] == ["ggplot2"]


def test_list_presets_validates_mirror_and_returns_active_urls():
    presets = mirror_presets.list_presets()
    assert [row["id"] for row in presets] == [
        "clinical_stats",
        "single_cell_omics",
        "writing_lit_review",
    ]
    for row in presets:
        assert row["pypi_index_url"] == "https://pypi.tuna.tsinghua.edu.cn/simple"
        assert row["cran_url"] == "https://mirrors.tuna.tsinghua.edu.cn/CRAN/"
        assert row["conda_channels"] == mirror_presets.MIRROR_PROFILES["tsinghua"][
            "conda_channels"
        ]
        assert row["title_zh"] and row["title_en"]
        assert row["description_zh"] and row["description_en"]

    official = mirror_presets.list_presets("official")
    assert all(row["pypi_index_url"] == "https://pypi.org/simple" for row in official)
    assert all(row["conda_channels"] == ["conda-forge", "bioconda"] for row in official)
    assert all(row["cran_url"] == "https://cloud.r-project.org/" for row in official)

    # Returned lists are copies and cannot mutate module constants.
    presets[0]["python_packages"].append("mutated")
    assert "mutated" not in mirror_presets.RESEARCH_ENV_PRESETS["clinical_stats"][
        "python_packages"
    ]
    with pytest.raises(ValueError):
        mirror_presets.list_presets("unknown-mirror")
    with pytest.raises(ValueError):
        mirror_presets.list_presets("TSINGHUA")


def _assert_safe_steps(plan: dict) -> None:
    assert isinstance(plan["steps"], list) and plan["steps"]
    for step in plan["steps"]:
        assert set(step) >= {"id", "title_zh", "title_en", "argv", "env"}
        assert isinstance(step["id"], str) and step["id"]
        assert isinstance(step["title_zh"], str) and step["title_zh"]
        assert isinstance(step["title_en"], str) and step["title_en"]
        assert isinstance(step["argv"], list) and step["argv"]
        assert all(isinstance(part, str) for part in step["argv"])
        assert not any(part.startswith("-o") and " " in part for part in step["argv"])
        assert isinstance(step["env"], dict)
        assert all(
            isinstance(k, str) and isinstance(v, str)
            for k, v in step["env"].items()
        )
        assert "command" not in step and "shell" not in step
        assert not any(" && " in part or " || " in part for part in step["argv"])


def test_build_preset_plan_venv_uv_conda_and_r_optional(tmp_path):
    tsinghua_pypi = "https://pypi.tuna.tsinghua.edu.cn/simple"

    venv_plan = mirror_presets.build_preset_install_plan(
        "clinical_stats", mirror="tsinghua", data_dir=tmp_path
    )
    assert venv_plan["backend"] == "venv"
    assert venv_plan["mirror"] == "tsinghua"
    assert venv_plan["env_dir"] == str(tmp_path / "venvs" / "clinical_stats")
    assert venv_plan["python_exe"] == str(
        tmp_path / "venvs" / "clinical_stats" / "bin" / "python"
    )
    _assert_safe_steps(venv_plan)
    assert [step["id"] for step in venv_plan["steps"]] == [
        "create_env",
        "install_python",
        "self_test",
    ]
    create = venv_plan["steps"][0]["argv"]
    assert create == [
        "python3",
        "-m",
        "venv",
        str(tmp_path / "venvs" / "clinical_stats"),
    ]
    install = venv_plan["steps"][1]["argv"]
    assert install[:6] == [
        str(tmp_path / "venvs" / "clinical_stats" / "bin" / "python"),
        "-m",
        "pip",
        "install",
        "-i",
        tsinghua_pypi,
    ]
    assert "python-docx" in install and "lifelines" in install
    assert venv_plan["steps"][1]["env"]["PIP_INDEX_URL"] == tsinghua_pypi
    self_test = venv_plan["steps"][-1]["argv"]
    assert self_test[0] == venv_plan["python_exe"]
    assert self_test[1] == "-c"
    assert self_test[2] == mirror_presets.RESEARCH_ENV_PRESETS["clinical_stats"][
        "self_test_python"
    ]
    assert venv_plan["steps"][-1]["env"]["MPLBACKEND"] == "Agg"

    uv_plan = mirror_presets.build_preset_install_plan(
        "writing_lit_review",
        mirror="ustc",
        data_dir=tmp_path,
        uv_exe="/usr/local/bin/uv",
    )
    assert uv_plan["backend"] == "uv"
    assert uv_plan["env_dir"] == str(tmp_path / "venvs" / "writing_lit_review")
    _assert_safe_steps(uv_plan)
    assert uv_plan["steps"][0]["argv"] == [
        "/usr/local/bin/uv",
        "venv",
        "--python",
        "3.11",
        str(tmp_path / "venvs" / "writing_lit_review"),
    ]
    uv_install = uv_plan["steps"][1]["argv"]
    assert uv_install[0] == "/usr/local/bin/uv"
    assert uv_install[1:3] == ["pip", "install"]
    assert "--index-url" in uv_install
    assert uv_install[uv_install.index("--index-url") + 1] == (
        "https://mirrors.ustc.edu.cn/pypi/simple"
    )
    assert "beautifulsoup4" in uv_install

    # conda_exe wins when both are supplied.
    conda_plan = mirror_presets.build_preset_install_plan(
        "single_cell_omics",
        mirror="tsinghua",
        data_dir=tmp_path,
        conda_exe="/opt/miniforge3/bin/conda",
        uv_exe="/usr/local/bin/uv",
    )
    assert conda_plan["backend"] == "conda"
    assert conda_plan["env_dir"] == str(
        tmp_path / "conda" / "envs" / "single_cell_omics"
    )
    _assert_safe_steps(conda_plan)
    conda_create = conda_plan["steps"][0]["argv"]
    assert conda_create[:5] == [
        "/opt/miniforge3/bin/conda",
        "create",
        "-y",
        "-p",
        str(tmp_path / "conda" / "envs" / "single_cell_omics"),
    ]
    assert "python=3.11" in conda_create
    assert "https://mirrors.tuna.tsinghua.edu.cn/anaconda/cloud/conda-forge" in conda_create
    assert "https://mirrors.tuna.tsinghua.edu.cn/anaconda/cloud/bioconda" in conda_create
    conda_install = conda_plan["steps"][1]["argv"]
    assert conda_install[0] == str(
        tmp_path / "conda" / "envs" / "single_cell_omics" / "bin" / "python"
    )
    assert "--index-url" in conda_install
    assert "leidenalg" in conda_install and "umap-learn" in conda_install

    # include_r appends an Rscript step using the mirror CRAN URL.
    r_plan = mirror_presets.build_preset_install_plan(
        "writing_lit_review",
        mirror="tsinghua",
        data_dir=tmp_path,
        include_r=True,
    )
    _assert_safe_steps(r_plan)
    r_steps = [step for step in r_plan["steps"] if step["id"] == "install_r"]
    assert len(r_steps) == 1
    r_argv = r_steps[0]["argv"]
    assert r_argv[0] == "Rscript"
    assert r_argv[1] == "-e"
    assert "install.packages" in r_argv[2]
    assert '"ggplot2"' in r_argv[2]
    assert "https://mirrors.tuna.tsinghua.edu.cn/CRAN/" in r_argv[2]
    assert r_plan["steps"][-1]["id"] == "self_test"

    # Official channel names (not URLs) are passed through verbatim.
    official_plan = mirror_presets.build_preset_install_plan(
        "clinical_stats",
        mirror="official",
        data_dir=tmp_path,
        conda_exe="conda",
    )
    official_argv = official_plan["steps"][0]["argv"]
    assert "conda-forge" in official_argv and "bioconda" in official_argv
    assert official_plan["steps"][1]["argv"][
        official_plan["steps"][1]["argv"].index("--index-url") + 1
    ] == "https://pypi.org/simple"


def test_build_preset_plan_rejects_unknown_preset_mirror_and_bad_executable(tmp_path):
    for bad_preset in ("unknown", "", None, "Clinical_Stats"):
        with pytest.raises(ValueError):
            mirror_presets.build_preset_install_plan(bad_preset, data_dir=tmp_path)
    for bad_mirror in ("unknown", "", None, "TUNA"):
        with pytest.raises(ValueError):
            mirror_presets.build_preset_install_plan(
                "clinical_stats", mirror=bad_mirror, data_dir=tmp_path
            )
    with pytest.raises(ValueError):
        mirror_presets.build_preset_install_plan(
            "clinical_stats", data_dir=tmp_path, conda_exe="bad\nconda"
        )
    with pytest.raises(ValueError):
        mirror_presets.build_preset_install_plan(
            "clinical_stats", data_dir=tmp_path, uv_exe="bad\x00uv"
        )


def test_new_modules_have_no_hardcoded_ip_literals_or_ssh_presets():
    repo = Path(__file__).resolve().parents[1]
    ssh_source = (repo / "openscidesk" / "compute" / "ssh_bootstrap.py").read_text(
        "utf-8"
    )
    mirror_source = (repo / "openscidesk" / "compute" / "mirror_presets.py").read_text(
        "utf-8"
    )
    ipv4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
    for name, source in (
        ("ssh_bootstrap.py", ssh_source),
        ("mirror_presets.py", mirror_source),
    ):
        assert ipv4.search(source) is None, f"hardcoded IPv4 literal in {name}"
    assert "BEGIN OPENSSH PRIVATE KEY" not in ssh_source
    assert "BEGIN RSA PRIVATE KEY" not in ssh_source
    assert "ssh-ed25519 AAAA" not in ssh_source
    assert "hospital" not in ssh_source.lower()
    assert "hospital" not in mirror_source.lower()


# ---------------------------------------------------------------------------
# Regressions: one-time password and authorized_keys safety
# ---------------------------------------------------------------------------

posix_only = pytest.mark.skipif(os.name != "posix", reason="runs /bin/sh")


def _ask(tmp_path, prompt: str, *, jump: str) -> str:
    """Run the generated askpass helper the way ssh does and return its answer."""
    answers: list[str] = []

    def fake_runner(cmd, **kwargs):
        proc = subprocess.run(
            [kwargs["env"]["SSH_ASKPASS"], prompt],
            env=kwargs["env"],
            capture_output=True,
            text=True,
            check=False,
        )
        answers.append(proc.stdout)
        return SimpleNamespace(returncode=255, stdout="", stderr="stop here")

    ssh_bootstrap.deploy_ssh_key_with_onetime_password(
        alias="lab-gpu",
        hostname="GPU.example.org",
        user="alice",
        password=SECRET,
        proxy_jump=jump,
        ssh_dir=tmp_path / ".ssh",
        runner=fake_runner,
    )
    return answers[0]


@posix_only
@pytest.mark.parametrize(
    "prompt",
    [
        "bob@bastion.example.org's password: ",
        "(bob@bastion.example.org) Password: ",
        "(bob@bastion.example.org) alice@gpu.example.org's password: ",
        "Password: ",
        "Are you sure you want to continue connecting (yes/no/[fingerprint])? ",
        "Enter passphrase for key '/home/alice/.ssh/id_ed25519': ",
    ],
)
def test_onetime_password_is_never_given_to_the_jump_host(tmp_path, prompt) -> None:
    assert _ask(tmp_path, prompt, jump="bob@bastion.example.org") == ""


@posix_only
@pytest.mark.parametrize(
    ("prompt", "jump"),
    [
        ("alice@gpu.example.org's password: ", "bob@bastion.example.org"),
        ("(alice@gpu.example.org) Password: ", "bob@bastion.example.org"),
        ("Password: ", ""),
    ],
)
def test_onetime_password_still_answers_the_target(tmp_path, prompt, jump) -> None:
    assert _ask(tmp_path, prompt, jump=jump) == SECRET + "\n"


@posix_only
@pytest.mark.parametrize(
    ("before", "after"),
    [
        (None, "ssh-ed25519 NEW me\n"),
        ("", "ssh-ed25519 NEW me\n"),
        ("ssh-rsa OLD them\n", "ssh-rsa OLD them\nssh-ed25519 NEW me\n"),
        ("ssh-rsa OLD them", "ssh-rsa OLD them\nssh-ed25519 NEW me\n"),
        ("ssh-ed25519 NEW me", "ssh-ed25519 NEW me"),
    ],
)
def test_remote_append_keeps_existing_keys_intact(tmp_path, before, after) -> None:
    keys = tmp_path / ".ssh" / "authorized_keys"
    if before is not None:
        keys.parent.mkdir()
        keys.write_text(before, encoding="utf-8")
    subprocess.run(
        ["/bin/sh", "-c", ssh_bootstrap._REMOTE_APPEND_COMMAND],
        input="ssh-ed25519 NEW me\n",
        env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
        text=True,
        capture_output=True,
        check=True,
    )
    assert keys.read_text(encoding="utf-8") == after


def test_ssh_bootstrap_timeout_is_reported_without_the_command(monkeypatch) -> None:
    from openscidesk.compute import routes

    def slow(**_kwargs):
        raise subprocess.TimeoutExpired(cmd=["ssh", "internal.invalid"], timeout=20)

    monkeypatch.setattr(ssh_bootstrap, "deploy_ssh_key_with_onetime_password", slow)
    sent: list[tuple[dict, int]] = []
    handler = SimpleNamespace(
        _body=lambda: {"alias": "lab-gpu"},
        _json=lambda payload, status=200: sent.append((payload, status)),
    )
    assert routes.handle(handler, "POST", "/ssh-bootstrap", {}, None, None, None) is True
    assert sent == [({"error": "SSH connection timed out after 20 seconds."}, 504)]


def _r_expression(preset_id: str) -> str:
    plan = mirror_presets.build_preset_install_plan(preset_id, mirror="official", include_r=True)
    return next(step for step in plan["steps"] if step["id"] == "install_r")["argv"][2]


def test_bioconductor_packages_are_not_requested_from_cran() -> None:
    omics = _r_expression("single_cell_omics")
    assert '"DESeq2"' in omics
    assert "BiocManager::install(pkgs, ask=FALSE, update=FALSE)" in omics
    # The only package fetched with plain install.packages() is BiocManager.
    assert re.findall(r"install\.packages\(([^)]*)\)", omics) == ['"BiocManager"']
    for preset_id in ("clinical_stats", "writing_lit_review"):
        assert "BiocManager" not in _r_expression(preset_id)


@pytest.mark.parametrize("preset_id", sorted(mirror_presets.RESEARCH_ENV_PRESETS))
def test_r_step_fails_when_a_package_did_not_install(preset_id) -> None:
    code = _r_expression(preset_id)
    assert "requireNamespace" in code and "stop(" in code
    assert code.count("(") == code.count(")") and code.count('"') % 2 == 0
