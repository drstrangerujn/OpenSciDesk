"""Quotes checked against one PDF share its extracted pages, never stale ones."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import zlib

import pytest

from openscidesk.documents import pdf_anchor


def make_pdf(*pages: str) -> bytes:
    """A small PDF that both pypdf and the built-in reader accept."""

    count = len(pages)
    kids = " ".join(f"{4 + 2 * n} 0 R" for n in range(count))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {count} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for number, text in enumerate(pages):
        stream = zlib.compress(f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET".encode())
        objects.append(
            (
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources "
                f"<< /Font << /F1 3 0 R >> >> /Contents {5 + 2 * number} 0 R >>"
            ).encode()
        )
        objects.append(
            b"<< /Length %d /Filter /FlateDecode >>\nstream\n%s\nendstream"
            % (len(stream), stream)
        )
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        start,
    )
    return bytes(out)


@pytest.fixture(autouse=True)
def reads(monkeypatch):
    """Start empty, and record every real extraction."""

    monkeypatch.setattr(pdf_anchor, "_TEXTS", type(pdf_anchor._TEXTS)())
    calls = []
    original = pdf_anchor._read_page_text

    def counted(path):
        calls.append(path)
        return original(path)

    monkeypatch.setattr(pdf_anchor, "_read_page_text", counted)
    return calls


@pytest.fixture
def paper(tmp_path):
    path = tmp_path / "paper.pdf"
    path.write_bytes(make_pdf("Alpha beta", "Gamma beta"))
    return path


def test_many_quotes_extract_once(paper, reads):
    expected = {"Alpha": [1], "beta": [1, 2], "Gamma": [2], "absent": []}
    for quote, pages in [*expected.items(), *expected.items()]:
        result = pdf_anchor.search_pdf_quote(paper, quote)
        assert [match["page_number"] for match in result["matches"]] == pages
        assert result["page_count"] == 2
    assert len(pdf_anchor.extract_pdf_pages(paper)) == 2
    assert len(reads) == 1


def test_results_equal_a_fresh_extraction(paper):
    pages = pdf_anchor.extract_pdf_pages(paper)
    again = pdf_anchor.extract_pdf_pages(paper)
    assert again == pages
    assert [page["text"] for page in again] == pdf_anchor._read_page_text(paper)


def test_a_caller_cannot_change_what_is_remembered(paper):
    pdf_anchor._page_text(paper).clear()
    pdf_anchor.extract_pdf_pages(paper)[0]["text"] = "changed"
    pdf_anchor._page_text(paper)[0] = "changed"
    assert pdf_anchor.search_pdf_quote(paper, "Alpha")["found"]


def test_edited_file_with_the_same_size_and_time_is_read_again(paper, reads):
    assert pdf_anchor.search_pdf_quote(paper, "Alpha")["found"]
    info = paper.stat()
    changed = make_pdf("Omega beta", "Gamma beta")
    assert len(changed) == info.st_size
    paper.write_bytes(changed)
    os.utime(paper, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert not pdf_anchor.search_pdf_quote(paper, "Alpha")["found"]
    assert pdf_anchor.search_pdf_quote(paper, "Omega")["found"]
    assert len(reads) == 2


def test_file_replaced_while_it_is_read_is_not_remembered(paper, reads, monkeypatch):
    counted = pdf_anchor._read_page_text
    later = make_pdf("Later text", "Gamma beta")

    def replaced_during_read(path):
        paper.write_bytes(later)
        return counted(path)

    monkeypatch.setattr(pdf_anchor, "_read_page_text", replaced_during_read)
    pdf_anchor.search_pdf_quote(paper, "Alpha")
    assert not pdf_anchor._TEXTS


def test_same_bytes_elsewhere_are_not_extracted_again(paper, reads, tmp_path):
    pdf_anchor.search_pdf_quote(paper, "Alpha")
    copy = tmp_path / "copy.pdf"
    copy.write_bytes(paper.read_bytes())
    assert pdf_anchor.search_pdf_quote(copy, "Alpha")["found"]
    assert len(reads) == 1


def test_a_deleted_file_is_still_an_error(paper):
    pdf_anchor.search_pdf_quote(paper, "Alpha")
    paper.unlink()
    with pytest.raises(FileNotFoundError):
        pdf_anchor.search_pdf_quote(paper, "Alpha")


def test_an_unreadable_pdf_fails_every_time(tmp_path, reads, monkeypatch):
    monkeypatch.setitem(sys.modules, "pypdf", None)
    monkeypatch.setattr(pdf_anchor.shutil, "which", lambda _name: None)
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"%PDF-1.4 nothing else")
    for _ in range(2):
        with pytest.raises(ValueError):
            pdf_anchor.search_pdf_quote(path, "Alpha")
    assert len(reads) == 2


def test_another_reader_is_asked_again(paper, reads, monkeypatch):
    pdf_anchor.search_pdf_quote(paper, "Alpha")
    monkeypatch.setitem(sys.modules, "pypdf", None)
    monkeypatch.setattr(pdf_anchor.shutil, "which", lambda _name: "/usr/bin/pdftotext")

    def run(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 0, b"From the tool\f", b"")

    monkeypatch.setattr(pdf_anchor.subprocess, "run", run)
    assert pdf_anchor.search_pdf_quote(paper, "From the tool")["found"]
    monkeypatch.setattr(pdf_anchor.shutil, "which", lambda _name: None)
    assert pdf_anchor.search_pdf_quote(paper, "Alpha")["found"]
    assert len(reads) == 3


def test_memory_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_anchor, "_MAX_TEXTS", 3)
    paths = []
    for number in range(6):
        path = tmp_path / f"{number}.pdf"
        path.write_bytes(make_pdf(f"Paper {number}"))
        paths.append(path)
        assert pdf_anchor.search_pdf_quote(path, f"Paper {number}")["found"]
    assert len(pdf_anchor._TEXTS) == 3
    monkeypatch.setattr(pdf_anchor, "_MAX_TEXTS_CHARS", 10)
    path = tmp_path / "small.pdf"
    path.write_bytes(make_pdf("Tiny"))
    pdf_anchor.search_pdf_quote(path, "Tiny")
    assert sum(len(p) for text in pdf_anchor._TEXTS.values() for p in text) <= 10
    path.write_bytes(make_pdf("Longer than the limit"))
    before = dict(pdf_anchor._TEXTS)
    assert pdf_anchor.search_pdf_quote(path, "Longer")["found"]
    assert dict(pdf_anchor._TEXTS) == before


def test_threads(tmp_path):
    paths = []
    for number in range(20):
        path = tmp_path / f"{number}.pdf"
        path.write_bytes(make_pdf(f"Paper {number}"))
        paths.append(path)
    wrong = []

    def work():
        for number, path in enumerate(paths):
            if not pdf_anchor.search_pdf_quote(path, f"Paper {number}")["found"]:
                wrong.append(number)

    threads = [threading.Thread(target=work) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not wrong
    assert len(pdf_anchor._TEXTS) <= pdf_anchor._MAX_TEXTS
