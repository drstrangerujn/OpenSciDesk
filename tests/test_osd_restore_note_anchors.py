"""Reverting or importing a session keeps what each note on a file points at."""

from __future__ import annotations

import hashlib
import json

import pytest

from openai4s.server.session_domain import SessionDomainService
from openai4s.store import Store


@pytest.fixture
def store(tmp_path):
    opened = Store(tmp_path / "s.db")
    yield opened
    opened.close()


def _session(store, tmp_path):
    root = store.new_frame(project_id="default", kind="turn")
    path = tmp_path / "paper.pdf"
    content = b"%PDF-1.4"
    path.write_bytes(content)
    artifact = store.save_artifact(
        path=str(path),
        filename="paper.pdf",
        content_type="application/pdf",
        size_bytes=len(content),
        checksum=hashlib.sha256(content).hexdigest(),
        frame_id=root,
        root_frame_id=root,
        project_id="default",
    )
    return root, artifact["artifact_id"]


def _checkpoint(store, root, name):
    states = store._checkpoint_states
    states.capture_checkpoint(checkpoint_id=name, root_frame_id=root, branch_id=root)
    return lambda: states.restore_checkpoint(
        checkpoint_id=name, root_frame_id=root, project_id="default"
    )


def test_notes_keep_their_kind_and_place(store, tmp_path):
    root, artifact = _session(store, tmp_path)
    quote = json.dumps({"page": 3, "quote": "p < 0.05"})
    common = dict(root_frame_id=root, artifact_id=artifact, artifact_name="paper.pdf")
    store.add_annotation(
        **common, rel_x=0, rel_y=0, body="check this", kind="pdf", locator=quote
    )
    store.add_annotation(**common, rel_x=0.25, rel_y=0.5, body="pin")
    before = store.list_annotations(root)

    revert = _checkpoint(store, root, "c1")
    store.add_annotation(**common, rel_x=0, rel_y=0, body="later")
    revert()

    after = store.list_annotations(root)
    assert after == before
    assert (after[0]["kind"], after[0]["locator"]) == ("pdf", quote)
    assert (after[1]["kind"], after[1]["locator"]) == ("image", None)


def test_a_checkpoint_from_before_note_kinds_still_restores(store, tmp_path):
    root, artifact = _session(store, tmp_path)
    store.add_annotation(
        root_frame_id=root,
        artifact_id=artifact,
        artifact_name="paper.pdf",
        rel_x=0.1,
        rel_y=0.2,
        body="old pin",
    )
    capture = store._checkpoint_states._capture_state

    def older(*args):
        state = capture(*args)
        for item in state["review"]["annotations"]:
            del item["kind"], item["locator"]
        return state

    store._checkpoint_states._capture_state = older
    _checkpoint(store, root, "c1")()
    (note,) = store.list_annotations(root)
    assert (note["body"], note["kind"], note["locator"]) == ("old pin", "image", None)


def _imported_notes(store, tmp_path, monkeypatch, note):
    monkeypatch.setenv("OPENAI4S_SECRET_STORE", "plaintext")
    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(tmp_path))
    root, artifact = _session(store, tmp_path)
    store.add_annotation(
        root_frame_id=root,
        artifact_id=artifact,
        artifact_name="paper.pdf",
        rel_x=0,
        rel_y=0,
        body="check this",
        **note,
    )

    def workspace(frame, _branch):
        path = tmp_path / f"ws-{frame}"
        path.mkdir(exist_ok=True)
        return path

    packages = SessionDomainService(
        store, data_dir=tmp_path, workspace=workspace
    ).packages
    imported = packages.import_bytes(packages.export(root)["data"])
    return store.list_annotations(imported["root_frame_id"])


@pytest.mark.parametrize(
    ("kind", "locator"),
    [
        ("pdf", {"end": 9, "page": 3, "quote": "β < 0.05", "start": 1}),
        ("html", {"quote": "", "selector": "#results"}),
        (
            "image",
            {"rel_h": 0.2, "rel_w": 0.1, "rel_x": 0.3, "rel_y": 0.4, "shape": "rect"},
        ),
    ],
)
def test_imported_notes_keep_their_place(store, tmp_path, monkeypatch, kind, locator):
    note = {"kind": kind, "locator": json.dumps(locator)}
    (found,) = _imported_notes(store, tmp_path, monkeypatch, note)
    assert found["body"] == "check this"
    assert found["kind"] == kind
    assert json.loads(found["locator"]) == locator


@pytest.mark.parametrize(
    "note",
    [
        {},
        {"kind": "pdf", "locator": "not json"},
        {"kind": "pdf", "locator": json.dumps({"page": 3})},
        {"kind": "../x", "locator": json.dumps({"page": 3})},
    ],
)
def test_a_note_without_a_usable_place_still_imports(
    store, tmp_path, monkeypatch, note
):
    (found,) = _imported_notes(store, tmp_path, monkeypatch, note)
    assert (found["body"], found["kind"], found["locator"]) == (
        "check this",
        "image",
        None,
    )
