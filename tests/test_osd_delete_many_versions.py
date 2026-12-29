"""A file with very many versions can still be deleted."""

from __future__ import annotations

import sqlite3

import pytest

from openai4s.store import Store


@pytest.mark.skipif(
    not hasattr(sqlite3.Connection, "setlimit"), reason="needs Python 3.11"
)
def test_deleting_a_file_with_many_versions(tmp_path) -> None:
    store = Store(tmp_path / "s.db")
    try:
        connection = store._conn
        for artifact in ("a_many", "a_other"):
            connection.execute(
                "INSERT INTO artifacts(artifact_id,filename,created_at,updated_at)"
                " VALUES(?,?,1,1)",
                (artifact, f"{artifact}.csv"),
            )
        # Some builds of SQLite allow more parameters than its own default does.
        connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 1000)
        count = 1500
        connection.executemany(
            "INSERT INTO artifact_versions"
            "(version_id,artifact_id,filename,path,env_snapshot_id,created_at)"
            " VALUES(?,?,?,?,?,1)",
            [
                (f"v{i}", "a_many", "a_many.csv", f"/x/{i}", f"e{i}")
                for i in range(count)
            ]
            + [("other", "a_other", "a_other.csv", "/x/other", "e_kept")]
            + [("shares", "a_other", "a_other.csv", "/x/shares", "e7")],
        )
        connection.executemany(
            "INSERT INTO env_snapshots(snapshot_id,created_at) VALUES(?,1)",
            [(f"e{i}",) for i in range(count)] + [("e_kept",)],
        )
        connection.executemany(
            "INSERT INTO lineage_edges"
            "(edge_id,input_version_id,output_version_id,created_at)"
            " VALUES(?,?,?,1)",
            [
                ("e0", "other", "v0"),
                ("e1", "v1", "other"),
                ("e2", "shares", "other"),
            ],
        )
        connection.commit()

        released = store.delete_artifact("a_many")

        assert len(released) == count
        rows = lambda sql: [tuple(row) for row in connection.execute(sql)]  # noqa: E731
        assert rows("SELECT count(*) FROM artifact_versions") == [(2,)]
        assert rows("SELECT input_version_id,output_version_id FROM lineage_edges") == [
            ("shares", "other")
        ]
        # An environment record that another file still uses stays.
        assert rows("SELECT snapshot_id FROM env_snapshots ORDER BY 1") == [
            ("e7",),
            ("e_kept",),
        ]
    finally:
        store.close()
