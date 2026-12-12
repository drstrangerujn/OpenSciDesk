"""The suite-wide guard that keeps the suite out of the developer's real data dir.

``conftest.py`` redirects ``OPENAI4S_DATA_DIR`` per test, but anything resolved
before that redirect -- a module-scoped fixture, a cache it filled -- keeps the
real ``~/.openai4s``. The guard refuses a Store or a data-dir creation there
outright and records it, so the test fails even when the code under test
swallows the refusal. These tests
point the guard at a stand-in under ``tmp_path``; a broken guard must never be
able to prove itself against the real directory.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

from openai4s.store import Store, get_store


@pytest.fixture
def stand_in_real_dir(real_data_dir_guard, tmp_path, monkeypatch) -> Path:
    root = (tmp_path / "home" / ".openai4s").resolve()
    monkeypatch.setattr(real_data_dir_guard, "roots", (root,))
    return root


def test_the_guard_covers_this_machines_default_data_dir(real_data_dir_guard) -> None:
    assert (Path.home() / ".openai4s").resolve() in real_data_dir_guard.roots
    assert (Path.home() / ".openscidesk").resolve() in real_data_dir_guard.roots


@pytest.mark.parametrize("workers", [0, 2])
@pytest.mark.parametrize("startup", ["clean", "inherited", "nested"])
def test_the_guard_captures_and_refuses_exported_data_dirs(
    tmp_path: Path, workers: int, startup: str
) -> None:
    fake_home = (tmp_path / "home").resolve()
    fake_home.mkdir()
    exported_o4s = (tmp_path / "exported-o4s").resolve()
    exported_osd = (tmp_path / "exported-osd").resolve()
    inherited_root = (tmp_path / "inherited").resolve()
    previous_floor = (tmp_path / "previous-suite-floor").resolve()
    roots = [fake_home / ".openai4s", fake_home / ".openscidesk", exported_osd]
    if startup != "clean":
        roots.append(inherited_root)
    if startup != "nested":
        roots.append(exported_o4s)
    writable = [str(previous_floor)] if startup == "nested" else []

    probe = tmp_path / "test_osd_guard_probe.py"
    probe.write_text(
        dedent(f"""\
            import os
            from pathlib import Path
            from tempfile import TemporaryDirectory

            import pytest

            from openai4s.config import Config
            from openai4s.store import Store

            ROOTS = {{Path(root) for root in {list(map(str, roots))!r}}}
            COLLECTION_DIR = Path(os.environ['OPENAI4S_DATA_DIR'])
            CONTROLLER_FLOOR = os.environ.get('_OPENAI4S_TEST_SUITE_FLOOR')
            assert 'OPENSCIDESK_DATA_DIR' not in os.environ

            def test_probe(real_data_dir_guard, tmp_path):
                assert set(real_data_dir_guard.roots) == ROOTS
                for root in ROOTS:
                    with pytest.raises(RuntimeError, match='real data dir'):
                        Store(root / 'openai4s.db')
                    with pytest.raises(RuntimeError, match='real data dir'):
                        Config(data_dir=root).ensure_dirs()
                    assert not root.exists()
                assert len(real_data_dir_guard.drain()) == 2 * len(ROOTS)

                Store(tmp_path / 'openai4s.db').close()
                assert CONTROLLER_FLOOR is not None
                scratch_dirs = {{COLLECTION_DIR, Path(CONTROLLER_FLOOR)}}
                scratch_dirs.update(map(Path, {writable!r}))
                for scratch in scratch_dirs:
                    with TemporaryDirectory(dir=scratch) as db_dir:
                        Store(Path(db_dir) / 'openai4s.db').close()
                assert real_data_dir_guard.drain() == []
            """),
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["HOME"] = str(fake_home)
    env["OPENAI4S_DATA_DIR"] = str(exported_o4s)
    env["OPENSCIDESK_DATA_DIR"] = str(exported_osd)
    env.pop("_OPENAI4S_TEST_REAL_DATA_DIRS", None)
    env.pop("_OPENAI4S_TEST_SUITE_FLOOR", None)
    env.pop("PYTEST_XDIST_WORKER", None)
    if startup != "clean":
        env["_OPENAI4S_TEST_REAL_DATA_DIRS"] = json.dumps([str(inherited_root)])
    if startup == "nested":
        previous_floor.mkdir()
        env["OPENAI4S_DATA_DIR"] = str(previous_floor)
        env["_OPENAI4S_TEST_SUITE_FLOOR"] = str(previous_floor)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent)
    env.pop("OPENAI4S_CAPTURE_SCHEMAS", None)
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
    real_data_dir_guard, stand_in_real_dir: Path, monkeypatch
) -> None:
    with pytest.raises(RuntimeError, match="real data dir"):
        Store(stand_in_real_dir / "openai4s.db")
    with pytest.raises(RuntimeError, match="real data dir"):
        get_store(stand_in_real_dir / "nested" / "openai4s.db")
    # Relative paths resolve against the cwd, as sqlite would open them.
    stand_in_real_dir.parent.mkdir(parents=True)
    monkeypatch.chdir(stand_in_real_dir.parent)
    with pytest.raises(RuntimeError, match="real data dir"):
        Store(Path(".openai4s") / "openai4s.db")

    # Refused before the schema preflight, the mkdir, or the connect.
    assert not stand_in_real_dir.exists()
    touched = real_data_dir_guard.drain()
    assert len(touched) == 3
    assert all(str(stand_in_real_dir) in entry for entry in touched)


def test_creating_the_data_dir_there_is_refused(
    real_data_dir_guard, stand_in_real_dir: Path, monkeypatch
) -> None:
    """``get_config()`` creates and hardens its data dir; that is a write too.

    Five Skill fixtures called it at module scope for ``skills_dir`` alone,
    before the per-test redirect, and so ran ``mkdir``/``chmod`` on the real
    ``~/.openai4s`` and its subdirectories.
    """

    from openai4s.config import Config, get_config

    with pytest.raises(RuntimeError, match="real data dir"):
        Config(data_dir=stand_in_real_dir).ensure_dirs()
    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(stand_in_real_dir))
    with pytest.raises(RuntimeError, match="real data dir"):
        get_config()
    # What those fixtures needed, without touching the directory at all.
    assert get_config(initialize_dirs=False).data_dir == stand_in_real_dir

    assert not stand_in_real_dir.exists()
    assert len(real_data_dir_guard.drain()) == 2


def test_a_swallowed_refusal_is_still_recorded(
    real_data_dir_guard, stand_in_real_dir: Path
) -> None:
    try:
        get_store(stand_in_real_dir / "openai4s.db")
    except Exception:  # what the eval's run_system does with every error
        pass
    touched = real_data_dir_guard.drain()
    assert len(touched) == 1
    # The record names the caller, since no traceback reached the test.
    assert __file__ in touched[0]


def test_stores_elsewhere_open_normally(
    real_data_dir_guard, stand_in_real_dir: Path, tmp_path: Path
) -> None:
    Store(tmp_path / "elsewhere" / "openai4s.db").close()
    # A name that merely shares the protected root's prefix is not under it.
    sibling = stand_in_real_dir.with_name(".openai4s-other")
    Store(sibling / "openai4s.db").close()
    assert real_data_dir_guard.drain() == []


@pytest.mark.parametrize("scope", ["module", "session"])
@pytest.mark.parametrize("workers", [0, 2])
def test_a_swallowed_refusal_in_the_last_fixture_teardown_fails_pytest(
    tmp_path: Path, scope: str, workers: int
) -> None:
    probe = tmp_path / "test_late_refusal.py"
    probe.write_text(
        "import pytest\n"
        "from openai4s.store import Store\n\n"
        f"@pytest.fixture(scope={scope!r}, autouse=True)\n"
        "def late(real_data_dir_guard, tmp_path_factory):\n"
        "    root = tmp_path_factory.mktemp('fake-real') / 'data'\n"
        "    real_data_dir_guard.roots = (root,)\n"
        "    yield\n"
        "    try:\n"
        "        Store(root / 'openai4s.db')\n"
        "    except RuntimeError:\n"
        "        pass\n"
        "    assert not root.exists()\n\n"
        "def test_pass():\n"
        "    pass\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    # Load the real suite fixtures without collecting any other test module.
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent)
    # A nested run must not publish over the outer schema capture's shares or
    # inherit the outer controller's serialized data-dir roots.
    env.pop("OPENAI4S_CAPTURE_SCHEMAS", None)
    env.pop("_OPENAI4S_TEST_REAL_DATA_DIRS", None)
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
            "addopts=",  # Keep the summary when TMPDIR is inside the repo.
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
