"""Rebuild the knowledge search indexes and reclaim unused SQLite pages."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from openscidesk.migration.archive_search import sync_archive_index
from openscidesk.migration.evidence_memory import (
    connect_knowledge_db,
    default_data_dir,
    knowledge_db_path,
    rebuild_memory_fts,
)

_SPECIALIST_PREFIX = "osd.session_specialist."
_REVIEW_TURN_PREFIX = "osd.review.turn:"


def compact_knowledge_db(data_dir: Path | str) -> dict[str, Any]:
    """Compact an existing knowledge database and return a maintenance receipt."""
    db_path = knowledge_db_path(data_dir)
    if not db_path.is_file():
        raise FileNotFoundError(db_path)
    before_bytes = db_path.stat().st_size

    with closing(connect_knowledge_db(data_dir)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        legacy_names = (
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND (name='osd_fts' OR name GLOB 'osd_fts_*')"
        )
        before = {row[0] for row in conn.execute(legacy_names)}
        conn.execute("DROP TABLE IF EXISTS osd_fts")
        dropped_tables = sorted(before - {row[0] for row in conn.execute(legacy_names)})
        rebuild_memory_fts(conn)
        memory_rows = conn.execute("SELECT COUNT(*) FROM osd_memories").fetchone()[0]

    sync_archive_index(data_dir, force_rebuild=True)

    with closing(connect_knowledge_db(data_dir)) as conn:
        archive_rows = conn.execute(
            "SELECT COUNT(*) FROM osd_archive_meta"
        ).fetchone()[0]
        has_content_shadow_table = bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table'"
                " AND name='osd_archive_fts_content'"
            ).fetchone()
        )
        conn.execute("PRAGMA optimize")
        conn.execute("VACUUM")
        integrity_ok = [row[0] for row in conn.execute("PRAGMA integrity_check")] == ["ok"]

    os.chmod(db_path, 0o600)
    after_bytes = db_path.stat().st_size
    return {
        "before_bytes": before_bytes,
        "after_bytes": after_bytes,
        "saved_bytes": before_bytes - after_bytes,
        "dropped_tables": dropped_tables,
        "integrity_ok": integrity_ok,
        "archive_rows": archive_rows,
        "has_content_shadow_table": has_content_shadow_table,
        "memory_rows": memory_rows,
        "path": str(db_path),
    }


def _setting_ids(value: object) -> set[str]:
    """Session/frame IDs referenced by a review-turn settings value, if parsable."""
    if not isinstance(value, str) or not value.strip():
        return set()
    try:
        payload = json.loads(value)
    except ValueError:
        return set()
    ids: set[str] = set()
    stack = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key in ("session_id", "root_frame_id", "frame_id"):
                candidate = node.get(key)
                if isinstance(candidate, str) and candidate:
                    ids.add(candidate)
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return ids


def prune_orphan_settings(data_dir: Path | str) -> dict[str, int]:
    """Delete settings keys whose owning session/frame no longer exists.

    Only two namespaces are touched, and only when ownership is provable:

    * ``osd.session_specialist.<frame_id>`` — deleted when ``frame_id`` is not a
      live ``frames.frame_id``.
    * ``osd.review.turn:<id>`` — deleted only when at least one session/frame ID
      can be extracted from its JSON value and none of them is live. A value
      that cannot be parsed is never deleted.
    """
    db_path = Path(data_dir).expanduser() / "openai4s.db"
    result = {
        "pruned_specialist_keys": 0,
        "pruned_review_turn_keys": 0,
        "kept_specialist_keys": 0,
        "kept_review_turn_keys": 0,
    }
    if not db_path.is_file():
        return result
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "settings" not in tables:
            conn.execute("COMMIT")
            return result
        live = (
            {row[0] for row in conn.execute("SELECT frame_id FROM frames")}
            if "frames" in tables
            else None
        )
        if live is None:
            # Without a frames table, orphanhood cannot be proven. Refuse to
            # prune rather than treating every key as orphaned.
            conn.execute("COMMIT")
            return result
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        specialist: list[str] = []
        review: list[str] = []
        for key, value in rows:
            if not isinstance(key, str):
                continue
            if key.startswith(_SPECIALIST_PREFIX):
                frame = key[len(_SPECIALIST_PREFIX) :]
                if frame and frame not in live:
                    specialist.append(key)
                else:
                    result["kept_specialist_keys"] += 1
            elif key.startswith(_REVIEW_TURN_PREFIX):
                ids = _setting_ids(value)
                if ids and ids.isdisjoint(live):
                    review.append(key)
                else:
                    result["kept_review_turn_keys"] += 1
        for key in specialist:
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        for key in review:
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        conn.execute("COMMIT")
        result["pruned_specialist_keys"] = len(specialist)
        result["pruned_review_turn_keys"] = len(review)
        return result
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_dir", type=Path, nargs="?", default=default_data_dir())
    parser.add_argument(
        "--prune-orphans",
        action="store_true",
        help="Also delete settings keys whose owning session/frame is gone.",
    )
    args = parser.parse_args()
    receipt = compact_knowledge_db(args.data_dir)
    if args.prune_orphans:
        receipt["orphans"] = prune_orphan_settings(args.data_dir)
    print(json.dumps(receipt, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
