"""A checkpoint re-reads a large workspace file only when it may have changed."""

import mmap
import os
from pathlib import Path

import pytest

from openai4s.server import artifacts
from openai4s.storage import snapshots
from openai4s.storage.snapshots import WorkspaceCAS

LARGE = snapshots._REUSE_MIN_BYTES


@pytest.fixture
def reads(monkeypatch):
    """How many files each capture hashed. Files count as old at once."""
    count = []
    digest = snapshots._digest_file

    def counted(fd, **options):
        count.append(fd)
        return digest(fd, **options)

    monkeypatch.setattr(snapshots, "_digest_file", counted)
    monkeypatch.setattr(snapshots, "_REUSE_MIN_AGE_NS", 0)
    return count


@pytest.fixture
def workspace(tmp_path):
    directory = tmp_path / "workspace"
    directory.mkdir()
    (directory / "data.csv").write_bytes(b"a" * LARGE)
    return directory


def _cas(tmp_path, **options):
    options.setdefault("metadata_is_reliable", lambda path: True)
    return WorkspaceCAS(tmp_path / "cas", **options)


def _bytes(cas, tree):
    return {item["path"]: cas.get_blob(item["blob"]) for item in tree["entries"]}


def test_unchanged_file_is_not_read_again(tmp_path, workspace, reads):
    cas = _cas(tmp_path)

    first = cas.capture(workspace)
    second = cas.capture(workspace)

    assert second == first
    assert len(reads) == 1


@pytest.mark.parametrize("reliable", [None, lambda path: False])
def test_reuse_needs_a_vouched_for_filesystem(tmp_path, workspace, reads, reliable):
    cas = _cas(tmp_path, metadata_is_reliable=reliable)

    assert cas.capture(workspace) == cas.capture(workspace)
    assert len(reads) == 2


def test_same_size_rewrite_with_its_old_mtime_is_captured(tmp_path, workspace, reads):
    cas = _cas(tmp_path)
    cas.capture(workspace)
    path = workspace / "data.csv"
    before = path.stat()

    path.write_bytes(b"b" * LARGE)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    assert path.stat().st_mtime_ns == before.st_mtime_ns
    assert _bytes(cas, cas.capture(workspace)) == {"data.csv": b"b" * LARGE}


def test_replacement_file_is_captured(tmp_path, workspace, reads):
    cas = _cas(tmp_path)
    cas.capture(workspace)
    path = workspace / "data.csv"
    before = path.stat()

    other = workspace / "other"
    other.write_bytes(b"c" * LARGE)
    os.utime(other, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(other, path)

    assert _bytes(cas, cas.capture(workspace)) == {"data.csv": b"c" * LARGE}


def test_write_through_a_live_memory_mapping_is_captured(tmp_path, workspace, reads):
    if not artifacts.ctime_proves_unchanged(workspace.resolve()):
        pytest.skip("reuse is not enabled on this filesystem")
    cas = _cas(tmp_path)
    path = workspace / "data.csv"
    with path.open("r+b") as handle, mmap.mmap(handle.fileno(), 0) as mapped:
        mapped[0:1] = b"x"
        for value in b"yz0123456789":
            cas.capture(workspace)
            # Neither closed nor flushed: only the page itself is dirty.
            mapped[0:1] = bytes([value])
            captured = _bytes(cas, cas.capture(workspace))["data.csv"]
            assert captured[0] == value


def test_recently_written_file_is_read_every_time(
    tmp_path, workspace, reads, monkeypatch
):
    monkeypatch.setattr(snapshots, "_REUSE_MIN_AGE_NS", 60_000_000_000)
    cas = _cas(tmp_path)

    cas.capture(workspace)
    cas.capture(workspace)

    assert len(reads) == 2


def test_missing_blob_is_stored_again(tmp_path, workspace, reads):
    cas = _cas(tmp_path)
    tree = cas.capture(workspace)
    cas._blob_path(tree["entries"][0]["blob"]).unlink()

    assert _bytes(cas, cas.capture(workspace)) == {"data.csv": b"a" * LARGE}


def test_restore_preview_reads_the_bytes(tmp_path, workspace, reads):
    cas = _cas(tmp_path)
    tree = cas.capture(workspace)
    cas.capture(workspace)
    del reads[:]

    cas.preview_restore(tree["tree_id"], workspace)

    assert len(reads) == 1


def test_size_limit_still_applies(tmp_path, workspace, reads):
    cas = _cas(tmp_path, max_file_bytes=LARGE)
    assert cas.capture(workspace)["skipped"] == []

    with (workspace / "data.csv").open("ab") as handle:
        handle.write(b"!")
    tree = cas.capture(workspace)

    assert tree["entries"] == []
    assert tree["skipped"] == [{"path": "data.csv", "reason": "too_large"}]


@pytest.mark.parametrize(
    ("filesystem", "expected"),
    [("ext4", True), ("btrfs", True), ("tmpfs", False), ("overlay", False)]
    + [("nfs4", False), ("fuse.sshfs", False), (None, False)],
)
def test_only_local_disk_filesystems_are_trusted(monkeypatch, filesystem, expected):
    monkeypatch.delenv(artifacts.CONTENT_FINGERPRINT_ENV, raising=False)
    monkeypatch.setattr(artifacts, "_metadata_ctime_can_lag", lambda: False)
    monkeypatch.setattr(artifacts, "_mount_type", lambda path: filesystem)

    assert artifacts.ctime_proves_unchanged(Path("/data")) is expected


def test_reading_refuses_a_name_that_no_longer_means_the_same_file(tmp_path):
    target = tmp_path / "data.bin"
    target.write_bytes(b"described")
    described = target.lstat()
    assert snapshots._read_regular_no_follow(target, described) == b"described"

    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"not in the workspace")
    target.unlink()
    target.symlink_to(outside)
    with pytest.raises(OSError):
        snapshots._read_regular_no_follow(target, described)
    with pytest.raises(OSError):
        snapshots._read_regular_no_follow(outside, described)
