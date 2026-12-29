"""The PDF viewer says why a page is missing.

The messages are those of poppler 24.02 for a missing page, a locked file and
a file that is not a PDF.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from openscidesk.documents import render_tools, routes

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 16
DAMAGED = (
    "Syntax Warning: May not be a PDF file (continuing anyway)\n"
    "Syntax Error: Couldn't find trailer dictionary\n"
    "Syntax Error: Couldn't read xref table\n"
)


@pytest.fixture
def page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workspace = tmp_path / "data" / "workspaces" / "s1"
    workspace.mkdir(parents=True)
    (workspace / "paper.pdf").write_bytes(b"%PDF-1.4 stand-in")
    cfg = SimpleNamespace(data_dir=str(tmp_path / "data"), artifacts_dir=str(tmp_path / "a"))
    store = SimpleNamespace(
        get_frame=lambda fid: {"frame_id": fid, "root_frame_id": fid},
        list_artifacts=lambda *a, **k: [],
    )
    runner = SimpleNamespace(active_workspace_for=lambda _sid: str(workspace))
    monkeypatch.setattr(routes.team_policy, "may_use_session", lambda *_: True)
    monkeypatch.setattr(routes, "pdf_render_available", lambda: True)
    monkeypatch.setattr(render_tools, "_sandbox_binaries", lambda: ("bwrap", "prlimit"))
    monkeypatch.setattr(render_tools.shutil, "which", lambda name: f"/usr/bin/{name}")

    def get(outcome) -> tuple[int, dict]:
        def run(argv, **kwargs):
            if isinstance(outcome, Exception):
                raise outcome
            code, out, err = outcome
            return subprocess.CompletedProcess(argv, code, out, err.encode())

        monkeypatch.setattr(render_tools.subprocess, "run", run)
        replies: list[tuple[int, dict]] = []
        handler = SimpleNamespace(
            _body=dict, _json=lambda body, status=200: replies.append((status, body))
        )
        query = {"session_id": ["s1"], "path": ["paper.pdf"], "page": ["2"]}
        assert routes.handle(handler, "GET", "/pdf/page-image", query, cfg, store, runner)
        return replies[-1] if replies else (handler._bytes["status"], {})

    return get


@pytest.mark.parametrize(
    ("outcome", "status", "words"),
    [
        (
            (99, b"", "Wrong page range given: the first page (2) can not be after the last page (1).\n"),
            404,
            "page not found",
        ),
        ((1, b"", "Command Line Error: Incorrect password\n"), 400, "password"),
        ((1, b"", DAMAGED), 400, "damaged"),
        ((1, b"", "bwrap: Creating new namespace failed: Operation not permitted\n"), 500, "could not"),
        (subprocess.TimeoutExpired("pdftoppm", 10), 504, "timed out"),
    ],
)
def test_the_reason_is_reported(page, outcome, status, words):
    got, body = page(outcome)
    assert got == status and words in body["error"]


def test_warnings_do_not_stop_a_page_that_was_drawn(page):
    assert page((0, PNG, "Syntax Error: Unknown font tag 'F1'\n"))[0] == 200
