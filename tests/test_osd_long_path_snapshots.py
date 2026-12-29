"""Every version of a file is kept, however long its path is.

A saved version is named after the file's path, folders included. Beyond 255
bytes the copy failed without a word, and the next write destroyed the only one."""

from __future__ import annotations

import http.client
import json
import threading
from dataclasses import replace
from pathlib import Path

import pytest


class _Gateway:
    """A real daemon on a loopback port, with its own empty data directory."""

    def __init__(self, tmp_path, monkeypatch, team=False):
        for key, value in {
            "OPENAI4S_DATA_DIR": str(tmp_path / "data"),
            "OPENAI4S_HOST": "127.0.0.1",
            "OPENAI4S_PORT": "0",
            "OPENAI4S_DEMO_SEED": "0",
            "OPENAI4S_ALLOW_NETWORK": "0",
            "OPENAI4S_SECRET_BACKEND": "file",
        }.items():
            monkeypatch.setenv(key, value)
        if team:
            monkeypatch.setenv("OPENAI4S_TEAM_MODE", "1")
        else:
            monkeypatch.delenv("OPENAI4S_TEAM_MODE", raising=False)
        from openai4s import config
        from openai4s.server import gateway, local_auth
        from openai4s.store import get_store

        monkeypatch.setattr(config, "_CONFIG", None)  # a per-process cache
        cfg = replace(config.get_config(), port=0, host="127.0.0.1")
        self.data_dir = Path(cfg.data_dir)
        self.httpd = gateway.build_app_server(cfg)
        self.port = self.httpd.server_port
        self.store = get_store(cfg.db_path)
        self.headers = {local_auth.TOKEN_HEADER: local_auth.load_or_mint(cfg.data_dir)}
        self.cookies: dict[str, str] = {}
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def raw(self, method, path, body=None, user=None):
        headers = {"Cookie": self.cookies[user]} if user else dict(self.headers)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            data = None if body is None else json.dumps(body).encode()
            conn.request(method, "/api/v1" + path, data, headers)
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    def call(self, method, path, body=None, user=None):
        status, _, payload = self.raw(method, path, body, user)
        return status, json.loads(payload)

    def session(self, user=None):
        """A project of its own with one session in it."""
        _, project = self.call("POST", "/projects", {"name": "P"}, user)
        _, frame = self.call(
            "POST", "/frames", {"project_id": project["project_id"]}, user
        )
        return project["project_id"], frame["id"]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture()
def gateway(tmp_path, monkeypatch):
    server = _Gateway(tmp_path, monkeypatch)
    yield server
    server.close()


@pytest.fixture(params=["0", "1"], ids=["plain", "trusted"])
def notebook(tmp_path, monkeypatch, request):
    """With and without the setting the OpenSciDesk launcher turns on."""
    from openai4s.kernel import readiness

    ready = {"ready": True, "state": "ready"}
    monkeypatch.setattr(readiness, "standard_profile_readiness", lambda **_: ready)
    monkeypatch.setenv("OPENAI4S_STAGE1_TRUSTED_DELIVERY", request.param)
    monkeypatch.setenv("OPENAI4S_NOTEBOOK_REPL", "1")
    server = _Gateway(tmp_path, monkeypatch)
    yield server
    server.close()


DEEP = "/".join(["run_2026_treated_vs_control_batch_correction"] * 5)


def _write(server, frame, name, text):
    code = (
        "import os\n"
        f"os.makedirs(os.path.dirname({name!r}) or '.', exist_ok=True)\n"
        f"open({name!r}, 'w').write({text!r})\n"
    )
    status, answer = server.call(
        "POST", f"/frames/{frame}/kernel/execute", {"code": code, "wait": True}
    )
    assert status == 200 and answer["status"] == "completed", answer


@pytest.mark.parametrize("name", [DEEP + "/deg_results.csv", "n" * 250 + ".csv"])
def test_overwritten_versions_can_still_be_read(notebook, name):
    _, frame = notebook.session()
    for text in ("first", "second", "third"):
        _write(notebook, frame, name, text)

    (artifact,) = notebook.store.list_artifacts({"root_frame_id": frame})
    versions = notebook.store.list_versions(artifact["artifact_id"])
    saved = [
        Path(notebook.store.version_meta(row["version_id"])["snapshot_path"] or "none")
        for row in versions
    ]
    assert sorted(path.read_text() for path in saved) == ["first", "second", "third"]


def test_a_file_with_a_long_name_can_be_frozen_and_edited(notebook):
    project, frame = notebook.session()
    name = "n" * 216 + ".csv"
    _write(notebook, frame, name, "first")
    (artifact,) = notebook.store.list_artifacts({"root_frame_id": frame})
    status, answer = notebook.call(
        "POST", f"/artifacts/{artifact['artifact_id']}/edit", {"content": "second"}
    )
    assert status == 200, answer
    current = notebook.store.get_artifact(artifact["artifact_id"])
    meta = notebook.store.version_meta(current["latest_version_id"])
    assert Path(meta["snapshot_path"]).read_text() == "second"


def test_names_that_already_fitted_are_unchanged():
    from openai4s.artifact_paths import snapshot_name

    assert snapshot_name("plots/a b.csv") == "plots_a_b.csv"
    assert snapshot_name("") == snapshot_name(None) == "artifact"
    assert snapshot_name("x" * 212) == "x" * 212


def test_a_shortened_name_keeps_its_end():
    from openai4s.artifact_paths import snapshot_name

    name = snapshot_name(DEEP + "/results.csv")
    assert len(name) == 212
    assert name.endswith("_results.csv")
