"""Preview keys, ETag helpers and a thread-safe, byte- and count-bounded LRU."""
from __future__ import annotations

import hashlib
import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, BinaryIO

__all__ = [
    "PreviewKey",
    "PreviewResult",
    "PreviewCache",
    "file_identity",
    "if_none_match",
]

#: The coarsest file time in common use (FAT). Two writes closer together than
#: this can leave the same modification time.
_COARSEST_TIME_NS = 2_000_000_000
#: Larger files take longer to write than any clock tick, so their time moves.
_MAX_DIGEST_BYTES = 64 << 20


def file_identity(name: str, handle: BinaryIO) -> tuple[str, int, int]:
    """``(source, stamp, size)`` of an open file that may still be edited.

    Time and size alone miss an edit that keeps the size: right after another
    write the time may not have moved yet, and tools such as ``rsync -t`` set
    it back. So the inode and change time count too, and a file written in the
    last moments is identified by its content.
    """
    st = os.fstat(handle.fileno())
    source = f"{name}|{st.st_ino:x}|{st.st_ctime_ns:x}"
    newest = max(st.st_mtime_ns, st.st_ctime_ns)
    if newest > time.time_ns() - _COARSEST_TIME_NS and st.st_size <= _MAX_DIGEST_BYTES:
        digest = hashlib.blake2b(digest_size=16)
        handle.seek(0)
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
        handle.seek(0)
        source += "|" + digest.hexdigest()
    return source, int(st.st_mtime_ns), int(st.st_size)


@dataclass(frozen=True)
class PreviewKey:
    """Identity of a rendered preview.

    ``stamp``/``size`` describe the source revision (e.g. mtime_ns and byte
    size) so that a changed source yields a different key and ETag.
    ``params`` must contain only hashable values with deterministic reprs.
    """

    kind: str
    source: str
    stamp: int
    size: int
    params: tuple = ()

    def etag(self) -> str:
        digest = hashlib.sha256(repr(self).encode("utf-8")).hexdigest()[:20]
        return 'W/"pv-%s"' % digest


@dataclass(frozen=True)
class PreviewResult:
    body: bytes
    content_type: str
    etag: str


# --------------------------------------------------------------------------
# If-None-Match (RFC 9110 section 13.1.2, weak comparison)
# --------------------------------------------------------------------------

def _parse_entity_tags(value: str) -> list[str]:
    """Split an If-None-Match header into normalized opaque tags.

    Weak prefixes are dropped (weak comparison). ``*`` is returned verbatim.
    Bare (unquoted) tokens are tolerated and wrapped in quotes. Commas inside
    a quoted opaque-tag do not split it.
    """
    tags: list[str] = []
    i, n = 0, len(value)
    while i < n:
        ch = value[i]
        if ch in " \t,":
            i += 1
            continue
        if ch == "*":
            tags.append("*")
            i += 1
            continue
        if value.startswith(("W/", "w/"), i):
            i += 2
        if i < n and value[i] == '"':
            end = value.find('"', i + 1)
            if end < 0:  # unterminated quote: malformed remainder, ignore it
                break
            tags.append(value[i : end + 1])
            i = end + 1
        else:
            end = value.find(",", i)
            if end < 0:
                end = n
            token = value[i:end].strip()
            if token:
                tags.append('"%s"' % token)
            i = end
    return tags


def _normalize_etag(etag: str) -> str:
    tag = etag.strip()
    if tag[:2] in ("W/", "w/"):
        tag = tag[2:]
    if not (len(tag) >= 2 and tag[0] == '"' and tag[-1] == '"'):
        tag = '"%s"' % tag
    return tag


def if_none_match(header_value: str | None, etag: str) -> bool:
    """Return True when ``header_value`` matches ``etag`` (=> respond 304).

    Uses the weak comparison function, as required for If-None-Match.
    """
    if header_value is None:
        return False
    header_value = header_value.strip()
    if not header_value:
        return False
    tags = _parse_entity_tags(header_value)
    if "*" in tags:
        return True
    target = _normalize_etag(etag)
    return any(tag == target for tag in tags)


# --------------------------------------------------------------------------
# LRU cache
# --------------------------------------------------------------------------

class PreviewCache:
    """Thread-safe LRU bounded by entry count *and* total body bytes.

    A single entry larger than ``max_bytes // 4`` is never admitted so one
    huge preview cannot flush the whole working set.
    """

    def __init__(self, max_entries: int = 512, max_bytes: int = 64 << 20) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        if max_bytes < 1:
            raise ValueError("max_bytes must be >= 1")
        self.max_entries = int(max_entries)
        self.max_bytes = int(max_bytes)
        self._data: OrderedDict[Any, PreviewResult] = OrderedDict()
        self._bytes = 0
        self._hits = 0
        self._misses = 0
        self._evictions = 0
        self._lock = threading.Lock()

    @property
    def max_item_bytes(self) -> int:
        return self.max_bytes // 4

    def get(self, key: Any) -> PreviewResult | None:
        with self._lock:
            result = self._data.get(key)
            if result is None:
                self._misses += 1
                return None
            self._data.move_to_end(key)
            self._hits += 1
            return result

    def peek(self, key: Any) -> PreviewResult | None:
        """Lookup without touching LRU order or hit/miss statistics."""
        with self._lock:
            return self._data.get(key)

    def put(self, key: Any, result: PreviewResult) -> None:
        size = len(result.body)
        with self._lock:
            old = self._data.pop(key, None)
            if old is not None:
                self._bytes -= len(old.body)
            if size > self.max_bytes // 4:
                return  # refuse admission; any stale value was dropped above
            self._data[key] = result
            self._bytes += size
            while self._data and (
                len(self._data) > self.max_entries or self._bytes > self.max_bytes
            ):
                _, victim = self._data.popitem(last=False)
                self._bytes -= len(victim.body)
                self._evictions += 1

    def invalidate_prefix(self, source_prefix: str) -> int:
        with self._lock:
            victims = [
                k
                for k in self._data
                if isinstance(getattr(k, "source", None), str)
                and k.source.startswith(source_prefix)
            ]
            for k in victims:
                self._bytes -= len(self._data.pop(k).body)
            return len(victims)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._bytes = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "entries": len(self._data),
                "bytes": self._bytes,
                "hits": self._hits,
                "misses": self._misses,
                "evictions": self._evictions,
                "max_entries": self.max_entries,
                "max_bytes": self.max_bytes,
            }

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)

    def __contains__(self, key: object) -> bool:
        with self._lock:
            return key in self._data
