"""Index Word paragraphs, render safe previews, and edit around citation fields."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from html import escape
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from . import zotero_docx_core as core

_DOCUMENT = "word/document.xml"


@dataclass
class _Field:
    instruction: list[str] = field(default_factory=list)
    displaying: bool = False

    @property
    def citation(self) -> bool:
        code = "".join(self.instruction)
        return "ZOTERO_ITEM" in code or "ZOTERO_TEMP" in code


@dataclass
class _Piece:
    text: str
    segment: int | None
    word_field: _Field | None


def _read(path: Path):
    try:
        report = core.precheck(path, allow_no_zotero=True)
        with ZipFile(path) as archive:
            root = core._from_xml(archive.read(_DOCUMENT))
    except (BadZipFile, core.etree.ParseError) as exc:
        raise core.Refused("The file is not a valid Word document.") from exc
    return report, root, core.Q(report["ns"])


def _layout(root, q):
    """Associate display text with the run group or field that owns it."""
    paragraphs = list(root.iter(q("p")))
    indices = {node: index for index, node in enumerate(paragraphs)}
    parents = core._parents(root)
    segments = [[] for _ in paragraphs]
    owners = {}
    for segment in core._segments(
        root, q, core.protected_runs(root, q), include_empty=True
    ):
        groups = segments[segment.paragraph_index]
        for node in segment.nodes:
            owners[node] = len(groups)
        groups.append(segment)

    pieces = [[] for _ in paragraphs]
    scope = {}
    open_fields = []
    visible = {q("t"): None, q("tab"): "\t", q("br"): "\n", q("cr"): "\n"}
    for node in root.iter():
        parent = parents.get(node)
        index, hidden, simple = scope.get(parent, (None, False, None))
        if node.tag == q("p"):
            index = indices[node]
        elif node.tag in (q("del"), q("moveFrom")):
            hidden = True
        elif node.tag == q("fldSimple"):
            simple = _Field([node.get(q("instr"), "")], True)
        scope[node] = (index, hidden, simple)
        if node.tag == q("fldChar"):
            kind = node.get(q("fldCharType"))
            if kind == "begin":
                open_fields.append(_Field())
            elif kind == "separate":
                open_fields[-1].displaying = True
            else:
                open_fields.pop()
        elif node.tag in (q("instrText"), q("delInstrText")) and open_fields:
            open_fields[-1].instruction.append(node.text or "")
        elif index is not None and not hidden and node.tag in visible:
            word_field = simple or (open_fields[-1] if open_fields else None)
            if word_field is not None and not word_field.displaying:
                continue
            text = (node.text or "") if node.tag == q("t") else visible[node.tag]
            segment = owners.get(node)
            parts = pieces[index]
            if (
                parts
                and parts[-1].segment == segment
                and parts[-1].word_field is word_field
            ):
                parts[-1].text += text
            else:
                parts.append(_Piece(text, segment, word_field))
    return paragraphs, segments, pieces, parents


def _inspect(path: Path) -> tuple[dict, list[list[_Piece]]]:
    report, root, q = _read(path)
    nodes, _, pieces, _ = _layout(root, q)
    paragraphs = []
    for index, (node, parts) in enumerate(zip(nodes, pieces)):
        style = node.find(f"{q('pPr')}/{q('pStyle')}")
        citations = []
        offset = 0
        for part in parts:
            end = offset + len(part.text)
            if part.word_field is not None and part.word_field.citation:
                citations.append({"text": part.text, "start": offset, "end": end})
            offset = end
        paragraphs.append(
            {
                "index": index,
                "style": style.get(q("val"), "Normal")
                if style is not None
                else "Normal",
                "text": "".join(part.text for part in parts),
                "citation_count": len(citations),
                "citations": citations,
            }
        )
    return {**report, "paragraphs": paragraphs}, pieces


def inspect_docx(path: Path) -> dict:
    """Return zero-based paragraphs and citation spans in their visible text."""
    return _inspect(path)[0]


def render_docx_preview_html(path: Path) -> str:
    """Render safe semantic HTML with the same paragraph indices as inspection."""
    result, paragraphs = _inspect(path)
    html = ["<article>"]
    for row, parts in zip(result["paragraphs"], paragraphs):
        heading = re.fullmatch(r"heading\s*([1-6])", row["style"], re.IGNORECASE)
        tag = f"h{heading.group(1)}" if heading else "p"
        html.append(f'<{tag} data-paragraph-index="{row["index"]}">')
        for part in parts:
            safe = escape(part.text).replace("\n", "<br>")
            if part.word_field is not None and part.word_field.citation:
                safe = f'<span class="osd-citation">{safe}</span>'
            html.append(safe)
        html.append(f"</{tag}>")
    html.append("</article>")
    return "".join(html)


def _redistribute(old: list[str], new: str) -> list[str]:
    """Project the string edit across the existing formatting boundaries."""
    if not old:
        if new:
            raise core.Refused("No editable text at this position in the paragraph.")
        return []
    if len(old) == 1:
        return [new]
    text = "".join(old)
    bounds = []
    offset = 0
    for part in old[:-1]:
        offset += len(part)
        bounds.append(offset)
    opcodes = iter(SequenceMatcher(None, text, new, autojunk=False).get_opcodes())
    opcode = next(opcodes, ("equal", 0, 0, 0, 0))
    positions = [0]
    for bound in bounds:
        while opcode[2] < bound:
            opcode = next(opcodes)
        _, left, right, start, end = opcode
        split = (
            end
            if right == left
            else start + (bound - left) * (end - start) // (right - left)
        )
        positions.append(split)
    positions.append(len(new))
    return [new[left:right] for left, right in zip(positions, positions[1:])]


def _replacement(parts: list[_Piece], texts: tuple[str, ...], new: str) -> list[str]:
    fixed = [part.text for part in parts if part.segment is None and part.text]
    if not fixed:
        return _redistribute(list(texts), new)

    # A frontend may submit the full visible paragraph or just its prose.
    # When it includes all protected text, use those positions as anchors.
    gaps = []
    cursor = 0
    for anchor in fixed:
        position = new.find(anchor, cursor)
        if position < 0:
            return _redistribute(list(texts), new)
        gaps.append(new[cursor:position])
        cursor = position + len(anchor)
    gaps.append(new[cursor:])

    edit_groups = [[]]
    for part in parts:
        if part.segment is not None:
            edit_groups[-1].append(part.segment)
        elif part.text:
            edit_groups.append([])
    result = list(texts)
    for group, replacement in zip(edit_groups, gaps):
        for index, text in zip(
            group, _redistribute([texts[i] for i in group], replacement)
        ):
            result[index] = text
    return result


def edit_docx_paragraphs(
    src_path: Path,
    dst_path: Path,
    edits: dict[int, str],
    new_style: str | None = None,
    allow_heavy_rewrite: bool = True,
) -> dict:
    """Apply indexed prose edits and verify the resulting Word package."""
    if type(allow_heavy_rewrite) is not bool:
        raise ValueError("allow_heavy_rewrite must be a boolean")
    if new_style is not None and (not isinstance(new_style, str) or not new_style):
        raise ValueError("new_style must be a nonempty style identifier")
    if not isinstance(edits, dict) or any(
        type(index) is not int or not isinstance(text, str)
        for index, text in edits.items()
    ):
        raise ValueError("edits must map integer paragraph indices to strings")
    report, root, q = _read(src_path)
    if new_style is not None and not (report["fields"] or report["bibl"]):
        raise core.Refused("The document has no Zotero fields to restyle.")
    nodes, segments, pieces, parents = _layout(root, q)
    replacements = {}
    for index, new in edits.items():
        if not 0 <= index < len(nodes):
            raise ValueError(f"paragraph index {index} is out of range")
        if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", new):
            raise ValueError("paragraph text contains an invalid XML character")
        group = segments[index]
        texts = tuple(segment.text for segment in group)
        if new == "".join(part.text for part in pieces[index]):
            continue
        values = _replacement(pieces[index], texts, new)
        for segment, value in zip(group, values):
            node = segment.nodes[0] if segment.nodes else nodes[index]
            if value != segment.text and core._revision_path(node, parents):
                raise core.Refused(
                    "Accept or reject tracked prose changes before editing them."
                )
        if tuple(values) != texts:
            replacements[index] = texts, values

    def rewrite(part, index, texts):
        if part != _DOCUMENT or index not in replacements:
            return None
        original, values = replacements[index]
        if original != texts:
            raise core.Refused("The source paragraph changed during editing.")
        return values

    try:
        receipt = core.process(
            src_path,
            dst_path,
            new_style=new_style,
            allow_heavy_rewrite=allow_heavy_rewrite,
            allow_revisions=True,
            allow_no_zotero=True,
            paragraph_fn=rewrite if replacements else None,
        )
    except (BadZipFile, core.etree.ParseError) as exc:
        raise core.Refused("The file is not a valid Word document.") from exc
    return {**receipt, "path": str(dst_path), "edited_paragraphs": sorted(replacements)}
