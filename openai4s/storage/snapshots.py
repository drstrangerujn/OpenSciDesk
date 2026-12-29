"""Content-addressed workspace snapshots and append-only session checkpoints.

The workspace is deliberately *not* implemented with the user's Git checkout:
capturing or restoring a session must never alter an index, branch, or working
tree owned by the researcher.  :class:`WorkspaceCAS` stores immutable blobs and
tree manifests below OpenAI4S' data directory using only the standard library.

``SessionSnapshotRepository`` stores the small, structured checkpoint envelope
in SQLite.  It does not pickle a Python/R namespace.  A checkpoint records the
facts needed by the recovery pipeline (ledger/cell cursors, artifact versions,
environment pins, generation references, capabilities, permissions, and a
safe recovery recipe); the kernel recovery service decides what can actually
be replayed and validated.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Mapping, TypedDict

from openai4s.artifact_paths import is_utf8_name
from openai4s.storage.blob_batch import (
    BlobBatch,
    BlobBatchFailed,
    RestoreBatch,
    stores_blobs_together,
)
from openai4s.storage.recipe_parts import (
    RECIPE_PARTS_SCHEMA,
    RecipeParts,
    StoredRecipe,
)

SNAPSHOT_SCHEMA = """
CREATE TABLE IF NOT EXISTS session_branches (
    branch_id             TEXT PRIMARY KEY,
    root_frame_id         TEXT NOT NULL,
    parent_branch_id      TEXT,
    base_checkpoint_id    TEXT,
    head_checkpoint_id    TEXT,
    name                  TEXT,
    created_at            INTEGER NOT NULL,
    updated_at            INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_session_branch_root
    ON session_branches(root_frame_id, created_at);

CREATE TABLE IF NOT EXISTS session_checkpoints (
    checkpoint_id         TEXT PRIMARY KEY,
    root_frame_id         TEXT NOT NULL,
    branch_id             TEXT NOT NULL,
    parent_checkpoint_id  TEXT,
    source_kind           TEXT,
    source_id             TEXT,
    internal              INTEGER NOT NULL DEFAULT 0,
    reason                TEXT NOT NULL,
    action_cursor         INTEGER,
    message_cursor        INTEGER,
    cell_cursor           INTEGER,
    auto_event_cursor     INTEGER NOT NULL DEFAULT 0,
    workspace_tree_id     TEXT,
    artifact_versions     TEXT NOT NULL,
    environment_pins      TEXT NOT NULL,
    generation_refs       TEXT NOT NULL,
    capability_state      TEXT NOT NULL,
    permission_state      TEXT NOT NULL,
    recovery_recipe       TEXT NOT NULL,
    metadata              TEXT NOT NULL,
    created_at            INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_session_checkpoint_branch
    ON session_checkpoints(root_frame_id, branch_id, created_at);

CREATE TABLE IF NOT EXISTS snapshot_operations (
    operation_id          TEXT PRIMARY KEY,
    root_frame_id         TEXT NOT NULL,
    branch_id             TEXT NOT NULL,
    kind                  TEXT NOT NULL,
    source_checkpoint_id  TEXT,
    target_checkpoint_id  TEXT,
    status                TEXT NOT NULL,
    preview               TEXT NOT NULL,
    error                 TEXT,
    created_at            INTEGER NOT NULL,
    finished_at           INTEGER
);
CREATE INDEX IF NOT EXISTS ix_snapshot_operation_branch
    ON snapshot_operations(root_frame_id, branch_id, created_at);
""" + RECIPE_PARTS_SCHEMA

#: Separate because an older session_checkpoints gains these columns first.
CHECKPOINT_SOURCE_INDEX = (
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_session_checkpoint_source "
    "ON session_checkpoints(root_frame_id,source_kind,source_id) "
    "WHERE source_kind IS NOT NULL AND source_id IS NOT NULL"
)


_DEFAULT_EXCLUDED_DIRS = frozenset(
    {".git", ".openai4s", ".venv", "__pycache__", "node_modules"}
)
_SECRET_SUFFIXES = frozenset({".key", ".pem", ".p12", ".pfx"})
_SECRET_ENDINGS = tuple(sorted(_SECRET_SUFFIXES))


#: What a list of checkpoints shows. The state columns are left out by name, so
#: a column added later is not sent by accident.
_SUMMARY_COLUMNS = (
    "checkpoint_id",
    "root_frame_id",
    "branch_id",
    "parent_checkpoint_id",
    "source_kind",
    "source_id",
    "internal",
    "reason",
    "action_cursor",
    "message_cursor",
    "cell_cursor",
    "auto_event_cursor",
    "workspace_tree_id",
    "created_at",
)
#: The metadata a list shows: a revert's undo target and its pending restore.
_SUMMARY_METADATA = ("requires_kernel_recovery", "undo_checkpoint_id")
_SUMMARY_SELECT = (
    ",".join(_SUMMARY_COLUMNS)
    + ",CASE WHEN "
    + " OR ".join(f"instr(metadata,'{key}')" for key in _SUMMARY_METADATA)
    + " THEN metadata ELSE '{}' END AS metadata"
)


def revert_recovery_setting_key(root_frame_id: str) -> str:
    """Durable session-wide write barrier for an unresolved workspace revert."""

    if not isinstance(root_frame_id, str) or not root_frame_id:
        raise ValueError("root_frame_id must be a non-empty string")
    digest = hashlib.sha256(root_frame_id.encode("utf-8")).hexdigest()
    return f"session:revert-recovery:{digest}"


class TreeEntry(TypedDict):
    path: str
    blob: str
    size: int
    mode: int


class WorkspaceTree(TypedDict):
    version: int
    tree_id: str
    entries: list[TreeEntry]
    skipped: list[dict[str, str]]


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


#: Below this, reading a file costs about as much as proving it unchanged.
_REUSE_MIN_BYTES = 64 << 10
#: How long a file must have been left alone before it is remembered. Two writes
#: within one clock tick of the filesystem leave identical times, so a recent
#: file is read every time. A minute, rather than a second or two, also lets the
#: system write the file out by itself (Linux does within about 35 seconds), so
#: that the flush below never makes a Cell wait for a large new output.
_REUSE_MIN_AGE_NS = 60_000_000_000
_REUSE_MAX_FILES = 20_000

#: Device, inode, size, mtime and ctime. The kernel sets ctime on every change
#: to a file, and a program cannot set it back.
_FileIdentity = tuple[int, int, int, int, int]


def _identity(info: os.stat_result) -> _FileIdentity:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _open_regular_no_follow(path: Path, expected: os.stat_result) -> int:
    """Open the exact file `lstat` described, or raise.

    `lstat` proves the entry was a regular file at that instant; a plain
    `read_bytes()` then follows whatever the name points at *now*. A child
    process still alive in the workspace can replace the file with a symlink
    to a Host-only path in between, and this walker runs with daemon
    privileges -- so the bytes it captures would be ones the child could not
    open itself. O_NOFOLLOW refuses a final-segment symlink; the fstat
    comparison refuses every other swap, including a fresh regular file at
    the same name. O_NONBLOCK keeps a FIFO planted at that name from hanging
    the open before the mode can be checked.
    """

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        actual = os.fstat(fd)
        if not stat.S_ISREG(actual.st_mode):
            raise OSError(errno.EINVAL, f"not a regular file: {path}")
        if (actual.st_ino, actual.st_dev) != (expected.st_ino, expected.st_dev):
            raise OSError(errno.ESTALE, f"file replaced between stat and read: {path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_all(fd: int) -> bytes:
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, 1 << 20)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _read_regular_no_follow(path: Path, expected: os.stat_result) -> bytes:
    """Read the exact file `lstat` described, or raise."""

    fd = _open_regular_no_follow(path, expected)
    try:
        return _read_all(fd)
    finally:
        os.close(fd)


def _digest_file(fd: int, *, limit: int) -> tuple[str, int]:
    """SHA-256 and size, read through one small buffer and not past ``limit``."""

    digest = hashlib.sha256()
    buffer = memoryview(bytearray(256 << 10))
    size = 0
    with os.fdopen(os.dup(fd), "rb", buffering=0) as handle:
        while size <= limit and (count := handle.readinto(buffer)):
            digest.update(buffer[:count])
            size += count
    return digest.hexdigest(), size


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


#: A path without these parts is already in the form `_safe_relative` returns.
_NOT_PLAIN_PARTS = frozenset({"", ".", ".."})
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def _safe_relative(value: str) -> str:
    """Return a normalized portable relative path or raise.

    Tree manifests are data that may later be imported.  They are therefore
    treated as untrusted even when loaded from the local CAS.
    """

    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError("snapshot path must be a non-empty string")
    if "\\" not in value and _NOT_PLAIN_PARTS.isdisjoint(value.split("/")):
        return value
    path = PurePosixPath(value.replace("\\", "/"))
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError(f"unsafe snapshot path: {value!r}")
    return path.as_posix()


def _unstorable(relative: str) -> dict[str, str]:
    """The skipped entry for a name that is not UTF-8, shown as ``\\udce9``."""

    shown = relative.encode("utf-8", "backslashreplace").decode("utf-8")
    return {"path": shown, "reason": "name_not_utf8"}


def _is_secret(relative: str) -> bool:
    path = PurePosixPath(relative)
    name = path.name.lower()
    if name == ".env" or name.startswith(".env."):
        return True
    if path.suffix.lower() in _SECRET_SUFFIXES:
        return True
    return name in {
        "credentials",
        "credentials.json",
        "service-account.json",
        "service_account.json",
    }


def _may_be_secret(filename: str) -> bool:
    """Whether `_is_secret` has to look at a file of this name.

    It parses the path, which costs more than reading a small file, and it can
    only say yes to a name that starts or ends in one of these ways.
    """

    name = filename.lower()
    return name.startswith((".env", "credentials", "service")) or name.endswith(
        _SECRET_ENDINGS
    )


class WorkspaceCAS:
    """Immutable blob/tree storage with conflict-aware materialization."""

    def __init__(
        self,
        root: str | Path,
        *,
        max_file_bytes: int = 64 << 20,
        metadata_is_reliable: Callable[[Path], bool] | None = None,
    ) -> None:
        """``metadata_is_reliable`` says whether, for a workspace directory, an
        unchanged ctime proves unchanged bytes. Without it every capture reads
        every file.
        """

        if max_file_bytes < 1:
            raise ValueError("max_file_bytes must be positive")
        self.root = Path(root).expanduser().resolve()
        self.blobs_dir = self.root / "blobs"
        self.trees_dir = self.root / "trees"
        self._blobs_prefix = os.path.join(str(self.blobs_dir), "")
        self.max_file_bytes = int(max_file_bytes)
        self._metadata_is_reliable = metadata_is_reliable
        self._captured: dict[str, tuple[_FileIdentity, str]] = {}
        self._lock = threading.RLock()
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.trees_dir.mkdir(parents=True, exist_ok=True)
        self._batch: BlobBatch | None = None

    @contextmanager
    def locked(self):
        """Hold the CAS lifecycle lock across a file + metadata transaction.

        Checkpoint creation uses this boundary from ``capture()`` through the
        SQLite checkpoint insert.  Garbage collection takes the same lock, so
        it can never remove a content-addressed tree in the small interval
        between writing its manifest and publishing its durable reference.
        """

        with self._lock:
            yield self

    @stores_blobs_together
    def capture(
        self,
        workspace: str | Path,
        *,
        exclude: Iterable[str] = (),
        reuse_unchanged: bool = True,
    ) -> WorkspaceTree:
        """Snapshot a workspace.

        ``reuse_unchanged=False`` reads every file even where the metadata
        would prove it unchanged since the last capture.
        """

        with self._lock:
            return self._capture_locked(
                workspace, exclude=exclude, reuse_unchanged=reuse_unchanged
            )

    def _capture_locked(
        self,
        workspace: str | Path,
        *,
        exclude: Iterable[str] = (),
        reuse_unchanged: bool = True,
    ) -> WorkspaceTree:
        """Capture regular non-secret files without following symlinks."""

        base = Path(workspace).expanduser().resolve()
        if not base.is_dir():
            raise ValueError(f"workspace is not a directory: {base}")
        # Another filesystem mounted inside the workspace was not asked about.
        reuse_device = (
            base.stat().st_dev
            if reuse_unchanged
            and self._metadata_is_reliable is not None
            and self._metadata_is_reliable(base)
            else None
        )
        extra = {_safe_relative(item).rstrip("/") for item in exclude}
        entries: list[TreeEntry] = []
        skipped: list[dict[str, str]] = []
        # Paths stay strings here: a package folder can hold thousands of small
        # files, and building path objects for each took most of a capture.
        prefix = os.path.join(str(base), "")
        for directory, dirnames, filenames in os.walk(base, followlinks=False):
            inside = os.path.join(directory, "")
            parent = inside[len(prefix) :].replace(os.sep, "/")
            # Mutate in place so os.walk never enters excluded or symlink dirs.
            kept_dirs: list[str] = []
            for name in sorted(dirnames):
                rel = parent + name
                if not is_utf8_name(name):
                    skipped.append(_unstorable(rel))
                    continue
                if (
                    name in _DEFAULT_EXCLUDED_DIRS
                    or rel in extra
                    or any(rel.startswith(item + "/") for item in extra)
                    or os.path.islink(inside + name)
                ):
                    skipped.append({"path": rel, "reason": "excluded"})
                else:
                    kept_dirs.append(name)
            dirnames[:] = kept_dirs
            for name in sorted(filenames):
                path = inside + name
                relative = parent + name
                if not is_utf8_name(name):
                    skipped.append(_unstorable(relative))
                    continue
                if (
                    relative in extra
                    or (extra and any(relative.startswith(f"{e}/") for e in extra))
                    or (_may_be_secret(name) and _is_secret(relative))
                ):
                    skipped.append({"path": relative, "reason": "secret_or_excluded"})
                    continue
                try:
                    info = os.lstat(path)
                except OSError as error:
                    skipped.append({"path": relative, "reason": f"stat: {error}"})
                    continue
                if not stat.S_ISREG(info.st_mode):
                    skipped.append({"path": relative, "reason": "not_regular_file"})
                    continue
                if info.st_size > self.max_file_bytes:
                    skipped.append({"path": relative, "reason": "too_large"})
                    continue
                try:
                    blob, size = self._capture_file(
                        Path(path),
                        info,
                        reuse=info.st_dev == reuse_device,
                    )
                except OSError as error:
                    skipped.append({"path": relative, "reason": f"read: {error}"})
                    continue
                # A file that grew past the bound between stat and read is not
                # silently admitted.
                if blob is None:
                    skipped.append({"path": relative, "reason": "too_large"})
                    continue
                entries.append(
                    {
                        "path": _safe_relative(relative),
                        "blob": blob,
                        "size": size,
                        "mode": stat.S_IMODE(info.st_mode),
                    }
                )
        entries.sort(key=lambda item: item["path"])
        skipped.sort(key=lambda item: (item["path"], item["reason"]))
        # The blobs were just stored or found, under the lock still held.
        return self._put_tree_locked(entries, skipped=skipped, blobs_exist=True)

    def _capture_file(
        self, path: Path, info: os.stat_result, *, reuse: bool
    ) -> tuple[str | None, int]:
        """Store one file and return its blob, or None if it is now too large.

        A checkpoint follows every message and Cell, so re-reading unchanged
        data files each time would dominate a session that has large ones.
        """

        if info.st_size < _REUSE_MIN_BYTES:
            data = _read_regular_no_follow(path, info)
            if len(data) > self.max_file_bytes:
                return None, len(data)
            return self.put_blob(data), len(data)
        # A recent file is read as it always was, and not flushed.
        reuse = reuse and time.time_ns() - info.st_ctime_ns > _REUSE_MIN_AGE_NS
        fd = _open_regular_no_follow(path, info)
        try:
            key = str(path)
            if reuse:
                try:
                    # Writes through a memory mapping reach the ctime only when
                    # the page is next written after being flushed.
                    os.fsync(fd)
                except OSError:
                    reuse = False
            before = _identity(os.fstat(fd))
            if reuse:
                known = self._captured.get(key)
                if (
                    known is not None
                    and known[0] == before
                    and self._blob_path(known[1]).is_file()
                ):
                    return known[1], before[2]
            if before[2] > self.max_file_bytes:
                return None, before[2]
            blob, size = _digest_file(fd, limit=self.max_file_bytes)
            if size <= self.max_file_bytes and not self._blob_path(blob).is_file():
                os.lseek(fd, 0, os.SEEK_SET)
                data = _read_all(fd)
                size = len(data)
                if size <= self.max_file_bytes:
                    # Names the bytes it stores, should they have just changed.
                    blob = self.put_blob(data)
            if size > self.max_file_bytes:
                return None, size
            settled = (
                reuse
                and size == before[2]
                and _identity(os.fstat(fd)) == before
                and time.time_ns() - before[4] > _REUSE_MIN_AGE_NS
            )
        finally:
            os.close(fd)
        if settled:
            if len(self._captured) >= _REUSE_MAX_FILES:
                self._captured.clear()
            self._captured[key] = (before, blob)
        else:
            self._captured.pop(key, None)
        return blob, size

    def release_trees(
        self,
        tree_ids: Iterable[str],
        *,
        retained_tree_ids: Iterable[str] = (),
        retained_tree_ids_provider: Callable[[], Iterable[str]] | None = None,
    ) -> dict[str, int]:
        """Release deleted checkpoint trees and only their unshared blobs.

        Every remaining manifest is scanned after candidate manifests are
        removed.  This preserves blobs shared by another session as well as a
        manifest produced immediately before its checkpoint row is committed.
        """

        candidates = set(dict.fromkeys(str(value) for value in tree_ids if value))
        retained = set(
            dict.fromkeys(str(value) for value in retained_tree_ids if value)
        )
        removed_trees = 0
        removed_blobs = 0
        candidate_blobs: set[str] = set()
        with self._lock:
            if retained_tree_ids_provider is not None:
                retained.update(
                    str(value) for value in retained_tree_ids_provider() if value
                )
            for tree_id in sorted(candidates - retained):
                try:
                    tree_path = self._tree_path(tree_id)
                    raw = json.loads(tree_path.read_text(encoding="utf-8"))
                    blobs = self._manifest_blob_ids(raw)
                    if blobs is None:
                        continue
                except (KeyError, OSError, TypeError, ValueError):
                    continue
                candidate_blobs.update(blobs)
                try:
                    tree_path.unlink()
                    removed_trees += 1
                except FileNotFoundError:
                    pass

            referenced_blobs: set[str] = set()
            for tree_path in self.trees_dir.glob("*.json"):
                try:
                    raw = json.loads(tree_path.read_text(encoding="utf-8"))
                except (OSError, TypeError, ValueError):
                    # A malformed/in-flight manifest fails closed: do not use
                    # it as authority to delete any additional blob.
                    return {
                        "trees": removed_trees,
                        "blobs": 0,
                        "shared_trees": len(candidates & retained),
                    }
                blobs = self._manifest_blob_ids(raw)
                if blobs is None:
                    return {
                        "trees": removed_trees,
                        "blobs": 0,
                        "shared_trees": len(candidates & retained),
                    }
                referenced_blobs.update(blobs)
            for blob_id in sorted(candidate_blobs - referenced_blobs):
                path = self._blob_path(blob_id)
                try:
                    path.unlink()
                    removed_blobs += 1
                except FileNotFoundError:
                    continue
                try:
                    path.parent.rmdir()
                except OSError:
                    pass
        return {
            "trees": removed_trees,
            "blobs": removed_blobs,
            "shared_trees": len(candidates & retained),
        }

    def put_blob(self, data: bytes) -> str:
        with self._lock:
            if self._batch is not None and isinstance(data, bytes):
                blob_id = _digest(data)
                if blob_id not in self._batch:
                    destination = self._blob_path(blob_id)
                    if not destination.is_file():
                        self._batch.add(blob_id, destination, data)
                return blob_id
            return self._put_blob_locked(data)

    def _put_blob_locked(self, data: bytes) -> str:
        if not isinstance(data, bytes):
            raise TypeError("blob data must be bytes")
        blob_id = _digest(data)
        if not self._has_blob(blob_id):
            destination = self._blob_path(blob_id)
            destination.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_write(destination, data, mode=0o600)
        return blob_id

    def get_blob(self, blob_id: str) -> bytes:
        with self._lock:
            return self._get_blob_locked(blob_id)

    def _get_blob_locked(self, blob_id: str) -> bytes:
        path = self._blob_path(blob_id)
        try:
            data = path.read_bytes()
        except OSError as error:
            raise KeyError(f"snapshot blob not found: {blob_id}") from error
        if _digest(data) != blob_id:
            raise ValueError(f"snapshot blob checksum mismatch: {blob_id}")
        return data

    def put_tree(
        self,
        entries: Iterable[Mapping[str, Any]],
        *,
        skipped: Iterable[Mapping[str, Any]] = (),
    ) -> WorkspaceTree:
        with self._lock:
            return self._put_tree_locked(entries, skipped=skipped)

    def _put_tree_locked(
        self,
        entries: Iterable[Mapping[str, Any]],
        *,
        skipped: Iterable[Mapping[str, Any]] = (),
        blobs_exist: bool = False,
    ) -> WorkspaceTree:
        normalized: list[TreeEntry] = []
        seen: set[str] = set()
        if self._batch is not None:
            # A tree may only name blobs that are already durable.
            self._batch.publish()
        for raw in entries:
            path = _safe_relative(str(raw.get("path") or ""))
            if path in seen:
                raise ValueError(f"duplicate snapshot path: {path}")
            seen.add(path)
            blob = str(raw.get("blob") or "")
            if _SHA256_HEX.fullmatch(blob) is None:
                raise ValueError(f"invalid blob id for {path}")
            if not blobs_exist and not self._has_blob(blob):
                raise ValueError(f"snapshot blob does not exist for {path}")
            size = int(raw.get("size") or 0)
            mode = int(raw.get("mode") or 0o600) & 0o777
            if size < 0:
                raise ValueError(f"invalid size for {path}")
            normalized.append({"path": path, "blob": blob, "size": size, "mode": mode})
        normalized.sort(key=lambda item: item["path"])
        safe_skipped = [
            {
                "path": str(item.get("path") or ""),
                "reason": str(item.get("reason") or ""),
            }
            for item in skipped
        ]
        safe_skipped.sort(key=lambda item: (item["path"], item["reason"]))
        body = {"version": 1, "entries": normalized, "skipped": safe_skipped}
        tree_id = _digest(_canonical_json(body))
        manifest: WorkspaceTree = {
            **body,
            "tree_id": tree_id,
        }  # type: ignore[typeddict-item]
        path = self._tree_path(tree_id)
        if not path.is_file():
            self._atomic_write(path, _canonical_json(manifest), mode=0o600)
        return manifest

    def get_tree(self, tree_id: str) -> WorkspaceTree:
        with self._lock:
            return self._get_tree_locked(tree_id)

    def verify_tree(self, tree_id: str) -> bool:
        """Return whether a tree and every referenced blob are recoverable."""

        try:
            with self._lock:
                tree = self._get_tree_locked(tree_id)
                for entry in tree.get("entries") or []:
                    data = self._get_blob_locked(str(entry.get("blob") or ""))
                    if len(data) != int(entry.get("size") or 0):
                        return False
        except (KeyError, OSError, TypeError, ValueError):
            return False
        return True

    def _get_tree_locked(self, tree_id: str) -> WorkspaceTree:
        path = self._tree_path(tree_id)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except OSError as error:
            raise KeyError(f"snapshot tree not found: {tree_id}") from error
        except (TypeError, ValueError) as error:
            raise ValueError(f"invalid snapshot tree: {tree_id}") from error
        if not isinstance(raw, dict) or raw.get("version") != 1:
            raise ValueError(f"unsupported snapshot tree: {tree_id}")
        rebuilt = self.put_tree(
            raw.get("entries") or [], skipped=raw.get("skipped") or []
        )
        if rebuilt["tree_id"] != tree_id:
            raise ValueError(f"snapshot tree checksum mismatch: {tree_id}")
        return rebuilt

    def preview_restore(
        self,
        target_tree_id: str,
        workspace: str | Path,
        *,
        baseline_tree_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            return self._preview_restore_locked(
                target_tree_id,
                workspace,
                baseline_tree_id=baseline_tree_id,
            )

    def _preview_restore_locked(
        self,
        target_tree_id: str,
        workspace: str | Path,
        *,
        baseline_tree_id: str | None = None,
    ) -> dict[str, Any]:
        """Describe a restore and surface post-checkpoint external edits.

        New untracked files are preserved.  A managed file is deleted only if
        it existed in the baseline and the target intentionally omits it.
        """

        target = self._entry_map(self.get_tree(target_tree_id))
        baseline = (
            self._entry_map(self.get_tree(baseline_tree_id))
            if baseline_tree_id is not None
            else {}
        )
        # A restore overwrites files, so what it compares is always read.
        current_tree = self.capture(workspace, reuse_unchanged=False)
        current = self._entry_map(current_tree)
        writes: list[dict[str, Any]] = []
        deletes: list[str] = []
        conflicts: list[dict[str, Any]] = []
        unchanged: list[str] = []

        for path in sorted(set(target) | set(baseline)):
            desired = target.get(path)
            before = baseline.get(path)
            actual = current.get(path)
            externally_changed = baseline_tree_id is not None and not self._same_entry(
                actual, before
            )
            if desired is None:
                if before is None or actual is None:
                    continue
                if externally_changed:
                    conflicts.append(self._conflict(path, before, actual, desired))
                else:
                    deletes.append(path)
                continue
            if self._same_entry(actual, desired):
                unchanged.append(path)
                continue
            if externally_changed and not self._same_entry(actual, desired):
                conflicts.append(self._conflict(path, before, actual, desired))
                continue
            writes.append(
                {
                    "path": path,
                    "operation": "create" if actual is None else "replace",
                    "from_blob": actual["blob"] if actual else None,
                    "to_blob": desired["blob"],
                    "size": desired["size"],
                }
            )
        return {
            "target_tree_id": target_tree_id,
            "baseline_tree_id": baseline_tree_id,
            "observed_tree_id": current_tree["tree_id"],
            "writes": writes,
            "deletes": deletes,
            "conflicts": conflicts,
            "unchanged": unchanged,
            "preserved_untracked": sorted(set(current) - set(target) - set(baseline)),
        }

    def restore(
        self,
        target_tree_id: str,
        workspace: str | Path,
        *,
        baseline_tree_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            return self._restore_locked(
                target_tree_id,
                workspace,
                baseline_tree_id=baseline_tree_id,
            )

    def _restore_locked(
        self,
        target_tree_id: str,
        workspace: str | Path,
        *,
        baseline_tree_id: str | None = None,
    ) -> dict[str, Any]:
        """Atomically replace individual files after a conflict-free preview."""

        base = Path(workspace).expanduser().resolve()
        preview = self.preview_restore(
            target_tree_id,
            base,
            baseline_tree_id=baseline_tree_id,
        )
        if preview["conflicts"]:
            return {**preview, "applied": False, "reason": "conflicts"}
        target = self._entry_map(self.get_tree(target_tree_id))
        # Deletes come first: a name may be a file on one side and a folder on
        # the other, and then the old one has to make room.
        for relative in preview["deletes"]:
            destination = (base / _safe_relative(relative)).resolve()
            if base not in destination.parents:
                raise ValueError(f"restore escaped workspace: {relative}")
            try:
                destination.unlink()
            except FileNotFoundError:
                pass
        writes: list[tuple[Path, bytes, int, bool]] = []
        for change in preview["writes"]:
            relative = _safe_relative(change["path"])
            destination = (base / relative).resolve()
            if base not in destination.parents:
                raise ValueError(f"restore escaped workspace: {relative}")
            is_dir_swap = destination.is_dir()
            entry = target[relative]
            writes.append(
                (destination, self.get_blob(entry["blob"]), entry["mode"], is_dir_swap)
            )
        self._write_many(writes)
        return {**preview, "applied": True}

    def materialize(
        self,
        tree_id: str,
        destination: str | Path,
        *,
        paths: Iterable[str] | None = None,
        file_mode: int | None = None,
    ) -> dict[str, Any]:
        """Write a tree (or selected paths) into ``destination``.

        Unlike :meth:`restore`, this does not delete extra files in the
        destination and never consults a baseline. It is the child-scratch and
        parent-materialize primitive: published Artifact versions are not
        touched.
        """

        with self._lock:
            return self._materialize_locked(
                tree_id, destination, paths=paths, file_mode=file_mode
            )

    def _materialize_locked(
        self,
        tree_id: str,
        destination: str | Path,
        *,
        paths: Iterable[str] | None = None,
        file_mode: int | None = None,
    ) -> dict[str, Any]:
        base = Path(destination).expanduser().resolve()
        base.mkdir(parents=True, exist_ok=True)
        tree = self.get_tree(tree_id)
        wanted = None if paths is None else {_safe_relative(item) for item in paths}
        written: list[str] = []
        writes: list[tuple[Path, bytes, int, bool]] = []
        for entry in tree.get("entries") or []:
            relative = _safe_relative(str(entry.get("path") or ""))
            if wanted is not None and relative not in wanted:
                continue
            target = (base / relative).resolve()
            if base not in target.parents and target != base:
                raise ValueError(f"materialize escaped destination: {relative}")
            mode = (
                int(file_mode)
                if file_mode is not None
                else int(entry.get("mode") or 0o600)
            )
            writes.append(
                (target, self.get_blob(str(entry["blob"])), mode & 0o777, False)
            )
            written.append(relative)
        self._write_many(writes)
        return {
            "tree_id": tree_id,
            "destination": str(base),
            "written": written,
            "deleted_versions": 0,
        }

    def _write_many(self, writes: list[tuple[Path, bytes, int, bool]]) -> None:
        if not writes:
            return
        uses_default_writer = (
            "_atomic_write" not in self.__dict__
            and type(self)._atomic_write is WorkspaceCAS._atomic_write
        )
        if len(writes) > 1 and uses_default_writer and RestoreBatch.supported():
            batch = RestoreBatch()
            group_start = 0
            try:
                for idx, (destination, data, mode, is_dir_swap) in enumerate(writes):
                    if is_dir_swap or destination.is_dir():
                        batch.publish()
                        group_start = idx
                        for folder, _, _ in os.walk(destination, topdown=False):
                            os.rmdir(folder)
                    before_pending = len(batch._pending)
                    batch.add(destination, data, mode=mode)
                    if len(batch._pending) == 0 and before_pending >= 0:
                        group_start = idx + 1
                batch.publish()
                return
            except BlobBatchFailed:
                batch.discard()
                remaining = writes[group_start:]
            else:
                remaining = []
        else:
            remaining = writes
        for destination, data, mode, is_dir_swap in remaining:
            if is_dir_swap or destination.is_dir():
                for folder, _, _ in os.walk(destination, topdown=False):
                    os.rmdir(folder)
            destination.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_write(destination, data, mode=mode)

    def diff_trees(self, before_tree_id: str, after_tree_id: str) -> dict[str, Any]:
        """Compare two captured trees. Used to isolate a child's outputs."""

        with self._lock:
            before = self._entry_map(self.get_tree(before_tree_id))
            after = self._entry_map(self.get_tree(after_tree_id))
        added: list[str] = []
        changed: list[str] = []
        removed: list[str] = []
        unchanged: list[str] = []
        for path in sorted(set(before) | set(after)):
            left = before.get(path)
            right = after.get(path)
            if left is None:
                added.append(path)
            elif right is None:
                removed.append(path)
            elif self._same_entry(left, right):
                unchanged.append(path)
            else:
                changed.append(path)
        return {
            "before_tree_id": before_tree_id,
            "after_tree_id": after_tree_id,
            "added": added,
            "changed": changed,
            "removed": removed,
            "unchanged": unchanged,
        }

    def _has_blob(self, blob_id: str) -> bool:
        """``self._blob_path(blob_id).is_file()`` for a valid id."""

        return os.path.isfile(f"{self._blobs_prefix}{blob_id[:2]}{os.sep}{blob_id}")

    def _blob_path(self, blob_id: str) -> Path:
        if len(blob_id) != 64 or any(ch not in "0123456789abcdef" for ch in blob_id):
            raise ValueError("invalid snapshot blob id")
        return self.blobs_dir / blob_id[:2] / blob_id

    def _tree_path(self, tree_id: str) -> Path:
        if len(tree_id) != 64 or any(ch not in "0123456789abcdef" for ch in tree_id):
            raise ValueError("invalid snapshot tree id")
        return self.trees_dir / f"{tree_id}.json"

    @staticmethod
    def _manifest_blob_ids(raw: Any) -> set[str] | None:
        if not isinstance(raw, dict) or not isinstance(raw.get("entries"), list):
            return None
        blobs: set[str] = set()
        for entry in raw["entries"]:
            if not isinstance(entry, dict):
                return None
            blob_id = entry.get("blob")
            if (
                not isinstance(blob_id, str)
                or len(blob_id) != 64
                or any(character not in "0123456789abcdef" for character in blob_id)
            ):
                return None
            blobs.add(blob_id)
        return blobs

    @staticmethod
    def _entry_map(tree: WorkspaceTree) -> dict[str, TreeEntry]:
        return {entry["path"]: entry for entry in tree["entries"]}

    @staticmethod
    def _same_entry(left: TreeEntry | None, right: TreeEntry | None) -> bool:
        if left is None or right is None:
            return left is right
        return left["blob"] == right["blob"] and left["mode"] == right["mode"]

    @staticmethod
    def _conflict(
        path: str,
        baseline: TreeEntry | None,
        actual: TreeEntry | None,
        target: TreeEntry | None,
    ) -> dict[str, Any]:
        return {
            "path": path,
            "baseline_blob": baseline["blob"] if baseline else None,
            "observed_blob": actual["blob"] if actual else None,
            "target_blob": target["blob"] if target else None,
        }

    @staticmethod
    def _atomic_write(path: Path, data: bytes, *, mode: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, mode & 0o777)
            os.replace(temporary, path)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


class SessionSnapshotRepository:
    """Store immutable checkpoints, branch heads, and restore operations."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        lock: Any,
        *,
        clock_ms: Callable[[], int],
        checkpoint_state: Any | None = None,
        revert_commit_hook: Callable[..., None] | None = None,
    ) -> None:
        self._connection = connection
        self._recipes = RecipeParts(connection)
        self._lock = lock
        self._clock_ms = clock_ms
        self._checkpoint_state = checkpoint_state
        self._revert_commit_hook = revert_commit_hook
        with self._lock:
            self._connection.executescript(SNAPSHOT_SCHEMA)
            self._migrate_cursor_checkpoints()
            self._connection.commit()

    def set_revert_commit_hook(self, hook: Callable[..., None] | None) -> None:
        """Install a same-transaction hook for successful revert checkpoints."""

        with self._lock:
            self._revert_commit_hook = hook

    def _migrate_cursor_checkpoints(self) -> None:
        """Add exact Cell/message cursor bindings to existing databases.

        ``CREATE TABLE IF NOT EXISTS`` does not add columns to an existing
        installation.  Keep this migration local to the owning repository so
        a checkpoint can never be advertised as forkable based on metadata or
        a guessed cursor alone.
        """

        columns = {
            row["name"]
            for row in self._connection.execute(
                "PRAGMA table_info(session_checkpoints)"
            ).fetchall()
        }
        for name, declaration in (
            ("source_kind", "TEXT"),
            ("source_id", "TEXT"),
            ("internal", "INTEGER NOT NULL DEFAULT 0"),
            # Auto Mode did not exist before this column. Existing checkpoint
            # rows therefore have an exact empty prefix, not an unknown
            # "latest" cursor; zero is the only safe backfill.
            ("auto_event_cursor", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in columns:
                self._connection.execute(
                    f"ALTER TABLE session_checkpoints ADD COLUMN {name} {declaration}"
                )
        self._connection.execute(CHECKPOINT_SOURCE_INDEX)

    def ensure_branch(
        self,
        *,
        root_frame_id: str,
        branch_id: str | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        root_frame_id = self._text("root_frame_id", root_frame_id)
        branch_id = self._text("branch_id", branch_id or root_frame_id)
        now = self._clock_ms()
        with self._lock:
            self._connection.execute(
                "INSERT OR IGNORE INTO session_branches("
                "branch_id,root_frame_id,name,created_at,updated_at) "
                "VALUES(?,?,?,?,?)",
                (branch_id, root_frame_id, name, now, now),
            )
            self._connection.commit()
            row = self._connection.execute(
                "SELECT * FROM session_branches WHERE branch_id=?", (branch_id,)
            ).fetchone()
        if row is None or row["root_frame_id"] != root_frame_id:
            raise ValueError(f"branch {branch_id!r} belongs to another session")
        return dict(row)

    def create_checkpoint(
        self,
        *,
        root_frame_id: str,
        branch_id: str | None = None,
        reason: str,
        workspace_tree_id: str | None,
        action_cursor: int | None = None,
        message_cursor: int | None = None,
        cell_cursor: int | None = None,
        auto_event_cursor: int | None = 0,
        artifact_versions: Any = None,
        environment_pins: Any = None,
        generation_refs: Any = None,
        capability_state: Any = None,
        permission_state: Any = None,
        recovery_recipe: Any = None,
        metadata: Any = None,
        source_kind: str | None = None,
        source_id: str | None = None,
        internal: bool = False,
        parent_checkpoint_id: str | None = None,
        checkpoint_id: str | None = None,
        expected_head: str | None = None,
    ) -> dict[str, Any]:
        root_frame_id = self._text("root_frame_id", root_frame_id)
        branch_id = self._text("branch_id", branch_id or root_frame_id)
        reason = self._text("reason", reason)
        checkpoint_id = self._text(
            "checkpoint_id", checkpoint_id or f"cp-{uuid.uuid4().hex[:16]}"
        )
        if workspace_tree_id is not None:
            self._sha256("workspace_tree_id", workspace_tree_id)
        if (source_kind is None) != (source_id is None):
            raise ValueError("source_kind and source_id must be provided together")
        if source_kind is not None:
            source_kind = self._text("source_kind", source_kind)
            if source_kind not in {"cell", "message"}:
                raise ValueError("source_kind must be cell or message")
            source_id = self._text("source_id", source_id or "")
            existing = self.get_checkpoint_for_source(
                root_frame_id,
                source_kind=source_kind,
                source_id=source_id,
            )
            if existing is not None:
                return existing
        self.ensure_branch(root_frame_id=root_frame_id, branch_id=branch_id)
        now = self._clock_ms()
        with self._lock:
            branch = self._connection.execute(
                "SELECT * FROM session_branches WHERE branch_id=?", (branch_id,)
            ).fetchone()
            if branch is None:
                raise KeyError(branch_id)
            current_head = branch["head_checkpoint_id"]
            if expected_head is not None and current_head != expected_head:
                raise RuntimeError(
                    "branch head changed: "
                    f"expected {expected_head!r}, got {current_head!r}"
                )
            if parent_checkpoint_id is None:
                parent_checkpoint_id = current_head
            elif parent_checkpoint_id != current_head:
                raise ValueError("parent checkpoint must be the branch's current head")
            try:
                self._connection.execute(
                    "INSERT INTO session_checkpoints("
                    "checkpoint_id,root_frame_id,branch_id,parent_checkpoint_id,"
                    "source_kind,source_id,internal,reason,action_cursor,message_cursor,"
                    "cell_cursor,auto_event_cursor,workspace_tree_id,"
                    "artifact_versions,environment_pins,generation_refs,capability_state,"
                    "permission_state,recovery_recipe,metadata,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        checkpoint_id,
                        root_frame_id,
                        branch_id,
                        parent_checkpoint_id,
                        source_kind,
                        source_id,
                        1 if internal else 0,
                        reason,
                        self._cursor(action_cursor),
                        self._cursor(message_cursor),
                        self._cursor(cell_cursor),
                        (
                            0
                            if auto_event_cursor is None
                            else self._cursor(auto_event_cursor)
                        ),
                        workspace_tree_id,
                        self._json(artifact_versions or []),
                        self._json(environment_pins or {}),
                        self._json(generation_refs or {}),
                        self._json(capability_state or {}),
                        self._json(permission_state or {}),
                        self._recipes.encode(root_frame_id, recovery_recipe or {}),
                        self._json(metadata or {}),
                        now,
                    ),
                )
                if self._checkpoint_state is not None:
                    safe_metadata = metadata if isinstance(metadata, Mapping) else {}
                    # Imported packages are intentionally quarantined and add
                    # plans/reviews/memories only after their checkpoint graph
                    # is rebuilt.  Do not manufacture an empty "exact" state
                    # snapshot for them.  Missing state remains an explicit
                    # backward-compatible Partial projection.
                    if not safe_metadata.get("imported"):
                        source_checkpoint_id = safe_metadata.get("reverted_to")
                        self._checkpoint_state.capture_checkpoint(
                            checkpoint_id=checkpoint_id,
                            root_frame_id=root_frame_id,
                            branch_id=branch_id,
                            source_checkpoint_id=(
                                str(source_checkpoint_id)
                                if source_checkpoint_id
                                else None
                            ),
                            commit=False,
                        )
                safe_metadata = metadata if isinstance(metadata, Mapping) else {}
                reverted_to = safe_metadata.get("reverted_to")
                if self._revert_commit_hook is not None and isinstance(
                    reverted_to, str
                ):
                    # This runs after the checkpoint INSERT and before the branch
                    # head CAS/commit. Recovery-sensitive domains can therefore
                    # invalidate stale work in the exact same SQLite transaction
                    # that publishes the revert continuation.
                    self._revert_commit_hook(
                        root_frame_id=root_frame_id,
                        branch_id=branch_id,
                        target_checkpoint_id=reverted_to,
                        revert_checkpoint_id=checkpoint_id,
                        reverted_at=now,
                    )
                self._connection.execute(
                    "UPDATE session_branches SET head_checkpoint_id=?,updated_at=? "
                    "WHERE branch_id=? AND head_checkpoint_id IS ?",
                    (checkpoint_id, now, branch_id, current_head),
                )
                if self._connection.execute("SELECT changes()").fetchone()[0] != 1:
                    raise RuntimeError("branch head changed while creating checkpoint")
            except Exception:
                self._connection.rollback()
                raise
            self._connection.commit()
        result = self.get_checkpoint(checkpoint_id)
        if result is None:
            raise RuntimeError("checkpoint insert did not persist")
        return result

    def fork_branch(
        self,
        *,
        root_frame_id: str,
        from_checkpoint_id: str,
        branch_id: str | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        root_frame_id = self._text("root_frame_id", root_frame_id)
        checkpoint = self.get_checkpoint(from_checkpoint_id)
        if checkpoint is None or checkpoint["root_frame_id"] != root_frame_id:
            raise KeyError(from_checkpoint_id)
        branch_id = self._text("branch_id", branch_id or f"br-{uuid.uuid4().hex[:16]}")
        now = self._clock_ms()
        with self._lock:
            try:
                self._connection.execute(
                    "INSERT INTO session_branches("
                    "branch_id,root_frame_id,parent_branch_id,base_checkpoint_id,"
                    "head_checkpoint_id,name,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        branch_id,
                        root_frame_id,
                        checkpoint["branch_id"],
                        from_checkpoint_id,
                        from_checkpoint_id,
                        name,
                        now,
                        now,
                    ),
                )
            except Exception:
                self._connection.rollback()
                raise
            self._connection.commit()
        result = self.get_branch(branch_id)
        if result is None:
            raise RuntimeError("branch insert did not persist")
        return result

    def get_checkpoint(self, checkpoint_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM session_checkpoints WHERE checkpoint_id=?",
                (checkpoint_id,),
            ).fetchone()
            recipes = self._fetch_recipes([row] if row else [])
        return self._decode_checkpoints([row], recipes)[0] if row else None

    def get_checkpoint_link(self, checkpoint_id: str) -> dict[str, Any] | None:
        """The parts of a checkpoint that place it in its branch's history.

        ``metadata`` is decoded only for a checkpoint that redirects history;
        for any other it is returned empty. The recovery recipe and the rest of
        the captured state, which grow with the session, are not read.
        """
        with self._lock:
            row = self._connection.execute(
                "SELECT checkpoint_id,root_frame_id,branch_id,parent_checkpoint_id,"
                "action_cursor,message_cursor,cell_cursor,auto_event_cursor,metadata "
                "FROM session_checkpoints WHERE checkpoint_id=?",
                (checkpoint_id,),
            ).fetchone()
        if row is None:
            return None
        link = dict(row)
        raw = link["metadata"] or ""
        redirects = '"history_projection"' in raw or '"reverted_to"' in raw
        link["metadata"] = self._load(raw, {}) if redirects else {}
        return link

    def get_checkpoint_for_source(
        self,
        root_frame_id: str,
        *,
        source_kind: str,
        source_id: str,
    ) -> dict[str, Any] | None:
        root_frame_id = self._text("root_frame_id", root_frame_id)
        source_kind = self._text("source_kind", source_kind)
        source_id = self._text("source_id", source_id)
        if source_kind not in {"cell", "message"}:
            raise ValueError("source_kind must be cell or message")
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM session_checkpoints WHERE root_frame_id=? "
                "AND source_kind=? AND source_id=?",
                (root_frame_id, source_kind, source_id),
            ).fetchone()
            recipes = self._fetch_recipes([row] if row else [])
        return self._decode_checkpoints([row], recipes)[0] if row else None

    def checkpoint_source_map(
        self,
        root_frame_id: str,
        *,
        source_kind: str,
    ) -> dict[str, str]:
        root_frame_id = self._text("root_frame_id", root_frame_id)
        source_kind = self._text("source_kind", source_kind)
        if source_kind not in {"cell", "message"}:
            raise ValueError("source_kind must be cell or message")
        with self._lock:
            rows = self._connection.execute(
                "SELECT source_id,checkpoint_id FROM session_checkpoints WHERE "
                "root_frame_id=? AND source_kind=? AND source_id IS NOT NULL",
                (root_frame_id, source_kind),
            ).fetchall()
        return {str(row["source_id"]): str(row["checkpoint_id"]) for row in rows}

    def list_checkpoints(
        self,
        root_frame_id: str,
        *,
        branch_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        sql = "SELECT * FROM session_checkpoints WHERE root_frame_id=?"
        params: list[Any] = [root_frame_id]
        if branch_id is not None:
            sql += " AND branch_id=?"
            params.append(branch_id)
        sql += " ORDER BY created_at DESC, checkpoint_id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._connection.execute(sql, params).fetchall()
            recipes = self._fetch_recipes(rows)
        return self._decode_checkpoints(rows, recipes)

    def list_checkpoint_summaries(
        self,
        root_frame_id: str,
        *,
        branch_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """The same rows, order and values as ``list_checkpoints``, without the
        captured state.

        A row carries the whole recovery recipe, which holds the source of
        every earlier Cell. A list of checkpoints needs the identity, cursors
        and revert markers only, so nothing else is read or decoded.
        """

        limit = max(1, min(int(limit), 1000))
        sql = f"SELECT {_SUMMARY_SELECT} FROM session_checkpoints WHERE root_frame_id=?"
        params: list[Any] = [root_frame_id]
        if branch_id is not None:
            sql += " AND branch_id=?"
            params.append(branch_id)
        sql += " ORDER BY created_at DESC, checkpoint_id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._connection.execute(sql, params).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["internal"] = bool(item["internal"])
            metadata = self._load(item["metadata"], {})
            item["metadata"] = (
                {key: metadata[key] for key in _SUMMARY_METADATA if key in metadata}
                if isinstance(metadata, dict)
                else {}
            )
            result.append(item)
        return result

    def retained_tree_ids(self) -> tuple[str, ...]:
        """Return every workspace tree referenced by a durable checkpoint."""

        with self._lock:
            rows = self._connection.execute(
                "SELECT DISTINCT workspace_tree_id FROM session_checkpoints "
                "WHERE workspace_tree_id IS NOT NULL"
            ).fetchall()
        return tuple(str(row["workspace_tree_id"]) for row in rows)

    def get_branch(self, branch_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM session_branches WHERE branch_id=?", (branch_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_branches(self, root_frame_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM session_branches WHERE root_frame_id=? "
                "ORDER BY created_at,branch_id",
                (root_frame_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def record_operation(
        self,
        *,
        root_frame_id: str,
        branch_id: str,
        kind: str,
        status: str,
        preview: Any,
        source_checkpoint_id: str | None = None,
        target_checkpoint_id: str | None = None,
        error: str | None = None,
        finished: bool = False,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        operation_id = self._text(
            "operation_id", operation_id or f"so-{uuid.uuid4().hex[:16]}"
        )
        now = self._clock_ms()
        with self._lock:
            branch = self._connection.execute(
                "SELECT root_frame_id FROM session_branches WHERE branch_id=?",
                (branch_id,),
            ).fetchone()
            if branch is None or branch["root_frame_id"] != root_frame_id:
                raise ValueError("snapshot operation branch/session mismatch")
            for checkpoint_id in (source_checkpoint_id, target_checkpoint_id):
                if checkpoint_id is None:
                    continue
                checkpoint = self._connection.execute(
                    "SELECT root_frame_id FROM session_checkpoints "
                    "WHERE checkpoint_id=?",
                    (checkpoint_id,),
                ).fetchone()
                if checkpoint is None or checkpoint["root_frame_id"] != root_frame_id:
                    raise ValueError("snapshot operation checkpoint mismatch")
            self._connection.execute(
                "INSERT INTO snapshot_operations("
                "operation_id,root_frame_id,branch_id,kind,source_checkpoint_id,"
                "target_checkpoint_id,status,preview,error,created_at,finished_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    operation_id,
                    root_frame_id,
                    branch_id,
                    self._text("kind", kind),
                    source_checkpoint_id,
                    target_checkpoint_id,
                    self._text("status", status),
                    self._json(preview or {}),
                    error,
                    now,
                    now if finished else None,
                ),
            )
            self._connection.commit()
            row = self._connection.execute(
                "SELECT * FROM snapshot_operations WHERE operation_id=?",
                (operation_id,),
            ).fetchone()
        result = dict(row)
        result["preview"] = self._load(result["preview"], {})
        return result

    def get_operation(self, operation_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM snapshot_operations WHERE operation_id=?",
                (operation_id,),
            ).fetchone()
        return self._decode_operation(row) if row else None

    def list_operations(
        self,
        root_frame_id: str,
        *,
        branch_id: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        root_frame_id = self._text("root_frame_id", root_frame_id)
        clauses = ["root_frame_id=?"]
        params: list[Any] = [root_frame_id]
        for column, value in (
            ("branch_id", branch_id),
            ("kind", kind),
            ("status", status),
        ):
            if value is not None:
                clauses.append(f"{column}=?")
                params.append(self._text(column, value))
        params.append(max(1, min(int(limit), 1000)))
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM snapshot_operations WHERE "
                + " AND ".join(clauses)
                + " ORDER BY created_at DESC,operation_id DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        return [self._decode_operation(row) for row in rows]

    @staticmethod
    def _text(name: str, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty string")
        return value

    @staticmethod
    def _cursor(value: int | None) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("checkpoint cursors must be non-negative integers")
        return value

    @staticmethod
    def _sha256(name: str, value: str) -> str:
        if (
            not isinstance(value, str)
            or len(value) != 64
            or any(character not in "0123456789abcdef" for character in value)
        ):
            raise ValueError(f"{name} must be a lowercase SHA-256 digest")
        return value

    @staticmethod
    def _json(value: Any) -> str:
        return _canonical_json(value).decode("utf-8")

    @staticmethod
    def _load(value: str | None, default: Any) -> Any:
        try:
            return json.loads(value) if value is not None else default
        except (TypeError, ValueError):
            return default

    def _fetch_recipes(self, rows: Iterable[sqlite3.Row]) -> list[StoredRecipe]:
        return self._recipes.fetch(
            (row["root_frame_id"], row["recovery_recipe"]) for row in rows
        )

    @classmethod
    def _decode_checkpoints(
        cls, rows: Iterable[sqlite3.Row], recipes: Iterable[StoredRecipe]
    ) -> list[dict[str, Any]]:
        result = []
        for row, recipe in zip(rows, recipes):
            checkpoint = cls._decode_checkpoint({**dict(row), "recovery_recipe": None})
            checkpoint["recovery_recipe"] = recipe.load()
            result.append(checkpoint)
        return result

    @classmethod
    def _decode_checkpoint(cls, row: Mapping[str, Any]) -> dict[str, Any]:
        result = dict(row)
        result["internal"] = bool(result.get("internal"))
        for key, default in (
            ("artifact_versions", []),
            ("environment_pins", {}),
            ("generation_refs", {}),
            ("capability_state", {}),
            ("permission_state", {}),
            ("recovery_recipe", {}),
            ("metadata", {}),
        ):
            result[key] = cls._load(result.get(key), default)
        return result

    @classmethod
    def _decode_operation(cls, row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["preview"] = cls._load(result.get("preview"), {})
        return result


__all__ = [
    "SNAPSHOT_SCHEMA",
    "SessionSnapshotRepository",
    "TreeEntry",
    "WorkspaceCAS",
    "WorkspaceTree",
    "revert_recovery_setting_key",
]
