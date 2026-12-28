"""A recovery recipe scans each Cell source once and still answers the same."""

import hashlib
import json

import pytest

from openai4s.server import recovery_recipe
from openai4s.server.recovery_recipe import build_recovery_recipe
from openai4s.server.session_domain import SessionDomainService

MANIFESTS = {
    language: {
        "bootstrap": {
            "version": 1,
            "language": language,
            "interpreter": "interpreter",
            "working_directory": "/work",
        }
    }
    for language in ("python", "r")
}


@pytest.fixture(autouse=True)
def _forget_sources():
    recovery_recipe._source_facts.clear()
    yield
    recovery_recipe._source_facts.clear()


def _cell(index, code, *, language="python", writes=("value",), **overrides):
    return {
        "producing_cell_id": f"cell-{index}",
        "state_revision": index,
        "language": language,
        "status": "ok",
        "code": code,
        "code_hash": hashlib.sha256(code.encode("utf-8")).hexdigest(),
        "variable_writes": list(writes),
        "replay_policy": "conditional",
        **overrides,
    }


def _compile(cells):
    return build_recovery_recipe(
        cells, generation_refs=MANIFESTS, artifact_hashes={"a.csv": "digest"}
    )


CASES = {
    "value = 1": [],
    "value = host.query('q')": None,
    "import random\nvalue = random.random()": [
        "Cell depends on uncaptured time or random state"
    ],
    "def broken(:\n": None,
    "alias = host\nvalue = alias.query('q')": None,
    "value.to_csv('out.csv')": [
        "recovery cell may write external state: to_csv",
    ],
}


def _reasons(recipe):
    return [step["payload"].get("manual_reasons") or [] for step in recipe["steps"]]


def test_a_remembered_source_gives_the_recipe_a_fresh_scan_gives():
    cells = [_cell(index, code) for index, code in enumerate(CASES)]
    cells.append(_cell(99, "value <- runif(3)", language="r"))

    first = _compile(cells)
    again = _compile(cells)
    recovery_recipe._source_facts.clear()
    fresh = _compile(cells)

    assert json.dumps(first) == json.dumps(again) == json.dumps(fresh)
    for expected, actual in zip(CASES.values(), _reasons(again)):
        if expected is not None:
            assert actual == expected
    assert _reasons(again)[-1] == ["Cell depends on uncaptured time or random state"]
    assert [step["replay_policy"] for step in again["steps"]].count("safe") >= 1


def test_only_a_new_source_is_scanned(monkeypatch):
    scanned = []
    for name in ("_python_host_usage", "_determinism_error"):
        original = getattr(recovery_recipe, name)

        def scan(code, language, original=original):
            scanned.append(code)
            return original(code, language)

        monkeypatch.setattr(recovery_recipe, name, scan)
    cells = [_cell(index, f"value = {index}") for index in range(20)]
    _compile(cells)
    assert len(scanned) == 40

    scanned.clear()
    _compile([*cells, _cell(20, "value = 'new'")])

    assert scanned == ["value = 'new'"] * 2


def test_the_same_text_in_another_language_is_another_source():
    code = "runif(3)"

    python, r = _reasons(
        _compile([_cell(0, code), _cell(1, code, language="r")]),
    )

    assert python == []
    assert r == ["Cell depends on uncaptured time or random state"]


def test_facts_of_the_record_are_never_remembered():
    """Status, hash, policy and symbols belong to a Cell, not to its source."""
    code = "value = 1"
    assert _reasons(_compile([_cell(0, code)])) == [[]]

    changed = [
        _cell(0, code, status="error"),
        _cell(1, code, code_hash="0" * 64),
        _cell(2, code, replay_policy="never"),
        _cell(3, code, mutation_uncertain=True),
        _cell(4, code, files_written=["out.csv"]),
        _cell(5, code, variable_reads=["missing"]),
    ]

    assert _reasons(_compile(changed)) == [
        ["Cell did not complete successfully"],
        ["recorded source hash does not match Cell source"],
        ["Cell replay policy is never"],
        ["Cell may mutate unknown namespace state"],
        ["Cell wrote external/workspace files"],
        ["unresolved input symbols: missing"],
    ]


def test_remembered_sources_are_bounded(monkeypatch):
    monkeypatch.setattr(recovery_recipe, "_SOURCE_FACTS_LIMIT", 6)
    cells = [_cell(index, f"value = {index}") for index in range(50)]

    first = _compile(cells)

    assert len(recovery_recipe._source_facts) == 6
    assert _compile(cells) == first
    held = repr(list(recovery_recipe._source_facts.items()))
    assert "value = 49" not in held


def test_a_scan_that_fails_is_tried_again():
    def fail():
        raise RecursionError("too deep")

    with pytest.raises(RecursionError):
        recovery_recipe._once_per_source("key", fail)

    assert recovery_recipe._once_per_source("key", lambda: "facts") == "facts"


class _BranchStore:
    """Two branches: ``child`` was forked from ``root`` after its second Cell."""

    def __init__(self):
        self.reads = []

    def list_cells(self, root_frame_id, *, branch_id=None):
        self.reads.append(branch_id)
        return {
            "root": [{"cell_index": index, "code": f"r{index}"} for index in (1, 2, 3)],
            "child": [{"cell_index": index, "code": f"c{index}"} for index in (4, 5)],
        }[branch_id]

    def get_session_branch(self, branch_id):
        return {
            "root": {"branch_id": "root", "root_frame_id": "root"},
            "child": {
                "branch_id": "child",
                "root_frame_id": "root",
                "base_checkpoint_id": "fork",
                "head_checkpoint_id": "fork",
            },
        }.get(branch_id)

    def get_session_checkpoint(self, checkpoint_id):
        return {
            "checkpoint_id": "fork",
            "root_frame_id": "root",
            "branch_id": "root",
            "cell_cursor": 2,
            "metadata": {},
        }


def test_a_cell_list_the_caller_already_read_is_not_read_again():
    service = object.__new__(SessionDomainService)
    service.store = _BranchStore()
    expected = service._branch_cells("root", "child")
    local = service.store.list_cells("root", branch_id="child")
    service.store.reads.clear()

    cells = service._branch_cells("root", "child", local_cells=local)

    assert cells == expected
    assert [cell["code"] for cell in cells] == ["r1", "r2", "c4", "c5"]
    assert service.store.reads == ["root"]
