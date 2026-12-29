"""The numbers the scientific review compares an answer with must be right."""

from __future__ import annotations

import json
import math

import pytest

from openai4s.server.evidence_adapters import adapt_artifact
from openai4s.server.scientific_review import ScientificReviewService


def _adapt(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return adapt_artifact(path, filename=name, version_id="v1", artifact_id="a1")


def _findings(adapter, answer):
    service = ScientificReviewService(store=None, config=None)
    snapshot = {
        "candidate_answer": answer,
        "artifacts": [],
        "adapters": [adapter],
        "complete": True,
    }
    return [row["reproduction"] for row in service.inspect_snapshot(snapshot)]


AGES = "age\n45\n45\n46\n"  # mean 45.3333…


@pytest.mark.parametrize("claimed", ["45.3", "45.33", "45.333333", "45", "4.53e1"])
def test_a_correctly_rounded_mean_is_accepted(tmp_path, claimed):
    adapter = _adapt(tmp_path, "t.csv", AGES)
    assert _findings(adapter, f"The mean of age = {claimed}.") == []


@pytest.mark.parametrize("claimed", ["45.34", "45.4", "45.30", "46", "4.6e1", "-45.33"])
def test_a_wrong_mean_is_still_reported(tmp_path, claimed):
    adapter = _adapt(tmp_path, "t.csv", AGES)
    assert len(_findings(adapter, f"The mean of age = {claimed}.")) == 1


@pytest.mark.parametrize(
    ("values", "claimed", "accepted"),
    [
        ("0.0012\n0.0012", "1.2e-3", True),
        ("0.0012\n0.0012", "1.3e-3", False),
        ("0.0000002\n0.0000002", "0.0000009", False),
        ("1234.5\n1234.5", "1,234.5", True),
        ("1234.5\n1234.5", "1,235.5", False),
        ("0.125\n0.125", "0.13", True),
    ],
)
def test_other_ways_to_write_a_mean(tmp_path, values, claimed, accepted):
    adapter = _adapt(tmp_path, "t.csv", f"x\n{values}\n")
    assert (_findings(adapter, f"mean = {claimed}") == []) is accepted


@pytest.mark.parametrize("blank", ["", "NA", "nan", "NaN", "N/A", "null", "<NA>"])
def test_missing_cells_are_counted_however_they_are_written(tmp_path, blank):
    adapter = _adapt(tmp_path, "t.csv", f"id,age\n1,40\n2,{blank}\n3,50\n")
    age = adapter["summary"]["columns"]["age"]
    assert age == {"null_count": 1, "min": 40, "max": 50, "mean": 45, "sum": 90}
    assert _findings(adapter, "missing values in age = 1") == []
    assert _findings(adapter, "There are no missing values.") == ["age null_count=1"]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("t.csv", "x\n1\ninf\n"),
        ("t.csv", "x\n1e308\n1e308\n"),
        ("t.json", '[{"x": 1}, {"x": NaN}, {"x": Infinity}]'),
    ],
)
def test_a_summary_never_holds_a_number_the_digest_refuses(tmp_path, name, text):
    adapter = _adapt(tmp_path, name, text)
    assert adapter["complete"] is True
    json.dumps(adapter, allow_nan=False)


def test_a_parquet_column_with_infinity(tmp_path):
    pd = pytest.importorskip("pandas")
    pytest.importorskip("pyarrow")
    path = tmp_path / "t.parquet"
    pd.DataFrame({"x": [1.0, math.inf], "y": [1.0, 3.0]}).to_parquet(path)
    adapter = adapt_artifact(
        path, filename="t.parquet", version_id="v1", artifact_id="a1"
    )
    json.dumps(adapter, allow_nan=False)
    assert adapter["summary"]["columns"]["y"]["mean"] == 2


def test_the_column_count_covers_a_wide_table(tmp_path):
    header = ",".join(f"g{i}" for i in range(200))
    row = ",".join("1" for _ in range(200))
    summary = _adapt(tmp_path, "t.csv", f"{header}\n{row}\n")["summary"]
    assert summary["column_count"] == 200
    assert len(summary["columns"]) == 64


def test_a_byte_order_mark_is_not_part_of_the_first_column(tmp_path):
    adapter = _adapt(tmp_path, "t.csv", "\ufeffage\n40\n")
    assert list(adapter["summary"]["columns"]) == ["age"]


@pytest.mark.parametrize(
    ("smiles", "atoms"),
    [
        ("CCO", 3),
        ("c1ccccc1", 6),
        ("Cc1ccccc1", 7),
        ("CC(=O)Oc1ccccc1C(=O)O", 13),  # aspirin
        ("CN1C=NC2=C1C(=O)N(C(=O)N2C)C", 14),  # caffeine
        ("ClCCBr", 4),
        ("[Na+].[Cl-]", 2),
        ("C[C@@H](N)C(=O)O", 6),  # alanine
        ("CCO Ethanol", 3),
    ],
)
def test_atoms_in_a_smiles_string(tmp_path, smiles, atoms):
    adapter = _adapt(tmp_path, "m.smi", smiles + "\n")
    assert adapter["complete"] is True
    assert adapter["summary"]["atom_count"] == atoms


@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        ("  3  2  0  0  0  0  0  0  0  0999 V2000", (3, 2)),
        ("100105  0  0  0  0  0  0  0  0999 V2000", (100, 105)),
        ("  0  0  0     0  0            999 V3000\nM  V30 BEGIN CTAB\n"
         "M  V30 COUNTS 1200 1250 0 0 0", (1200, 1250)),
        ("  3  2", (3, 2)),
    ],
)
def test_atoms_and_bonds_in_a_mol_file(tmp_path, counts, expected):
    summary = _adapt(tmp_path, "m.mol", f"name\n  prog\n\n{counts}\n")["summary"]
    assert (summary["atom_count"], summary["bond_count"]) == expected


def test_a_v3000_file_without_counts_is_not_read_as_empty(tmp_path):
    adapter = _adapt(tmp_path, "m.mol", "name\n  prog\n\n  0  0  0  999 V3000\n")
    assert adapter["complete"] is False
