"""A Cell's files are recorded in a few commits, with the result they always had."""

from __future__ import annotations

import errno
import hashlib
import itertools
import os
import sqlite3
import stat
import sys
from pathlib import Path

import pytest

from openai4s.server import artifacts as artifacts_module
from openai4s.server.artifacts import ArtifactManager, PromotionTarget
from openai4s.store import Store


class _Lab:
    def __init__(self, root: Path, trusted: bool = True) -> None:
        self.root = root
        self.workspace = root / "workspace"
        self.workspace.mkdir(parents=True)
        self.store = Store(root / "test.db")
        # Without this, files recorded within one millisecond list in any order.
        ticks = itertools.count(1_000_000, 100)
        self.store._artifacts._clock_ms = lambda: next(ticks)
        project = self.store.create_project(name="p", description="", context="")
        self.project_id = project["project_id"]
        self.frame_id = self.store.new_frame(name="n", project_id=self.project_id)
        self.manager = ArtifactManager(
            data_dir=root,
            store=self.store,
            workspace_for=lambda _frame: self.workspace,
            broadcast=lambda _frame, _event: None,
            guess_content_type=lambda name: "text/" + name.rsplit(".", 1)[-1],
            checksum=lambda path: hashlib.sha256(path.read_bytes()).hexdigest(),
            trusted_delivery=trusted,
        )
        self.session = PromotionTarget(self.frame_id, self.project_id, self.workspace)
        self.events: list[dict] = []
        self.cells = 0

    def cell(self, files: dict[str, bytes], emit=None, **options):
        before = self.manager.snapshot(self.workspace)
        for name, data in files.items():
            path = self.workspace / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.cells += 1
        return self.manager.capture(
            self.session,
            self.cells,
            f"cell-{self.cells}",
            before,
            emit or self.events.append,
            **options,
        )

    def rows(self, sql: str) -> list[tuple]:
        return [tuple(row) for row in self.store._conn.execute(sql).fetchall()]

    def state(self, *results) -> list:
        """Everything recorded, reported and announced, with ids in order."""
        ids = {self.project_id: "project", self.frame_id: "frame"}

        def plain(value):
            if isinstance(value, dict):
                return {
                    key: plain(item)
                    for key, item in value.items()
                    if key not in {"created_at", "updated_at"}
                }
            if isinstance(value, (list, tuple)):
                return [plain(item) for item in value]
            if isinstance(value, str) and value[:2] in {"a-", "v-"}:
                return ids.setdefault(value, f"id{len(ids)}")
            if isinstance(value, str) and value in ids:
                return ids[value]
            if isinstance(value, str) and value.startswith(str(self.workspace)):
                return value[len(str(self.workspace)) :]
            return value

        versions = self.rows(
            "SELECT version_id,artifact_id,filename,content_type,size_bytes,checksum,"
            "path,producing_cell_id,source,env_snapshot_id IS NULL,snapshot_path "
            "FROM artifact_versions ORDER BY rowid"
        )
        return plain(
            [
                [
                    (*row[:-1], row[-1] and Path(row[-1]).read_bytes().hex())
                    for row in versions
                ],
                [Path(row[-1]).name.split("__", 1)[1] for row in versions],
                self.rows(
                    "SELECT artifact_id,version_id,producing_cell_id,capture_kind,"
                    "filename,size_bytes,checksum FROM artifact_capture_observations "
                    "ORDER BY rowid"
                ),
                sorted(
                    path.name.split("__", 1)[-1]
                    for path in self.manager.versions_dir().iterdir()
                ),
                self.rows(
                    "SELECT artifact_id,filename,content_type,priority,"
                    "latest_version_id FROM artifacts ORDER BY rowid"
                ),
                [
                    item["filename"]
                    for item in self.store.list_artifacts(
                        {"root_frame_id": self.frame_id}
                    )
                ],
                [
                    (result.figures, result.files_written, result.artifacts)
                    for result in results
                ],
                self.events,
            ]
        )


def _cells(lab: _Lab):
    yield lab.cell({f"out/f{index:03}.csv": b"%d" % index for index in range(150)})
    # New versions, equal bytes in several files, one large file in the middle.
    changed = {f"out/f{index:03}.csv": b"same" for index in range(40, 80)}
    changed["out/f050.csv"] = b"x" * (artifacts_module._REGISTER_TOGETHER_MAX_BYTES + 1)
    yield lab.cell(changed)
    yield lab.cell({"one.txt": b"1"})
    yield lab.cell({"a b.txt": b"1", ".osd_pylibs/pkg/x.py": b"2", "empty": b""})
    # Rewritten with the same bytes: seen again, but no new version.
    yield lab.cell({"one.txt": b"1", "empty": b"", "a b.txt": b"1"})
    yield lab.cell({})


def _one_by_one(monkeypatch) -> None:
    monkeypatch.setattr(ArtifactManager, "_may_register_together", lambda _self, _path: False)


def _commits(lab: _Lab) -> list[str]:
    """Collects transaction ends; releasing an outermost savepoint is one."""
    ends: list[str] = []
    begun = [False]

    def trace(sql: str) -> None:
        word = sql.split()[0].upper()
        if word == "BEGIN":
            begun[0] = True
        elif word == "COMMIT" or (word == "RELEASE" and not begun[0]):
            begun[0] = False
            ends.append(sql)

    lab.store._conn.set_trace_callback(trace)
    return ends


def test_the_result_is_the_same_as_one_file_at_a_time(tmp_path, monkeypatch):
    grouped = _Lab(tmp_path / "a")
    state = grouped.state(*_cells(grouped))
    _one_by_one(monkeypatch)
    single = _Lab(tmp_path / "b")
    assert single.state(*_cells(single)) == state
    assert len(state[0]) == 193


def test_a_group_needs_one_commit(tmp_path, monkeypatch):
    lab = _Lab(tmp_path / "a")
    commits = _commits(lab)
    lab.cell({f"f{index:03}": b"%d" % index for index in range(130)})
    assert len(commits) <= 3 + 1  # three groups, one environment snapshot
    _one_by_one(monkeypatch)
    lab = _Lab(tmp_path / "b")
    commits = _commits(lab)
    lab.cell({f"f{index:03}": b"%d" % index for index in range(130)})
    assert len(commits) >= 130


def test_everything_announced_is_already_durable(tmp_path):
    lab = _Lab(tmp_path / "a")
    seen = []

    def emit(event):
        artifact = event["artifact"]
        with sqlite3.connect(tmp_path / "a" / "test.db") as other:
            row = other.execute(
                "SELECT snapshot_path FROM artifact_versions WHERE version_id=?",
                (artifact["version_id"],),
            ).fetchone()
        assert Path(row[0]).is_file()
        seen.append(artifact["filename"])

    lab.cell({f"f{index}": b"%d" % index for index in range(5)}, emit=emit)
    assert seen == [f"f{index}" for index in range(5)]


def test_files_keep_distinct_ascending_times(tmp_path, monkeypatch):
    lab = _Lab(tmp_path / "a")
    monkeypatch.setattr(lab.store._artifacts, "_clock_ms", lambda: 1_000)
    lab.cell({f"f{index:03}": b"%d" % index for index in range(150)})
    times = [
        row[0]
        for row in lab.rows("SELECT created_at FROM artifact_versions ORDER BY rowid")
    ]
    assert times == list(range(1_000, 1_150))
    # What follows sorts after the group, and then the clock is used again.
    lab.cell({"next": b"1"})
    monkeypatch.setattr(lab.store._artifacts, "_clock_ms", lambda: 5_000)
    lab.cell({"later": b"1"})
    lab.cell({"last": b"1"})
    times = lab.rows("SELECT created_at FROM artifact_versions ORDER BY rowid")
    assert [time for (time,) in times[150:]] == [1_150, 5_000, 5_000]


@pytest.mark.parametrize("broken", [0, 3, 69])
def test_a_failed_group_leaves_what_one_at_a_time_would(tmp_path, monkeypatch, broken):
    def run(root):
        lab = _Lab(root)
        record = lab.store.record_cell_artifact

        def fail(**fields):
            if fields["filename"] == f"f{broken:03}":
                raise sqlite3.OperationalError("no")
            return record(**fields)

        monkeypatch.setattr(lab.store, "record_cell_artifact", fail)
        with pytest.raises(sqlite3.OperationalError):
            lab.cell({f"f{index:03}": b"%d" % index for index in range(80)})
        assert not lab.store._conn.in_transaction
        monkeypatch.setattr(lab.store, "record_cell_artifact", record)
        lab.cell({"after": b"1", "after2": b"2"})
        return lab.state()

    grouped = run(tmp_path / "a")
    assert len(grouped[0]) == broken + 2
    with monkeypatch.context() as patch:
        _one_by_one(patch)
        single = run(tmp_path / "b")
    assert single == grouped


@pytest.mark.parametrize("call", ["fsync", "replace", "open", "read", "write"])
def test_a_failed_freeze_is_retried_one_by_one(tmp_path, monkeypatch, call):
    lab = _Lab(tmp_path / "a")
    real = getattr(os, call)
    failed = []

    def fail_once(*args, **options):
        inside = sys._getframe(1).f_code.co_name
        if inside in {"_freeze_capture_snapshots", "_copy_descriptor"} and not failed:
            if len(list(lab.manager.versions_dir().iterdir())) >= 7:
                failed.append(call)
                raise OSError(errno.EIO, "disk error")
        return real(*args, **options)

    monkeypatch.setattr(os, call, fail_once)
    result = lab.cell({f"f{index}": b"%d" % index for index in range(9)})
    monkeypatch.setattr(os, call, real)
    assert failed
    assert len(result.artifacts) == len(lab.events) == 9
    _one_by_one(monkeypatch)
    single = _Lab(tmp_path / "b")
    expected = single.cell({f"f{index}": b"%d" % index for index in range(9)})
    assert single.state(expected) == lab.state(result)


def test_every_copy_is_synced_before_its_name_and_record(tmp_path, monkeypatch):
    lab = _Lab(tmp_path / "a")
    steps: list[tuple[str, object]] = []
    fsync, replace, record = os.fsync, os.replace, lab.store.record_cell_artifact

    def record_sync(fd):
        fsync(fd)
        info = os.fstat(fd)
        steps.append(("folder" if stat.S_ISDIR(info.st_mode) else "sync", info.st_ino))

    def record_replace(source, target):
        assert ("sync", os.stat(source).st_ino) in steps
        steps.append(("name", str(target)))
        replace(source, target)

    def record_row(**fields):
        named = steps.index(("name", fields["snapshot_path"]))
        assert "folder" in [step for step, _ in steps[named:]]
        steps.append(("row", fields["filename"]))
        return record(**fields)

    monkeypatch.setattr(os, "fsync", record_sync)
    monkeypatch.setattr(os, "replace", record_replace)
    monkeypatch.setattr(lab.store, "record_cell_artifact", record_row)
    lab.cell({f"f{index}": b"%d" % index for index in range(5)})
    kinds = [step for step, _ in steps]
    assert kinds == ["sync"] * 5 + ["name"] * 5 + ["folder"] + ["row"] * 5


def test_a_file_changed_while_it_is_copied_is_refused(tmp_path, monkeypatch):
    lab = _Lab(tmp_path / "a")
    copy = ArtifactManager._copy_descriptor

    def rewrite(source, target):
        done = copy(source, target)
        if os.fstat(source).st_size == 3:
            (lab.workspace / "f1").write_bytes(b"changed")
        return done

    monkeypatch.setattr(ArtifactManager, "_copy_descriptor", staticmethod(rewrite))
    # The group is refused, and on its own the file is stable again.
    result = lab.cell({"f0": b"0", "f1": b"abc", "f2": b"2"})
    assert [item["size_bytes"] for item in result.artifacts] == [1, 7, 1]
    stored = lab.rows("SELECT snapshot_path FROM artifact_versions ORDER BY rowid")
    assert [Path(path).read_bytes() for (path,) in stored] == [b"0", b"changed", b"2"]
    assert len(list(lab.manager.versions_dir().iterdir())) == 3


def test_an_interrupted_freeze_leaves_nothing(tmp_path, monkeypatch):
    lab = _Lab(tmp_path / "a")

    def interrupt(_source, _target):
        if len(list(lab.manager.versions_dir().iterdir())) == 3:
            raise KeyboardInterrupt
        return 1, "x"

    monkeypatch.setattr(
        ArtifactManager, "_require_unchanged_source", staticmethod(lambda *_: None)
    )
    monkeypatch.setattr(ArtifactManager, "_copy_descriptor", staticmethod(interrupt))
    with pytest.raises(KeyboardInterrupt):
        lab.cell({f"f{index}": b"0" for index in range(5)})
    assert list(lab.manager.versions_dir().iterdir()) == []
    assert lab.rows("SELECT * FROM artifact_versions") == []


def test_links_and_large_files_are_not_grouped(tmp_path):
    lab = _Lab(tmp_path / "a")
    big = lab.workspace / "big"
    big.write_bytes(b"x" * (artifacts_module._REGISTER_TOGETHER_MAX_BYTES + 1))
    small = lab.workspace / "small"
    small.write_bytes(b"x")
    assert not lab.manager._may_register_together(big)
    assert not lab.manager._may_register_together(lab.workspace / "missing")
    assert lab.manager._may_register_together(small)
    (lab.workspace / "link").symlink_to(small)
    with pytest.raises(OSError):
        lab.manager._freeze_capture_snapshots(
            [("small", small), ("link", lab.workspace / "link")]
        )
    assert list(lab.manager.versions_dir().iterdir()) == []


def test_without_trusted_delivery_nothing_changes(tmp_path):
    lab = _Lab(tmp_path / "a", trusted=False)
    commits = _commits(lab)
    result = lab.cell({f"f{index}": b"%d" % index for index in range(5)})
    assert len(result.artifacts) == 5
    # Each file is still recorded in its own transaction (not batched). Since
    # capture now freezes before recording, no follow-up snapshot UPDATE commit
    # is needed (5 individual artifact_record_cell savepoints instead of 10+).
    assert sum("artifact_record_cell" in entry for entry in commits) == 5


def test_a_receipt_between_other_files_keeps_its_place(tmp_path):
    lab = _Lab(tmp_path / "a")
    receipt = {
        "filename": "f2",
        "checksum": hashlib.sha256(b"2").hexdigest(),
        "source": {"kind": "test"},
    }
    result = lab.cell(
        {f"f{index}": b"%d" % index for index in range(5)},
        artifact_receipts={"f2": receipt},
    )
    names = [f"f{index}" for index in range(5)]
    assert [item["filename"] for item in result.artifacts] == names
    assert result.files_written == names
    assert [event["artifact"]["filename"] for event in lab.events] == names
    sources = lab.rows("SELECT source FROM artifact_versions ORDER BY rowid")
    assert [bool(source) for (source,) in sources] == [False, False, True, False, False]


def test_a_store_without_the_new_calls_still_works(tmp_path):
    lab = _Lab(tmp_path / "a")

    class Older:
        def __getattr__(self, name):
            if name == "record_cell_artifacts_together":
                raise AttributeError(name)
            return getattr(lab.store, name)

    lab.manager.store = Older()
    assert len(lab.cell({"a": b"1", "b": b"2"}).artifacts) == 2


def test_the_shared_transaction_refuses_to_nest(tmp_path):
    store = _Lab(tmp_path / "a").store
    with store.record_cell_artifacts_together():
        with pytest.raises(RuntimeError):
            with store.record_cell_artifacts_together():
                pass
        assert store._conn.in_transaction
    assert not store._conn.in_transaction
