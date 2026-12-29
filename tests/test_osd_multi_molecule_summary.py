"""A file with several molecules is not described by its first one."""

from __future__ import annotations

import pytest

from openai4s.server.evidence_adapters import adapt_structure


def _block(name, atoms):
    lines = [name, "", "", f"{atoms:3d}  0  0  0  0  0  0  0  0  0999 V2000"]
    lines += ["    0.0000    0.0000    0.0000 C   0  0"] * atoms
    return "\n".join([*lines, "M  END"]) + "\n"


def _summary(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text)
    answer = adapt_structure(path, version_id="v1", artifact_id="a1")
    assert answer["complete"] is True, answer
    return answer["summary"]


@pytest.mark.parametrize(
    "name, text, first",
    [
        ("hits.smi", "CCO ethanol\nc1ccccc1 benzene\n\nC methane\n", 3),
        ("hits.sdf", "$$$$\n".join(_block(f"m{n}", n) for n in (4, 9, 2)), 4),
    ],
)
def test_a_library_reports_how_many_molecules_it_holds(tmp_path, name, text, first):
    summary = _summary(tmp_path, name, text)
    assert summary["molecule_count"] == 3
    assert summary["first_molecule"]["atom_count"] == first
    assert "atom_count" not in summary  # the Reviewer compares claims with this


@pytest.mark.parametrize(
    "name, text, atoms",
    [
        ("one.smi", "# a comment\nCCO ethanol\n", 3),
        ("one.sdf", _block("m", 5) + "> <IC50>\n12\n\n$$$$\n", 5),
        ("one.mol", _block("m", 7), 7),
    ],
)
def test_a_single_molecule_is_described_as_before(tmp_path, name, text, atoms):
    summary = _summary(tmp_path, name, text)
    assert summary["atom_count"] == atoms
    assert "molecule_count" not in summary
