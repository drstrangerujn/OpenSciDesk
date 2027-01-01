"""Mode-0600 atomic JSON credential store implementing CredentialPort.

Secret values never appear in ``__repr__``, exceptions, or logs.
Uses cross-process ``fcntl.flock`` locking (lockfile is never unlinked),
``O_NOFOLLOW | O_NONBLOCK`` regular-file opens with strict ``0600`` permission
verification on load, fail-closed ``os.fchmod(fd, 0o600)`` before atomic
replace, and zero post-replace symlink-following ``os.chmod`` calls.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import stat
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from openscidesk.runtime.ports import CredentialStoreError

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_FILE_MODE = 0o600
_DIR_MODE = 0o700
_LOAD_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_LOCK_FLAGS = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC


def _validate_name(name: str) -> str:
    if not isinstance(name, str) or not name:
        raise ValueError("credential name must be a non-empty string")
    if ".." in name or not _NAME_RE.fullmatch(name):
        raise ValueError(f"invalid credential name: {name!r}")
    return name


def _fsync_dir(directory: Path) -> None:
    try:
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


class FileCredentialStore:
    """Thread- and process-safe JSON credential store persisted atomically with mode ``0600``."""

    def __init__(self, path: str | Path) -> None:
        # Anchor against os.chdir() without resolving a final symlink so
        # symlink rejection still catches a symlinked credential store path.
        self._path = Path(os.path.abspath(path))
        self._lock_path = self._path.parent / f".{self._path.name}.lock"
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return self._path

    def __repr__(self) -> str:
        try:
            with self._lock, self._file_lock(exclusive=False, create_parent=False) as acquired:
                count: int | str = len(self._load_unlocked()) if acquired else 0
        except Exception:  # noqa: BLE001 - __repr__ must never raise or leak data
            count = "?"
        return f"FileCredentialStore(path={str(self._path)!r}, count={count})"

    __str__ = __repr__

    def _check_not_symlink(self) -> None:
        if self._path.parent.is_symlink():
            raise CredentialStoreError("credential store parent directory must not be a symlink")
        if self._path.is_symlink():
            raise CredentialStoreError("credential store path must not be a symlink")

    def _ensure_parent_dir(self) -> Path:
        parent = self._path.parent
        if parent.is_symlink():
            raise CredentialStoreError("credential store parent directory must not be a symlink")
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
            try:
                os.chmod(parent, _DIR_MODE)
            except OSError as exc:
                raise CredentialStoreError(
                    "failed to enforce 0700 permissions on credential store directory"
                ) from exc
        return parent

    @contextmanager
    def _file_lock(
        self, *, exclusive: bool, create_parent: bool
    ) -> Iterator[bool]:
        """Acquire a cross-process ``fcntl.flock`` on the persistent lockfile."""
        self._check_not_symlink()
        parent = self._path.parent
        if not parent.exists():
            if not create_parent:
                yield False
                return
            self._ensure_parent_dir()

        try:
            lock_fd = os.open(self._lock_path, _LOCK_FLAGS, _FILE_MODE)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise CredentialStoreError(
                    "credential store lockfile must not be a symlink"
                ) from None
            raise CredentialStoreError("failed to open credential store lockfile") from None

        try:
            st = os.fstat(lock_fd)
            if not stat.S_ISREG(st.st_mode):
                raise CredentialStoreError("credential store lockfile must be a regular file")
            try:
                os.fchmod(lock_fd, _FILE_MODE)
            except OSError:
                raise CredentialStoreError(
                    "failed to enforce 0600 permissions on credential store lockfile"
                ) from None
            fcntl.flock(lock_fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            try:
                yield True
            finally:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            os.close(lock_fd)

    def _load_unlocked(self) -> dict[str, str]:
        self._check_not_symlink()
        try:
            fd = os.open(self._path, _LOAD_FLAGS)
        except FileNotFoundError:
            return {}
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise CredentialStoreError(
                    "credential store path must not be a symlink"
                ) from None
            raise CredentialStoreError("failed to read credential store") from None

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise CredentialStoreError("credential store must be a regular file")
            if os.name == "posix" and (st.st_mode & 0o077) != 0:
                raise CredentialStoreError(
                    "credential store permissions are too permissive; expected 0600"
                )
            chunks: list[bytes] = []
            while True:
                buf = os.read(fd, 65_536)
                if not buf:
                    break
                chunks.append(buf)
            raw = b"".join(chunks).decode("utf-8")
        except CredentialStoreError:
            raise
        except (OSError, UnicodeDecodeError):
            raise CredentialStoreError("failed to read credential store") from None
        finally:
            os.close(fd)

        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise CredentialStoreError("credential store contains invalid JSON") from None
        if not isinstance(data, dict):
            raise CredentialStoreError("credential store root must be a JSON object")
        cleaned: dict[str, str] = {}
        for key, value in data.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise CredentialStoreError(
                    "credential store entries must map strings to strings"
                )
            try:
                _validate_name(key)
            except ValueError:
                raise CredentialStoreError(
                    "credential store contains invalid entry name"
                ) from None
            cleaned[key] = value
        return cleaned

    def _write_atomic_unlocked(self, data: dict[str, str]) -> None:
        self._check_not_symlink()
        parent = self._ensure_parent_dir()
        payload = json.dumps(data, sort_keys=True, ensure_ascii=True).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(
            dir=parent, prefix=f".{self._path.name}.", suffix=".tmp"
        )
        tmp_path = Path(tmp_name)
        try:
            try:
                os.fchmod(fd, _FILE_MODE)
            except OSError:
                raise CredentialStoreError(
                    "failed to enforce 0600 permissions on credential store"
                ) from None
            view = memoryview(payload)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write to credential store temp file")
                written += n
            os.fsync(fd)
        except BaseException:
            os.close(fd)
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        else:
            os.close(fd)
        try:
            os.replace(tmp_path, self._path)
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        _fsync_dir(parent)

    def names(self) -> list[str]:
        """Return sorted credential names without exposing any secret values."""
        with self._lock, self._file_lock(exclusive=False, create_parent=False) as acquired:
            if not acquired:
                return []
            return sorted(self._load_unlocked().keys())

    def get(self, name: str) -> str | None:
        """Return the secret stored under *name*, or ``None`` if absent."""
        key = _validate_name(name)
        with self._lock, self._file_lock(exclusive=False, create_parent=False) as acquired:
            if not acquired:
                return None
            return self._load_unlocked().get(key)

    def put(self, name: str, secret: str) -> None:
        """Store *secret* under *name* atomically with mode ``0600``."""
        key = _validate_name(name)
        if not isinstance(secret, str):
            raise TypeError("credential value must be a string")
        cleaned = secret.strip()
        if not cleaned:
            raise ValueError("credential value must not be empty")
        with self._lock, self._file_lock(exclusive=True, create_parent=True):
            data = self._load_unlocked()
            data[key] = cleaned
            self._write_atomic_unlocked(data)

    def delete(self, name: str) -> None:
        """Delete *name* if present (idempotent) and persist atomically."""
        key = _validate_name(name)
        with self._lock, self._file_lock(exclusive=True, create_parent=False) as acquired:
            if not acquired:
                return
            data = self._load_unlocked()
            if key not in data:
                return
            del data[key]
            self._write_atomic_unlocked(data)
