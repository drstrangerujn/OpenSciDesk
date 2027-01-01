"""Pytest fixtures and isolation guards for the zero-legacy OpenSciDesk v1.0 test suite."""

from __future__ import annotations

import atexit
import functools
import json
import os
import re
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

# Scrub leaked provider credentials and OpenSciDesk runtime env overrides before
# collection so developer exports never alter offline test behavior.
_PROVIDER_KEY_ENVS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GEMINI_BASE_URL",
    "DEEPSEEK_API_KEY",
    "NVIDIA_API_KEY",
    "OPENSCIDESK_API_KEY",
    "YDC_API_KEY",
    "GITHUB_RUN_ID",
)
_OSD_LEAK_RE = re.compile(r"^OPENSCIDESK_(?!TEST_)[A-Z0-9_]+$")
_LEGACY_LEAK_RE = re.compile(r"^OPENAI4S_[A-Z0-9_]+$")

_REAL_DATA_DIRS_ENV = "_OPENSCIDESK_TEST_REAL_DATA_DIRS"
_SUITE_FLOOR_ENV = "_OPENSCIDESK_TEST_SUITE_FLOOR"
_IS_XDIST_WORKER = bool(os.environ.get("PYTEST_XDIST_WORKER"))


def _real_data_dirs() -> tuple[Path, ...]:
    """Resolve protected roots before redirecting the suite to scratch space."""
    roots: list[Path] = []
    inherited = os.environ.get(_REAL_DATA_DIRS_ENV)
    if inherited:
        for item in json.loads(inherited):
            if item:
                roots.append(Path(item).expanduser())
    if not _IS_XDIST_WORKER:
        floor = os.environ.get(_SUITE_FLOOR_ENV)
        floor_path = Path(floor).expanduser().resolve() if floor else None
        for var in ("OPENSCIDESK_DATA_DIR", "OPENAI4S_DATA_DIR"):
            exported = os.environ.get(var)
            if exported:
                path = Path(exported).expanduser().resolve()
                if path != floor_path:
                    roots.append(path)
    try:
        home = Path.home()
    except RuntimeError:
        pass
    else:
        roots.append(home / ".openscidesk")
        roots.append(home / ".openai4s")
    return tuple(dict.fromkeys(root.resolve() for root in roots))


class RealDataDirError(RuntimeError):
    """A test tried to open or lock under the developer's real data dir."""


class _RealDataDirGuard:
    """Refuse, and remember, every StoreDB or DataDirLock under a real data dir."""

    def __init__(self, roots: tuple[Path, ...]) -> None:
        self.roots = roots
        self.violations: list[str] = []

    def covers(self, path: str | os.PathLike[str]) -> bool:
        target = Path(os.fspath(path)).expanduser().resolve()
        return any(target == root or root in target.parents for root in self.roots)

    def check(self, path: str | os.PathLike[str], action: str) -> None:
        if not self.covers(path):
            return
        message = (
            f"refused to {action} {path} under the developer's real data dir "
            f"({', '.join(map(str, self.roots))}); something resolved its data "
            "dir before isolated_openscidesk_home redirected it."
        )
        stack = "".join(traceback.format_stack(limit=12)[:-2])
        self.violations.append(f"{message}\n{stack}")
        raise RealDataDirError(message)

    def drain(self) -> list[str]:
        drained, self.violations = self.violations, []
        return drained


_REAL_DATA_DIR_GUARD = _RealDataDirGuard(_real_data_dirs())
if not _IS_XDIST_WORKER:
    os.environ[_REAL_DATA_DIRS_ENV] = json.dumps(
        [str(root) for root in _REAL_DATA_DIR_GUARD.roots]
    )

# Scrub leaked env vars AFTER capturing the developer's real exported data dirs.
for _var in _PROVIDER_KEY_ENVS:
    os.environ.pop(_var, None)
for _var in [n for n in list(os.environ) if _OSD_LEAK_RE.match(n) or _LEGACY_LEAK_RE.match(n)]:
    os.environ.pop(_var, None)

_SUITE_DATA_DIR = tempfile.mkdtemp(prefix="openscidesk-suite-data-")
os.environ["OPENSCIDESK_DATA_DIR"] = _SUITE_DATA_DIR
if not _IS_XDIST_WORKER:
    os.environ[_SUITE_FLOOR_ENV] = _SUITE_DATA_DIR
atexit.register(shutil.rmtree, _SUITE_DATA_DIR, ignore_errors=True)


def _fail_on_real_data_dir_violations() -> None:
    touched = _REAL_DATA_DIR_GUARD.drain()
    if touched:
        pytest.fail(
            "test code attempted to access the developer's real data dir:\n\n"
            + "\n".join(touched),
            pytrace=False,
        )


@pytest.fixture(scope="session", autouse=True)
def real_data_dir_guard():
    """Install the guard on ``StoreDB.__init__`` and ``DataDirLock.__init__``."""
    from openscidesk.store import db as store_db_mod

    original_store_init = store_db_mod.StoreDB.__init__
    original_lock_init = store_db_mod.DataDirLock.__init__

    @functools.wraps(original_store_init)
    def guarded_store_init(self, path, *args, **kwargs):
        _REAL_DATA_DIR_GUARD.check(path, "open a StoreDB at")
        original_store_init(self, path, *args, **kwargs)

    @functools.wraps(original_lock_init)
    def guarded_lock_init(self, data_dir, *args, **kwargs):
        _REAL_DATA_DIR_GUARD.check(data_dir, "lock the data dir")
        original_lock_init(self, data_dir, *args, **kwargs)

    store_db_mod.StoreDB.__init__ = guarded_store_init  # type: ignore[method-assign]
    store_db_mod.DataDirLock.__init__ = guarded_lock_init  # type: ignore[method-assign]
    try:
        yield _REAL_DATA_DIR_GUARD
    finally:
        store_db_mod.StoreDB.__init__ = original_store_init  # type: ignore[method-assign]
        store_db_mod.DataDirLock.__init__ = original_lock_init  # type: ignore[method-assign]
        _fail_on_real_data_dir_violations()


@pytest.fixture(autouse=True)
def isolated_openscidesk_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate ``OPENSCIDESK_DATA_DIR`` and scrub provider/runtime env leaks per test."""
    for name in _PROVIDER_KEY_ENVS:
        monkeypatch.delenv(name, raising=False)
    for name in [n for n in list(os.environ) if _OSD_LEAK_RE.match(n) or _LEGACY_LEAK_RE.match(n)]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENSCIDESK_DATA_DIR", str(tmp_path / "openscidesk-data"))
    yield
    _fail_on_real_data_dir_violations()
