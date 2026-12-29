"""One file whose name is not UTF-8 must not stop work on the other files."""

from __future__ import annotations

import http.client
import json
import os
import threading
import time
from dataclasses import replace

import pytest

from openai4s.server.artifacts import _capturable_paths
from openai4s.storage.snapshots import WorkspaceCAS

FILE = os.fsdecode(b"caf\xe9.csv")
FOLDER = os.fsdecode(b"donn\xe9es")


@pytest.fixture
def workspace(tmp_path):
    base = tmp_path / "workspace"
    base.mkdir()
    try:
        (base / FILE).write_text("a\n1\n")
        (base / FOLDER).mkdir()
    except OSError:
        pytest.skip("this filesystem accepts UTF-8 names only")
    (base / FOLDER / "inside.csv").write_text("a\n2\n")
    (base / "ok.csv").write_text("a\n3\n")
    (base / "données.csv").write_text("a\n4\n")
    return base


def test_other_files_are_still_found(workspace):
    found = {path.name for path in _capturable_paths(workspace)}
    assert found == {"ok.csv", "données.csv"}


def test_a_checkpoint_can_be_made_and_says_what_it_left_out(workspace, tmp_path):
    cas = WorkspaceCAS(tmp_path / "cas")
    tree = cas.capture(workspace)
    assert [entry["path"] for entry in tree["entries"]] == ["données.csv", "ok.csv"]
    assert tree["skipped"] == [
        {"path": "caf\\udce9.csv", "reason": "name_not_utf8"},
        {"path": "donn\\udce9es", "reason": "name_not_utf8"},
    ]
    assert cas.get_tree(tree["tree_id"]) == tree


def test_restoring_leaves_the_odd_file_alone(workspace, tmp_path):
    cas = WorkspaceCAS(tmp_path / "cas")
    first = cas.capture(workspace)["tree_id"]
    (workspace / "ok.csv").write_text("changed\n")
    second = cas.capture(workspace)["tree_id"]
    done = cas.restore(first, workspace, baseline_tree_id=second)
    assert done["applied"] is True
    assert (workspace / "ok.csv").read_text() == "a\n3\n"
    assert (workspace / FILE).read_text() == "a\n1\n"
    assert (workspace / FOLDER / "inside.csv").read_text() == "a\n2\n"


class _Gateway:
    """A real daemon on a loopback port, with its own empty data directory."""

    def __init__(self, tmp_path, monkeypatch):
        for key, value in {
            "OPENAI4S_DATA_DIR": str(tmp_path / "data"),
            "OPENAI4S_HOST": "127.0.0.1",
            "OPENAI4S_PORT": "0",
            "OPENAI4S_DEMO_SEED": "0",
            "OPENAI4S_ALLOW_NETWORK": "0",
            "OPENAI4S_SECRET_BACKEND": "file",
            "OPENAI4S_NOTEBOOK_REPL": "1",
            # Another test may have left this on; it needs the full science setup.
            "OPENAI4S_STAGE1_TRUSTED_DELIVERY": "0",
        }.items():
            monkeypatch.setenv(key, value)
        monkeypatch.delenv("OPENAI4S_TEAM_MODE", raising=False)
        from openai4s import config
        from openai4s.server import gateway, local_auth

        monkeypatch.setattr(config, "_CONFIG", None)  # a per-process cache
        cfg = replace(config.get_config(), port=0, host="127.0.0.1")
        self.httpd = gateway.build_app_server(cfg)
        self.port = self.httpd.server_port
        self.headers = {local_auth.TOKEN_HEADER: local_auth.load_or_mint(cfg.data_dir)}
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def raw(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            data = None if body is None else json.dumps(body).encode()
            conn.request(method, "/api/v1" + path, data, self.headers)
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    def call(self, method, path, body=None):
        status, payload = self.raw(method, path, body)
        return status, json.loads(payload)

    def session(self):
        """A project of its own with one session in it."""
        _, project = self.call("POST", "/projects", {"name": "P"})
        _, frame = self.call("POST", "/frames", {"project_id": project["project_id"]})
        return project["project_id"], frame["id"]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture()
def gateway(tmp_path, monkeypatch):
    server = _Gateway(tmp_path, monkeypatch)
    yield server
    server.close()


CELL = f"""
open({FILE!r}, "w").write("a\\n1\\n")
open("ok.csv", "w").write("a\\n2\\n")
"""


def test_a_cell_and_a_checkpoint_in_the_running_app(gateway, tmp_path):
    try:
        (tmp_path / FILE).write_text("")
    except OSError:
        pytest.skip("this filesystem accepts UTF-8 names only")
    _, frame = gateway.session()
    status, _ = gateway.call("POST", f"/frames/{frame}/kernel/execute", {"code": CELL})
    assert status == 202
    names = []
    deadline = time.monotonic() + 15
    while not names and time.monotonic() < deadline:
        time.sleep(0.1)
        _, rows = gateway.call("GET", f"/frames/{frame}/artifacts")
        names = [row["filename"] for row in rows]
    assert names == ["ok.csv"]
    status, checkpoint = gateway.call(
        "POST", f"/frames/{frame}/checkpoints", {"reason": "test"}
    )
    assert status == 200, checkpoint


def test_a_folder_listing_with_such_a_name_is_answered(gateway, tmp_path):
    base = tmp_path / "browse"
    base.mkdir()
    try:
        (base / FOLDER).mkdir()
    except OSError:
        pytest.skip("this filesystem accepts UTF-8 names only")
    (base / "plain").mkdir()
    status, listing = gateway.call("GET", f"/local-folders?path={base}")
    assert status == 200, listing
    assert [row["name"] for row in listing["entries"]] == ["donn?es", "plain"]
