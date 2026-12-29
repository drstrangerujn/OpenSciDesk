"""Checkpoints of one session share the steps of their recovery recipes."""

from __future__ import annotations

import json
import random
import sqlite3

import pytest

from openai4s.server.recovery_control import _restorable
from openai4s.storage.recipe_parts import RecipeParts, canonical_json
from openai4s.store import Store

MARKER = "session-recipe-parts"


@pytest.fixture
def store(tmp_path):
    opened = Store(tmp_path / "store.db")
    yield opened
    opened.close()


def _step(index, lines=40):
    return {
        "kind": "replay_cell",
        "payload": {"cell_id": f"c{index}", "code": f"value_{index} = 1\n" * lines},
        "replay_policy": "safe",
    }


def _recipe(cells, artifacts=0):
    return {
        "version": 1,
        "steps": [
            {"kind": "hydrate_workspace", "payload": {"tree_id": f"t{cells // 3}"}},
            *(_step(index) for index in range(cells)),
        ],
        "required_symbols": {"python": [f"value_{i}" for i in range(cells)]},
        "artifact_hashes": {f"out/π{i}.csv": f"{i:064x}" for i in range(artifacts)},
        "environment_requirements": {},
        "summary": {"state_cells": cells},
    }


def _save(store, root, recipe, **fields):
    return store.create_session_checkpoint(
        root_frame_id=root,
        branch_id=fields.pop("branch_id", root),
        reason="cursor_cell",
        workspace_tree_id=None,
        recovery_recipe=recipe,
        **fields,
    )


def _root(store, name="long"):
    return store.new_frame(name=name, project_id="default")


def _sql(store, text, *params):
    return store._session_snapshots._connection.execute(text, params)


def _stored(store, checkpoint):
    return _sql(
        store,
        "SELECT recovery_recipe FROM session_checkpoints WHERE checkpoint_id=?",
        checkpoint["checkpoint_id"],
    ).fetchone()[0]


def _as_written_in_full(recipe):
    """The exact value, key order included, that a full row reads back as."""
    return json.dumps(json.loads(canonical_json(recipe)))


def test_a_long_session_stores_each_step_once(store):
    root = _root(store)
    recipes = [_recipe(cells, artifacts=cells) for cells in range(120)]
    made = [_save(store, root, recipe) for recipe in recipes]

    for checkpoint, recipe in zip(made, recipes):
        expected = _as_written_in_full(recipe)
        assert json.dumps(checkpoint["recovery_recipe"]) == expected
        read = store.get_session_checkpoint(checkpoint["checkpoint_id"])
        assert json.dumps(read["recovery_recipe"]) == expected
    listed = store.list_session_checkpoints(root, limit=1000)
    by_id = {item["checkpoint_id"]: item["recovery_recipe"] for item in listed}
    assert by_id == {
        checkpoint["checkpoint_id"]: json.loads(canonical_json(recipe))
        for checkpoint, recipe in zip(made, recipes)
    }

    in_full = sum(len(canonical_json(recipe)) for recipe in recipes)
    [rows] = _sql(
        store, "SELECT SUM(LENGTH(recovery_recipe)) FROM session_checkpoints"
    ).fetchone()
    [parts] = _sql(
        store, "SELECT SUM(LENGTH(body)) FROM session_recipe_parts"
    ).fetchone()
    assert (rows + parts) * 15 < in_full


def test_a_short_recipe_is_written_as_before(store):
    root = _root(store)
    recipe = {"version": 1, "steps": [_step(0, lines=2)], "artifact_hashes": {"a": "b"}}

    checkpoint = _save(store, root, recipe)

    assert _stored(store, checkpoint) == canonical_json(recipe)
    assert _sql(store, "SELECT COUNT(*) FROM session_recipe_parts").fetchone()[0] == 0


def test_rows_from_before_this_format_are_read_unchanged(store):
    root = _root(store)
    old, new = _save(store, root, _recipe(30)), _save(store, root, _recipe(31))
    _sql(
        store,
        "UPDATE session_checkpoints SET recovery_recipe=? WHERE checkpoint_id=?",
        canonical_json(_recipe(30, artifacts=5)),
        old["checkpoint_id"],
    )

    by_id = {
        item["checkpoint_id"]: item["recovery_recipe"]
        for item in store.list_session_checkpoints(root)
    }

    assert by_id == {
        old["checkpoint_id"]: _recipe(30, artifacts=5),
        new["checkpoint_id"]: _recipe(31),
    }


@pytest.mark.parametrize("text", ["{broken", "", "null", "[1]", '{"format":'])
def test_an_unreadable_row_reads_as_it_did(store, text):
    root = _root(store)
    checkpoint = _save(store, root, _recipe(30))
    _sql(store, "UPDATE session_checkpoints SET recovery_recipe=?", text)

    recipe = store.get_session_checkpoint(checkpoint["checkpoint_id"])[
        "recovery_recipe"
    ]

    try:
        assert recipe == json.loads(text)
    except ValueError:
        assert recipe == {}


def test_a_missing_part_refuses_recovery(store):
    root = _root(store)
    checkpoint = _save(store, root, _recipe(30))
    _sql(
        store,
        "DELETE FROM session_recipe_parts WHERE part_id="
        "(SELECT MAX(part_id) FROM session_recipe_parts)",
    )

    damaged = store.get_session_checkpoint(checkpoint["checkpoint_id"])

    assert damaged["recovery_recipe"] == {}
    assert _restorable(damaged)[0] is False


def test_code_from_before_this_format_refuses_the_row(store):
    """It reads the row as plain JSON and accepts version 1 only."""
    row = json.loads(_stored(store, _save(store, _root(store), _recipe(30))))

    assert row["format"] == MARKER
    assert int(row["version"]) != 1
    assert "steps" not in row


def test_a_part_of_another_session_is_never_read(store):
    mine, other = _root(store, "mine"), _root(store, "other")
    _save(store, other, _recipe(30))
    checkpoint = _save(store, mine, _recipe(30))
    [theirs] = _sql(
        store,
        "SELECT MIN(part_id) FROM session_recipe_parts WHERE root_frame_id=?",
        other,
    ).fetchone()
    row = json.loads(_stored(store, checkpoint))
    row["parts"]["steps"][0] = theirs
    _sql(
        store,
        "UPDATE session_checkpoints SET recovery_recipe=? WHERE checkpoint_id=?",
        canonical_json(row),
        checkpoint["checkpoint_id"],
    )

    read = store.get_session_checkpoint(checkpoint["checkpoint_id"])

    assert read["recovery_recipe"] == {}


@pytest.mark.parametrize(
    "recipe",
    [
        {"format": MARKER, "version": 2, "rest": {}, "parts": {"steps": [1, 2]}},
        {"format": MARKER, "version": 2, "rest": {"a": 1}, "parts": {}, "steps": []},
        {"format": MARKER, "steps": [_step(i) for i in range(30)], "parts": "x"},
        {"format": MARKER, "artifact_hashes": {"a": None}, "Zed": 1},
        {"steps": tuple(_step(i) for i in range(30)), "artifact_hashes": [1]},
        {"steps": ["x" * 5000, None, 3, [1], "x" * 5000]},
        {"steps": "x" * 9000, "artifact_hashes": {f"n{i}": [i] for i in range(900)}},
        {"steps": [_step(i) for i in range(30)], "artifact_hashes": {1: "a", 2: "b"}},
        ["x" * 9000],
    ],
)
def test_unusual_recipes_read_back_as_given(store, recipe):
    root = _root(store)
    _save(store, root, _recipe(30))

    checkpoint = _save(store, root, recipe)

    assert json.dumps(checkpoint["recovery_recipe"]) == _as_written_in_full(recipe)
    assert checkpoint["recovery_recipe"] == json.loads(canonical_json(recipe))


def test_random_edits_read_back_as_given(store):
    rng = random.Random(5)
    root, recipe = _root(store), _recipe(20, artifacts=20)
    for turn in range(150):
        steps = recipe["steps"]
        for _ in range(rng.randrange(4)):
            steps.insert(rng.randrange(len(steps) + 1), _step(rng.randrange(60)))
        if rng.random() < 0.3:
            del steps[rng.randrange(len(steps))]
        recipe["artifact_hashes"][f"n{rng.randrange(40)}"] = str(turn)
        checkpoint = _save(store, root, recipe)
        assert json.dumps(checkpoint["recovery_recipe"]) == _as_written_in_full(recipe)


def test_a_failed_checkpoint_leaves_no_parts(store):
    root = _root(store)
    store.ensure_session_branch(root_frame_id=root, branch_id=root)

    def fail(**fields):
        raise RuntimeError("stop")

    store._session_snapshots.set_revert_commit_hook(fail)
    with pytest.raises(RuntimeError, match="stop"):
        _save(store, root, _recipe(30), metadata={"reverted_to": "cp-x"})

    assert _sql(store, "SELECT COUNT(*) FROM session_recipe_parts").fetchone()[0] == 0


def test_a_part_stored_meanwhile_by_another_process_is_used(store):
    root = _root(store)
    first = _save(store, root, _recipe(30))
    parts = RecipeParts(store._session_snapshots._connection)
    listed = json.loads(_stored(store, first))["parts"]["steps"]

    for index, part in enumerate(listed):
        body = canonical_json(_recipe(30)["steps"][index])
        assert parts._part_id(root, body, {}) == part


def test_deleting_a_session_deletes_its_parts_only(store):
    gone, kept = _root(store, "gone"), _root(store, "kept")
    _save(store, gone, _recipe(30))
    checkpoint = _save(store, kept, _recipe(30))

    result = store.delete_frame(gone)

    roots = _sql(store, "SELECT DISTINCT root_frame_id FROM session_recipe_parts")
    assert [row[0] for row in roots] == [kept]
    assert "session_recipe_parts" not in result["deleted_rows"]
    read = store.get_session_checkpoint(checkpoint["checkpoint_id"])
    assert read["recovery_recipe"] == _recipe(30)


def test_agent_sql_cannot_read_the_parts(store):
    _save(store, _root(store), _recipe(30))
    with pytest.raises(Exception, match="session_recipe_parts"):
        store.query("SELECT body FROM session_recipe_parts")


def test_a_database_from_before_this_format_opens(tmp_path):
    path = tmp_path / "old.db"
    first = Store(path)
    root = _root(first)
    checkpoint = _save(first, root, _recipe(3))
    first.close()
    raw = sqlite3.connect(path)
    raw.execute("DROP TABLE session_recipe_parts")
    raw.execute(
        "UPDATE session_checkpoints SET recovery_recipe=?",
        (canonical_json(_recipe(30)),),
    )
    raw.commit()
    raw.close()

    again = Store(path)
    try:
        read = again.get_session_checkpoint(checkpoint["checkpoint_id"])
        assert read["recovery_recipe"] == _recipe(30)
        later = _save(again, root, _recipe(31))
        assert later["recovery_recipe"] == _recipe(31)
    finally:
        again.close()
