"""An exported session holds all its files and can be imported again."""

from __future__ import annotations

import hashlib
import io
import json
import uuid
import zipfile
from pathlib import Path

import pytest

from openai4s.server import session_package as package
from openai4s.server.share_projection import ShareProjectionBuilder
from tests.test_osd_session_export_scan_once import Session


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI4S_SECRET_STORE", "plaintext")
    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(tmp_path))
    made = Session(tmp_path)
    yield made
    made.store.close()


def _artifact(session, name, data, *, path=None):
    path = path or session.workspace(session.frame, "") / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    frozen = session.root / "frozen" / uuid.uuid4().hex
    frozen.parent.mkdir(exist_ok=True)
    frozen.write_bytes(data)
    return session.store.save_artifact(
        path=str(path),
        snapshot_path=str(frozen),
        filename=name,
        content_type="text/csv",
        size_bytes=len(data),
        checksum=hashlib.sha256(data).hexdigest(),
        frame_id=session.frame,
        root_frame_id=session.frame,
        project_id=session.project,
    )


def _document(data, name="artifacts.json"):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return json.loads(archive.read(name))


def _round_trip(session):
    """Export, import, and return the new session's artifacts and workspace."""
    before = {row["root_frame_id"] for row in _roots(session)}
    session.packages.import_bytes(session.export())
    (root,) = {row["root_frame_id"] for row in _roots(session)} - before
    saved = {}
    for artifact in session.store.list_artifacts({"root_frame_id": root}):
        (version,) = session.store.list_versions(artifact["artifact_id"])
        meta = session.store.version_meta(version["version_id"])
        saved.setdefault(artifact["filename"], []).append(
            Path(meta["snapshot_path"]).read_bytes()
        )
    return saved, session.workspace(root, "")


def _roots(session):
    return session.store._conn.execute(
        "SELECT root_frame_id FROM frames WHERE root_frame_id=frame_id"
    ).fetchall()


def test_artifacts_in_folders_survive(session):
    _artifact(session, "a.csv", b"top\n")
    _artifact(session, "plots/a.csv", b"plots\n")
    _artifact(session, "out/2026/a.csv", b"deep\n")
    assert _document(session.export())["excluded"] == []
    saved, workspace = _round_trip(session)
    assert saved == {
        "a.csv": [b"top\n"],
        "plots/a.csv": [b"plots\n"],
        "out/2026/a.csv": [b"deep\n"],
    }
    assert (workspace / "plots" / "a.csv").read_bytes() == b"plots\n"


def test_artifacts_in_folders_are_shared(session):
    _artifact(session, "plots/a.csv", b"one\n")
    session.store.log_cell(
        frame_id=session.frame,
        root_frame_id=session.frame,
        project_id=session.project,
        code="save()",
        result={"stdout": "ok", "id": "c1", "files_written": ["plots/a.csv"]},
        cell_index=1,
        visibility="scientific",
    )
    builder = ShareProjectionBuilder(
        session.store,
        data_dir=session.root,
        workspace=session.workspace,
        cas=session.domain.cas,
    )
    projection = builder.build(session.frame, session.frame)
    view = json.loads(builder.serialize_view(projection))
    assert [row["filename"] for row in view["artifacts"]] == ["plots/a.csv"]
    package_bytes = builder.serialize_package(projection)["data"]
    session.packages.import_bytes(package_bytes)


def test_shared_names_that_collide_stay_in_their_folder():
    names: set[str] = set()
    dedupe = ShareProjectionBuilder._dedupe_name
    assert dedupe("Plots/a.csv", names) == "Plots/a.csv"
    assert dedupe("plots/a.csv", names) == "plots/a-2.csv"


@pytest.mark.parametrize(
    "name",
    [
        "../a.csv",
        "plots/../../a.csv",
        "/etc/a.csv",
        "plots//a.csv",
        "plots/",
        "./a.csv",
        "plots\\a.csv",
        " plots/a.csv",
        "C:/a.csv",
        "plots/.env",
        ".env.local/a.csv",
        "credentials/a.csv",
        "keys/server.pem",
        "a" * 256,
        "/".join(["folder"] * 200),
        "",
    ],
)
def test_unsafe_names_are_still_refused(name):
    with pytest.raises(package.SessionPackageError):
        package._safe_artifact_filename(name)


def test_left_out_artifacts_say_why(session):
    _artifact(session, "plots/what?.csv", b"1")
    _artifact(session, "keys/server.pem", b"2")
    reasons = [row["reason"] for row in _document(session.export())["excluded"]]
    assert sorted(reasons) == ["secret_filename", "unsupported_filename"]


def test_two_subagents_saving_the_same_name(session, tmp_path):
    for child in ("child-1", "child-2"):
        _artifact(
            session,
            "result.csv",
            child.encode(),
            path=tmp_path / "artifacts" / child / "result.csv",
        )
    saved, workspace = _round_trip(session)
    assert sorted(saved["result.csv"]) == [b"child-1", b"child-2"]


def test_the_workspace_file_belongs_to_the_artifact_that_wrote_it(session, tmp_path):
    for index in range(6):
        inside = index == 3
        _artifact(
            session,
            "result.csv",
            b"%d" % index,
            path=None if inside else tmp_path / "children" / str(index) / "result.csv",
        )
    before = {row["root_frame_id"] for row in _roots(session)}
    session.packages.import_bytes(session.export())
    (root,) = {row["root_frame_id"] for row in _roots(session)} - before
    live = session.workspace(root, "") / "result.csv"
    owners = [
        Path(version["snapshot_path"]).read_bytes()
        for artifact in session.store.list_artifacts({"root_frame_id": root})
        for row in session.store.list_versions(artifact["artifact_id"])
        for version in [session.store.version_meta(row["version_id"])]
        if version["path"] == str(live)
    ]
    assert owners == [b"3"]
    assert live.read_bytes() == b"3"


def test_an_edited_file_is_not_replaced_by_the_older_artifact(session):
    _artifact(session, "plots/a.csv", b"captured\n")
    session.write("plots/a.csv", b"edited later\n")
    saved, workspace = _round_trip(session)
    assert saved == {"plots/a.csv": [b"captured\n"]}
    assert (workspace / "plots" / "a.csv").read_bytes() == b"edited later\n"


def test_a_folder_that_became_a_file(session):
    _artifact(session, "plots/a.csv", b"1")
    folder = session.workspace(session.frame, "") / "plots"
    (folder / "a.csv").unlink()
    folder.rmdir()
    folder.write_bytes(b"now a file")
    saved, workspace = _round_trip(session)
    assert saved == {"plots/a.csv": [b"1"]}
    assert (workspace / "plots").read_bytes() == b"now a file"


def test_names_that_differ_only_by_case(session):
    probe = session.root / "Probe"
    probe.write_bytes(b"")
    if (session.root / "probe").exists():
        pytest.skip("this disk ignores letter case")
    session.write("Data.csv", b"upper")
    session.write("data.csv", b"lower")
    _, workspace = _round_trip(session)
    assert (workspace / "Data.csv").read_bytes() == b"upper"
    assert (workspace / "data.csv").read_bytes() == b"lower"


def test_a_disk_that_ignores_case_refuses_rather_than_losing_a_file(
    session, monkeypatch
):
    session.write("Data.csv", b"upper")
    session.write("data.csv", b"lower")
    data = session.export()
    monkeypatch.setattr(package, "_names_ignore_case", lambda folder: True)
    with pytest.raises(package.SessionPackageError, match="letter case"):
        session.packages.import_bytes(data)


def test_more_than_four_thousand_files(session):
    for index in range(4_100):
        session.write(f"d{index % 41}/f{index}.txt", str(index).encode())
    _, workspace = _round_trip(session)
    assert sum(path.is_file() for path in workspace.rglob("*")) == 4_100


@pytest.mark.parametrize(
    "limit, value, message",
    [("MAX_ENTRIES", 10, "too many files"), ("MAX_ENTRY_BYTES", 40, "too large")],
)
def test_a_package_import_would_refuse_is_not_written(
    session, monkeypatch, limit, value, message
):
    for index in range(12):
        session.write(f"{index}.txt", str(index).encode())
    monkeypatch.setattr(package, limit, value)
    with pytest.raises(package.SessionPackageError, match=message):
        session.export()


def test_large_artifacts_are_not_read_into_memory(session, monkeypatch):
    big = session.root / "big.bin"
    with big.open("wb") as handle:
        handle.truncate(package.MAX_ENTRY_BYTES + 1)

    def refuse(self):
        raise AssertionError(f"{self} was read")

    monkeypatch.setattr(Path, "read_bytes", refuse)
    assert package.read_artifact_bytes(big) is None
