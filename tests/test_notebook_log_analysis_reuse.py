"""The Notebook log reuses stored Cell metadata instead of re-parsing source."""

from __future__ import annotations

import random

import pytest

from openai4s.agent.actions import is_completion_only_cell
from openai4s.execution import dependencies
from openai4s.execution.dependencies import analyze_code, compute_stale_cells
from openai4s.server import execution_views


def _cell(**overrides):
    code = overrides.pop("code", "y = x + 1\ndel z\n")
    return {
        "producing_cell_id": "c1",
        "code": code,
        "language": "python",
        "origin": "agent",
        "visibility": "scientific",
        "pin": False,
        "replay_policy": "conditional",
        **analyze_code(code).as_record(),
        **overrides,
    }


def test_complete_row_is_projected_without_parsing(monkeypatch):
    cell = _cell()
    expected = execution_views._with_dependency_defaults(cell)

    def refuse(*_args, **_kwargs):
        raise AssertionError("stored metadata must be reused")

    monkeypatch.setattr(execution_views, "analyze_code", refuse)
    assert execution_views._with_dependency_defaults(cell) == expected
    assert expected["variable_reads"] == ["x"]
    assert expected["variable_writes"] == ["y"]
    assert expected["variable_deletes"] == ["z"]


@pytest.mark.parametrize(
    "field",
    [
        "code_hash",
        "variable_reads",
        "variable_writes",
        "variable_deletes",
        "mutation_uncertain",
    ],
)
def test_legacy_row_missing_one_field_is_still_analysed(field):
    complete = execution_views._with_dependency_defaults(_cell())
    legacy = _cell()
    del legacy[field]
    assert execution_views._with_dependency_defaults(legacy) == complete


def test_stored_values_win_over_static_analysis():
    row = _cell(code_hash=None, variable_reads=["stored"], mutation_uncertain=1)
    projected = execution_views._with_dependency_defaults(row)
    assert projected["variable_reads"] == ["stored"]
    assert projected["mutation_uncertain"] is True
    assert projected["code_hash"] == analyze_code(row["code"]).code_hash


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("host.submit_output({'a': 1})", True),
        ("host.submit_output(compute())", False),
        ("x = 1", False),
        ("# café\nx = 1", False),
        # Fullwidth letters fold to the same identifier.
        ("host.\uff53ubmit_output(1)", True),
        ("host.submit_output(", False),
        ("", False),
    ],
)
def test_completion_only_detection(code, expected):
    assert is_completion_only_cell(code) is expected


def test_repeated_identity_does_not_repeat_a_reason():
    # Two legacy rows sharing an identity emit the same text for Cell 0.
    cells = [
        {"producing_cell_id": "a", "variable_writes": ["x"]},
        {"producing_cell_id": "dup", "mutation_uncertain": True},
        {"producing_cell_id": "dup", "mutation_uncertain": True},
    ]
    reasons = [row["stale_reasons"] for row in compute_stale_cells(cells)]
    text = "dup may have mutated unknown namespace state"
    assert reasons == [[text], [text], []]


def test_random_sessions_never_repeat_a_reason():
    rng = random.Random(11)
    for _ in range(60):
        cells = [
            {
                "producing_cell_id": f"c{rng.randrange(12)}",
                "state_revision": rng.randrange(4),
                "variable_reads": rng.sample("abcd", rng.randrange(3)),
                "variable_writes": rng.sample("abcd", rng.randrange(3)),
                "variable_deletes": rng.sample("abcd", rng.randrange(2)),
                "mutation_uncertain": rng.random() < 0.3,
            }
            for _ in range(20)
        ]
        for row in compute_stale_cells(cells):
            assert len(row["stale_reasons"]) == len(set(row["stale_reasons"]))


def test_empty_lists_normalize_to_an_empty_tuple():
    for value in ([], (), None, "", "x", 0):
        assert dependencies.normalize_string_list(value) == ()
