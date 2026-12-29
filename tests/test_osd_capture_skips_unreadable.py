"""One file that cannot be saved must not lose the Cell and its other files."""

from __future__ import annotations

import http.client
import json
import os
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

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


@pytest.fixture()
def notebook(tmp_path, monkeypatch):
    """A gateway with the setting the OpenSciDesk launcher turns on."""
    from openai4s.kernel import readiness

    ready = {"ready": True, "state": "ready"}
    monkeypatch.setattr(readiness, "standard_profile_readiness", lambda **_: ready)
    monkeypatch.setenv("OPENAI4S_STAGE1_TRUSTED_DELIVERY", "1")
    monkeypatch.setenv("OPENAI4S_NOTEBOOK_REPL", "1")
    server = _Gateway(tmp_path, monkeypatch)
    yield server
    server.close()


def _run(server, code):
    _, frame = server.session()
    status, answer = server.call(
        "POST", f"/frames/{frame}/kernel/execute", {"code": code, "wait": True}
    )
    assert status == 200
    cells = server.store._conn.execute(
        "SELECT status,stdout,stderr FROM execution_log WHERE root_frame_id=?", (frame,)
    ).fetchall()
    files = server.store.list_artifacts({"root_frame_id": frame})
    return answer["status"], [tuple(c) for c in cells], {f["filename"] for f in files}


WRITE = "for n in ('bad.csv', 'ok.csv', 'zz.csv'): open(n, 'w').write('1')\n"


@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: 0)() == 0, reason="this user reads any file"
)
def test_an_unreadable_file_costs_only_itself(notebook):
    code = WRITE + "import os; os.chmod('bad.csv', 0); print('mean 4.2')"
    status, ((state, stdout, stderr),), files = _run(notebook, code)
    assert (status, state, stdout) == ("completed", "ok", "mean 4.2\n")
    assert files == {"ok.csv", "zz.csv"}
    assert "No version was saved of: bad.csv." in stderr


def test_a_file_that_keeps_changing_costs_only_itself(notebook, monkeypatch):
    from openai4s.server.artifacts import ArtifactManager

    copy = ArtifactManager._copy_descriptor

    def copy_while_written(source, target):
        result = copy(source, target)
        path = os.readlink(f"/proc/self/fd/{source}")
        if path.endswith("bad.csv"):
            with open(path, "a") as stream:
                stream.write("more")
        return result

    if not os.path.isdir("/proc/self/fd"):
        pytest.skip("needs /proc")
    monkeypatch.setattr(
        ArtifactManager, "_copy_descriptor", staticmethod(copy_while_written)
    )
    status, ((state, _, stderr),), files = _run(notebook, WRITE)
    assert (status, state) == ("completed", "ok")
    assert files == {"ok.csv", "zz.csv"}
    assert "No version was saved of: bad.csv." in stderr


def test_a_cell_without_such_a_file_has_no_note(notebook):
    status, ((state, _, stderr),), files = _run(notebook, WRITE)
    assert (status, state, stderr or "") == ("completed", "ok", "")
    assert files == {"bad.csv", "ok.csv", "zz.csv"}


def test_a_promised_file_still_has_to_be_saved(tmp_path, monkeypatch):
    from openai4s.server import artifacts

    session = SimpleNamespace(
        workspace=tmp_path / "ws", root_frame_id="f", project_id="p"
    )
    session.workspace.mkdir()
    (session.workspace / "bad.csv").write_text("1")
    manager = artifacts.ArtifactManager(
        data_dir=tmp_path,
        store=SimpleNamespace(),
        workspace_for=lambda _frame: session.workspace,
        broadcast=lambda *_: None,
        guess_content_type=lambda _name: "text/csv",
        checksum=lambda _path: "0" * 64,
        trusted_delivery=True,
        recover_uploads=False,
    )
    monkeypatch.setattr(manager, "capture_environment", lambda *_, **__: None)

    def unavailable(*_args):
        raise artifacts._SourceUnavailable("changed")

    monkeypatch.setattr(manager, "freeze_capture_snapshot", unavailable)
    promise = {"bad.csv": {"filename": "bad.csv", "checksum": "0" * 64, "source": {}}}

    def capture(**options):
        return manager.capture(session, 1, None, {}, lambda _: None, **options)

    assert capture(skip_unavailable=True).not_saved == ["bad.csv"]
    for strict in ({"skip_unavailable": True, "artifact_receipts": promise}, {}):
        with pytest.raises(artifacts.ArtifactOperationError, match="freeze failed"):
            capture(**strict)
