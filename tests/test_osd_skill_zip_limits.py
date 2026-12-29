"""Scanning a skill ZIP must not unpack more than a manifest can need."""

from __future__ import annotations

import zipfile

import pytest

from openscidesk.domain_packs.skill_importer import SkillImporter

MANIFEST = b"---\nname: demo\ndescription: d\nlicense: MIT\n---\n# Demo\n"


def test_an_oversized_manifest_is_refused_before_it_is_unpacked(tmp_path, monkeypatch):
    archive = tmp_path / "bomb.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("demo/SKILL.md", MANIFEST + b" " * (64 << 20))
    assert archive.stat().st_size < 200_000
    unpacked: list[str] = []
    real = zipfile.ZipFile.read
    monkeypatch.setattr(
        zipfile.ZipFile,
        "read",
        lambda self, name, *a, **k: unpacked.append(name) or real(self, name, *a, **k),
    )
    with pytest.raises(ValueError, match="too large"):
        SkillImporter(tmp_path / "data").scan_zip(archive)
    assert unpacked == []


def test_too_many_skills_are_refused(tmp_path):
    archive = tmp_path / "many.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for index in range(257):
            zf.writestr(f"s{index}/SKILL.md", MANIFEST)
    with pytest.raises(ValueError, match="too many skills"):
        SkillImporter(tmp_path / "data").scan_zip(archive)


def test_an_ordinary_zip_still_imports(tmp_path):
    archive = tmp_path / "ok.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("demo/SKILL.md", MANIFEST)
        zf.writestr("demo/data.txt", b"x" * (2 << 20))
    importer = SkillImporter(tmp_path / "data")
    assert [row["name"] for row in importer.import_zip(archive)] == ["demo"]
    copied = tmp_path / "data" / "imported_skills" / "demo" / "data.txt"
    assert copied.stat().st_size == 2 << 20
