"""The archive scan skips work, never results, when the index is out of date."""

import json
import sqlite3

import pytest

from openscidesk.migration import archive_search
from openscidesk.migration.archive_search import search_archive
from openscidesk.migration.evidence_memory import connect_knowledge_db

IMPORTED = "operon-sqlite:one"


def _insert(conn, table, **values):
    names = ",".join(values)
    marks = ",".join("?" * len(values))
    conn.execute(f"INSERT INTO {table}({names}) VALUES({marks})", list(values.values()))


@pytest.fixture
def archive(tmp_path):
    conn = connect_knowledge_db(tmp_path)
    for project in ("alpha", "beta"):
        _insert(
            conn,
            "osd_projects",
            source_origin=IMPORTED,
            source_id=project,
            name=f"needle {project}",
        )
    for index in range(6):
        _insert(
            conn,
            "osd_frames",
            source_origin=IMPORTED,
            source_id=f"f{index}",
            # Frames are inserted out of project order, so a query that walked
            # the project index first would return messages in another order.
            project_id=("alpha", "beta")[index % 2],
            name="frame",
        )
    messages = [
        {"role": "user", "content": "needle one"},
        {"role": "user", "content": "nothing here"},
        {"role": "assistant", "content": [{"type": "text", "text": "NEEDLE two"}]},
        {"role": "system", "content": "needle needle needle needle"},
        {"role": "user", "content": "脂质 needle 数据"},
        {"role": "assistant", "content": "x", "reasoning": "needle needle needle"},
    ]
    for index in range(36):
        _insert(
            conn,
            "osd_frame_messages",
            source_origin=IMPORTED,
            source_id=f"m{index}",
            frame_id=f"f{(35 - index) % 7}",
            idx=index,
            msg_json=json.dumps(
                messages[index % len(messages)], ensure_ascii=index % 4 < 2
            ),
        )
    for index in range(4):
        _insert(
            conn,
            "osd_artifacts",
            source_origin=IMPORTED,
            source_id=f"a{index}",
            project_id=("alpha", "beta")[index % 2],
            filename="plot.png",
        )
        for version in (2, 1):
            _insert(
                conn,
                "osd_artifact_versions",
                source_origin=IMPORTED,
                source_id=f"v{index}{version}",
                artifact_id=f"a{index}",
                version_number=version,
                extracted_code=f"needle_{version} needle",
            )
    _insert(
        conn,
        "osd_memories",
        project_id="operon_alpha",
        body="needle in a private profile",
        scope="profile",
        created_at="t",
        updated_at="t",
    )
    # Two source projects that are one workbench project, in alternation.
    for index in range(6):
        _insert(
            conn,
            "osd_memories",
            source_origin=IMPORTED if index % 2 else "local",
            source_id=f"note{index}",
            project_id="alpha" if index % 2 else "operon_alpha",
            body=f"needle note {index}",
            created_at="t",
            updated_at="t",
        )
    conn.commit()
    conn.close()
    native = sqlite3.connect(tmp_path / "openai4s.db")
    native.executescript(
        "CREATE TABLE frames(frame_id TEXT PRIMARY KEY, project_id TEXT);"
        "CREATE TABLE execution_log(producing_cell_id TEXT PRIMARY KEY, frame_id TEXT,"
        " project_id TEXT, language TEXT, visibility TEXT, code TEXT, stdout TEXT);"
        "CREATE TABLE cells(cell_id TEXT PRIMARY KEY, project_id TEXT, code TEXT)"
        " WITHOUT ROWID;"
        "CREATE TABLE compaction_archives(archive_id TEXT PRIMARY KEY, frame_id TEXT,"
        " compacted TEXT, summary TEXT);"
        "INSERT INTO frames VALUES('n1', 'operon_alpha'), ('n2', 'default');"
    )
    for index in range(8):
        native.execute(
            "INSERT INTO execution_log VALUES(?, ?, ?, 'python', ?, 'needle()', 'ok')",
            (
                f"cell-{9 - index}",
                f"n{index % 2 + 1}",
                None if index % 3 else "default",
                "scientific" if index else "hidden",
            ),
        )
    for index, role in enumerate(("user", "system", "user")):
        native.execute(
            "INSERT INTO compaction_archives VALUES(?, 'n1', ?, 'summary')",
            (f"z{index}", json.dumps([{"role": role, "content": f"for {role}: " + "needle, " * 9}])),
        )
    native.execute("INSERT INTO cells VALUES('foreign', 'operon_alpha', 'needle')")
    native.commit()
    native.close()
    return tmp_path


def _reference(data_dir, tokens, project_id, kind, limit, scope, include_profile):
    """Read, parse and rank every row of the archive, as the scan is defined."""
    phrase = " ".join(tokens)
    hits = []
    with archive_search._connections(data_dir) as (conn, native):
        for doc in archive_search._documents(conn, native, kind):
            if not include_profile and doc.get("scope") == "profile":
                continue
            if project_id is not None and doc[scope] != project_id:
                continue
            text = doc["text"].lower()
            score = sum(text.count(token) for token in tokens)
            if phrase in text:
                score *= 2
            if score:
                snippet = archive_search._snippet(doc["text"], tokens)
                hits.append(archive_search._result(doc, snippet, float(score)))
    hits.sort(key=lambda hit: hit["score"], reverse=True)
    return hits[:limit]


@pytest.mark.parametrize("limit", [1, 3, 100])
@pytest.mark.parametrize("workbench", [True, False])
@pytest.mark.parametrize(
    "project_id", [None, "alpha", "operon_alpha", "operon_beta", "default", "absent"]
)
def test_the_scan_returns_what_reading_everything_returns(
    archive, project_id, workbench, limit
):
    found = 0
    for query in ("needle", "needle one", "脂质", "user", "absent"):
        for kind in (None, "message", "memory", "artifact", "cell", "compaction"):
            for include_profile in (True, False):
                hits = search_archive(
                    archive,
                    query,
                    project_id=project_id,
                    kind=kind,
                    limit=limit,
                    workbench_scope=workbench,
                    include_profile=include_profile,
                )
                assert hits == _reference(
                    archive,
                    query.split(),
                    project_id,
                    kind,
                    limit,
                    "workbench_project" if workbench else "project_id",
                    include_profile,
                )
                found += len(hits)
    expected = {("alpha", True), ("operon_beta", False), ("absent", True)}
    if (project_id, workbench) not in expected | {("absent", False)}:
        assert found


def test_private_envelopes_stay_withheld_from_the_agent(archive):
    hits = search_archive(
        archive, "needle", project_id="operon_alpha", workbench_scope=True, limit=100
    )

    # The withheld messages have the highest scores of all.
    assert hits
    snippets = " | ".join(hit["snippet"] for hit in hits)
    assert "needle needle needle" not in snippets
    assert "for user:" in snippets and "for system:" not in snippets


def test_withheld_hits_do_not_crowd_out_weaker_ones(archive):
    conn = connect_knowledge_db(archive)
    for index in range(40):
        role = "system" if 2 <= index < 30 else "user"
        text = "zebra zebra" if index < 30 else "a zebra"
        _insert(
            conn,
            "osd_frame_messages",
            source_origin=IMPORTED,
            source_id=f"crowd{index}",
            frame_id="f0",
            msg_json=json.dumps({"role": role, "content": text}),
        )
    conn.commit()
    conn.close()

    hits = search_archive(
        archive, "zebra", project_id="operon_alpha", workbench_scope=True, limit=5
    )

    assert [hit["snippet"] for hit in hits] == [
        *["[user]\nzebra zebra"] * 2,
        *["[user]\na zebra"] * 3,
    ]


def test_a_scoped_scan_parses_only_messages_that_can_match(archive, monkeypatch):
    parsed = []
    original = archive_search._message_text
    monkeypatch.setattr(
        archive_search,
        "_message_text",
        lambda raw: parsed.append(raw) or original(raw),
    )

    search_archive(archive, "needle", project_id="operon_alpha", workbench_scope=True)
    scoped = len(parsed)
    parsed.clear()
    search_archive(archive, "needle")

    assert 0 < scoped < len(parsed) < 36
    assert not any("nothing here" in raw for raw in parsed)


def test_an_escaped_word_is_still_found(archive):
    conn = connect_knowledge_db(archive)
    _insert(
        conn,
        "osd_frame_messages",
        source_origin=IMPORTED,
        source_id="escaped",
        frame_id="f0",
        msg_json='{"role": "user", "content": "z\\u0065bra"}',
    )
    conn.commit()
    conn.close()

    assert [hit["kind"] for hit in search_archive(archive, "zebra")] == ["message"]


def test_a_search_never_writes(archive):
    before = {path.name: path.read_bytes() for path in archive.glob("*.db")}

    search_archive(archive, "needle", project_id="operon_alpha", workbench_scope=True)

    assert {path.name: path.read_bytes() for path in archive.glob("*.db")} == before
