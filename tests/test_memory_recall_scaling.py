"""Memory recall runs its full-text match once, however large the archive is."""

import pytest

from openscidesk.migration import evidence_memory
from openscidesk.migration.evidence_memory import EvidenceMemory, connect_knowledge_db

STAMP = "2026-01-01T00:00:00+00:00"


def _archive(path, bodies):
    connection = connect_knowledge_db(path)
    with connection:
        connection.executemany(
            "INSERT INTO osd_memories(project_id,scope,body,evidence_tier,"
            "created_at,updated_at) VALUES('P','project',?,'observed',?,?)",
            [(body, STAMP, STAMP) for body in bodies],
        )
    indexed = evidence_memory._fts_ready(connection)
    connection.close()
    if not indexed:
        pytest.skip("this SQLite has no FTS5")
    return EvidenceMemory(path)


def test_full_text_match_is_not_rescanned_for_every_memory(tmp_path, monkeypatch):
    memory = _archive(tmp_path, [f"cluster {i} expression" for i in range(20)])
    statements = []
    opened = evidence_memory._open_read_only

    def traced(path):
        connection = opened(path)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(evidence_memory, "_open_read_only", traced)
    assert memory.recall_items("cluster expression", project_id="P")

    (query,) = [text for text in statements if "osd_memory_text MATCH" in text]
    connection = connect_knowledge_db(tmp_path)
    try:
        plan = connection.execute("EXPLAIN QUERY PLAN " + query).fetchall()
    finally:
        connection.close()
    parents = [row[1] for row in plan if "VIRTUAL TABLE" in row[3]]
    # At the top level (parent 0) the match is an inner loop of the join: the
    # whole index scan repeats per memory. Under a subquery node it runs once.
    assert len(parents) == 1 and parents[0] != 0, [tuple(row) for row in plan]


def test_every_match_is_ranked_before_the_limit_applies(tmp_path):
    bodies = [f"unrelated note {i}" for i in range(50)]
    bodies[3] = "zebrafish zebrafish zebrafish"
    bodies[17] = "one zebrafish among a good many other unrelated words here"
    memory = _archive(tmp_path, bodies)

    found = [
        item["body"] for item in memory.recall_items("zebrafish", project_id="P")
    ]

    assert found[:2] == [bodies[3], bodies[17]]
    # Memories without a match still follow, newest first.
    assert found[2:] == [bodies[i] for i in (49, 48, 47, 46)]
    assert len(memory.recall_items("note", project_id="P", limit=100)) == 50
