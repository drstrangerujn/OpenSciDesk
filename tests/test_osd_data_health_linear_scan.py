"""PII pre-check on long cells: same categories, linear time."""

from __future__ import annotations

import csv
import random
import time
from pathlib import Path

import pytest

from openscidesk.preview import data_health
from openscidesk.preview.data_health import inspect_data_health

_ATOMS = [
    "@", ".", "-", "a", "Z9", "_%+", "é", "٣", "１", "138", "00138000", "+86 ",
    "2024-01-02", "20240102", "12 Main St", "a@b.c", "a@b", "@b.co", "x@-.y",
    "@@", "a@b..c", "\n", " ", "\t", "11010519491231002X", "13800001111",
]


def _reference_categories(value: str) -> set[str]:
    """The un-short-circuited scan: every pattern on every cell."""
    s = value.strip()
    cats: set[str] = set()
    if not s:
        return cats
    if data_health._SSN_RE.search(s) or any(
        data_health.is_valid_prc_id_18(match)
        for match in data_health._PRC_TEXT_RE.findall(s)
    ):
        cats.add("prc_national_id")
    if data_health._find_phone(s) is not None:
        cats.add("phone")
    if data_health._EMAIL_RE.search(s):
        cats.add("email")
    if data_health._looks_like_address(s):
        cats.add("address")
    if (
        data_health._DATE_VALUE_RE.fullmatch(s)
        and data_health._parse_date_like(s) is not None
    ):
        cats.add("dob")
    return cats


def test_cell_categories_match_the_original_scan() -> None:
    rng = random.Random(20261228)
    seen: set[str] = set()
    for _ in range(20_000):
        cell = "".join(rng.choices(_ATOMS, k=rng.randint(0, 8)))
        expected = _reference_categories(cell)
        assert data_health._cell_categories(cell) == expected, cell
        seen |= expected
    assert {"email", "phone", "address", "dob", "prc_national_id"} <= seen


@pytest.mark.parametrize("unit", ["ACGT", "a.b-", "A1%+", "x@", "@", "a@b"])
def test_long_cell_is_scanned_in_linear_time(unit: str) -> None:
    # The original email pattern needed about 20 s for each of the first three.
    cell = (unit * 120_000)[:120_000]
    started = time.perf_counter()
    data_health._cell_categories(cell)
    assert time.perf_counter() - started < 2.0


def test_sequence_table_health_card(tmp_path: Path) -> None:
    rng = random.Random(7)
    path = tmp_path / "sequences.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["gene", "cds", "contact"])
        for i in range(300):
            cds = "".join(rng.choices("ACGT", k=4000))
            writer.writerow([f"g{i}", cds, f"lab{i}@example.org"])
    started = time.perf_counter()
    card = inspect_data_health(path)
    assert time.perf_counter() - started < 5.0
    assert card["row_count"] == 300
    assert [f["column"] for f in card["pii"]["findings"]] == ["contact"]
    assert card["pii"]["findings"][0]["categories"] == ["email"]
