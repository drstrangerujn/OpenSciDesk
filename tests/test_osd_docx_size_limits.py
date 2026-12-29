"""A small file that unpacks to a huge document is refused before it is parsed."""

from __future__ import annotations

import time
import tracemalloc
import zipfile
from pathlib import Path

import pytest

from openscidesk.documents import docx_service
from openscidesk.documents import zotero_docx_core as core

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
MB = 1 << 20


def _docx(path: Path, *, xml_bytes: int = 0, media_bytes: int = 0) -> Path:
    head = f'<w:document xmlns:w="{W}"><w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p>'.encode()
    paragraph = b"<w:p/>"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr(
            "word/document.xml",
            head + paragraph * (xml_bytes // len(paragraph)) + b"</w:body></w:document>",
        )
        if media_bytes:
            with archive.open("word/media/image1.png", "w") as member:
                for _ in range(media_bytes // MB):
                    member.write(bytes(MB))
    return path


def _edit(path: Path):
    return docx_service.edit_docx_paragraphs(path, path.with_name("out.docx"), {0: "Bye"})


@pytest.mark.parametrize(
    "use", [docx_service.inspect_docx, docx_service.render_docx_preview_html, _edit]
)
def test_too_much_xml_is_refused_at_once(tmp_path, use):
    path = _docx(tmp_path / "bomb.docx", xml_bytes=core.MAX_XML_PART_BYTES + MB)
    assert path.stat().st_size < MB
    tracemalloc.start()
    started = time.monotonic()
    try:
        with pytest.raises(core.Refused, match="word/document.xml is too large"):
            use(path)
        assert time.monotonic() - started < 1
        assert tracemalloc.get_traced_memory()[1] < 8 * MB
    finally:
        tracemalloc.stop()


def test_the_whole_archive_has_a_limit_too(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "MAX_UNPACKED_BYTES", 4 * MB)
    with pytest.raises(core.Refused, match="too large to open"):
        docx_service.inspect_docx(_docx(tmp_path / "media.docx", media_bytes=5 * MB))


def test_pictures_do_not_count_as_xml(tmp_path):
    path = _docx(tmp_path / "ok.docx", media_bytes=core.MAX_XML_PART_BYTES + 2 * MB)
    assert "Hello" in docx_service.render_docx_preview_html(path)
    assert _edit(path)["written"]
