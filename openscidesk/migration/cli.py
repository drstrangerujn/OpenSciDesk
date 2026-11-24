"""CLI entry points for the Claude Science (``operon-cli.db``) migration."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

from openscidesk.migration.operon_importer import import_operon_sqlite as _import_operon_sqlite


def import_operon_sqlite(
    db: Path | str | None = None,
    db_path: Path | str | None = None,
    data_dir: Path | str | None = None,
    source_blobs_dir: Path | str | None = None,
    store: object | None = None,
) -> dict:
    """Run one lossless import and return the structured counts."""
    source = db if db is not None else db_path
    return _import_operon_sqlite(
        source_db_path=source,
        data_dir=data_dir,
        source_blobs_dir=source_blobs_dir,
        store=store,
    )


def run_import_summary(
    db: Path | str | None = None,
    db_path: Path | str | None = None,
    data_dir: Path | str | None = None,
) -> dict:
    """Structured import summary: ``*_imported`` counts and provenance."""
    from openai4s.config import Config, get_config
    from openai4s.store import Store

    target_dir = Path(data_dir).expanduser() if data_dir is not None else get_config().data_dir
    cfg = Config(data_dir=target_dir)
    store = Store(cfg.db_path)
    try:
        return import_operon_sqlite(db=db, db_path=db_path, data_dir=target_dir, store=store)
    finally:
        store.close()


def run_import(
    db: Path | str | None = None,
    db_path: Path | str | None = None,
    data_dir: Path | str | None = None,
) -> int:
    """Print a human-readable JSON summary; exit code 0 on success."""
    try:
        result = run_import_summary(db=db, db_path=db_path, data_dir=data_dir)
    except FileNotFoundError as exc:
        print(f"error: the migration module could not find the source database: {exc}", file=sys.stderr)
        return 2
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        print(f"error: migration import failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
