"""First-class Conda / Micromamba environment isolation for OpenSciDesk.

Just like Claude Science's ``operon`` runtime, scientific package mutations
never run ``pip install --break-system-packages`` against the daemon's own
virtualenv (``base`` / ``sys.executable``) when Conda or Micromamba is present.
Instead:
1. Prebuilt domain Conda environments (``python``, ``r``, ``dock``, ``matchms``,
   ``pymol_render``, etc.) are discovered automatically from
   ``<data_dir>/conda/envs`` and ``~/.claude-science/conda/envs``.
2. New task/project environments (``env_create(name="...", packages=[...])``)
   create isolated Conda prefixes under ``<data_dir>/conda/envs/<name>``,
   sharing the host's package cache via hardlinks so creation is fast and
   near-zero disk overhead.
3. Installing extra packages while on ``base`` or the shared ``python``/``r``
   template automatically forks or targets an isolated Conda prefix under
   ``<data_dir>/conda/envs/`` rather than mutating the server runtime.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

_SAFE_ENV_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SAFE_PKG_SPEC = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.+\[\]=<>!~:/@-]{0,200}$")
_PROTECTED_ENV_NAMES = frozenset({"base", "python", "r"})


def managed_conda_envs_dir(data_dir: Path | str | None = None) -> Path:
    """Writable directory where OpenSciDesk creates isolated Conda environments."""
    if data_dir is None:
        from openai4s.config import Config

        data_dir = Config().data_dir
    return Path(data_dir).expanduser() / "conda" / "envs"


def discover_conda_exe(data_dir: Path | str | None = None) -> tuple[str | None, str]:
    """Return ``(executable_path, flavor)`` where flavor is ``'micromamba'|'mamba'|'conda'``."""
    for env_var, default_flavor in (
        ("OPENAI4S_MAMBA_EXE", "micromamba"),
        ("MAMBA_EXE", "micromamba"),
        ("CONDA_EXE", "conda"),
    ):
        val = (os.environ.get(env_var) or "").strip()
        if val and Path(val).expanduser().is_file() and os.access(Path(val).expanduser(), os.X_OK):
            exe = str(Path(val).expanduser())
            flavor = "micromamba" if "micromamba" in Path(exe).name else ("mamba" if "mamba" in Path(exe).name else default_flavor)
            return exe, flavor

    home = Path.home()
    candidates: list[tuple[Path, str]] = []
    if data_dir is not None:
        base = Path(data_dir).expanduser()
        candidates.append((base / "conda" / "bin" / "micromamba", "micromamba"))
    else:
        try:
            from openai4s.config import Config

            candidates.append((Path(Config().data_dir) / "conda" / "bin" / "micromamba", "micromamba"))
        except Exception:  # noqa: BLE001
            pass

    candidates.extend(
        [
            (home / ".claude-science" / "conda" / "bin" / "micromamba", "micromamba"),
            (home / ".local" / "bin" / "micromamba", "micromamba"),
            (Path("/usr/local/bin/micromamba"), "micromamba"),
            (home / "miniforge3" / "bin" / "mamba", "mamba"),
            (home / "mambaforge" / "bin" / "mamba", "mamba"),
            (home / "miniforge3" / "bin" / "conda", "conda"),
            (home / "miniconda3" / "bin" / "conda", "conda"),
            (home / "anaconda3" / "bin" / "conda", "conda"),
            (Path("/opt/conda/bin/conda"), "conda"),
        ]
    )
    for path, flavor in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return str(path), flavor

    for cmd, flavor in (("micromamba", "micromamba"), ("mamba", "mamba"), ("conda", "conda")):
        found = shutil.which(cmd)
        if found:
            return found, flavor

    return None, ""


def shared_pkgs_dirs(data_dir: Path | str | None = None) -> list[str]:
    """Return existing + writable package cache dirs so new envs hardlink cached tarballs."""
    dirs: list[str] = []
    writable = managed_conda_envs_dir(data_dir).parent / "pkgs"
    dirs.append(str(writable))
    cs_pkgs = Path.home() / ".claude-science" / "conda" / "envs" / ".pkgs"
    if cs_pkgs.is_dir():
        dirs.append(str(cs_pkgs))
    for cand in (
        Path.home() / "miniforge3" / "pkgs",
        Path.home() / "miniconda3" / "pkgs",
    ):
        if cand.is_dir():
            dirs.append(str(cand))
    return dirs


def _safe_prefix_under(envs_root: Path, env_name: str) -> Path | None:
    """Return a resolved env prefix guaranteed to sit strictly inside ``envs_root``."""
    candidate_name = str(env_name or "").strip()
    if not candidate_name or not _SAFE_ENV_NAME.fullmatch(candidate_name):
        return None
    root_resolved = envs_root.resolve(strict=False)
    candidate = (root_resolved / candidate_name).resolve(strict=False)
    try:
        candidate.relative_to(root_resolved)
    except ValueError:
        return None
    if candidate == root_resolved:
        return None
    return candidate


def sanitize_env_name(raw: str | None, *, session_id: str | None = None) -> str:
    text = str(raw or "").strip()
    if not text or text in _PROTECTED_ENV_NAMES:
        suffix = re.sub(r"[^A-Za-z0-9]+", "", str(session_id or ""))[:8] or "isolated"
        return f"task-{suffix}"
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.")
    if not cleaned or cleaned in _PROTECTED_ENV_NAMES or not _SAFE_ENV_NAME.fullmatch(cleaned):
        return "task-isolated"
    return cleaned


def validate_packages(packages: list[str]) -> list[str]:
    valid: list[str] = []
    for raw in packages:
        pkg = str(raw or "").strip()
        if not pkg:
            continue
        if pkg.startswith("-") or not _SAFE_PKG_SPEC.fullmatch(pkg):
            raise ValueError(f"invalid or unsafe package specification: {pkg!r}")
        valid.append(pkg)
    return valid


def _conda_subprocess_env(data_dir: Path | str | None = None) -> dict[str, str]:
    env = {
        k: os.environ[k]
        for k in ("HOME", "PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY")
        if k in os.environ
    }
    pkgs = shared_pkgs_dirs(data_dir)
    if pkgs:
        Path(pkgs[0]).mkdir(parents=True, exist_ok=True)
        # A comma: with ":" the whole list is read as the name of one directory.
        env["CONDA_PKGS_DIRS"] = ",".join(pkgs)
    root_prefix = managed_conda_envs_dir(data_dir).parent
    root_prefix.mkdir(parents=True, exist_ok=True)
    env["MAMBA_ROOT_PREFIX"] = str(root_prefix)
    return env


def _pip_in_prefix(
    prefix: Path,
    packages: list[str],
    *,
    upgrade: bool = False,
    timeout: int = 1200,
    data_dir: Path | str | None = None,
) -> tuple[bool, str]:
    py = prefix / "bin" / "python"
    if not py.is_file():
        py = prefix / "bin" / "python3"
    if not py.is_file():
        return False, f"isolated Conda prefix {prefix} has no Python interpreter"
    cmd = [
        str(py),
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--no-input",
    ]
    if upgrade:
        cmd.append("--upgrade")
    cmd.extend(packages)
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_conda_subprocess_env(data_dir),
    )
    log = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode == 0, log[-4000:]


def install_isolated(
    packages: list[str],
    *,
    name: str | None = None,
    session_id: str | None = None,
    current_env: str | None = None,
    use_pip: bool = False,
    channels: list[str] | None = None,
    python_version: str = "3.11",
    upgrade: bool = False,
    data_dir: Path | str | None = None,
    timeout: int = 1200,
) -> dict[str, Any]:
    """Install packages inside an isolated Conda environment, never ``base`` venv.

    Falls back to ``preinstall.install`` ONLY if no ``micromamba``/``mamba``/``conda``
    binary is present on the host.
    """
    try:
        clean_pkgs = validate_packages(packages)
    except ValueError as exc:
        return {"ok": False, "installed": [], "failed": [{"name": "validation", "error": str(exc)}], "error": str(exc)}

    if not clean_pkgs:
        return {"ok": True, "installed": [], "failed": [], "log": "nothing to do", "isolated": True}

    exe, flavor = discover_conda_exe(data_dir)
    if exe is None:
        from openai4s.kernel import preinstall

        fallback = preinstall.install(clean_pkgs, upgrade=upgrade)
        fallback["isolated"] = False
        return fallback

    # Decide target isolated prefix:
    # - If caller gave an explicit non-protected name, use `<data_dir>/conda/envs/<name>`.
    # - Else if session already runs in a writable isolated env under `<data_dir>/conda/envs/`, reuse it.
    # - Else create/reuse `task-<session8>` under `<data_dir>/conda/envs/` so `base` and shared
    #   `python`/`r` templates stay untouched!
    envs_root = managed_conda_envs_dir(data_dir)
    envs_root.mkdir(parents=True, exist_ok=True)
    envs_root_resolved = envs_root.resolve(strict=False)
    current_prefix = (
        _safe_prefix_under(envs_root_resolved, current_env)
        if current_env and current_env not in _PROTECTED_ENV_NAMES
        else None
    )
    if name and name.strip() and name.strip() not in _PROTECTED_ENV_NAMES and name.strip() != "analysis":
        target_name = sanitize_env_name(name, session_id=session_id)
    elif current_prefix is not None and current_prefix.is_dir():
        target_name = current_env  # type: ignore[assignment]
    else:
        target_name = sanitize_env_name(None, session_id=session_id)

    prefix = _safe_prefix_under(envs_root_resolved, target_name)
    if prefix is None:
        msg = f"unsafe Conda environment name: {target_name!r}"
        return {"ok": False, "installed": [], "failed": [{"name": "validation", "error": msg}], "error": msg}
    ch_args: list[str] = []
    for ch in (channels or ["conda-forge", "bioconda"]):
        ch_clean = str(ch or "").strip()
        if ch_clean and _SAFE_ENV_NAME.fullmatch(ch_clean):
            ch_args.extend(["-c", ch_clean])

    sub_env = _conda_subprocess_env(data_dir)
    created = built = False
    created_by_call = False
    logs: list[str] = []

    def _remove_if_created() -> None:
        if not created_by_call:
            return
        try:
            resolved_prefix = prefix.resolve(strict=False)
            resolved_prefix.relative_to(envs_root_resolved)
        except ValueError:
            return
        if resolved_prefix != envs_root_resolved:
            shutil.rmtree(resolved_prefix, ignore_errors=True)

    try:
        if not (prefix / "conda-meta").is_dir():
            created = True
            created_by_call = not prefix.exists() and not prefix.is_symlink()
            base_specs = [f"python={python_version}", "pip"]
            if not use_pip:
                base_specs.extend(clean_pkgs)
            cmd = [exe, "create", "-y", "-p", str(prefix), *ch_args, *base_specs]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=sub_env)
            logs.append((proc.stdout or "") + (proc.stderr or ""))
            built = proc.returncode == 0
            if not built:
                _remove_if_created()
                if not use_pip:
                    # Retry creating base Python+pip via Conda and installing requested packages via pip inside prefix
                    created_by_call = created_by_call or (not prefix.exists() and not prefix.is_symlink())
                    cmd_py = [exe, "create", "-y", "-p", str(prefix), "-c", "conda-forge", f"python={python_version}", "pip"]
                    proc_py = subprocess.run(cmd_py, capture_output=True, text=True, timeout=timeout, env=sub_env)
                    logs.append((proc_py.stdout or "") + (proc_py.stderr or ""))
                    if proc_py.returncode != 0:
                        _remove_if_created()
                        tail = "\n".join(logs)[-2000:]
                        return {
                            "ok": False,
                            "name": target_name,
                            "env_root": str(prefix),
                            "isolated": True,
                            "installed": [],
                            "failed": [{"name": ", ".join(clean_pkgs), "error": tail[-600:]}],
                            "log": tail,
                        }
                    built = use_pip = True
                else:
                    tail = "\n".join(logs)[-2000:]
                    return {
                        "ok": False,
                        "name": target_name,
                        "env_root": str(prefix),
                        "isolated": True,
                        "installed": [],
                        "failed": [{"name": ", ".join(clean_pkgs), "error": tail[-600:]}],
                        "log": tail,
                    }
        elif not use_pip:
            cmd = [exe, "install", "-y", "-p", str(prefix), *ch_args, *clean_pkgs]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=sub_env)
            logs.append((proc.stdout or "") + (proc.stderr or ""))
            if proc.returncode != 0:
                # Package may be PyPI-only; fall back to pip INSIDE the isolated Conda prefix!
                use_pip = True

        if use_pip:
            ok_pip, pip_log = _pip_in_prefix(prefix, clean_pkgs, upgrade=upgrade, timeout=timeout, data_dir=data_dir)
            logs.append(pip_log)
            if not ok_pip:
                tail = "\n".join(logs)[-2000:]
                return {
                    "ok": False,
                    "name": target_name,
                    "env_root": str(prefix),
                    "isolated": True,
                    "installed": [],
                    "failed": [{"name": ", ".join(clean_pkgs), "error": tail[-600:]}],
                    "log": tail,
                }
    except subprocess.TimeoutExpired:
        # conda-meta is written first, so the next call would take the rest of
        # an interrupted creation for a finished environment.
        if created and not built:
            _remove_if_created()
        return {
            "ok": False,
            "name": target_name,
            "env_root": str(prefix),
            "isolated": True,
            "installed": [],
            "failed": [{"name": ", ".join(clean_pkgs), "error": f"conda install timed out after {timeout}s"}],
            "log": f"conda install timed out after {timeout}s",
        }

    from openai4s.kernel import environments as envmod

    envmod.invalidate_cache()
    tail = "\n".join(logs)[-4000:]
    return {
        "ok": True,
        "name": target_name,
        "env_root": str(prefix),
        "conda_flavor": flavor,
        "created": created,
        "isolated": True,
        "installed": clean_pkgs,
        "failed": [],
        "log": tail,
    }


def list_hot_packages(
    workspace: Path | str,
    *,
    language: str = "python",
) -> dict[str, Any]:
    """List packages installed in a workspace's zero-restart hot overlay."""
    lang = str(language or "python").strip().lower()
    if lang not in {"python", "r"}:
        raise ValueError("language must be 'python' or 'r'")
    ws = Path(workspace).resolve()
    rel = ".osd_pylibs" if lang == "python" else ".osd_rlibs"
    overlay = ws / rel
    if not overlay.is_dir():
        return {"ok": True, "language": lang, "overlay_dir": str(overlay), "packages": []}
    if lang == "python":
        names = sorted(
            {
                entry.name.removesuffix(".dist-info").split("-", 1)[0]
                for entry in overlay.iterdir()
                if entry.name.endswith(".dist-info")
            }
        )
        if not names:
            names = sorted(
                entry.name
                for entry in overlay.iterdir()
                if not entry.name.startswith((".", "__"))
            )
    else:
        names = sorted(
            entry.name
            for entry in overlay.iterdir()
            if entry.is_dir() and not entry.name.startswith(".")
        )
    return {"ok": True, "language": lang, "overlay_dir": str(overlay), "packages": names}


def _merge_tree(staging: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for item in staging.iterdir():
        dest = target / item.name
        if item.is_dir():
            if dest.exists() and not dest.is_dir():
                dest.unlink()
            shutil.copytree(item, dest, dirs_exist_ok=True)
        else:
            shutil.copy2(item, dest)


def _r_package_name(spec: str) -> str:
    """The library directory name an R package spec will produce.

    `install.packages` takes bare names; version suffixes are not part of
    CRAN's API, so anything after the first non-name character is ignored
    for the existence check only -- the spec is passed through unchanged.
    """
    match = re.match(r"^[A-Za-z][A-Za-z0-9._]*", str(spec or ""))
    return match.group(0) if match else str(spec or "")


def _missing_r_packages(staging: Path, specs: list[str]) -> list[str]:
    """`Rscript -e install.packages(...)` exits 0 even when a package fails.

    R reports a failed dependency as a message and still returns success, so
    the exit status alone cannot be trusted the way pip's can. Each requested
    package must have left a library directory with a DESCRIPTION file.
    """
    missing: list[str] = []
    for spec in specs:
        name = _r_package_name(spec)
        if not name:
            continue
        if not (staging / name / "DESCRIPTION").is_file():
            missing.append(name)
    return missing


def install_hot_overlay(
    workspace: Path | str,
    packages: list[str],
    *,
    language: str = "python",
    python_exe: str | None = None,
    r_exe: str | None = None,
    data_dir: Path | str | None = None,
    timeout: int = 1200,
) -> dict[str, Any]:
    """Install Python or R packages into a workspace-local overlay without restart."""
    lang = str(language or "python").strip().lower()
    if lang not in {"python", "r"}:
        raise ValueError("language must be 'python' or 'r'")
    clean_pkgs = validate_packages(packages)
    ws = Path(workspace).resolve()
    ws.mkdir(parents=True, exist_ok=True)
    rel = ".osd_pylibs" if lang == "python" else ".osd_rlibs"
    overlay = ws / rel
    staging = ws / f"{rel}.staging.{uuid.uuid4().hex[:10]}"
    staging.mkdir(parents=True, exist_ok=True)

    try:
        sub_env = _conda_subprocess_env(data_dir)
        if lang == "python":
            exe = str(python_exe or sys.executable)
            cmd = [
                exe,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-input",
                "--upgrade",
                "--target",
                str(staging),
                *clean_pkgs,
            ]
        else:
            exe = str(r_exe or shutil.which("Rscript") or "")
            if not exe:
                return {
                    "ok": False,
                    "mode": "hot",
                    "language": lang,
                    "overlay_dir": str(overlay),
                    "installed": [],
                    "failed": [{"name": ", ".join(clean_pkgs), "error": "Rscript not found"}],
                    "log": "Rscript executable is unavailable",
                }
            quoted = ", ".join(repr(pkg) for pkg in clean_pkgs)
            r_expr = (
                f"install.packages(c({quoted}), lib={repr(str(staging))}, "
                "repos=getOption('repos', c(CRAN='https://cloud.r-project.org')))"
            )
            cmd = [exe, "-e", r_expr]

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=sub_env,
        )
        log = ((proc.stdout or "") + (proc.stderr or ""))[-4000:]
        if proc.returncode != 0:
            return {
                "ok": False,
                "mode": "hot",
                "language": lang,
                "overlay_dir": str(overlay),
                "installed": [],
                "failed": [{"name": ", ".join(clean_pkgs), "error": log[-600:]}],
                "log": log,
            }
        if lang == "r":
            missing = _missing_r_packages(staging, clean_pkgs)
            if missing and len(missing) == len(clean_pkgs):
                return {
                    "ok": False,
                    "mode": "hot",
                    "language": lang,
                    "overlay_dir": str(overlay),
                    "installed": [],
                    "failed": [
                        {
                            "name": ", ".join(missing),
                            "error": "R reported success but no package library was written",
                        }
                    ],
                    "log": log,
                }
            if missing:
                # Partial success is reported as such rather than as a
                # clean install, so the caller does not try to import a
                # name that never landed.
                _merge_tree(staging, overlay)
                return {
                    "ok": False,
                    "mode": "hot",
                    "language": lang,
                    "overlay_dir": str(overlay),
                    "installed": [name for name in clean_pkgs if name not in missing],
                    "failed": [
                        {"name": name, "error": "package library not written"}
                        for name in missing
                    ],
                    "log": log,
                }

        _merge_tree(staging, overlay)
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "mode": "hot",
            "language": lang,
            "overlay_dir": str(overlay),
            "installed": [],
            "failed": [
                {"name": ", ".join(clean_pkgs), "error": f"hot install timed out after {timeout}s"}
            ],
            "log": f"hot install timed out after {timeout}s",
        }
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    return {
        "ok": True,
        "mode": "hot",
        "language": lang,
        "overlay_dir": str(overlay),
        "overlay_rel": rel,
        "isolated": False,
        "restarted": False,
        "installed": clean_pkgs,
        "failed": [],
        "log": log,
    }
