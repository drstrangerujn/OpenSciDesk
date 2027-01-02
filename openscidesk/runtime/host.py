"""openscidesk/runtime/host.py - Workspace-rooted LocalHost (HostPort).

Enforces ``O_DIRECTORY | O_NOFOLLOW`` ``openat`` traversal, ``O_NONBLOCK``
FIFO rejection, blocks daemon and credential paths (direct or via symlinks),
provides ``expect_sha256`` CAS with advisory locking and atomic
temp+``fsync``+``os.replace`` writes, AST-validated ReDoS-safe bounded ``grep``,
and dedicated process-group streaming ``bash`` with sanitized launcher env,
strict ``sandbox.rw`` workspace confinement, bounded event queue, and off-loop
orphan-free teardown.
"""

from __future__ import annotations

import asyncio
import codecs
import errno
import fcntl
import fnmatch
import hashlib
import logging
import math
import os
import re
import secrets
import shutil
import stat
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any, TypeVar

from openscidesk.runtime.isolation import (
    kill_process_tree,
    sanitized_wrapper_env,
    wait_process_exit,
)
from openscidesk.runtime.ports import (
    MAX_REGEX_LENGTH,
    FileStat,
    HostPort,
    IsolationPort,
    ProcEvent,
    SandboxSpec,
    UnsafeRegexError as _PortUnsafeRegexError,
    validate_safe_regex as _validate_safe_regex,
)

__all__ = [
    "ConflictError", "HostError", "LocalHost", "PathEscapeError",
    "SensitivePathError", "UnsafeRegexError", "validate_safe_regex",
]

_LOG = logging.getLogger(__name__)
_T = TypeVar("_T")
_SENSITIVE_NAMES = frozenset({
    ".openscidesk",
    ".openai4s",
    ".env",
    ".ssh",
    ".aws",
    ".gnupg",
    ".netrc",
    ".npmrc",
    "id_rsa",
    "id_ed25519",
    ".git-credentials",
    ".pypirc",
    ".renviron",
})
_MAX_GREP_FILES, _MAX_GREP_FILE_BYTES = 2000, 2 * 1024 * 1024
_MAX_GREP_LINE_CHARS, _MAX_GREP_SEARCH_LINE = 1000, 16_384
_DEFAULT_GREP_TIMEOUT_S = 5.0
_MAX_LS_LIMIT, _MAX_GREP_LIMIT = 10_000, 2000
_BASH_QUEUE_MAXSIZE = 256
_DEFAULT_KILL_GRACE_S = 0.5
_SAFE_DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_DANGEROUS_UNSANDBOXED_ENV_PREFIXES = ("LD_", "DYLD_")
_DANGEROUS_UNSANDBOXED_ENV_KEYS = frozenset(
    {"BASH_ENV", "ENV", "IFS", "PROMPT_COMMAND", "SHELLOPTS", "BASHOPTS", "CDPATH"}
)




class HostError(RuntimeError):
    """Base error for ``LocalHost`` operations."""


class PathEscapeError(HostError, PermissionError):
    """Raised when a path escapes the workspace or traverses a symlink."""


class SensitivePathError(HostError, PermissionError):
    """Raised when accessing a blocked daemon or credential path."""


class ConflictError(HostError):
    """Raised when ``expect_sha256`` does not match the on-disk file content."""

    def __init__(self, path: str, *, expected: str | None, actual: str | None) -> None:
        self.path, self.expected, self.actual = path, expected, actual
        super().__init__(f"sha256 conflict on {path!r}: expected {expected!r}, actual {actual!r}")


class UnsafeRegexError(HostError, _PortUnsafeRegexError):
    """Raised when a ``grep`` regex is invalid, oversized, or ReDoS-unsafe."""


def _is_sensitive_name(name: str) -> bool:
    low = name.casefold()
    return low in _SENSITIVE_NAMES or low.startswith(".env.")


def _check_not_sensitive(name: str, *, context: str = "") -> None:
    if _is_sensitive_name(name):
        detail = f" ({context})" if context else ""
        raise SensitivePathError(f"access to sensitive path {name!r} is blocked{detail}")


def _check_path_not_sensitive(raw: str) -> None:
    for part in Path(raw).parts:
        if part and part not in ("/", "\\", "."):
            _check_not_sensitive(part, context=raw)


def _strip_dangerous_unsandboxed_env(env: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in env.items():
        ku = k.upper()
        if ku in _DANGEROUS_UNSANDBOXED_ENV_KEYS or ku.startswith(
            _DANGEROUS_UNSANDBOXED_ENV_PREFIXES
        ):
            continue
        out[k] = v
    return out


def validate_safe_regex(pattern: str, *, max_length: int = MAX_REGEX_LENGTH) -> re.Pattern[str]:
    """Validate and compile a regex, rejecting ReDoS-prone AST shapes in < 0.1s."""
    return _validate_safe_regex(pattern, max_length=max_length, error_cls=UnsafeRegexError)

# ---------------------------------------------------------------------------
# Workspace-rooted openat helpers
# ---------------------------------------------------------------------------


@contextmanager
def _managed_fd(fd: int) -> Iterator[int]:
    try:
        yield fd
    finally:
        os.close(fd)


def _classify_nofollow_error(dir_fd: int, name: str, exc: OSError) -> None:
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        raise exc
    if not stat.S_ISLNK(st.st_mode):
        raise exc
    try:
        target = os.readlink(name, dir_fd=dir_fd)
    except OSError:
        target = ""
    for part in Path(target).parts:
        if part and _is_sensitive_name(part):
            raise SensitivePathError(f"symlink {name!r} targets sensitive path {part!r}") from exc
    raise PathEscapeError(f"symlink traversal forbidden: {name!r}") from exc


def _open_dir_step(cur_fd: int, part: str, *, create: bool) -> int:
    for attempt in range(2 if create else 1):
        try:
            return os.open(part, _DIR_FLAGS, dir_fd=cur_fd)
        except FileNotFoundError:
            if not create or attempt:
                raise
            with suppress(FileExistsError):
                os.mkdir(part, 0o755, dir_fd=cur_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                _classify_nofollow_error(cur_fd, part, exc)
            raise
    raise AssertionError("unreachable")  # pragma: no cover


def _open_dir_chain(root_fd: int, dir_parts: Sequence[str], *, create_parents: bool = False) -> int:
    cur_fd = os.dup(root_fd)
    try:
        for part in dir_parts:
            _check_not_sensitive(part)
            nxt = _open_dir_step(cur_fd, part, create=create_parents)
            os.close(cur_fd)
            cur_fd = nxt
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def _open_regular_readonly(parent_fd: int, leaf: str) -> int:
    try:
        fd = os.open(leaf, _FILE_FLAGS, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            _classify_nofollow_error(parent_fd, leaf, exc)
        raise
    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), leaf)
        if not stat.S_ISREG(st.st_mode):
            raise PathEscapeError(f"non-regular file rejected: {leaf!r}")
        with suppress(OSError):
            cur_fl = fcntl.fcntl(fd, fcntl.F_GETFL)
            fcntl.fcntl(fd, fcntl.F_SETFL, cur_fl & ~os.O_NONBLOCK)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _iter_safe_entries(dir_fd: int) -> Iterator[tuple[str, os.stat_result]]:
    for name in sorted(os.listdir(dir_fd)):
        if _is_sensitive_name(name) or name.startswith(".osd-tmp-"):
            continue
        try:
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISLNK(st.st_mode):
            yield name, st


def _sha256_fd(fd: int) -> str:
    os.lseek(fd, 0, os.SEEK_SET)
    h = hashlib.sha256()
    while chunk := os.read(fd, 65_536):
        h.update(chunk)
    return h.hexdigest()


def _fsync_dir_best_effort(dir_fd: int) -> None:
    with suppress(OSError):
        os.fsync(dir_fd)


async def _await_before(
    coro: Awaitable[_T], deadline: float, timeout_s: float, *, min_left: float = 0.0
) -> _T:
    left = deadline - asyncio.get_running_loop().time()
    if left <= 0 and min_left <= 0:
        raise TimeoutError(f"bash timed out after {timeout_s}s")
    try:
        return await asyncio.wait_for(coro, timeout=max(min_left, left))
    except TimeoutError:
        raise TimeoutError(f"bash timed out after {timeout_s}s") from None


class LocalHost:
    """``HostPort`` strictly rooted in a local workspace directory."""

    def __init__(
        self,
        workspace: str | Path,
        *,
        isolation: IsolationPort | None = None,
        kill_grace_s: float = _DEFAULT_KILL_GRACE_S,
        max_grep_files: int = _MAX_GREP_FILES,
        max_grep_file_bytes: int = _MAX_GREP_FILE_BYTES,
        grep_timeout_s: float = _DEFAULT_GREP_TIMEOUT_S,
    ) -> None:
        root = Path(workspace).resolve(strict=True)
        if not root.is_dir():
            raise NotADirectoryError(f"workspace is not a directory: {root}")
        root_st = os.stat(root, follow_symlinks=False)
        self._root, self._root_str = root, str(root)
        self._root_dev_ino = (root_st.st_dev, root_st.st_ino)
        self._isolation = isolation
        self._kill_grace_s = max(0.0, float(kill_grace_s))
        self._max_grep_files = max(1, int(max_grep_files))
        self._max_grep_file_bytes = max(1, int(max_grep_file_bytes))
        self._grep_timeout_s = max(0.05, float(grep_timeout_s))
        self._write_lock = threading.Lock()
        self._last_grep_skipped: tuple[str, ...] = ()

    @property
    def workspace(self) -> Path:
        return self._root

    @property
    def last_grep_skipped(self) -> tuple[str, ...]:
        """Sorted relative paths skipped due to exceeding ``max_grep_file_bytes`` in the last grep."""
        return self._last_grep_skipped

    @contextmanager
    def _open_root_fd(self) -> Iterator[int]:
        fd = os.open(
            self._root_str,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
        with _managed_fd(fd):
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) != self._root_dev_ino:
                raise PathEscapeError("workspace root directory identity changed")
            yield fd

    def _parse_rel_parts(self, raw_path: str) -> tuple[str, ...]:
        if not isinstance(raw_path, str) or "\x00" in raw_path:
            raise PathEscapeError("path must be a string without NUL bytes")
        text = raw_path.strip()
        if not text or text == ".":
            return ()
        if os.path.isabs(text):
            if text == self._root_str:
                return ()
            prefix = self._root_str.rstrip("/") + "/"
            if not text.startswith(prefix):
                _check_path_not_sensitive(text)
                raise PathEscapeError(f"absolute path outside workspace: {raw_path!r}")
            text = text[len(prefix) :]
        parts: list[str] = []
        for seg in text.split("/"):
            if not seg or seg == ".":
                continue
            if seg == "..":
                raise PathEscapeError(f"parent traversal forbidden: {raw_path!r}")
            _check_not_sensitive(seg, context=raw_path)
            parts.append(seg)
        return tuple(parts)

    # ------------------------------------------------------------------ ls
    def _ls_sync(self, path: str, glob: str, limit: int) -> list[FileStat]:
        cap = max(0, min(int(limit), _MAX_LS_LIMIT))
        parts, results, recursive = self._parse_rel_parts(path), [], "**" in glob

        def walk(dir_fd: int, prefix: tuple[str, ...]) -> None:
            for name, st in _iter_safe_entries(dir_fd):
                if len(results) >= cap:
                    return
                rel_parts = (*prefix, name)
                rel, is_dir = "/".join(rel_parts), stat.S_ISDIR(st.st_mode)
                matched = fnmatch.fnmatchcase(name, glob) or (
                    recursive
                    and (
                        fnmatch.fnmatchcase(rel, glob)
                        or (glob.startswith("**/") and fnmatch.fnmatchcase(rel, glob[3:]))
                    )
                )
                if matched:
                    results.append(
                        FileStat(
                            path=rel, size=0 if is_dir else st.st_size,
                            mtime_ns=st.st_mtime_ns, is_dir=is_dir,
                        )
                    )
                    if len(results) >= cap:
                        return
                if recursive and is_dir:
                    with suppress(OSError):
                        with _managed_fd(os.open(name, _DIR_FLAGS, dir_fd=dir_fd)) as sub_fd:
                            walk(sub_fd, rel_parts)

        with self._open_root_fd() as root_fd, _managed_fd(_open_dir_chain(root_fd, parts)) as base:
            if cap > 0:
                walk(base, parts)
        return results

    async def ls(self, path: str, glob: str = "*", limit: int = 1000) -> list[FileStat]:
        return await asyncio.to_thread(self._ls_sync, path, glob, limit)

    # ---------------------------------------------------------------- read
    def _read_sync(self, path: str, offset: int, limit: int) -> bytes:
        if offset < 0 or limit < 0:
            raise ValueError("offset and limit must be non-negative")
        parts = self._parse_rel_parts(path)
        if not parts:
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), path)
        with (
            self._open_root_fd() as root_fd,
            _managed_fd(_open_dir_chain(root_fd, parts[:-1])) as pfd,
            _managed_fd(_open_regular_readonly(pfd, parts[-1])) as fd,
        ):
            if offset > 0:
                os.lseek(fd, offset, os.SEEK_SET)
            rem, chunks = limit, []
            while rem > 0 and (buf := os.read(fd, min(65_536, rem))):
                chunks.append(buf)
                rem -= len(buf)
            return b"".join(chunks)

    async def read(self, path: str, offset: int = 0, limit: int = 1_000_000) -> bytes:
        return await asyncio.to_thread(self._read_sync, path, offset, limit)

    # --------------------------------------------------------------- write
    def _write_sync(self, path: str, data: bytes, expect_sha256: str | None) -> FileStat:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("data must be bytes-like")
        payload, parts = bytes(data), self._parse_rel_parts(path)
        if not parts:
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), path)
        leaf, rel = parts[-1], "/".join(parts)
        expected_norm = expect_sha256.strip().lower() if expect_sha256 is not None else None

        with self._write_lock, self._open_root_fd() as root_fd:
            # When expect_sha256 is set, avoid creating parent directories before verifying target.
            if expected_norm is not None:
                try:
                    pfd = _open_dir_chain(root_fd, parts[:-1], create_parents=False)
                except FileNotFoundError:
                    raise ConflictError(rel, expected=expected_norm, actual=None) from None
            else:
                pfd = _open_dir_chain(root_fd, parts[:-1], create_parents=True)

            with _managed_fd(pfd), ExitStack() as stack:
                existing_fd: int | None = None
                before_st: os.stat_result | None = None
                existing_mode = 0o644
                actual_sha: str | None = None

                try:
                    existing_fd = _open_regular_readonly(pfd, leaf)
                except FileNotFoundError:
                    existing_fd = None

                if existing_fd is not None:
                    stack.enter_context(_managed_fd(existing_fd))
                    with suppress(OSError):
                        fcntl.flock(existing_fd, fcntl.LOCK_EX)
                    before_st = os.fstat(existing_fd)
                    existing_mode = stat.S_IMODE(before_st.st_mode)
                    actual_sha = _sha256_fd(existing_fd)

                if expected_norm is None:
                    if existing_fd is not None:
                        raise ConflictError(rel, expected=None, actual=actual_sha)
                elif actual_sha != expected_norm:
                    raise ConflictError(rel, expected=expected_norm, actual=actual_sha)

                tmp_name = f".osd-tmp-{os.getpid()}-{secrets.token_hex(8)}"
                tmp_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
                tmp_fd = os.open(tmp_name, tmp_flags, existing_mode, dir_fd=pfd)
                replaced = False
                try:
                    with _managed_fd(tmp_fd):
                        if existing_fd is not None:
                            with suppress(OSError):
                                os.fchmod(tmp_fd, existing_mode)
                        view, written = memoryview(payload), 0
                        while written < len(view):
                            n = os.write(tmp_fd, view[written:])
                            if n <= 0:
                                raise OSError("short write to temp file")
                            written += n
                        os.fsync(tmp_fd)
                        st = os.fstat(tmp_fd)

                    if expected_norm is None:
                        # Atomic create-only commit: refuse to overwrite if file raced into existence.
                        try:
                            os.link(tmp_name, leaf, src_dir_fd=pfd, dst_dir_fd=pfd)
                            replaced = True
                            with suppress(OSError):
                                os.unlink(tmp_name, dir_fd=pfd)
                        except FileExistsError:
                            cur_sha: str | None = None
                            with suppress(OSError):
                                with _managed_fd(_open_regular_readonly(pfd, leaf)) as cur_fd:
                                    cur_sha = _sha256_fd(cur_fd)
                            raise ConflictError(rel, expected=None, actual=cur_sha) from None
                        except OSError as exc:
                            if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV, errno.ENOSYS):
                                raise
                            try:
                                os.stat(leaf, dir_fd=pfd, follow_symlinks=False)
                            except FileNotFoundError:
                                os.replace(tmp_name, leaf, src_dir_fd=pfd, dst_dir_fd=pfd)
                                replaced = True
                            else:
                                cur_sha = None
                                with suppress(OSError):
                                    with _managed_fd(_open_regular_readonly(pfd, leaf)) as cur_fd:
                                        cur_sha = _sha256_fd(cur_fd)
                                raise ConflictError(rel, expected=None, actual=cur_sha) from None
                    else:
                        # Re-verify target right before atomic replace to narrow CAS TOCTOU window.
                        try:
                            with _managed_fd(_open_regular_readonly(pfd, leaf)) as cur_fd:
                                cur_st = os.fstat(cur_fd)
                                if (
                                    before_st is None
                                    or (cur_st.st_dev, cur_st.st_ino)
                                    != (before_st.st_dev, before_st.st_ino)
                                    or cur_st.st_mtime_ns != before_st.st_mtime_ns
                                    or cur_st.st_size != before_st.st_size
                                ):
                                    cur_sha = _sha256_fd(cur_fd)
                                    if cur_sha != expected_norm:
                                        raise ConflictError(
                                            rel, expected=expected_norm, actual=cur_sha
                                        )
                        except FileNotFoundError:
                            raise ConflictError(
                                rel, expected=expected_norm, actual=None
                            ) from None

                        os.replace(tmp_name, leaf, src_dir_fd=pfd, dst_dir_fd=pfd)
                        replaced = True
                finally:
                    if not replaced:
                        with suppress(OSError):
                            os.unlink(tmp_name, dir_fd=pfd)
                _fsync_dir_best_effort(pfd)
                return FileStat(
                    path=rel, size=st.st_size, mtime_ns=st.st_mtime_ns,
                    is_dir=False, sha256=hashlib.sha256(payload).hexdigest(),
                )

    async def write(
        self, path: str, data: bytes, expect_sha256: str | None = None
    ) -> FileStat:
        return await asyncio.to_thread(self._write_sync, path, data, expect_sha256)

    # -------------------------------------------------------------- delete
    def _delete_sync(self, path: str, expect_sha256: str) -> None:
        if not isinstance(expect_sha256, str) or not expect_sha256.strip():
            raise ConflictError(path, expected=expect_sha256, actual=None)
        parts = self._parse_rel_parts(path)
        if not parts:
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), path)
        leaf, rel, expected_norm = parts[-1], "/".join(parts), expect_sha256.strip().lower()
        with (
            self._write_lock, self._open_root_fd() as root_fd,
            _managed_fd(_open_dir_chain(root_fd, parts[:-1])) as pfd,
        ):
            with _managed_fd(_open_regular_readonly(pfd, leaf)) as fd:
                with suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_EX)
                before_st = os.fstat(fd)
                actual_sha = _sha256_fd(fd)
                if actual_sha != expected_norm:
                    raise ConflictError(rel, expected=expected_norm, actual=actual_sha)
                # Verify directory entry still points to the verified inode before unlink.
                cur_st = os.stat(leaf, dir_fd=pfd, follow_symlinks=False)
                if (
                    (cur_st.st_dev, cur_st.st_ino) != (before_st.st_dev, before_st.st_ino)
                    or cur_st.st_mtime_ns != before_st.st_mtime_ns
                    or cur_st.st_size != before_st.st_size
                ):
                    with _managed_fd(_open_regular_readonly(pfd, leaf)) as cur_fd:
                        cur_sha = _sha256_fd(cur_fd)
                    if cur_sha != expected_norm:
                        raise ConflictError(rel, expected=expected_norm, actual=cur_sha)
                os.unlink(leaf, dir_fd=pfd)
            _fsync_dir_best_effort(pfd)

    async def delete(self, path: str, expect_sha256: str) -> None:
        await asyncio.to_thread(self._delete_sync, path, expect_sha256)

    # ---------------------------------------------------------------- grep
    def _grep_file_fd(
        self,
        fd: int,
        rel_path: str,
        compiled: re.Pattern[str],
        cap: int,
        out: list[tuple[str, int, str]],
        deadline: float,
        skipped: list[str],
    ) -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"grep timed out after {self._grep_timeout_s}s")
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return
        if st.st_size > self._max_grep_file_bytes:
            skipped.append(rel_path)
            _LOG.warning(
                "grep skipped oversized file %s (%d > %d bytes)",
                rel_path,
                st.st_size,
                self._max_grep_file_bytes,
            )
            return
        chunks, total = [], 0
        while total <= self._max_grep_file_bytes and (buf := os.read(fd, 65_536)):
            if total == 0 and b"\x00" in buf[:8192]:
                return
            chunks.append(buf)
            total += len(buf)
        if total > self._max_grep_file_bytes:
            skipped.append(rel_path)
            _LOG.warning(
                "grep skipped oversized file %s (> %d bytes)",
                rel_path,
                self._max_grep_file_bytes,
            )
            return
        for line_no, line in enumerate(b"".join(chunks).decode("utf-8", "replace").splitlines(), 1):
            if (line_no & 0x3F) == 0 and time.monotonic() >= deadline:
                raise TimeoutError(f"grep timed out after {self._grep_timeout_s}s")
            if compiled.search(line[:_MAX_GREP_SEARCH_LINE]):
                out.append((rel_path, line_no, line[:_MAX_GREP_LINE_CHARS]))
                if len(out) >= cap:
                    return

    def _grep_sync(
        self, pattern: str, path: str, glob: str, limit: int
    ) -> list[tuple[str, int, str]]:
        compiled = validate_safe_regex(pattern)
        cap, parts = max(0, min(int(limit), _MAX_GREP_LIMIT)), self._parse_rel_parts(path)
        self._last_grep_skipped = ()
        if cap == 0:
            return []
        matches: list[tuple[str, int, str]] = []
        skipped: list[str] = []
        scanned = 0
        deadline = time.monotonic() + self._grep_timeout_s

        def walk_dir(dir_fd: int, prefix: tuple[str, ...]) -> None:
            nonlocal scanned
            for name, st in _iter_safe_entries(dir_fd):
                if len(matches) >= cap or scanned >= self._max_grep_files:
                    return
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"grep timed out after {self._grep_timeout_s}s")
                rel_parts = (*prefix, name)
                if stat.S_ISDIR(st.st_mode):
                    with suppress(OSError):
                        with _managed_fd(os.open(name, _DIR_FLAGS, dir_fd=dir_fd)) as sub_fd:
                            walk_dir(sub_fd, rel_parts)
                elif stat.S_ISREG(st.st_mode) and fnmatch.fnmatchcase(name, glob):
                    scanned += 1
                    with suppress(OSError):
                        with _managed_fd(_open_regular_readonly(dir_fd, name)) as ffd:
                            self._grep_file_fd(
                                ffd,
                                "/".join(rel_parts),
                                compiled,
                                cap,
                                matches,
                                deadline,
                                skipped,
                            )

        try:
            with self._open_root_fd() as root_fd:
                if not parts:
                    walk_dir(root_fd, ())
                    return matches
                with _managed_fd(_open_dir_chain(root_fd, parts[:-1])) as pfd:
                    leaf = parts[-1]
                    st = os.stat(leaf, dir_fd=pfd, follow_symlinks=False)
                    if stat.S_ISLNK(st.st_mode):
                        _classify_nofollow_error(
                            pfd, leaf, OSError(errno.ELOOP, os.strerror(errno.ELOOP), leaf)
                        )
                    if stat.S_ISDIR(st.st_mode):
                        with _managed_fd(_open_dir_chain(pfd, (leaf,))) as sub_fd:
                            walk_dir(sub_fd, parts)
                    else:
                        with _managed_fd(_open_regular_readonly(pfd, leaf)) as ffd:
                            self._grep_file_fd(
                                ffd, "/".join(parts), compiled, cap, matches, deadline, skipped
                            )
            return matches
        finally:
            self._last_grep_skipped = tuple(sorted(set(skipped)))

    async def grep(
        self, pattern: str, path: str, glob: str = "*", limit: int = 200
    ) -> list[tuple[str, int, str]]:
        return await asyncio.to_thread(self._grep_sync, pattern, path, glob, limit)

    # ---------------------------------------------------------------- bash
    def _validate_bash_cwd(self, cwd: str) -> Path:
        parts = self._parse_rel_parts(cwd)
        with self._open_root_fd() as root_fd, _managed_fd(_open_dir_chain(root_fd, parts)):
            return self._root.joinpath(*parts)

    def _validate_sandbox_paths(
        self, sandbox: SandboxSpec
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Resolve symlinks before sensitive-path checks and confine ``rw`` to ``self._root``."""
        home_resolved = Path(os.path.realpath(os.path.expanduser("~")))
        validated_rw: list[str] = []
        for raw in sandbox.rw:
            if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
                raise PathEscapeError(f"invalid sandbox rw path: {raw!r}")
            _check_path_not_sensitive(raw)
            resolved = Path(os.path.realpath(os.path.abspath(raw)))
            _check_path_not_sensitive(str(resolved))
            if not resolved.is_relative_to(self._root):
                raise PathEscapeError(
                    f"sandbox rw path must stay inside workspace {self._root_str!r}: {raw!r}"
                )
            validated_rw.append(str(resolved))

        validated_ro: list[str] = []
        for raw in sandbox.ro:
            if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
                raise PathEscapeError(f"invalid sandbox ro path: {raw!r}")
            _check_path_not_sensitive(raw)
            resolved = Path(os.path.realpath(os.path.abspath(raw)))
            _check_path_not_sensitive(str(resolved))
            if resolved == Path("/") or resolved == home_resolved:
                raise SensitivePathError(
                    f"sandbox ro path {raw!r} exposes sensitive ancestor directory"
                )
            validated_ro.append(str(resolved))

        return tuple(validated_rw), tuple(validated_ro)

    def _kill_tree(self, pid: int) -> None:
        if self._isolation is not None:
            self._isolation.kill_tree(pid, grace_s=self._kill_grace_s)
        else:
            kill_process_tree(pid, grace_s=self._kill_grace_s)

    async def bash(
        self, script: str, cwd: str, timeout_s: float, sandbox: SandboxSpec
    ) -> AsyncIterator[ProcEvent]:
        if not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("timeout_s must be a positive finite number")
        cwd_abs = await asyncio.to_thread(self._validate_bash_cwd, cwd)
        validated_rw, validated_ro = await asyncio.to_thread(
            self._validate_sandbox_paths, sandbox
        )

        isolated = self._isolation is not None and self._isolation.level() != "none"
        user_env = (
            dict(sandbox.env)
            if isolated
            else _strip_dangerous_unsandboxed_env(dict(sandbox.env))
        )
        sandbox_env: dict[str, str] = {
            "PATH": _SAFE_DEFAULT_PATH,
            "LC_ALL": "C.UTF-8",
            "LANG": "C.UTF-8",
            "TMPDIR": "/tmp",
            "HOME": str(cwd_abs),
            **user_env,
        }
        effective_spec = SandboxSpec(
            rw=validated_rw,
            ro=validated_ro,
            network=sandbox.network,
            env=sandbox_env,
            mem_mb=sandbox.mem_mb,
            cpus=sandbox.cpus,
        )
        shell_bin = shutil.which("bash") or "/bin/bash"
        if not os.path.isfile(shell_bin):
            shell_bin = "/bin/sh"
        base_argv = [shell_bin, "-c", script]
        argv = self._isolation.wrap(base_argv, effective_spec) if self._isolation else base_argv

        # Never pass sandbox.env to unsandboxed bwrap/sandbox-exec launcher process.
        launcher_env = sanitized_wrapper_env() if isolated else sandbox_env
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd_abs),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=launcher_env,
            start_new_session=True,
        )
        queue: asyncio.Queue[ProcEvent | None] = asyncio.Queue(maxsize=_BASH_QUEUE_MAXSIZE)

        async def _pump(stream: asyncio.StreamReader | None, kind: str) -> None:
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            cancelled = False
            try:
                if stream is not None:
                    while chunk := await stream.read(4096):
                        if text := decoder.decode(chunk, final=False):
                            await queue.put(ProcEvent(kind=kind, text=text))  # type: ignore[arg-type]
                    if tail := decoder.decode(b"", final=True):
                        await queue.put(ProcEvent(kind=kind, text=tail))  # type: ignore[arg-type]
            except asyncio.CancelledError:
                cancelled = True
                raise
            finally:
                if not cancelled:
                    await queue.put(None)

        deadline = asyncio.get_running_loop().time() + float(timeout_s)
        pumps = [
            asyncio.create_task(_pump(proc.stdout, "stdout")),
            asyncio.create_task(_pump(proc.stderr, "stderr")),
        ]
        wait_task: asyncio.Task[int] = asyncio.create_task(wait_process_exit(proc))
        get_task: asyncio.Task[ProcEvent | None] | None = None
        killed_tree = False
        exit_code: int | None = None
        try:
            remaining = len(pumps)
            while remaining > 0:
                if get_task is None:
                    get_task = asyncio.create_task(queue.get())
                wait_set: set[asyncio.Task[Any]] = {get_task}
                if exit_code is None:
                    wait_set.add(wait_task)
                left = deadline - asyncio.get_running_loop().time()
                if left <= 0:
                    raise TimeoutError(f"bash timed out after {timeout_s}s")
                done, _ = await asyncio.wait(
                    wait_set, timeout=left, return_when=asyncio.FIRST_COMPLETED
                )
                if not done:
                    raise TimeoutError(f"bash timed out after {timeout_s}s")
                if get_task in done:
                    ev = get_task.result()
                    get_task = None
                    if ev is None:
                        remaining -= 1
                    else:
                        yield ev
                if exit_code is None and wait_task in done:
                    exit_code = wait_task.result()
                    # Main shell exited: reap any lingering background children in its
                    # process group so inherited pipe FDs close without false timeout or leaks.
                    if not killed_tree:
                        killed_tree = True
                        await asyncio.to_thread(self._kill_tree, proc.pid)
            if exit_code is None:
                exit_code = await _await_before(wait_task, deadline, timeout_s, min_left=0.05)
            if not killed_tree:
                killed_tree = True
                await asyncio.to_thread(self._kill_tree, proc.pid)
            yield ProcEvent(kind="exit", code=exit_code)
        finally:
            if get_task is not None and not get_task.done():
                get_task.cancel()
                with suppress(asyncio.CancelledError, BaseException):
                    await get_task
            if not wait_task.done():
                wait_task.cancel()
            for t in pumps:
                if not t.done():
                    t.cancel()
            if not killed_tree:
                killed_tree = True
                kill_task = asyncio.create_task(asyncio.to_thread(self._kill_tree, proc.pid))
                try:
                    await asyncio.shield(kill_task)
                except asyncio.CancelledError:
                    with suppress(BaseException):
                        await kill_task
                    raise
            await asyncio.gather(*pumps, wait_task, return_exceptions=True)
            with suppress(BaseException):
                await asyncio.wait_for(proc.wait(), timeout=1.0)


_PORT_CHECK: type[HostPort] = HostPort
