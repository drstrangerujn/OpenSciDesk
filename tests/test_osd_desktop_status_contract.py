"""`status` output the Windows launcher reads (desktop-rs/src/ownership.rs)."""

from __future__ import annotations

import importlib
import json
import os
import re
import threading
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

# `openai4s.cli.main` is also the name of a function in that package.
cli = importlib.import_module("openai4s.cli.main")

OWNERSHIP = (
    Path(__file__).resolve().parents[1] / "scripts/desktop/desktop-rs/src/ownership.rs"
)


class _Health(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = b'{"status": "ok"}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture
def server():
    httpd = HTTPServer(("127.0.0.1", 0), _Health)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def status(tmp_path, monkeypatch, capsys):
    pidfile = tmp_path / "openai4s.pid"
    cfg = SimpleNamespace(
        data_dir=tmp_path,
        pidfile=pidfile,
        statefile=tmp_path / "daemon.json",
        host="127.0.0.1",
        port=1,
    )
    monkeypatch.setattr(cli, "get_config", lambda: cfg)

    def run(port: int | None) -> tuple[int, str]:
        if port is not None:
            pid = os.getpid()
            pidfile.write_text(str(pid))
            cfg.statefile.write_text(
                json.dumps(
                    {
                        "pid": pid,
                        "pid_start": cli._process_start_token(pid),
                        "host": "127.0.0.1",
                        "port": port,
                    }
                )
            )
        return cli.cmd_status(Namespace(json=False)), capsys.readouterr().out

    return run


def test_the_three_answers_the_launcher_knows(status, server):
    source = OWNERSHIP.read_text("utf-8")
    prefix = re.search(r'starts_with\("([^"]+)"\)', source)[1]
    unreachable = re.search(r'contains\("([^"]+)"\)', source)[1]

    code, out = status(None)
    assert code not in (0, 2) and prefix not in out

    port = server.server_address[1]
    code, out = status(port)
    line = next(line for line in out.splitlines() if line.startswith(prefix))
    assert code == 0 and f"http://127.0.0.1:{port}/" in line

    server.shutdown()
    server.server_close()
    code, out = status(port)
    assert code == 2 and unreachable in out
