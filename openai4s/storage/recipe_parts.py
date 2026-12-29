"""Shared storage for the recovery recipes of one session's checkpoints.

A checkpoint is captured after every message and every Cell, and its recovery
recipe holds one step, source included, for each earlier Cell. Written out in
full each time, the recipes of a long session outweigh everything else in the
database. Consecutive recipes differ by a step or two, so each distinct step is
stored once per session here, and the checkpoint row lists the steps it uses.

The row keeps ``version: 2`` beside its marker. Code from before this format
accepts version 1 only, so it reports such a checkpoint as having no supported
recovery recipe instead of restoring from an empty one. Rows written before
this format stay as they are and are read as before.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable, Mapping
from typing import Any

# AUTOINCREMENT: an id is never used again, so a row can never point at a step
# that was stored after the one it meant had been deleted.
RECIPE_PARTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS session_recipe_parts (
    part_id               INTEGER PRIMARY KEY AUTOINCREMENT,
    root_frame_id         TEXT NOT NULL,
    digest                BLOB NOT NULL,
    body                  TEXT NOT NULL,
    UNIQUE(root_frame_id, digest)
);
"""

_FORMAT = "session-recipe-parts"
_VERSION = 2
#: A recipe smaller than this is written in full, as before.
_MIN_SHARED_CHARS = 4096
_ID_BATCH = 500
#: How a row that lists parts begins. Canonical JSON sorts the keys.
_ROW_START = f'{{"format":"{_FORMAT}",'


def canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _split(recipe: Any) -> tuple[dict[str, Any], dict[str, list[str]]]:
    """The recipe without the lists that grow, and the items of those lists."""

    rest = dict(recipe)
    items: dict[str, list[str]] = {}
    steps = recipe.get("steps")
    if isinstance(steps, (list, tuple)) and steps:
        items["steps"] = [canonical_json(step) for step in steps]
        del rest["steps"]
    hashes = recipe.get("artifact_hashes")
    if isinstance(hashes, dict) and hashes and all(type(k) is str for k in hashes):
        # In key order, which is the order canonical JSON gives them.
        items["artifact_hashes"] = [
            canonical_json([name, hashes[name]]) for name in sorted(hashes)
        ]
        del rest["artifact_hashes"]
    return rest, items


class RecipeParts:
    """Encode and decode one repository's recipes.

    Callers hold the store lock. ``encode`` writes in the caller's transaction,
    so a step exists exactly when the checkpoint that introduced it does.
    """

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def encode(self, root_frame_id: str, recipe: Any) -> str:
        """The text to keep in the checkpoint row."""

        if not isinstance(recipe, dict) or not all(type(k) is str for k in recipe):
            return canonical_json(recipe)
        rest, items = _split(recipe)
        size = sum(len(body) for bodies in items.values() for body in bodies)
        # A recipe that carries the marker itself (one can be imported) is
        # always wrapped, so that it reads back as data.
        if size < _MIN_SHARED_CHARS and recipe.get("format") != _FORMAT:
            return canonical_json(recipe)
        known = {
            bytes(row[0]): int(row[1])
            for row in self._connection.execute(
                "SELECT digest,part_id FROM session_recipe_parts "
                "WHERE root_frame_id=?",
                (root_frame_id,),
            )
        }
        parts = {
            key: [self._part_id(root_frame_id, body, known) for body in bodies]
            for key, bodies in items.items()
        }
        return canonical_json(
            {"format": _FORMAT, "version": _VERSION, "rest": rest, "parts": parts}
        )

    def _part_id(self, root_frame_id: str, body: str, known: dict[bytes, int]) -> int:
        digest = hashlib.sha256(body.encode("utf-8")).digest()
        part_id = known.get(digest)
        if part_id is None:
            cursor = self._connection.execute(
                "INSERT INTO session_recipe_parts(root_frame_id,digest,body) "
                "VALUES(?,?,?) ON CONFLICT(root_frame_id,digest) DO NOTHING",
                (root_frame_id, digest, body),
            )
            if cursor.rowcount == 1:
                part_id = int(cursor.lastrowid)
            else:  # another process stored it since `known` was read
                part_id = int(
                    self._connection.execute(
                        "SELECT part_id FROM session_recipe_parts "
                        "WHERE root_frame_id=? AND digest=?",
                        (root_frame_id, digest),
                    ).fetchone()[0]
                )
            known[digest] = part_id
        return part_id

    def fetch(self, rows: Iterable[tuple[str, str | None]]) -> list[StoredRecipe]:
        """Read what ``(root_frame_id, stored text)`` pairs refer to, in order.

        Only this needs the lock. ``StoredRecipe.load`` does the decoding, which
        takes most of the time for a list of long recipes.
        """

        recipes = [StoredRecipe(root, text) for root, text in rows]
        wanted: dict[str, set[int]] = {}
        for recipe in recipes:
            for ids in recipe.parts.values():
                wanted.setdefault(recipe.root_frame_id, set()).update(ids)
        bodies = {root: self._bodies(root, ids) for root, ids in wanted.items()}
        for recipe in recipes:
            recipe.bodies = bodies.get(recipe.root_frame_id, {})
        return recipes

    def _bodies(self, root_frame_id: str, ids: set[int]) -> dict[int, str]:
        found: dict[int, str] = {}
        ordered = sorted(ids)
        for start in range(0, len(ordered), _ID_BATCH):
            batch = ordered[start : start + _ID_BATCH]
            marks = ",".join("?" * len(batch))
            for row in self._connection.execute(
                "SELECT part_id,body FROM session_recipe_parts "
                f"WHERE part_id IN ({marks}) AND root_frame_id=?",
                (*batch, root_frame_id),
            ):
                found[int(row[0])] = row[1]
        return found


class StoredRecipe:
    """One row's recipe, with the shared parts it lists."""

    def __init__(self, root_frame_id: str, text: str | None) -> None:
        self.root_frame_id = root_frame_id
        self.bodies: Mapping[int, str] = {}
        self._text = text
        self._row: dict[str, Any] | None = None
        # The marker is looked for first: a row written in full can be large,
        # and it is decoded once, by `load`.
        if isinstance(text, str) and text.startswith(_ROW_START):
            value = _loads(text)
            if _is_shared(value):
                self._row = value

    @property
    def parts(self) -> dict[str, list[int]]:
        return self._row["parts"] if self._row is not None else {}

    def load(self) -> Any:
        """The recipe as it was given to ``encode``.

        One with a missing or unreadable part becomes ``{}``, as an unreadable
        row always has: recovery then refuses the checkpoint.
        """

        if self._row is None:
            return _loads(self._text)
        recipe = dict(self._row["rest"])
        try:
            for key, ids in self.parts.items():
                items = json.loads(
                    "[" + ",".join(self.bodies[part] for part in ids) + "]"
                )
                recipe[key] = dict(items) if key == "artifact_hashes" else items
        except (KeyError, TypeError, ValueError):
            return {}
        # Key order as it is read back from a row written in full.
        return {key: recipe[key] for key in sorted(recipe)}


def _loads(value: str | None) -> Any:
    try:
        return json.loads(value) if value is not None else {}
    except (TypeError, ValueError):
        return {}


def _is_shared(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and value.get("version") == _VERSION
        and isinstance(value.get("rest"), dict)
        and isinstance(value.get("parts"), dict)
        and all(
            isinstance(ids, list) and all(type(part) is int for part in ids)
            for ids in value["parts"].values()
        )
    )


__all__ = ["RECIPE_PARTS_SCHEMA", "RecipeParts", "StoredRecipe", "canonical_json"]
