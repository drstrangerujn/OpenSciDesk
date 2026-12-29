"""A capture may sync its new blobs in groups, but never weaker than one by one."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from pathlib import Path

import pytest

from openai4s.storage import blob_batch
from openai4s.storage.snapshots import WorkspaceCAS

needs_batches = pytest.mark.skipif(
    not blob_batch.BlobBatch.supported(), reason="blobs are stored one by one here"
)


def _fill(workspace: Path, count: int = 150) -> Path:
    workspace.mkdir()
    for index in range(count):
        folder = workspace / f"d{index % 7}"
        folder.mkdir(exist_ok=True)
        # Every fifth file repeats the bytes of another one.
        (folder / f"f{index}.txt").write_text(f"{index - index % 5 // 4}\n" * 50)
    (workspace / "empty").write_bytes(b"")
    (workspace / ".env").write_text("x")
    return workspace


def _stored(cas: WorkspaceCAS) -> dict[str, tuple[bytes, int]]:
    return {
        str(path.relative_to(cas.root)): (path.read_bytes(), path.stat().st_mode)
        for path in cas.root.rglob("*")
        if path.is_file()
    }


def _one_by_one(monkeypatch, root: Path) -> WorkspaceCAS:
    monkeypatch.setattr(blob_batch.BlobBatch, "supported", staticmethod(lambda: False))
    return WorkspaceCAS(root)


@pytest.mark.parametrize("max_files", [1, 3, 64])
def test_the_store_is_the_same_as_one_by_one(tmp_path, monkeypatch, max_files):
    workspace = _fill(tmp_path / "w")
    monkeypatch.setattr(blob_batch.BlobBatch, "MAX_FILES", max_files)
    grouped = WorkspaceCAS(tmp_path / "a")
    first = grouped.capture(workspace)
    (workspace / "d1" / "new.txt").write_text("new")
    second = grouped.capture(workspace)
    (workspace / "d1" / "new.txt").unlink()

    single = _one_by_one(monkeypatch, tmp_path / "b")
    assert single.capture(workspace) == first
    (workspace / "d1" / "new.txt").write_text("new")
    assert single.capture(workspace) == second
    assert _stored(grouped) == _stored(single)
    assert grouped.verify_tree(second["tree_id"])


@needs_batches
def test_every_name_is_given_after_its_bytes_are_synced(tmp_path, monkeypatch):
    workspace = _fill(tmp_path / "w")
    cas = WorkspaceCAS(tmp_path / "cas")
    synced: dict[int, int] = {}
    named: list[str] = []
    fsync, replace = os.fsync, os.replace

    def record_sync(fd):
        fsync(fd)
        info = os.fstat(fd)
        synced[info.st_ino] = info.st_size

    def record_replace(source, destination):
        info = os.stat(source)
        assert synced.get(info.st_ino) == info.st_size, destination
        if Path(destination).parent == cas.trees_dir:
            # The tree comes last, when all it names is in place.
            assert len(named) == sum(
                path.is_file() for path in cas.blobs_dir.rglob("*")
            )
        named.append(str(destination))
        replace(source, destination)

    monkeypatch.setattr(os, "fsync", record_sync)
    monkeypatch.setattr(os, "replace", record_replace)
    tree = cas.capture(workspace)
    assert Path(named[-1]).parent == cas.trees_dir
    assert len(named) == len(set(named))
    assert len(named) == len({entry["blob"] for entry in tree["entries"]}) + 1


@needs_batches
def test_a_group_is_bounded_in_files_and_bytes(tmp_path, monkeypatch):
    workspace = tmp_path / "w"
    workspace.mkdir()
    for index in range(12):
        (workspace / f"{index}.bin").write_bytes(bytes([index]) * 1000)
    waiting: list[int] = []
    publish = blob_batch.BlobBatch.publish

    def record(self):
        waiting.append(len(self._files))
        publish(self)

    monkeypatch.setattr(blob_batch.BlobBatch, "publish", record)
    monkeypatch.setattr(blob_batch.BlobBatch, "MAX_FILES", 5)
    WorkspaceCAS(tmp_path / "a").capture(workspace)
    assert waiting == [5, 5, 2]
    waiting.clear()
    monkeypatch.setattr(blob_batch.BlobBatch, "MAX_BYTES", 3000)
    WorkspaceCAS(tmp_path / "b").capture(workspace)
    assert waiting == [3, 3, 3, 3, 0]


@needs_batches
@pytest.mark.parametrize("call", ["fsync", "replace", "posix_fadvise", "write"])
def test_a_failed_group_is_stored_one_by_one(tmp_path, monkeypatch, call):
    workspace = _fill(tmp_path / "w")
    cas = WorkspaceCAS(tmp_path / "cas")
    real = getattr(os, call)
    calls = []

    def fail_once(*args):
        calls.append(args)
        if len(calls) == 70:
            raise OSError(errno.EIO, "disk error")
        return real(*args)

    monkeypatch.setattr(os, call, fail_once)
    tree = cas.capture(workspace)
    monkeypatch.setattr(os, call, real)
    assert len(calls) >= 70
    assert cas.verify_tree(tree["tree_id"])
    other = _one_by_one(monkeypatch, tmp_path / "other")
    assert other.capture(workspace) == tree
    assert _stored(other) == _stored(cas)


def test_a_lasting_disk_error_is_still_reported(tmp_path, monkeypatch):
    workspace = _fill(tmp_path / "w")
    cas = WorkspaceCAS(tmp_path / "cas")

    def fail(_fd):
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError) as error:
        cas.capture(workspace)
    assert error.value.errno == errno.ENOSPC
    assert _stored(cas) == {}


@needs_batches
def test_an_interrupted_capture_leaves_no_files_or_descriptors(tmp_path, monkeypatch):
    workspace = _fill(tmp_path / "w")
    cas = WorkspaceCAS(tmp_path / "cas")
    descriptors = Path("/proc/self/fd")
    before = len(list(descriptors.iterdir())) if descriptors.is_dir() else 0
    advise = os.posix_fadvise
    calls = []

    def interrupt(*args):
        calls.append(args)
        if len(calls) == 40:
            raise KeyboardInterrupt
        return advise(*args)

    monkeypatch.setattr(os, "posix_fadvise", interrupt)
    with pytest.raises(KeyboardInterrupt):
        cas.capture(workspace)
    assert _stored(cas) == {}
    if descriptors.is_dir():
        assert len(list(descriptors.iterdir())) == before
    monkeypatch.setattr(os, "posix_fadvise", advise)
    assert cas.verify_tree(cas.capture(workspace)["tree_id"])


def test_blobs_outside_a_capture_are_stored_at_once(tmp_path):
    cas = WorkspaceCAS(tmp_path / "cas")
    blob = cas.put_blob(b"bytes")
    assert cas.get_blob(blob) == b"bytes"
    with pytest.raises(TypeError):
        cas.put_blob("text")  # type: ignore[arg-type]


@pytest.mark.skipif(sys.platform == "win32", reason="needs descriptor limits")
def test_few_free_descriptors_do_not_lose_files(tmp_path):
    workspace = _fill(tmp_path / "w")
    code = """
import resource, sys
from openai4s.storage.snapshots import WorkspaceCAS
cas = WorkspaceCAS(sys.argv[2])
resource.setrlimit(resource.RLIMIT_NOFILE, (30, 30))
tree = cas.capture(sys.argv[1])
print(len(tree["entries"]), [item["path"] for item in tree["skipped"]])
"""
    done = subprocess.run(
        [sys.executable, "-c", code, str(workspace), str(tmp_path / "cas")],
        capture_output=True,
        text=True,
        cwd=Path(__file__).resolve().parents[1],
        timeout=60,
    )
    assert done.stdout.strip() == "151 ['.env']", done.stderr
