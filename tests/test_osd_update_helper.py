"""Exercise a local release transition and failed-health rollback."""
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location("local_update", Path(__file__).parents[1] / "scripts/openscidesk_local_update.py")
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)


def command(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def release(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    command(repo, "init", "--quiet")
    command(repo, "config", "user.email", "fixture@example.test")
    command(repo, "config", "user.name", "Fixture")
    (repo / "openscidesk").mkdir()
    version = repo / "openscidesk/__init__.py"
    version.write_text('__version__ = "0.0.1"\n')
    (repo / "pyproject.toml").write_text('[project]\ndependencies = []\n')
    command(repo, "add", ".")
    command(repo, "commit", "-qm", "first")
    old = command(repo, "rev-parse", "HEAD")
    version.write_text('__version__ = "0.0.2"\n')
    command(repo, "commit", "-qam", "second")
    commit = command(repo, "rev-parse", "HEAD")
    command(repo, "tag", "openscidesk-v0.0.2")
    source = tmp_path / "source.git"
    subprocess.run(["git", "clone", "--bare", str(repo), str(source)], check=True, capture_output=True)
    command(repo, "reset", "--hard", old)
    data = tmp_path / "data"
    data.mkdir()
    updater = helper.Updater({"source_repo": str(source), "install_repo": str(repo), "data_dir": str(data), "unit": "openscidesk.service", "health_url": "http://127.0.0.1:8000/osd/health"})
    actions = []
    updater.service = actions.append
    updater.healthy = lambda version: True
    request = updater.folder / "product-request.json"
    request.write_text(json.dumps({"version": "0.0.2", "commit": commit}))
    request.chmod(0o600)
    return updater, old, commit, actions


def test_applies_local_tagged_release(release):
    updater, old, commit, actions = release
    assert updater.run() == 0
    assert command(updater.repo, "rev-parse", "HEAD") == commit
    assert actions == ["stop", "start"]
    result = json.loads((updater.folder / "product-result.json").read_text())
    assert result == {"status": "updated", "version": "0.0.2", "code": "updated"}
    assert not (updater.folder / "product-request.json").exists()


def test_health_failure_restores_prior_release(release):
    updater, old, commit, actions = release
    updater.healthy = lambda version: version == "0.0.1"
    assert updater.run() == 1
    assert command(updater.repo, "rev-parse", "HEAD") == old
    assert actions == ["stop", "start", "stop", "start"]
    assert json.loads((updater.folder / "product-result.json").read_text())["code"] == "health_failed"


def test_dirty_checkout_stays_running(release):
    updater, old, commit, actions = release
    (updater.repo / "user-file").write_text("keep")
    assert updater.run() == 1
    assert not actions
    assert (updater.repo / "user-file").read_text() == "keep"


def test_mismatched_tag_is_rejected(release):
    updater, old, commit, actions = release
    path = updater.folder / "product-request.json"
    path.write_text(json.dumps({"version": "0.0.2", "commit": old}))
    assert updater.run() == 1
    assert not actions
    assert command(updater.repo, "rev-parse", "HEAD") == old


def test_dependency_update_requires_manual_install(release):
    updater, old, commit, actions = release
    command(updater.repo, "reset", "--hard", commit)
    (updater.repo / "pyproject.toml").write_text('[project]\ndependencies = ["new-package"]\n')
    command(updater.repo, "add", ".")
    command(updater.repo, "commit", "-qm", "dependency")
    changed = command(updater.repo, "rev-parse", "HEAD")
    command(updater.repo, "tag", "-f", "openscidesk-v0.0.2")
    command(updater.repo, "push", "--force", str(updater.source), "refs/tags/openscidesk-v0.0.2")
    command(updater.repo, "reset", "--hard", old)
    (updater.folder / "product-request.json").write_text(json.dumps({"version": "0.0.2", "commit": changed}))
    assert updater.run() == 1
    assert not actions
    assert json.loads((updater.folder / "product-result.json").read_text())["code"] == "manual_update_required"


def test_schema_upgrade_health_failure_restores_database(release):
    import sqlite3

    updater, old, commit, actions = release
    database = updater.data / "openai4s.db"
    with sqlite3.connect(database) as conn:
        conn.execute("create table example (value text)")
        conn.execute("insert into example values ('before')")
    def healthy(version):
        if version == "0.0.2":
            with sqlite3.connect(database) as conn:
                conn.execute("alter table example add column extra text")
                conn.execute("update example set value='after'")
            return False
        return True
    updater.healthy = healthy
    assert updater.run() == 1
    assert command(updater.repo, "rev-parse", "HEAD") == old
    with sqlite3.connect(database) as conn:
        assert conn.execute("select * from example").fetchall() == [("before",)]
        assert len(conn.execute("pragma table_info(example)").fetchall()) == 1


def test_refusal_after_stop_restarts_daemon(release):
    updater, old, commit, actions = release
    count = 0
    def idle():
        nonlocal count
        count += 1
        if count == 2:
            raise helper.Refusal("active_work")
    updater.idle = idle
    assert updater.run() == 1
    assert actions == ["stop", "start"]


def test_v1_openscidesk_db_active_work_blocks_update_and_bearer_header(release):
    import sqlite3

    updater, old, commit, actions = release
    run_dir = updater.data / "run"
    run_dir.mkdir(mode=0o700)
    (run_dir / "server.json").write_text(json.dumps({"bearer": "tok-123"}), encoding="utf-8")
    assert updater._health_headers() == {"Authorization": "Bearer tok-123"}

    db_path = updater.data / "openscidesk.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE turn (id TEXT, status TEXT)")
        conn.execute("CREATE TABLE auto_run (id TEXT, state TEXT)")
        conn.execute("INSERT INTO turn VALUES ('t1', 'running')")
    assert updater.run() == 1
    assert not actions
    assert json.loads((updater.folder / "product-result.json").read_text())["code"] == "active_work"

    # Also refuses when only auto_run.state is active (column is `state`, not `status`).
    request = updater.folder / "product-request.json"
    request.write_text(json.dumps({"version": "0.0.2", "commit": commit}))
    request.chmod(0o600)
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM turn")
        conn.execute("INSERT INTO auto_run VALUES ('a1', 'running')")
    assert updater.run() == 1
    assert not actions
    assert json.loads((updater.folder / "product-result.json").read_text())["code"] == "active_work"
