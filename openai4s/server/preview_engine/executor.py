"""Single-flight, admission-controlled preview builder."""
from __future__ import annotations

import concurrent.futures as cf
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Callable

from .cache import PreviewCache, PreviewKey, PreviewResult

__all__ = ["Saturated", "PreviewExecutor"]


class Saturated(RuntimeError):
    """Raised when no admission slot is free for a new build."""


class PreviewExecutor:
    """Builds previews on a bounded thread pool with request coalescing.

    Invariants:

    * Concurrent requests for the same key share a single ``build()`` call.
    * No executor or cache lock is held while ``build()`` runs, so ``build``
      may freely call back into the cache (or into this executor for other
      keys, given enough workers).
    * Failures are propagated to every waiter and never cached.
    * A waiter timing out does not cancel the build; the result still lands
      in the cache for later requests.
    """

    def __init__(
        self, cache: PreviewCache, *, workers: int = 4, max_pending: int = 32
    ) -> None:
        if workers < 1:
            raise ValueError("workers must be >= 1")
        if max_pending < 0:
            raise ValueError("max_pending must be >= 0")
        self._cache = cache
        self.workers = int(workers)
        self.max_pending = int(max_pending)
        self._pool = ThreadPoolExecutor(
            max_workers=self.workers, thread_name_prefix="osd-preview"
        )
        self._slots = threading.BoundedSemaphore(self.workers + self.max_pending)
        self._lock = threading.Lock()
        self._inflight: dict[PreviewKey, Future[PreviewResult]] = {}
        self._waiters: dict[PreviewKey, int] = {}
        self._closed = False

    # ------------------------------------------------------------------ API

    def get_or_build(
        self,
        key: PreviewKey,
        build: Callable[[], tuple[bytes, str]],
        *,
        timeout: float | None = 10.0,
    ) -> PreviewResult:
        hit = self._cache.get(key)
        if hit is not None:
            return hit

        leader = False
        with self._lock:
            fut = self._inflight.get(key)
            if fut is None:
                # A leader may have finished between our miss and taking the
                # lock: it populates the cache *before* leaving _inflight.
                hit = self._cache.peek(key)
                if hit is not None:
                    return hit
                if self._closed:
                    raise RuntimeError("PreviewExecutor is closed")
                if not self._slots.acquire(blocking=False):
                    raise Saturated(key.kind)
                fut = Future()
                self._inflight[key] = fut
                leader = True
            self._waiters[key] = self._waiters.get(key, 0) + 1

        if leader:
            try:
                pool_fut = self._pool.submit(self._run, key, build, fut)
            except BaseException as exc:  # e.g. pool already shut down
                self._fail(key, fut, exc, release=True)
            else:
                pool_fut.add_done_callback(
                    lambda pf, k=key, f=fut: self._on_pool_done(pf, k, f)
                )

        return self._wait(fut, timeout)

    def waiter_count(self, key: PreviewKey) -> int:
        """Callers currently attached to the in-flight build for ``key``."""
        with self._lock:
            return self._waiters.get(key, 0) if key in self._inflight else 0

    @property
    def cache(self) -> PreviewCache:
        """The bounded result cache every completed build is published to."""
        return self._cache

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "inflight": len(self._inflight),
                "waiters": sum(self._waiters.get(k, 0) for k in self._inflight),
                "workers": self.workers,
                "max_pending": self.max_pending,
            }

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self._pool.shutdown(wait=False, cancel_futures=True)

    def __enter__(self) -> "PreviewExecutor":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ------------------------------------------------------------ internals

    def _detach(self, key: PreviewKey, fut: Future) -> None:
        with self._lock:
            if self._inflight.get(key) is fut:
                del self._inflight[key]
                self._waiters.pop(key, None)

    def _fail(
        self, key: PreviewKey, fut: Future, exc: BaseException, *, release: bool
    ) -> None:
        self._detach(key, fut)
        if release:
            self._slots.release()
        if not fut.done():
            fut.set_exception(exc)

    def _run(
        self,
        key: PreviewKey,
        build: Callable[[], tuple[bytes, str]],
        fut: Future,
    ) -> None:
        # Runs on a pool thread with NO locks held.
        try:
            body, content_type = build()
            if isinstance(body, (bytearray, memoryview)):
                body = bytes(body)
            if not isinstance(body, bytes):
                raise TypeError(
                    "build() must return (bytes, str), got body of type %s"
                    % type(body).__name__
                )
            result = PreviewResult(body, str(content_type), key.etag())
        except BaseException as exc:
            self._fail(key, fut, exc, release=True)
            if not isinstance(exc, Exception):
                raise
            return
        # Publish to the cache before leaving _inflight so there is no window
        # in which neither holds the result.
        self._cache.put(key, result)
        self._detach(key, fut)
        self._slots.release()
        fut.set_result(result)

    def _on_pool_done(self, pool_fut: Future, key: PreviewKey, fut: Future) -> None:
        # Only relevant if the task was cancelled before it ever ran (close()).
        if pool_fut.cancelled():
            self._fail(
                key,
                fut,
                RuntimeError("PreviewExecutor closed before build started"),
                release=True,
            )

    @staticmethod
    def _wait(fut: Future, timeout: float | None) -> PreviewResult:
        try:
            return fut.result(timeout=timeout)
        except cf.TimeoutError:
            if fut.done():  # build() itself raised TimeoutError (py3.11+ alias)
                raise
            raise TimeoutError(
                "preview build did not finish within %r seconds" % timeout
            ) from None
