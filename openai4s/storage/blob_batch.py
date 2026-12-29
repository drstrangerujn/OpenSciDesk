"""Storing the new blobs of one workspace capture without a disk wait for each."""

from __future__ import annotations

import functools
import os
import tempfile
from pathlib import Path
from typing import Any, Callable


class BlobBatchFailed(Exception):
    """A batch could not be stored.  Not an OSError, which means one file."""


class BlobBatch:
    """New blobs of one capture, written but not yet under their names.

    Syncing each file before writing the next made the disk wait once per
    file.  Here the kernel is told to start writing each file at once, and a
    group is synced afterwards, when most of it is already on disk.  Every blob
    is still synced through the descriptor it was written with before it gets
    its name, so a name never stands for bytes that a power cut could lose.
    """

    MAX_FILES = 64
    MAX_BYTES = 32 * 1024 * 1024

    def __init__(self) -> None:
        self._files: dict[str, tuple[int, str, Path]] = {}
        self._bytes = 0
        self._checked_descriptors = False

    def __contains__(self, blob_id: str) -> bool:
        return blob_id in self._files

    @staticmethod
    def supported() -> bool:
        return hasattr(os, "posix_fadvise")

    def add(self, blob_id: str, destination: Path, data: bytes) -> None:
        try:
            if not self._checked_descriptors:
                self._check_descriptors()
            destination.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(
                prefix=f".{destination.name}.", dir=destination.parent
            )
            self._files[blob_id] = (fd, temporary, destination)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fchmod(fd, 0o600)
            # Starts writing the file out, without waiting for it.
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError as error:
            raise BlobBatchFailed from error
        self._bytes += len(data)
        if len(self._files) >= self.MAX_FILES or self._bytes >= self.MAX_BYTES:
            self.publish()

    def publish(self) -> None:
        """Sync every waiting blob, then give each its name."""
        try:
            for fd, _temporary, _destination in self._files.values():
                os.fsync(fd)
            for blob_id in list(self._files):
                fd, temporary, destination = self._files[blob_id]
                os.replace(temporary, destination)
                del self._files[blob_id]
                os.close(fd)
        except OSError as error:
            raise BlobBatchFailed from error
        self._bytes = 0

    def discard(self) -> None:
        for fd, temporary, _destination in self._files.values():
            for release in (lambda: os.close(fd), lambda: os.unlink(temporary)):
                try:
                    release()
                except OSError:
                    pass
        self._files.clear()

    def _check_descriptors(self) -> None:
        """Fail now if the batch would use up the process's descriptors.

        Otherwise the capture itself could no longer open a file or a folder,
        and would leave it out of the checkpoint.
        """
        spare: list[int] = []
        try:
            fd = os.open(os.devnull, os.O_RDONLY)
            spare.append(fd)
            spare.extend(os.dup(fd) for _ in range(2 * self.MAX_FILES))
        finally:
            for descriptor in spare:
                os.close(descriptor)
        self._checked_descriptors = True


def stores_blobs_together(capture: Callable[..., Any]) -> Callable[..., Any]:
    """Let one capture sync its new blobs in groups.

    If that fails for any reason, what was not published is removed and the
    capture runs again storing one blob at a time, so an error is reported, or
    a file skipped, just as it would be without groups.
    """

    @functools.wraps(capture)
    def together(self: Any, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            if self._batch is None and BlobBatch.supported():
                batch = self._batch = BlobBatch()
                try:
                    return capture(self, *args, **kwargs)
                except BlobBatchFailed:
                    pass
                finally:
                    self._batch = None
                    batch.discard()
            return capture(self, *args, **kwargs)

    return together


class RestoreBatch:
    """Group workspace restore/materialize writes so fsync overlaps writeback.

    Every file is still fsynced through the descriptor it was written with
    before ``os.replace`` publishes it at its destination path.
    """

    MAX_FILES = BlobBatch.MAX_FILES
    MAX_BYTES = BlobBatch.MAX_BYTES

    def __init__(self) -> None:
        self._pending: list[tuple[int, str, Path]] = []
        self._bytes = 0
        self._checked_descriptors = False

    @staticmethod
    def supported() -> bool:
        return hasattr(os, "posix_fadvise")

    def add(self, destination: Path, data: bytes, *, mode: int) -> None:
        try:
            if not self._checked_descriptors:
                self._check_descriptors()
            destination.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(
                prefix=f".{destination.name}.", dir=destination.parent
            )
            self._pending.append((fd, temporary, destination))
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fchmod(fd, mode & 0o777)
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError as error:
            raise BlobBatchFailed from error
        self._bytes += len(data)
        if len(self._pending) >= self.MAX_FILES or self._bytes >= self.MAX_BYTES:
            self.publish()

    def publish(self) -> None:
        """Sync every pending temp file, then atomically publish each name."""
        if not self._pending:
            return
        try:
            for fd, _temporary, _destination in self._pending:
                os.fsync(fd)
            while self._pending:
                fd, temporary, destination = self._pending[0]
                os.replace(temporary, destination)
                self._pending.pop(0)
                os.close(fd)
        except OSError as error:
            raise BlobBatchFailed from error
        self._bytes = 0

    def discard(self) -> None:
        for fd, temporary, _destination in self._pending:
            for release in (lambda f=fd: os.close(f), lambda t=temporary: os.unlink(t)):
                try:
                    release()
                except OSError:
                    pass
        self._pending.clear()
        self._bytes = 0

    def _check_descriptors(self) -> None:
        spare: list[int] = []
        try:
            fd = os.open(os.devnull, os.O_RDONLY)
            spare.append(fd)
            spare.extend(os.dup(fd) for _ in range(2 * self.MAX_FILES))
        finally:
            for descriptor in spare:
                os.close(descriptor)
        self._checked_descriptors = True
