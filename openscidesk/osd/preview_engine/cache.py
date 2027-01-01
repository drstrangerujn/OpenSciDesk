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
    "PreviewCache",
    "PreviewKey",
    "PreviewResult",
    "file_identity",
    "if_none_match",
]

_COARSEST_TIME_NS = 2_000_000_000
_MAX_DIGEST_BYTES = 64 << 20


def file_identity(name: str, handle: BinaryIO) -> tuple[str, int, int]:
    """Return ``(source, stamp, size)`` of an open file that may still be edited."""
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
    """Identity of a rendered preview."""

    kind: str
    source: str
    stamp: int
    size: int
    params: tuple[Any, ...] = ()

    def etag(self) -> str:
        digest = hashlib.sha256(repr(self).encode("utf-8")).hexdigest()[:20]
        return f'W/"pv-{digest}"'


@dataclass(frozen=True)
class PreviewResult:
    body: bytes
    content_type: str
    etag: str


def _parse_entity_tags(value: str) -> list[str]:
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
            if end < 0:
                break
            tags.append(value[i : end + 1])
            i = end + 1
        else:
            end = value.find(",", i)
            if end < 0:
                end = n
            token = value[i:end].strip()
            if token:
                tags.append(f'"{token}"')
            i = end
    return tags


def _normalize_etag(etag: str) -> str:
    tag = etag.strip()
    if tag[:2] in ("W/", "w/"):
        tag = tag[2:]
    if not (len(tag) >= 2 and tag[0] == '"' and tag[-1] == '"'):
        tag = f'"{tag}"'
    return tag


def if_none_match(header_value: str | None, etag: str) -> bool:
    """Return True when ``header_value`` matches ``etag`` (weak comparison)."""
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


class PreviewCache:
    """Thread-safe LRU bounded by entry count and total body bytes."""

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
        with self._lock:
            return self._data.get(key)

    def put(self, key: Any, result: PreviewResult) -> None:
        size = len(result.body)
        with self._lock:
            old = self._data.pop(key, None)
            if old is not None:
                self._bytes -= len(old.body)
            if size > self.max_bytes // 4:
                return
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
