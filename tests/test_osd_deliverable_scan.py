"""Deliverable discovery: one directory pass, same files and names."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from openscidesk.documents import deliverable_bundle
from openscidesk.documents.deliverable_bundle import export_deliverable_bundle


def _touch(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _discover(workspace: Path, out: Path) -> list[str]:
    root = workspace.resolve()
    found = deliverable_bundle._discover_files(
        root, out.resolve(), out.resolve().parent / f"{out.name}.zip", ()
    )
    return [path.relative_to(root).as_posix() for path in found]


def test_discovers_recognized_files_and_skips_the_rest(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    for name in ("b.PNG", "a.csv", "notes.txt", "sub/c.pdf", "sub/deep/d.svg", ".png"):
        _touch(ws / name)
    for name in (".git/x.png", "node_modules/y.png", ".out_bundle/z.png", "sub/.venv/v.csv"):
        _touch(ws / name)
    (ws / "folder.png").mkdir()
    _touch(ws / "folder.png" / "inner.csv")
    assert _discover(ws, ws / ".out_bundle") == [
        "a.csv", "b.PNG", "folder.png/inner.csv", "sub/c.pdf", "sub/deep/d.svg",
    ]


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_symlinks_resolve_inside_and_never_escape(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _touch(ws / "real.png")
    _touch(ws / "data" / "t.csv")
    _touch(tmp_path / "outside" / "secret.png")
    (ws / "alias.txt").symlink_to(ws / "real.png")
    (ws / "leak.png").symlink_to(tmp_path / "outside" / "secret.png")
    (ws / "leakdir").symlink_to(tmp_path / "outside", target_is_directory=True)
    (ws / "again").symlink_to(ws / "data", target_is_directory=True)
    (ws / "gone.png").symlink_to(ws / "missing.png")
    (ws / "loop.png").symlink_to(ws / "loop.png")
    # A link counts as the file it names, as before; the export dedupes later.
    assert _discover(ws, tmp_path / "out") == ["real.png", "real.png", "data/t.csv"]


def test_unrelated_files_are_not_resolved(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "ws"
    for i in range(200):
        _touch(ws / "run" / f"log{i}.txt")
    _touch(ws / "fig.png")
    root, out = ws.resolve(), tmp_path.resolve() / "out"
    calls = []
    real = Path.resolve
    monkeypatch.setattr(
        Path, "resolve", lambda self, *a, **k: calls.append(self) or real(self, *a, **k)
    )
    assert deliverable_bundle._discover_files(root, out, None, ()) == [root / "fig.png"]
    assert calls == []


def test_vector_siblings_list_each_directory_once(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "ws"
    for i in range(30):
        _touch(ws / f"fig{i}.png")
        if i % 2:
            _touch(ws / f"fig{i}.SVG")
    (ws / "fig0.pdf").mkdir()
    listed = []
    real = deliverable_bundle._vector_stems
    monkeypatch.setattr(
        deliverable_bundle, "_vector_stems", lambda d: listed.append(d) or real(d)
    )
    result = export_deliverable_bundle(ws, tmp_path / "out", make_zip=False)
    missing = {w for w in result["warnings"] if "no vector sibling" in w}
    assert missing == {
        f"PNG has no vector sibling (.pdf/.svg): fig{i}.png" for i in range(0, 30, 2)
    }
    assert listed == [ws.resolve()]


def test_same_named_figures_keep_their_numbering(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _touch(ws / "a" / "umap_3.png")
    for sample in ("b", "c", "d", "e"):
        _touch(ws / sample / "umap.png")
    export_deliverable_bundle(ws, tmp_path / "out", make_zip=False)
    names = sorted(p.name for p in (tmp_path / "out" / "01_figures").iterdir())
    assert names == ["umap.png", "umap_2.png", "umap_3.png", "umap_4.png", "umap_5.png"]
