"""Text-layer extraction and quote anchors with one-based PDF page numbers."""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import threading
import zlib
from collections import OrderedDict
from pathlib import Path

_OBJECT_START = re.compile(rb"(?m)^[ \t]*(\d+)[ \t]+(\d+)[ \t]+obj\b")
_REF = re.compile(rb"(\d+)\s+(\d+)\s+R\b")
_TYPE = re.compile(rb"/Type\s*/(Catalog|Pages|Page)\b")
_STREAM = re.compile(rb"\bstream(?:\r\n|\n|\r)")
_CONTENTS = re.compile(rb"/Contents\s*(\[[^\]]*\]|\d+\s+\d+\s+R)")
_TOKEN = re.compile(rb"\s+|%[^\r\n]*|<([\da-fA-F\s]*)>|[^\s()\[\]<>%]+|.", re.DOTALL)
_MAX_FALLBACK_BYTES = 8 * 1024 * 1024
_MAX_TEXT_STREAM = 16 * 1024 * 1024


def _is_pdf_word_byte(byte: int) -> bool:
    return (
        48 <= byte <= 57
        or 65 <= byte <= 90
        or 97 <= byte <= 122
        or byte == 95
    )


def _iter_pdf_objects(data: bytes):
    """Scan indirect PDF objects in linear time using a forward-only cursor."""
    pos = 0
    length = len(data)
    while pos < length:
        match = _OBJECT_START.search(data, pos)
        if match is None:
            break
        body_start = match.end()
        search_from = body_start
        end_idx = -1
        while True:
            candidate = data.find(b"endobj", search_from)
            if candidate < 0:
                break
            before_ok = candidate == 0 or not _is_pdf_word_byte(data[candidate - 1])
            after_pos = candidate + 6
            after_ok = after_pos >= length or not _is_pdf_word_byte(data[after_pos])
            if before_ok and after_ok:
                end_idx = candidate
                break
            search_from = candidate + 6
        if end_idx < 0:
            break
        yield match.group(1), match.group(2), data[body_start:end_idx]
        pos = end_idx + 6

#: Page text of the PDFs read last. A reader checks one quote after another
#: against the same paper, and extracting its pages takes seconds each time.
_TEXTS: OrderedDict[tuple, tuple[str, ...]] = OrderedDict()
_TEXTS_LOCK = threading.Lock()
_MAX_TEXTS = 16
_MAX_TEXTS_CHARS = 8 * 1024 * 1024


def _literal(data: bytes, start: int) -> tuple[bytes, int]:
    out = bytearray()
    depth = 1
    index = start + 1
    while index < len(data):
        char = data[index]
        index += 1
        if char == 92:  # Backslash escape.
            if index == len(data):
                break
            char = data[index]
            index += 1
            if 48 <= char <= 55:
                stop = index
                while stop < min(index + 2, len(data)) and 48 <= data[stop] <= 55:
                    stop += 1
                out.append(int(data[index - 1 : stop], 8) & 255)
                index = stop
                continue
            if char in (10, 13):
                if char == 13 and data[index : index + 1] == b"\n":
                    index += 1
                continue
            char = {
                ord("n"): 10,
                ord("r"): 13,
                ord("t"): 9,
                ord("b"): 8,
                ord("f"): 12,
            }.get(char, char)
        elif char == 40:
            depth += 1
        elif char == 41:
            depth -= 1
            if depth == 0:
                return bytes(out), index
        out.append(char)
    raise ValueError("Unterminated PDF text string")


def _decode(data: bytes) -> str:
    if data.startswith((b"\xfe\xff", b"\xff\xfe")):
        return data.decode("utf-16", "replace")
    return data.decode("cp1252", "replace")


def _content_text(data: bytes) -> str:
    shown: list[str] = []
    array: list[str] | None = None
    operand = ""
    in_text = False
    position = 0
    while position < len(data):
        match = _TOKEN.match(data, position)
        token = match[0]
        position = match.end()
        if token.startswith(b"%") or token.isspace():
            continue
        if token == b"(":
            value, position = _literal(data, match.start())
            operand = _decode(value)
            if array is not None:
                array.append(operand)
        elif match[1] is not None:
            value = re.sub(rb"\s", b"", match[1])
            if len(value) % 2:
                value += b"0"
            operand = _decode(bytes.fromhex(value.decode("ascii")))
            if array is not None:
                array.append(operand)
        elif token == b"[":
            array = []
        elif token == b"]" and array is not None:
            operand = "".join(array)
            array = None
        elif array is not None:
            if token.startswith(b"-") and re.fullmatch(rb"-\d+(?:\.\d+)?", token):
                if float(token) <= -120:
                    array.append(" ")
        elif token == b"BT":
            in_text = True
        elif token == b"ET":
            in_text = False
            shown.append("\n")
        elif in_text:
            if token in {b"Td", b"TD", b"Tm", b"T*", b"'", b'"'}:
                shown.append("\n")
            if token in {b"Tj", b"TJ", b"'", b'"'}:
                shown.append(operand)
                operand = ""
    return "".join(shown).strip()


def _stream(obj: bytes) -> bytes:
    match = _STREAM.search(obj)
    if not match:
        raise ValueError("PDF content reference has no stream")
    header = obj[: match.start()]
    length = re.search(rb"/Length\s+(\d+)\b(?!\s+\d+\s+R)", header)
    if length:
        data = obj[match.end() : match.end() + int(length[1])]
    else:
        data, separator, _ = obj[match.end() :].rpartition(b"endstream")
        if not separator:
            raise ValueError("Unterminated PDF content stream")
        data = data.rstrip(b"\r\n")
    filters = re.search(rb"/Filter\s*(\[[^\]]*\]|/\w+)", header)
    if filters:
        if re.findall(rb"/\w+", filters[1]) not in ([b"/FlateDecode"], [b"/Fl"]):
            raise ValueError("PDF stream requires pypdf or pdftotext")
        decoder = zlib.decompressobj()
        data = decoder.decompress(data, _MAX_TEXT_STREAM + 1)
        if not decoder.eof:
            raise ValueError("Incomplete or oversized PDF text stream")
    if len(data) > _MAX_TEXT_STREAM:
        raise ValueError("PDF text stream exceeds the fallback size limit")
    return data


def _stream_pages(path: Path) -> list[str]:
    """Read basic PDF page trees and literal text in plain or Flate streams."""
    with path.open("rb") as source:
        data = source.read(_MAX_FALLBACK_BYTES + 1)
    if not data.startswith(b"%PDF-") or len(data) > _MAX_FALLBACK_BYTES:
        raise ValueError("PDF is invalid or exceeds the fallback size limit")
    if re.search(rb"/Encrypt\b", data):
        raise ValueError("Encrypted PDF requires an external PDF reader")
    objects = {(obj_num, gen_num): body for obj_num, gen_num, body in _iter_pdf_objects(data)}
    try:
        catalog = next(
            obj for obj in objects.values() if re.search(rb"/Type\s*/Catalog\b", obj)
        )
        page_ref = re.search(rb"/Pages\s+(\d+)\s+(\d+)\s+R", catalog)
        if page_ref is None:
            raise KeyError("missing page tree")

        seen = set()
        pending = [page_ref.groups()]
        pages = []
        while pending:
            ref = pending.pop()
            if ref in seen:
                raise ValueError("PDF page tree references the same object twice")
            seen.add(ref)
            obj = objects[ref]
            kind = _TYPE.search(obj)
            if kind is not None and kind[1] == b"Pages":
                kids = re.search(rb"/Kids\s*\[([^\]]*)\]", obj)
                if kids is None:
                    raise KeyError("missing page children")
                pending.extend(reversed(_REF.findall(kids[1])))
            elif kind is not None and kind[1] == b"Page":
                contents = _CONTENTS.search(obj)
                streams = _REF.findall(contents[1]) if contents else []
                pages.append(
                    "\n".join(_content_text(_stream(objects[key])) for key in streams)
                )
            else:
                raise KeyError("invalid page object")
    except (KeyError, StopIteration, zlib.error) as exc:
        raise ValueError(
            "PDF page tree requires pypdf or pdftotext, or the file is damaged"
        ) from exc
    count = re.search(rb"/Count\s+(\d+)\b", objects[page_ref.groups()])
    if count is not None and len(pages) != int(count[1]):
        raise ValueError("PDF page count disagrees with the fallback page tree")
    return pages


def _text_key(path: Path) -> tuple:
    """The bytes of the PDF, and everything that decides how they are read."""

    try:
        from pypdf import PdfReader
    except ImportError:
        PdfReader = None
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while block := source.read(1 << 20):
            digest.update(block)
    return (
        digest.digest(),
        PdfReader,
        shutil.which("pdftotext"),
        subprocess.run,
        _stream_pages,
    )


def _page_text(path: Path) -> list[str]:
    key = _text_key(path)
    with _TEXTS_LOCK:
        known = _TEXTS.get(key)
        if known is not None:
            _TEXTS.move_to_end(key)
            return list(known)
    pages = _read_page_text(path)
    # Only if the file did not change while its pages were being read.
    if sum(map(len, pages)) <= _MAX_TEXTS_CHARS and _text_key(path) == key:
        with _TEXTS_LOCK:
            _TEXTS[key] = tuple(pages)
            _TEXTS.move_to_end(key)
            size = sum(len(page) for text in _TEXTS.values() for page in text)
            while len(_TEXTS) > _MAX_TEXTS or size > _MAX_TEXTS_CHARS:
                _, dropped = _TEXTS.popitem(last=False)
                size -= sum(map(len, dropped))
    return pages


def _read_page_text(path: Path) -> list[str]:
    try:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError
    except ImportError:
        pass
    else:
        try:
            with path.open("rb") as source:
                return [(page.extract_text() or "") for page in PdfReader(source).pages]
        except (PdfReadError, ValueError, NotImplementedError):
            pass

    executable = shutil.which("pdftotext")
    if executable:
        try:
            process = subprocess.run(
                [executable, "-enc", "UTF-8", str(path.resolve()), "-"],
                capture_output=True,
                timeout=30,
                check=True,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        else:
            text = process.stdout.decode("utf-8", "replace")
            return text.removesuffix("\f").split("\f") if text else []
    return _stream_pages(path)


def extract_pdf_pages(path: Path) -> list[dict]:
    """Extract page text from a searchable PDF, including empty pages."""
    return [
        {"page_number": index, "text": text, "char_count": len(text)}
        for index, text in enumerate(_page_text(Path(path)), start=1)
    ]


def search_pdf_quote(path: Path, quote: str) -> dict:
    """Find case-sensitive quote occurrences, tolerating layout whitespace."""
    if not isinstance(quote, str) or not quote.split():
        raise ValueError("quote must be a nonempty string")
    pattern = re.compile(r"\s+".join(map(re.escape, quote.split())))
    pages = extract_pdf_pages(path)
    matches = [
        {
            "page_number": page["page_number"],
            "start": match.start(),
            "end": match.end(),
            "text": match[0],
        }
        for page in pages
        for match in pattern.finditer(page["text"])
    ]
    return {
        "quote": quote,
        "found": bool(matches),
        "page_count": len(pages),
        "matches": matches,
    }
