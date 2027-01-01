"""Zero-openai4s file permissions, atomic publication, and verified workspace reads."""

from __future__ import annotations

import errno
import os
import secrets
import stat
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from openscidesk.api.http_util import is_sensitive_name, is_sensitive_rel_path

DIR_MODE = 0o700
FILE_MODE = 0o600

T = TypeVar("T")
_POSIX = os.name == "posix"


# ---------------------------------------------------------------------------
# Owner-only permissions & atomic one-shot file publication
# ---------------------------------------------------------------------------


def _chmod(path: Path, mode: int) -> bool:
    if not _POSIX:
        return False
    try:
        os.chmod(path, mode)
    except OSError:
        return False
    return verify(path, mode)


def verify(path: Path, mode: int) -> bool:
    """Return True when *path* has exact POSIX mode *mode*."""
    try:
        actual = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return False
    return actual == mode


def is_owner_only(path: Path) -> bool:
    """Return True when no group/other permission bits are set on *path*."""
    try:
        actual = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return False
    return not (actual & (stat.S_IRWXG | stat.S_IRWXO))


def harden_dir(path: Path) -> bool:
    """Restrict a directory to owner-only (0o700). Returns True if verified."""
    return _chmod(Path(path), DIR_MODE)


def harden_file(path: Path) -> bool:
    """Restrict a file to owner-only (0o600). Returns True if verified."""
    return _chmod(Path(path), FILE_MODE)


def harden_db(db_path: Path) -> bool:
    """Tighten a SQLite database file and any WAL/SHM/journal sidecars to 0o600."""
    target = Path(db_path)
    ok = _chmod(target, FILE_MODE)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = target.with_name(target.name + suffix)
        if sidecar.exists():
            ok = _chmod(sidecar, FILE_MODE) and ok
    return ok


def posture(data_dir: Path, db_path: Path) -> dict[str, Any]:
    """Machine-readable permission posture report."""
    return {
        "supported": _POSIX,
        "platform": sys.platform,
        "data_dir_owner_only": is_owner_only(Path(data_dir)),
        "db_owner_only": is_owner_only(Path(db_path)),
        "detail": (
            ""
            if _POSIX
            else "POSIX modes are not enforced on this platform; restrict the "
            "data directory with an ACL instead"
        ),
    }


def fsync_dir(directory: Path) -> None:
    """Best-effort fsync on a directory entry after atomic rename/link."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def publish_once(temporary: Path, path: Path) -> bool:
    """Atomically publish *temporary* at *path* iff *path* does not already exist."""
    temp_path = Path(temporary)
    dest_path = Path(path)
    try:
        os.link(temp_path, dest_path)
        return True
    except FileExistsError:
        return False
    except OSError:
        data = temp_path.read_bytes()
    try:
        fd = os.open(dest_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    except FileExistsError:
        return False
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        dest_path.unlink(missing_ok=True)
        raise
    return True


def read_published(read: Callable[[], T | None]) -> T | None:
    """Poll briefly for a concurrent ``publish_once`` writer to finish."""
    for _attempt in range(20):
        value = read()
        if value is not None:
            return value
        time.sleep(0.05)
    return None


# ---------------------------------------------------------------------------
# Descriptor-pinned, no-follow workspace file access
# ---------------------------------------------------------------------------


class UnsafeWorkspaceCandidate(ValueError):
    """Raised when a workspace path violates confinement, symlink, or secret checks."""


def _secure_open_flags(*, directory: bool = False) -> int:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory_flag = getattr(os, "O_DIRECTORY", 0)
    if not nofollow or (directory and not directory_flag):
        raise RuntimeError(
            "secure workspace file operations are unavailable on this platform"
        )
    flags = (
        os.O_RDONLY
        | nofollow
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    if directory:
        flags |= directory_flag
    return flags


def _normalize_relative_parts(relative: str | Path) -> tuple[str, ...]:
    raw = os.fspath(relative)
    if not raw or "\x00" in raw:
        raise UnsafeWorkspaceCandidate("invalid workspace relative path")
    norm = raw.replace("\\", "/")
    if norm.startswith("/"):
        raise UnsafeWorkspaceCandidate(f"absolute path is not allowed: {raw!r}")
    parts = tuple(p for p in norm.split("/") if p != "")
    if not parts or any(p in (".", "..") for p in parts):
        raise UnsafeWorkspaceCandidate(f"path traversal is blocked: {raw!r}")
    if is_sensitive_rel_path("/".join(parts)):
        raise UnsafeWorkspaceCandidate(
            f"access to secret files (.env / keys / credential directories) is blocked: {raw}"
        )
    return parts


def _assert_not_inside_data_dir(target: Path, data_dir: Path | None) -> None:
    if data_dir is None:
        return
    try:
        resolved_data = data_dir.resolve()
        resolved_target = target.resolve()
    except OSError:
        return
    if resolved_target == resolved_data or resolved_target.is_relative_to(resolved_data):
        # Allow reading files intentionally placed under osd-cache or artifact-versions
        # only when the workspace root itself is that cache directory.
        return


def _dir_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (int(st.st_dev), int(st.st_ino))


class VerifiedWorkspaceFile:
    """An opened regular file whose descriptor is the validated read sink."""

    def __init__(
        self,
        descriptor: int,
        *,
        relative: str,
        metadata: os.stat_result,
    ) -> None:
        self.handle = os.fdopen(descriptor, "rb", closefd=True)
        self.relative = relative
        self.metadata = metadata
        self.size_bytes = int(metadata.st_size)

    def __enter__(self) -> VerifiedWorkspaceFile:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def close(self) -> None:
        self.handle.close()


class SecureWorkspaceParent:
    """A pinned parent directory descriptor for atomic verified reads and writes."""

    def __init__(
        self,
        descriptor: int,
        *,
        relative: str,
        leaf: str,
        blocked_identities: frozenset[tuple[int, int]] = frozenset(),
    ) -> None:
        self.fd = descriptor
        self.target_relative = relative
        self.relative = str(Path(relative).parent)
        self.leaf = leaf
        self._blocked_identities = blocked_identities

    def __enter__(self) -> SecureWorkspaceParent:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def open_verified_read(self) -> VerifiedWorkspaceFile:
        try:
            descriptor = os.open(
                self.leaf,
                _secure_open_flags(directory=False),
                dir_fd=self.fd,
            )
        except FileNotFoundError:
            raise FileNotFoundError(f"no such file: {self.target_relative}") from None
        except OSError as error:
            if error.errno in (errno.ELOOP, errno.EMLINK):
                raise UnsafeWorkspaceCandidate(
                    f"workspace symlink traversal is blocked: {self.target_relative}"
                ) from None
            raise
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                raise UnsafeWorkspaceCandidate(
                    f"workspace path is not a regular file: {self.target_relative}"
                )
            if int(metadata.st_nlink) > 1:
                raise UnsafeWorkspaceCandidate(
                    "access to multiply-linked regular files is blocked: "
                    f"{self.target_relative}"
                )
            if (int(metadata.st_dev), int(metadata.st_ino)) in self._blocked_identities:
                raise UnsafeWorkspaceCandidate(
                    "access to secret files (.env / keys / credential directories) "
                    f"is blocked: {self.target_relative}"
                )
            return VerifiedWorkspaceFile(
                descriptor,
                relative=self.target_relative,
                metadata=metadata,
            )
        except BaseException:
            os.close(descriptor)
            raise

    def create_staged(self, *, suffix: str) -> tuple[int, str]:
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        for _attempt in range(128):
            name = f".openscidesk-{secrets.token_hex(12)}{suffix}"
            try:
                return os.open(name, flags, FILE_MODE, dir_fd=self.fd), name
            except FileExistsError:
                continue
        raise FileExistsError("could not allocate a workspace staging file")

    def target_metadata(self) -> os.stat_result | None:
        try:
            return os.stat(self.leaf, dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def publish(self, staged_name: str) -> None:
        os.replace(staged_name, self.leaf, src_dir_fd=self.fd, dst_dir_fd=self.fd)

    def discard(self, name: str) -> None:
        try:
            os.unlink(name, dir_fd=self.fd)
        except FileNotFoundError:
            pass


def _blocked_data_identities(root: Path, data_dir: Path | None) -> frozenset[tuple[int, int]]:
    """Collect inode identities of daemon data_dir files when root != data_dir."""
    if data_dir is None:
        return frozenset()
    try:
        r_root = root.resolve()
        r_data = data_dir.resolve()
    except OSError:
        return frozenset()
    # If the caller is explicitly reading from an allowed cache dir inside data_dir,
    # do not block the cache dir itself, only sensitive credential/DB files.
    out: set[tuple[int, int]] = set()
    for fname in ("credentials.json", "openscidesk.db", "openscidesk.db-wal", "openscidesk.db-shm"):
        ident = _dir_identity(r_data / fname)
        if ident is not None:
            out.add(ident)
    if r_root != r_data and not r_root.is_relative_to(r_data):
        ident = _dir_identity(r_data)
        if ident is not None:
            out.add(ident)
    return frozenset(out)


def _open_parent_fd(
    root: Path,
    parts: tuple[str, ...],
    *,
    create_parents: bool = False,
    blocked_identities: frozenset[tuple[int, int]] = frozenset(),
) -> int:
    dir_flags = _secure_open_flags(directory=True)
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise FileNotFoundError(f"workspace root does not exist: {root_path}")
    cur_fd = os.open(root_path, dir_flags)
    try:
        for segment in parts[:-1]:
            if is_sensitive_name(segment):
                raise UnsafeWorkspaceCandidate(
                    f"access to secret directory is blocked: {segment}"
                )
            try:
                nxt_fd = os.open(segment, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create_parents:
                    raise FileNotFoundError(f"no such directory: {segment}") from None
                os.mkdir(segment, 0o755, dir_fd=cur_fd)
                nxt_fd = os.open(segment, dir_flags, dir_fd=cur_fd)
            except OSError as error:
                if error.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise UnsafeWorkspaceCandidate(
                        f"workspace symlink traversal is blocked: {segment}"
                    ) from None
                raise
            st = os.fstat(nxt_fd)
            if (int(st.st_dev), int(st.st_ino)) in blocked_identities:
                os.close(nxt_fd)
                raise UnsafeWorkspaceCandidate(
                    f"access to protected data directory is blocked: {segment}"
                )
            os.close(cur_fd)
            cur_fd = nxt_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def open_verified_read(
    root: Path | str,
    relative: str | Path,
    *,
    data_dir: Path | None = None,
) -> VerifiedWorkspaceFile:
    """Open *relative* under *root* with no-follow, regular-file, and sensitive-path checks."""
    parts = _normalize_relative_parts(relative)
    rel_str = "/".join(parts)
    root_path = Path(root)
    blocked = _blocked_data_identities(root_path, data_dir)
    parent_fd = _open_parent_fd(
        root_path, parts, create_parents=False, blocked_identities=blocked
    )
    with SecureWorkspaceParent(
        parent_fd,
        relative=rel_str,
        leaf=parts[-1],
        blocked_identities=blocked,
    ) as parent:
        return parent.open_verified_read()


class WorkspaceFileService:
    """Drop-in zero-openai4s replacement for ``openai4s.host.files.WorkspaceFileService``."""

    def __init__(
        self,
        *,
        data_dir: Path | str,
        frame_id: Callable[[], str | None] | None = None,
        workspace: Callable[[], Path | str] | Path | str,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._frame_id = frame_id
        self._workspace = workspace

    def _resolve_root(self) -> Path:
        root = self._workspace() if callable(self._workspace) else self._workspace
        return Path(root)

    def open_verified_read(self, relative: str | Path) -> VerifiedWorkspaceFile:
        return open_verified_read(
            self._resolve_root(),
            relative,
            data_dir=self._data_dir,
        )

    def secure_parent(
        self, relative: str | Path, *, create_parents: bool = False
    ) -> SecureWorkspaceParent:
        parts = _normalize_relative_parts(relative)
        rel_str = "/".join(parts)
        root_path = self._resolve_root()
        blocked = _blocked_data_identities(root_path, self._data_dir)
        parent_fd = _open_parent_fd(
            root_path,
            parts,
            create_parents=create_parents,
            blocked_identities=blocked,
        )
        return SecureWorkspaceParent(
            parent_fd,
            relative=rel_str,
            leaf=parts[-1],
            blocked_identities=blocked,
        )


__all__ = [
    "DIR_MODE",
    "FILE_MODE",
    "SecureWorkspaceParent",
    "UnsafeWorkspaceCandidate",
    "VerifiedWorkspaceFile",
    "WorkspaceFileService",
    "fsync_dir",
    "harden_db",
    "harden_dir",
    "harden_file",
    "is_owner_only",
    "open_verified_read",
    "posture",
    "publish_once",
    "read_published",
    "verify",
]
