"""Legacy v16/17 schema and artifact deletion for previously indexed results."""

from __future__ import annotations

import sqlite3
from typing import Any

DATAPRO_INDEX_DDL = (
    """CREATE TABLE IF NOT EXISTS datapro_index_batches (
        batch_id           TEXT PRIMARY KEY,
        query              TEXT NOT NULL,
        project_id         TEXT NOT NULL DEFAULT 'default',
        root_frame_id      TEXT,
        artifact_id        TEXT,
        structured_content TEXT NOT NULL,
        search_text        TEXT NOT NULL,
        source_leaf_count  INTEGER NOT NULL,
        indexed_leaf_count INTEGER NOT NULL,
        source_digest      TEXT NOT NULL,
        indexed_digest     TEXT NOT NULL,
        entry_count        INTEGER NOT NULL,
        created_at         INTEGER NOT NULL,
        updated_at         INTEGER NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS ix_datapro_batches_scope
       ON datapro_index_batches(project_id, root_frame_id, created_at)""",
    """CREATE INDEX IF NOT EXISTS ix_datapro_batches_artifact
       ON datapro_index_batches(artifact_id)""",
    """CREATE TABLE IF NOT EXISTS datapro_index_entries (
        entry_id      TEXT PRIMARY KEY,
        batch_id      TEXT NOT NULL,
        json_pointer  TEXT NOT NULL,
        content_json  TEXT NOT NULL,
        context_json  TEXT,
        search_text   TEXT NOT NULL,
        created_at    INTEGER NOT NULL,
        UNIQUE(batch_id, json_pointer),
        FOREIGN KEY(batch_id) REFERENCES datapro_index_batches(batch_id)
            ON DELETE CASCADE
    )""",
    """CREATE INDEX IF NOT EXISTS ix_datapro_entries_batch
       ON datapro_index_entries(batch_id, json_pointer)""",
)


def create_datapro_index_schema(connection: sqlite3.Connection) -> None:
    """Create the DataPro index tables without committing the caller transaction."""

    for statement in DATAPRO_INDEX_DDL:
        connection.execute(statement)


class DataProIndexRepository:
    """Clean up legacy rows when their owning artifact is deleted."""

    def __init__(self, connection: sqlite3.Connection, lock: Any) -> None:
        self._connection = connection
        self._lock = lock

    def delete_for_artifact(self, artifact_id: str) -> None:
        """Forget index content whose user-visible saved result was deleted."""

        with self._lock:
            try:
                self._connection.execute("SAVEPOINT datapro_index_artifact_delete")
                self._connection.execute(
                    "DELETE FROM datapro_index_entries WHERE batch_id IN "
                    "(SELECT batch_id FROM datapro_index_batches WHERE artifact_id=?)",
                    (artifact_id,),
                )
                self._connection.execute(
                    "DELETE FROM datapro_index_batches WHERE artifact_id=?",
                    (artifact_id,),
                )
                self._connection.execute(
                    "RELEASE SAVEPOINT datapro_index_artifact_delete"
                )
            except Exception:
                self._connection.execute(
                    "ROLLBACK TO SAVEPOINT datapro_index_artifact_delete"
                )
                self._connection.execute(
                    "RELEASE SAVEPOINT datapro_index_artifact_delete"
                )
                raise
