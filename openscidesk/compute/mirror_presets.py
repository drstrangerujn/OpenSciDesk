"""China mirror profiles and research Python/R environment presets.

The module is pure stdlib and side-effect free: it only describes mirror
endpoints and returns argv-list installation plans. No shell command strings
are constructed for execution, and callers can render or run each step safely.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_SAFE_EXECUTABLE_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_R_PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

# Published on Bioconductor, not CRAN; install.packages() cannot find these.
_BIOCONDUCTOR_PACKAGES = frozenset({"DESeq2"})

MIRROR_PROFILES: dict[str, dict[str, Any]] = {
    "tsinghua": {
        "id": "tsinghua",
        "title_zh": "清华大学开源软件镜像站 (TUNA)",
        "title_en": "Tsinghua University TUNA Mirror",
        "pypi_index_url": "https://pypi.tuna.tsinghua.edu.cn/simple",
        "pypi_url": "https://pypi.tuna.tsinghua.edu.cn/simple",
        "pypi": "https://pypi.tuna.tsinghua.edu.cn/simple",
        "conda_channels": [
            "https://mirrors.tuna.tsinghua.edu.cn/anaconda/cloud/conda-forge",
            "https://mirrors.tuna.tsinghua.edu.cn/anaconda/cloud/bioconda",
        ],
        "cran_url": "https://mirrors.tuna.tsinghua.edu.cn/CRAN/",
        "cran": "https://mirrors.tuna.tsinghua.edu.cn/CRAN/",
    },
    "ustc": {
        "id": "ustc",
        "title_zh": "中国科学技术大学开源软件镜像站",
        "title_en": "USTC Open Source Mirror",
        "pypi_index_url": "https://mirrors.ustc.edu.cn/pypi/simple",
        "pypi_url": "https://mirrors.ustc.edu.cn/pypi/simple",
        "pypi": "https://mirrors.ustc.edu.cn/pypi/simple",
        "conda_channels": [
            "https://mirrors.ustc.edu.cn/anaconda/cloud/conda-forge",
            "https://mirrors.ustc.edu.cn/anaconda/cloud/bioconda",
        ],
        "cran_url": "https://mirrors.ustc.edu.cn/CRAN/",
        "cran": "https://mirrors.ustc.edu.cn/CRAN/",
    },
    "official": {
        "id": "official",
        "title_zh": "官方源",
        "title_en": "Official Upstream Repositories",
        "pypi_index_url": "https://pypi.org/simple",
        "pypi_url": "https://pypi.org/simple",
        "pypi": "https://pypi.org/simple",
        "conda_channels": ["conda-forge", "bioconda"],
        "cran_url": "https://cloud.r-project.org/",
        "cran": "https://cloud.r-project.org/",
    },
}

RESEARCH_ENV_PRESETS: dict[str, dict[str, Any]] = {
    "clinical_stats": {
        "id": "clinical_stats",
        "title_zh": "临床统计与论文绘图",
        "title_en": "Clinical Statistics & Publication Plotting",
        "description_zh": "临床研究常用的统计分析、生存分析、Excel/Word 处理与出版级绘图环境。",
        "description_en": (
            "Statistical analysis, survival modeling, Excel/Word handling, and "
            "publication-quality plotting for clinical research."
        ),
        "estimated_disk_gb": 3.0,
        "python_packages": [
            "numpy",
            "pandas",
            "scipy",
            "statsmodels",
            "lifelines",
            "matplotlib",
            "seaborn",
            "openpyxl",
            "python-docx",
        ],
        "r_packages": ["survival", "ggplot2", "tableone", "dplyr"],
        "python_version": "3.11",
        "self_test_python": (
            "import importlib, pathlib, tempfile\n"
            "for mod in ('numpy', 'pandas', 'scipy', 'statsmodels', 'lifelines', "
            "'matplotlib', 'seaborn', 'openpyxl', 'docx'):\n"
            "    importlib.import_module(mod)\n"
            "import matplotlib\n"
            "matplotlib.use('Agg')\n"
            "import matplotlib.pyplot as plt\n"
            "fig, ax = plt.subplots()\n"
            "ax.plot([0, 1], [0, 1])\n"
            "with tempfile.TemporaryDirectory() as td:\n"
            "    out = pathlib.Path(td)\n"
            "    fig.savefig(out / 'self_test.pdf')\n"
            "    fig.savefig(out / 'self_test.svg')\n"
            "plt.close(fig)\n"
            "print('OSD_SELF_TEST_OK')\n"
        ),
    },
    "single_cell_omics": {
        "id": "single_cell_omics",
        "title_zh": "单细胞与多组学分析",
        "title_en": "Single-Cell & Multi-Omics Analysis",
        "description_zh": "单细胞转录组、AnnData、聚类降维与 Seurat/DESeq2 等组学分析环境。",
        "description_en": (
            "Single-cell transcriptomics, AnnData, clustering/embedding, and "
            "Seurat/DESeq2 multi-omics analysis."
        ),
        "estimated_disk_gb": 6.0,
        "python_packages": [
            "numpy",
            "pandas",
            "scipy",
            "scanpy",
            "anndata",
            "matplotlib",
            "seaborn",
            "leidenalg",
            "umap-learn",
        ],
        "r_packages": ["Seurat", "DESeq2", "ggplot2", "dplyr"],
        "python_version": "3.11",
        "self_test_python": (
            "import importlib\n"
            "for mod in ('numpy', 'pandas', 'scipy', 'scanpy', 'anndata', "
            "'matplotlib', 'seaborn', 'leidenalg', 'umap'):\n"
            "    importlib.import_module(mod)\n"
            "import numpy as np\n"
            "import anndata as ad\n"
            "adata = ad.AnnData(X=np.zeros((4, 3), dtype='float32'))\n"
            "assert adata.shape == (4, 3)\n"
            "print('OSD_SELF_TEST_OK')\n"
        ),
    },
    "writing_lit_review": {
        "id": "writing_lit_review",
        "title_zh": "学术写作与文献综述",
        "title_en": "Academic Writing & Literature Review",
        "description_zh": "Word/PDF 文档处理、表格、网页请求与解析、文献整理与基础绘图环境。",
        "description_en": (
            "Word/PDF processing, spreadsheets, web requests/parsing, and basic "
            "plotting for academic writing and literature review."
        ),
        "estimated_disk_gb": 1.5,
        "python_packages": [
            "python-docx",
            "pypdf",
            "openpyxl",
            "requests",
            "beautifulsoup4",
            "lxml",
            "matplotlib",
        ],
        "r_packages": ["ggplot2"],
        "python_version": "3.11",
        "self_test_python": (
            "import importlib\n"
            "for mod in ('docx', 'pypdf', 'openpyxl', 'requests', 'bs4', "
            "'lxml', 'matplotlib'):\n"
            "    importlib.import_module(mod)\n"
            "print('OSD_SELF_TEST_OK')\n"
        ),
    },
}


def _require_mirror(mirror: Any) -> str:
    if not isinstance(mirror, str) or mirror not in MIRROR_PROFILES:
        choices = ", ".join(sorted(MIRROR_PROFILES))
        raise ValueError(
            f"Unknown mirror profile: {mirror!r}. Choose one of: {choices}."
        )
    return mirror


def _require_preset(preset_id: Any) -> str:
    if not isinstance(preset_id, str) or preset_id not in RESEARCH_ENV_PRESETS:
        choices = ", ".join(sorted(RESEARCH_ENV_PRESETS))
        raise ValueError(
            f"Unknown environment preset: {preset_id!r}. Choose one of: {choices}."
        )
    return preset_id


def _safe_executable(value: Any, label: str) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if _SAFE_EXECUTABLE_CONTROL_RE.search(text):
        raise ValueError(f"{label} contains invalid control characters.")
    return text


def _resolve_data_dir(data_dir: Path | str | None) -> Path:
    if data_dir is None or not str(data_dir).strip():
        return Path.home() / ".openscidesk"
    return Path(data_dir).expanduser()


def _mirror_urls(profile: dict[str, Any]) -> dict[str, Any]:
    return {
        "pypi_index_url": profile["pypi_index_url"],
        "pypi_url": profile["pypi_url"],
        "pypi": profile["pypi_index_url"],
        "conda_channels": list(profile["conda_channels"]),
        "cran_url": profile["cran_url"],
        "cran": profile["cran_url"],
    }


def _preset_metadata(preset_id: str, mirror_id: str) -> dict[str, Any]:
    preset = RESEARCH_ENV_PRESETS[preset_id]
    profile = MIRROR_PROFILES[mirror_id]
    urls = _mirror_urls(profile)
    return {
        "id": preset_id,
        "preset_id": preset_id,
        "title_zh": preset["title_zh"],
        "title_en": preset["title_en"],
        "description_zh": preset["description_zh"],
        "description_en": preset["description_en"],
        "estimated_disk_gb": preset["estimated_disk_gb"],
        "python_packages": list(preset["python_packages"]),
        "r_packages": list(preset["r_packages"]),
        "python_version": preset["python_version"],
        "self_test_python": preset["self_test_python"],
        "mirror": mirror_id,
        "mirror_id": mirror_id,
        "pypi_index_url": urls["pypi_index_url"],
        "pypi_url": urls["pypi_url"],
        "pypi": urls["pypi_index_url"],
        "conda_channels": urls["conda_channels"],
        "cran_url": urls["cran_url"],
        "cran": urls["cran_url"],
        "mirror_urls": urls,
        "mirror_profile": {
            "id": mirror_id,
            "title_zh": profile["title_zh"],
            "title_en": profile["title_en"],
            **urls,
        },
    }


def list_presets(mirror: str = "tsinghua") -> list[dict[str, Any]]:
    """Return all research environment presets with active mirror URLs."""

    mirror_id = _require_mirror(mirror)
    return [
        _preset_metadata(preset_id, mirror_id)
        for preset_id in RESEARCH_ENV_PRESETS
    ]


def list_mirrors() -> list[dict[str, Any]]:
    """Return the mirrors a plan accepts, with the package indexes they use."""

    return [
        {
            key: profile[key]
            for key in ("id", "title_zh", "title_en", "pypi_index_url", "cran_url")
        }
        for profile in MIRROR_PROFILES.values()
    ]


def _r_install_expression(packages: list[str], cran_url: str) -> str:
    clean_packages: list[str] = []
    for package in packages:
        name = str(package)
        if not _R_PACKAGE_RE.fullmatch(name):
            raise ValueError(f"Invalid R package name: {package!r}.")
        clean_packages.append(name)
    url = str(cran_url)
    if '"' in url or "\\" in url or _SAFE_EXECUTABLE_CONTROL_RE.search(url):
        raise ValueError("Invalid CRAN repository URL.")
    quoted = ", ".join(f'"{name}"' for name in clean_packages)
    if _BIOCONDUCTOR_PACKAGES.isdisjoint(clean_packages):
        install = "install.packages(pkgs)"
    else:
        # BiocManager resolves CRAN and Bioconductor packages together.
        install = (
            'if (!requireNamespace("BiocManager", quietly=TRUE)) '
            'install.packages("BiocManager"); '
            "BiocManager::install(pkgs, ask=FALSE, update=FALSE)"
        )
    # A failed R install is only a warning, so check the result: otherwise
    # Rscript exits 0 and the plan carries on.
    return (
        f'options(repos=c(CRAN="{url}")); pkgs <- c({quoted}); {install}; '
        "failed <- pkgs[!vapply(pkgs, requireNamespace, logical(1), quietly=TRUE)]; "
        'if (length(failed)) stop("Not installed: ", toString(failed))'
    )


def _step(
    step_id: str,
    title_zh: str,
    title_en: str,
    argv: list[str],
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "id": step_id,
        "title_zh": title_zh,
        "title_en": title_en,
        "argv": list(argv),
        "env": dict(env or {}),
    }


def build_preset_install_plan(
    preset_id: str,
    *,
    mirror: str = "tsinghua",
    data_dir: Path | str | None = None,
    conda_exe: str | None = None,
    uv_exe: str | None = None,
    include_r: bool = False,
) -> dict[str, Any]:
    """Build an argv-list installation plan for one research preset."""

    clean_preset_id = _require_preset(preset_id)
    mirror_id = _require_mirror(mirror)
    preset = RESEARCH_ENV_PRESETS[clean_preset_id]
    profile = MIRROR_PROFILES[mirror_id]
    pypi_url = str(profile["pypi_index_url"])
    cran_url = str(profile["cran_url"])
    conda_channels = [str(channel) for channel in profile["conda_channels"]]

    clean_conda = _safe_executable(conda_exe, "conda_exe")
    clean_uv = _safe_executable(uv_exe, "uv_exe")
    root = _resolve_data_dir(data_dir)
    python_version = str(preset["python_version"])
    python_packages = [str(package) for package in preset["python_packages"]]
    r_packages = [str(package) for package in preset["r_packages"]]

    steps: list[dict[str, Any]] = []
    if clean_conda:
        backend = "conda"
        env_dir = root / "conda" / "envs" / clean_preset_id
        python_exe = str(env_dir / "bin" / "python")
        create_argv = [
            clean_conda,
            "create",
            "-y",
            "-p",
            str(env_dir),
            f"python={python_version}",
        ]
        if mirror_id != "official":
            # Otherwise conda also contacts "defaults" and the channels in
            # .condarc, which the mirror was chosen to avoid.
            create_argv.append("--override-channels")
        for channel in conda_channels:
            create_argv.extend(["-c", channel])
        steps.append(
            _step(
                "create_env",
                "创建 Conda 环境",
                "Create Conda environment",
                create_argv,
            )
        )
        steps.append(
            _step(
                "install_python",
                "安装 Python 依赖包",
                "Install Python packages",
                [
                    python_exe,
                    "-m",
                    "pip",
                    "install",
                    "--index-url",
                    pypi_url,
                    *python_packages,
                ],
                {"PIP_INDEX_URL": pypi_url},
            )
        )
    elif clean_uv:
        backend = "uv"
        env_dir = root / "venvs" / clean_preset_id
        python_exe = str(env_dir / "bin" / "python")
        steps.append(
            _step(
                "create_env",
                "创建 uv 虚拟环境",
                "Create uv virtual environment",
                [clean_uv, "venv", "--python", python_version, str(env_dir)],
            )
        )
        steps.append(
            _step(
                "install_python",
                "安装 Python 依赖包",
                "Install Python packages",
                [
                    clean_uv,
                    "pip",
                    "install",
                    "--python",
                    python_exe,
                    "--index-url",
                    pypi_url,
                    *python_packages,
                ],
                {
                    "UV_DEFAULT_INDEX": pypi_url,
                    "UV_INDEX_URL": pypi_url,
                },
            )
        )
    else:
        backend = "venv"
        env_dir = root / "venvs" / clean_preset_id
        python_exe = str(env_dir / "bin" / "python")
        steps.append(
            _step(
                "create_env",
                "创建 Python 虚拟环境",
                "Create Python virtual environment",
                ["python3", "-m", "venv", str(env_dir)],
            )
        )
        steps.append(
            _step(
                "install_python",
                "安装 Python 依赖包",
                "Install Python packages",
                [
                    python_exe,
                    "-m",
                    "pip",
                    "install",
                    "-i",
                    pypi_url,
                    *python_packages,
                ],
                {"PIP_INDEX_URL": pypi_url},
            )
        )

    if include_r and r_packages:
        steps.append(
            _step(
                "install_r",
                "安装 R 依赖包",
                "Install R packages",
                [
                    "Rscript",
                    "-e",
                    _r_install_expression(r_packages, cran_url),
                ],
            )
        )

    steps.append(
        _step(
            "self_test",
            "运行环境自检",
            "Run environment self-test",
            [python_exe, "-c", str(preset["self_test_python"])],
            {"MPLBACKEND": "Agg"},
        )
    )

    metadata = _preset_metadata(clean_preset_id, mirror_id)
    return {
        **metadata,
        "backend": backend,
        "env_dir": str(env_dir),
        "env_path": str(env_dir),
        "python_exe": python_exe,
        "include_r": bool(include_r),
        "mirror_urls": _mirror_urls(profile),
        "steps": steps,
    }
