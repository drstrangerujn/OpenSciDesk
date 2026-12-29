"""Everything that publishes a file by hard link also works without them.

exFAT, FAT and some network drives answer ``os.link`` with an error.
"""

from __future__ import annotations

import errno
import os
import threading
import zipfile

import pytest

from openai4s.orchestration import bootstrap
from openai4s.project_history import ProjectHistoryError, _Tree
from openai4s.server import local_auth
from openscidesk.documents import docx_service
from openscidesk.documents import zotero_docx_core as core

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


@pytest.fixture(autouse=True, params=["EPERM", "ENOTSUP"])
def no_hard_links(request, monkeypatch):
    def refuse(*_args, **_kwargs):
        code = getattr(errno, request.param)
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "link", refuse)


def test_the_access_token_is_created_once(tmp_path) -> None:
    token = local_auth.load_or_mint(tmp_path)
    assert len(token) > 20
    assert local_auth.load_or_mint(tmp_path) == token
    assert [entry.name for entry in tmp_path.iterdir()] == [
        local_auth.token_path(tmp_path).name
    ]


@pytest.mark.parametrize("mint", [local_auth.load_or_mint, bootstrap.load_or_mint_secret])
def test_daemons_that_start_together_agree(tmp_path, mint) -> None:
    for attempt in range(10):
        directory = tmp_path / str(attempt)
        gate = threading.Barrier(6)
        found: list = []

        def start() -> None:
            gate.wait()
            found.append(mint(directory))

        threads = [threading.Thread(target=start) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(found) == 6
        assert len(set(found)) == 1


def _docx(path):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="{W}"><w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p>'
            "</w:body></w:document>",
        )
    return path


def test_an_edited_document_is_saved_and_never_replaces_another(tmp_path) -> None:
    source, target = _docx(tmp_path / "in.docx"), tmp_path / "out.docx"
    docx_service.edit_docx_paragraphs(source, target, {0: "Bye"})
    with zipfile.ZipFile(target) as archive:
        assert b"Bye" in archive.read("word/document.xml")
    saved = target.read_bytes()
    with pytest.raises(core.Refused):
        docx_service.edit_docx_paragraphs(source, target, {0: "Again"})
    assert target.read_bytes() == saved
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["in.docx", "out.docx"]


@pytest.mark.skipif(os.name == "nt", reason="the archive needs POSIX descriptors")
def test_project_history_can_be_saved(tmp_path) -> None:
    with _Tree(tmp_path) as tree:
        tree.write("history/one.json", b"{}", immutable=True)
        tree.write("history/one.json", b"{}", immutable=True)
        assert tree.read("history/one.json") == b"{}"
        with pytest.raises(ProjectHistoryError):
            tree.write("history/one.json", b"[]", immutable=True)
    assert [entry.name for entry in (tmp_path / "history").iterdir()] == ["one.json"]
