"""A share that shows an older version of a file says so."""

from __future__ import annotations

import hashlib

from openai4s.server.share_projection import ShareProjectionBuilder
from openai4s.store import Store


def _shared(tmp_path, versions):
    from openai4s.server.session_domain import SessionDomainService

    store = Store(tmp_path / "s.db")
    folder = tmp_path / "work"
    folder.mkdir()
    domain = SessionDomainService(
        store, data_dir=tmp_path, workspace=lambda _root, _branch: folder
    )
    project = store.create_project(name="Study")["project_id"]
    root = store.new_frame(project_id=project, kind="turn", status="done")
    (folder / "table.csv").write_text("current")
    store.log_cell(
        frame_id=root,
        root_frame_id=root,
        project_id=project,
        code="write_table()",
        result={"id": "c1", "stdout": "", "stderr": "", "error": None},
        cell_index=1,
        state_revision=1,
        visibility="scientific",
    )
    artifact = None
    for index, text in enumerate(versions):
        path = tmp_path / f"v{index}.csv"
        path.write_text(text)
        saved = store.save_artifact(
            filename="table.csv",
            path=str(path),
            snapshot_path=str(path),
            root_frame_id=root,
            frame_id=root,
            project_id=project,
            content_type="text/csv",
            size_bytes=len(text),
            checksum=hashlib.sha256(text.encode()).hexdigest(),
            artifact_id=artifact,
            producing_cell_id="c1",
        )
        artifact = saved["artifact_id"]
    builder = ShareProjectionBuilder(
        store,
        data_dir=tmp_path,
        workspace=lambda _root, _branch: folder,
        cas=domain.cas,
    )
    projection = builder.build(root, root)
    store.close()
    return projection


def test_an_older_version_is_reported(tmp_path) -> None:
    key = "sk-" + "abcdefghijklmnop"
    projection = _shared(tmp_path, ["a,1\n", f"a,1\n# {key}\n"])
    assert len(projection.artifacts) == 1
    assert {"reason": "latest_version_withheld", "count": 1} in list(
        projection.excluded["artifacts_excluded"]
    )


def test_a_current_version_is_not(tmp_path) -> None:
    projection = _shared(tmp_path, ["a,1\n", "a,2\n"])
    assert len(projection.artifacts) == 1
    assert not projection.excluded["artifacts_excluded"]
