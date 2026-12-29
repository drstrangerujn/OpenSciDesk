"""A saved compound library is not described by its first molecule alone."""

from __future__ import annotations

import pytest

from openai4s.server.artifact_workbench import is_benzene, structure_summary

_MOL = """{title}
  test

  2  1  0  0  0  0            999 V2000
    0.0000    0.0000    0.0000 {atom}   0  0
    1.5000    0.0000    0.0000 C   0  0
  1  2  1  0
M  END
"""


def test_a_smiles_library_reports_how_many_molecules_it_holds() -> None:
    text = "# screening set\nc1ccccc1 benzene\nCCO ethanol\n\nO water\n"
    summary = structure_summary(text, "set.smi")
    assert summary["molecule_count"] == 3
    assert summary["carbon_count"] is None
    assert summary["first_molecule"]["smiles"] == "c1ccccc1"
    assert not is_benzene(summary)


def test_an_sdf_library_reports_how_many_molecules_it_holds() -> None:
    records = [_MOL.format(title=name, atom=atom) for name, atom in ("AN", "BO")]
    summary = structure_summary("$$$$\n".join(records) + "$$$$\n", "set.sdf")
    assert summary["molecule_count"] == 2
    assert summary["bond_count"] is None
    assert summary["first_molecule"]["title"] == "A"


def test_one_molecule_is_described_as_before() -> None:
    one = structure_summary("# drawn\nc1ccccc1 benzene\n", "one.smi")
    assert one["carbon_count"] == 6 and is_benzene(one)
    for text in (_MOL, _MOL + "$$$$\n"):
        one = structure_summary(text.format(title="A", atom="N"), "one.sdf")
        assert (one["carbon_count"], one["bond_count"]) == (1, 1)
        assert "molecule_count" not in one


@pytest.mark.parametrize(
    "smiles, carbons",
    [
        ("CCO", 2),
        ("c1ccccc1", 6),
        ("Cc1ccccc1", 7),
        ("ClCCl", 1),
        ("CC(=O)Oc1ccccc1C(=O)O", 9),
        ("C[C@H](N)C(=O)O", 3),
        ("[Co+2]", 0),
        ("[13CH4]", 1),
        ("c1cc[nH]c1", 4),
        ("[Cl-].[Ca+2]", 0),
    ],
)
def test_carbons_are_counted_in_aromatic_rings_too(smiles, carbons) -> None:
    assert structure_summary(smiles, "one.smi")["carbon_count"] == carbons
