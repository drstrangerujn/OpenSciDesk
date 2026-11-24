"""Bounded, display-only projection of a Newick tree or a NEXUS TREES block."""

from __future__ import annotations

import io
import math
import re
from pathlib import Path

_URL = re.compile(r"(?:\b[a-z][a-z0-9+.-]{0,31}:)?//\S+|\bwww\.\S+", re.I)


def _split(text, separator):
    """Split NEXUS commands/translation pairs outside quoted names and comments."""
    start = depth = 0
    quoted = False
    for i, char in enumerate(text):
        if char == "'" and not depth:
            quoted = not quoted
        elif not quoted:
            if char == "[":
                depth += 1
            elif char == "]":
                depth = max(0, depth - 1)
            elif char == separator and not depth:
                yield text[start:i]
                start = i + 1
    if quoted or depth:
        raise ValueError("Unclosed tree label or comment")
    if text[start:].strip():
        yield text[start:]


def _nexus_tree(text):
    # Only these literal records are relevant to previews. Never pass executable,
    # matrix, SETS or file commands into a general-purpose NEXUS interpreter.
    in_trees = False
    translation = {}
    text = re.sub(r"^\s*#nexus\b", "", text, flags=re.I)
    for statement in _split(text, ";"):
        statement = re.sub(r"^\s*(?:\[[^\]]*\]\s*)*", "", statement).strip()
        if re.fullmatch(r"begin\s+trees", statement, re.I):
            in_trees = True
        elif re.fullmatch(r"end(block)?", statement, re.I):
            in_trees = False
        elif in_trees and re.match(r"translate\s", statement, re.I):
            for pair in _split(statement.split(None, 1)[1], ","):
                fields = pair.strip().split(None, 1)
                if len(fields) != 2 or len(translation) >= 10000:
                    raise ValueError("Invalid or oversized NEXUS translation")
                translation[fields[0]] = fields[1].strip().strip("'").replace("''", "'")
        elif in_trees and re.match(r"u?tree\s", statement, re.I):
            _, sep, newick = statement.partition("=")
            if not sep:
                raise ValueError("Missing NEXUS tree data")
            return newick.strip() + ";", translation
    raise ValueError("NEXUS file contains no tree")


def _number(value):
    if value is None:
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def inspect_tree(path, *, filename=None, max_nodes=1000, max_depth=32):
    try:
        from Bio import Phylo
        from Bio.Phylo.NewickIO import NewickError
    except ImportError as exc:
        raise ValueError("Tree preview requires Biopython") from exc
    suffix = Path(filename or path).suffix.lower()
    if suffix not in {".nwk", ".newick", ".tree", ".treefile", ".nex", ".nexus"}:
        raise ValueError("Unsupported tree format")
    with Path(path).open("rb") as src:
        data = src.read(512 * 1024 + 1)
    if len(data) > 512 * 1024:
        raise ValueError("Tree exceeds preview byte limit")
    source = data.decode("utf-8-sig").strip()
    if suffix in {".nex", ".nexus"}:
        source, translation = _nexus_tree(source)
    else:
        source = next(_split(source, ";"), "") + ";"
        translation = {}
    rooted = re.match(r"^\s*\[&R\]", source, re.I) is not None
    source = re.sub(r"^\s*\[&[RU]\]\s*", "", source, flags=re.I)
    if source in ("", ";") or source.count(",") + source.count("(") > 20000:
        raise ValueError("Empty or oversized tree")
    try:
        tree = Phylo.read(io.StringIO(source), "newick", rooted=rooted)
    except (NewickError, ValueError, RuntimeError, IndexError) as exc:
        raise ValueError("Cannot parse tree") from exc
    # Calculate full subtree counts iteratively, even when the response has to
    # collapse a deep branch or stop partway through a wide tree.
    preorder = [tree.root]
    for clade in preorder:
        preorder.extend(clade.clades)
    leaf_counts = {}
    for clade in reversed(preorder):
        leaf_counts[clade] = (
            sum(leaf_counts[x] for x in clade.clades) if clade.clades else 1
        )
    max_nodes = min(2048, max(1, int(max_nodes)))
    max_depth = min(48, max(0, int(max_depth)))
    root = {}
    count = 0
    truncated = False
    stack = [(tree.root, root, 0)]
    while stack:
        clade, node, depth = stack.pop()
        count += 1
        name = clade.name or ""
        if not clade.clades:
            name = translation.get(name, name)
        node.update(
            name=_URL.sub("", name[:256]),
            branch_length=_number(clade.branch_length),
            confidence=_number(clade.confidence),
            children=[],
            leaf_count=leaf_counts[clade],
        )
        available = max_nodes - count - len(stack) if depth < max_depth else 0
        children = clade.clades[:available]
        if len(children) < len(clade.clades):
            node["truncated"] = truncated = True
        node["children"] = [{} for _ in children]
        stack.extend(
            (child, projection, depth + 1)
            for child, projection in reversed(list(zip(children, node["children"])))
        )
    return dict(
        root=root,
        leaf_count=leaf_counts[tree.root],
        rooted=tree.rooted,
        node_count=count,
        truncated=truncated,
    )
