"""Files published by a delegated child must keep their recorded content."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from openai4s.agent.delegation_workspace import (
    materialize_outputs_into_parent,
    prepare_child_scratch,
    publish_child_outputs,
)
from openai4s.store import Store


@pytest.fixture
def store(tmp_path):
    opened = Store(tmp_path / "openai4s.db")
    yield opened
    opened.close()


def _publish(store, tmp_path, *, root, text, child_id="child-1-1"):
    child = store.new_frame(parent_id=root, kind="delegate", name="child")
    workspace = tmp_path / f"workspace-{child}"
    workspace.mkdir()
    scratch = prepare_child_scratch(
        data_dir=tmp_path,
        root_frame_id=str(root or "cli"),
        child_id=child_id,
        parent_workspace=workspace,
    )
    (scratch.directory / "result.csv").write_text(text)
    (ref,) = publish_child_outputs(
        scratch, store=store, child_frame_id=child, root_frame_id=root
    )
    return ref, workspace


def _stored(store, ref):
    meta = store.version_meta(ref["version_id"])
    return Path(meta.get("snapshot_path") or meta["path"]).read_bytes()


def test_two_sessions_do_not_share_a_file(store, tmp_path):
    published = []
    for text in ("first\n", "second\n"):
        root = store.new_frame(kind="session", name=text.strip())
        published.append((text, *_publish(store, tmp_path, root=root, text=text)))
    for text, ref, workspace in published:
        data = _stored(store, ref)
        assert data == text.encode()
        assert hashlib.sha256(data).hexdigest() == ref["checksum"]
        done = materialize_outputs_into_parent(
            parent_workspace=workspace, artifact_refs=[ref], store=store
        )
        assert done["written"] == ["result.csv"]
        assert (workspace / "result.csv").read_text() == text


def test_two_runs_without_a_session_do_not_share_a_file(store, tmp_path):
    first, _ = _publish(store, tmp_path, root=None, text="first\n")
    second, _ = _publish(store, tmp_path, root=None, text="second\n")
    assert _stored(store, first) == b"first\n"
    assert _stored(store, second) == b"second\n"


def test_files_stay_under_the_artifact_folder(store, tmp_path):
    root = store.new_frame(kind="session", name="s")
    ref, _ = _publish(store, tmp_path, root=root, text="x\n")
    path = Path(ref["durable_path"]).resolve()
    assert (tmp_path / "artifacts" / "delegation").resolve() in path.parents
