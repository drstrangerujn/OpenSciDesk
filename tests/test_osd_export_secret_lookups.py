"""Exporting a session asks for each stored credential a fixed number of times."""

from __future__ import annotations

import hashlib

import pytest

from openai4s.server import session_package
from openai4s.server.session_domain import SessionDomainService
from openai4s.server.share_projection import ShareProjectionBuilder
from openai4s.store import Store

# Not key-shaped, so only a comparison with the stored value can find it.
STORED = "zq" * 9


def _session(tmp_path, versions: int, texts=()):
    """A session whose one file has ``versions`` versions, then ``texts``."""

    tmp_path.mkdir()
    store = Store(tmp_path / "s.db")
    folder = tmp_path / "work"
    folder.mkdir()
    domain = SessionDomainService(
        store, data_dir=tmp_path, workspace=lambda _root, _branch: folder
    )
    project = store.create_project(name="Study")["project_id"]
    root = store.new_frame(project_id=project, kind="turn", status="done")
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
    for index, text in enumerate([*(f"a,{n}\n" for n in range(versions)), *texts]):
        path = tmp_path / f"v{index}.csv"
        path.write_text(text)
        artifact = store.save_artifact(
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
        )["artifact_id"]
    builder = ShareProjectionBuilder(
        store,
        data_dir=tmp_path,
        workspace=lambda _root, _branch: folder,
        cas=domain.cas,
    )
    return store, root, domain, builder


@pytest.fixture()
def lookups(monkeypatch):
    """How often the stored credentials were collected."""

    calls = []
    real = session_package.known_secret_bytes

    def counted(store):
        calls.append(1)
        return (*real(store), STORED.encode())

    monkeypatch.setattr(session_package, "known_secret_bytes", counted)
    return calls


def test_lookups_do_not_grow_with_the_versions(tmp_path, lookups) -> None:
    counts = []
    for versions in (1, 12):
        store, root, domain, builder = _session(tmp_path / str(versions), versions)
        try:
            seen = []
            package = domain.packages.export(root)["data"]
            seen.append(len(lookups))
            domain.packages.import_bytes(package)
            seen.append(len(lookups))
            builder.build(root, root)
            seen.append(len(lookups))
            counts.append(seen)
            lookups.clear()
        finally:
            store.close()
    assert counts[0] == counts[1]


def test_a_stored_credential_is_still_withheld(tmp_path, lookups) -> None:
    store, root, domain, builder = _session(tmp_path / "s", 1, texts=[f"a,{STORED}\n"])
    try:
        package = domain.packages.export(root)["data"]
        files, _ = domain.packages._read_untrusted(package)
        assert not any(STORED.encode() in data for data in files.values())
        kept = [name for name in files if name.startswith("artifact-data/")]
        assert len(kept) == 1
        shared = builder.build(root, root)
        assert not any(STORED.encode() in v for v in shared.artifact_bytes.values())
    finally:
        store.close()
