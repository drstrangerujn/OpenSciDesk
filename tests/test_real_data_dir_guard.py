"""The suite-wide guard that keeps tests out of the developer's real data dir.

``conftest.py`` redirects ``OPENSCIDESK_DATA_DIR`` per test, and installs a
session-scoped guard on ``openscidesk.store.db.StoreDB`` and
``openscidesk.store.db.DataDirLock`` so anything resolved before the per-test
redirect cannot open or lock the real ``~/.openscidesk`` or ``~/.openai4s``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

from openscidesk.store.db import DEFAULT_DB_FILENAME, DataDirLock, StoreDB


@pytest.fixture
def stand_in_real_dir(real_data_dir_guard, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = (tmp_path / "home" / ".openscidesk").resolve()
    monkeypatch.setattr(real_data_dir_guard, "roots", (root,))
    return root


def test_the_guard_covers_this_machines_default_data_dir(real_data_dir_guard) -> None:
    assert (Path.home() / ".openscidesk").resolve() in real_data_dir_guard.roots
    assert (Path.home() / ".openai4s").resolve() in real_data_dir_guard.roots


@pytest.mark.parametrize(
    ("workers", "startup"),
    [(0, "clean"), (0, "inherited"), (0, "nested"), (2, "nested")],
)
def test_the_guard_captures_and_refuses_exported_data_dirs(
    tmp_path: Path, workers: int, startup: str
) -> None:
    fake_home = (tmp_path / "home").resolve()
    fake_home.mkdir()
    exported_osd = (tmp_path / "exported-osd").resolve()
    exported_o4s = (tmp_path / "exported-o4s").resolve()
    inherited_root = (tmp_path / "inherited").resolve()
    previous_floor = (tmp_path / "previous-suite-floor").resolve()
    roots = [fake_home / ".openscidesk", fake_home / ".openai4s", exported_o4s]
    if startup != "clean":
        roots.append(inherited_root)
    if startup != "nested":
        roots.append(exported_osd)
    writable = [str(previous_floor)] if startup == "nested" else []

    probe = tmp_path / "test_osd_guard_probe.py"
    probe.write_text(
        dedent(f"""\
            import os
            from pathlib import Path
            from tempfile import TemporaryDirectory

            import pytest

            from openscidesk.store.db import DEFAULT_DB_FILENAME, DataDirLock, StoreDB

            ROOTS = {{Path(root) for root in {list(map(str, roots))!r}}}
            COLLECTION_DIR = Path(os.environ['OPENSCIDESK_DATA_DIR'])
            CONTROLLER_FLOOR = os.environ.get('_OPENSCIDESK_TEST_SUITE_FLOOR')
            assert 'OPENAI4S_DATA_DIR' not in os.environ

            def test_probe(real_data_dir_guard, tmp_path):
                assert set(real_data_dir_guard.roots) == ROOTS
                for root in ROOTS:
                    with pytest.raises(RuntimeError, match='real data dir'):
                        StoreDB(root / DEFAULT_DB_FILENAME)
                    with pytest.raises(RuntimeError, match='real data dir'):
                        DataDirLock(root)
                    assert not root.exists()
                assert len(real_data_dir_guard.drain()) == 2 * len(ROOTS)

                StoreDB(tmp_path / DEFAULT_DB_FILENAME).close()
                assert CONTROLLER_FLOOR is not None
                scratch_dirs = {{COLLECTION_DIR, Path(CONTROLLER_FLOOR)}}
                scratch_dirs.update(map(Path, {writable!r}))
                for scratch in scratch_dirs:
                    with TemporaryDirectory(dir=scratch) as db_dir:
                        StoreDB(Path(db_dir) / DEFAULT_DB_FILENAME).close()
                assert real_data_dir_guard.drain() == []
            """),
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["HOME"] = str(fake_home)
    env["OPENSCIDESK_DATA_DIR"] = str(exported_osd)
    env["OPENAI4S_DATA_DIR"] = str(exported_o4s)
    env.pop("_OPENSCIDESK_TEST_REAL_DATA_DIRS", None)
    env.pop("_OPENSCIDESK_TEST_SUITE_FLOOR", None)
    env.pop("PYTEST_XDIST_WORKER", None)
    if startup != "clean":
        env["_OPENSCIDESK_TEST_REAL_DATA_DIRS"] = json.dumps([str(inherited_root)])
    if startup == "nested":
        previous_floor.mkdir()
        env["OPENSCIDESK_DATA_DIR"] = str(previous_floor)
        env["_OPENSCIDESK_TEST_SUITE_FLOOR"] = str(previous_floor)
    repo_root = Path(__file__).resolve().parents[1]
    env["PYTHONPATH"] = f"{Path(__file__).resolve().parent}{os.pathsep}{repo_root}"
    env.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "conftest",
            "-o",
            "addopts=",
            "-q",
            "-n",
            str(workers),
            "--dist=each",
            str(probe),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert all(not root.exists() for root in roots)


def test_a_store_there_is_refused_before_it_touches_disk(
    real_data_dir_guard, stand_in_real_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(RuntimeError, match="real data dir"):
        StoreDB(stand_in_real_dir / DEFAULT_DB_FILENAME)
    with pytest.raises(RuntimeError, match="real data dir"):
        StoreDB(stand_in_real_dir / "nested" / DEFAULT_DB_FILENAME)
    stand_in_real_dir.parent.mkdir(parents=True)
    monkeypatch.chdir(stand_in_real_dir.parent)
    with pytest.raises(RuntimeError, match="real data dir"):
        StoreDB(Path(".openscidesk") / DEFAULT_DB_FILENAME)

    assert not stand_in_real_dir.exists()
    touched = real_data_dir_guard.drain()
    assert len(touched) == 3
    assert all(str(stand_in_real_dir) in entry for entry in touched)


def test_locking_the_data_dir_there_is_refused(
    real_data_dir_guard, stand_in_real_dir: Path
) -> None:
    with pytest.raises(RuntimeError, match="real data dir"):
        DataDirLock(stand_in_real_dir)
    with pytest.raises(RuntimeError, match="real data dir"):
        DataDirLock(stand_in_real_dir / "v1")

    assert not stand_in_real_dir.exists()
    assert len(real_data_dir_guard.drain()) == 2


def test_a_swallowed_refusal_is_still_recorded(
    real_data_dir_guard, stand_in_real_dir: Path
) -> None:
    try:
        StoreDB(stand_in_real_dir / DEFAULT_DB_FILENAME)
    except Exception:
        pass
    touched = real_data_dir_guard.drain()
    assert len(touched) == 1
    assert __file__ in touched[0]


def test_stores_elsewhere_open_normally(
    real_data_dir_guard, stand_in_real_dir: Path, tmp_path: Path
) -> None:
    StoreDB(tmp_path / "elsewhere" / DEFAULT_DB_FILENAME).close()
    sibling = stand_in_real_dir.with_name(".openscidesk-other")
    StoreDB(sibling / DEFAULT_DB_FILENAME).close()
    with DataDirLock(tmp_path / "lock-elsewhere"):
        pass
    assert real_data_dir_guard.drain() == []


@pytest.mark.parametrize(
    ("scope", "workers"),
    [("module", 0), ("session", 0), ("session", 2)],
)
def test_a_swallowed_refusal_in_the_last_fixture_teardown_fails_pytest(
    tmp_path: Path, scope: str, workers: int
) -> None:
    probe = tmp_path / "test_late_refusal.py"
    probe.write_text(
        "import pytest\n"
        "from openscidesk.store.db import DEFAULT_DB_FILENAME, StoreDB\n\n"
        f"@pytest.fixture(scope={scope!r}, autouse=True)\n"
        "def late(real_data_dir_guard, tmp_path_factory):\n"
        "    root = tmp_path_factory.mktemp('fake-real') / 'data'\n"
        "    real_data_dir_guard.roots = (root,)\n"
        "    yield\n"
        "    try:\n"
        "        StoreDB(root / DEFAULT_DB_FILENAME)\n"
        "    except RuntimeError:\n"
        "        pass\n"
        "    assert not root.exists()\n\n"
        "def test_pass():\n"
        "    pass\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    repo_root = Path(__file__).resolve().parents[1]
    env["PYTHONPATH"] = f"{Path(__file__).resolve().parent}{os.pathsep}{repo_root}"
    env.pop("_OPENSCIDESK_TEST_REAL_DATA_DIRS", None)
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_XDIST_WORKER", None)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "conftest",
            "-o",
            "addopts=",
            "-q",
            "-n",
            str(workers),
            str(probe),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "real data dir" in output
    assert "1 passed, 1 error" in output
