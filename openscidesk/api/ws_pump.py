"""openscidesk/api/ws_pump.py - resumable DB-paged /v2/ws pump (O16 §6.6).

Replay and live delivery share the exact same DB query path (``seq > after``,
pages of 200, round-robin per subscribed session). No unbounded durable queue
is stored per client; only cursors and bounded live buffers.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from typing import Literal, Protocol

import msgspec

from openscidesk.api.ws import (
    CLIENT_FRAME_DECODER,
    CLOSE_BAD_FRAME,
    CLOSE_FORBIDDEN_ORIGIN,
    CLOSE_TIMEOUT,
    CLOSE_UNAUTHORIZED,
    SERVER_FRAME_ENCODER,
    CaughtUp,
    Error,
    Event,
    Hello,
    Live,
    Ping,
    Pong,
    ServerFrame,
    State,
    Sub,
    Unsub,
    Welcome,
)
from openscidesk.control.events import AssistantMsg, Item, TurnEnd
from openscidesk.control.ledger import read_items
from openscidesk.store import DbConnection

PAGE_SIZE = 200
LIVE_MAX_BYTES = 64 * 1024
MAX_LIVE_BUFFERS = 256
MAX_FINISHED_STREAMS = 512
HELLO_TIMEOUT_S = 5.0
HEARTBEAT_INTERVAL_S = 15.0
HEARTBEAT_TIMEOUT_S = 10.0
SEND_TIMEOUT_S = 10.0


class WsTransport(Protocol):
    async def send_text(self, data: str) -> None: ...
    async def receive_text(self) -> str: ...
    async def close(self, code: int = 1000, reason: str = "") -> None: ...


def u16_len(text: str) -> int:
    """Return UTF-16 code-unit length (matching JS/TypeScript string.length)."""
    return len(text) + sum(ch > "\uffff" for ch in text)


class _LiveBuf:
    """Bounded 64 KB live chunk coalescer preserving true UTF-16 stream offsets."""

    __slots__ = ("off", "chunks", "size", "units", "dropped")

    def __init__(self, off: int) -> None:
        self.off = off
        self.chunks: list[str] = []
        self.size = 0
        self.units = 0
        self.dropped = False

    @property
    def end(self) -> int:
        return self.off + self.units

    def append(self, text: str) -> None:
        if not text:
            return
        raw = text.encode("utf-8", "replace")
        clean = raw.decode("utf-8", "replace")
        self.units += u16_len(clean)
        if self.dropped:
            return
        if self.size + len(raw) > LIVE_MAX_BYTES:
            remaining = LIVE_MAX_BYTES - self.size
            if remaining > 0:
                kept = raw[:remaining].decode("utf-8", errors="ignore")
                if kept:
                    self.chunks.append(kept)
                    self.size += len(kept.encode("utf-8"))
            self.dropped = True
            return
        self.chunks.append(clean)
        self.size += len(raw)

    def drain(self) -> tuple[int, str] | None:
        if not self.chunks:
            if self.units:
                self.off = self.end
                self.units = 0
                self.dropped = False
            return None
        merged = "".join(self.chunks)
        off = self.off
        self.off = self.end
        self.chunks.clear()
        self.size = 0
        self.units = 0
        self.dropped = False
        return off, merged


def apply_client_event(
    cursors: dict[str, int], ev: Event
) -> Literal["applied", "duplicate", "gap"]:
    """Reference client-side ordering check (O16 §6.6)."""
    cur = cursors.get(ev.session_id, 0)
    if ev.seq == cur + 1:
        cursors[ev.session_id] = ev.seq
        return "applied"
    if ev.seq <= cur:
        return "duplicate"
    return "gap"


class WsPump:
    """Per-connection resumable DB-paged pump enforcing O16 §6.6 guarantees."""

    def __init__(
        self,
        transport: WsTransport,
        *,
        boot_id: str,
        db: DbConnection | None = None,
        fetch_items: Callable[[str, int, int], list[Item]] | None = None,
        session_info: Callable[[str], tuple[int, State] | None] | None = None,
        page_size: int = PAGE_SIZE,
        hello_timeout_s: float = HELLO_TIMEOUT_S,
        hb_interval_s: float = HEARTBEAT_INTERVAL_S,
        hb_timeout_s: float = HEARTBEAT_TIMEOUT_S,
        send_timeout_s: float = SEND_TIMEOUT_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if fetch_items is None and db is None:
            raise ValueError("either db or fetch_items must be provided")
        self.transport = transport
        self.boot_id = boot_id
        self._fetch_items = fetch_items or (
            lambda sid, after, limit: read_items(db, sid, after=after, limit=limit)  # type: ignore[arg-type]
        )
        self._session_info = session_info
        self.page_size = page_size
        self.hello_timeout_s = hello_timeout_s
        self.hb_interval_s = hb_interval_s
        self.hb_timeout_s = hb_timeout_s
        self.send_timeout_s = send_timeout_s
        self._clock = clock

        self.cursors: dict[str, int] = {}
        self._sub_gen: dict[str, int] = {}
        self._next_gen = 0
        self._caught_up: set[str] = set()
        self._dirty: set[str] = set()
        self._latest_state: dict[str, State] = {}
        self._pending_errors: deque[Error] = deque()
        self._live: OrderedDict[tuple[str, str], _LiveBuf] = OrderedDict()
        self._finished_streams: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._wake = asyncio.Event()
        self._closed = False
        self._close_code: int | None = None

        self._ping_seq = 0
        self._awaiting_pong: int | None = None
        self._ping_sent_at = 0.0
        self._last_ping_at = self._clock()

    @property
    def close_code(self) -> int | None:
        return self._close_code

    def notify(self, session_id: str) -> None:
        """Signal that new durable items may exist in ``session_id``."""
        if session_id in self.cursors:
            self._dirty.add(session_id)
            self._caught_up.discard(session_id)
            self._wake.set()

    def push_state(self, state: State) -> None:
        """Update ephemeral session state (newest wins per session)."""
        if state.session_id in self.cursors:
            self._latest_state[state.session_id] = state
            self._wake.set()

    def finish_live(self, session_id: str, stream: str) -> None:
        """Evict live buffer for a completed turn/stream and ignore late chunks."""
        key = (session_id, stream)
        self._live.pop(key, None)
        self._finished_streams[key] = None
        self._finished_streams.move_to_end(key)
        while len(self._finished_streams) > MAX_FINISHED_STREAMS:
            self._finished_streams.popitem(last=False)

    def push_live(self, session_id: str, stream: str, text: str, *, off: int = 0) -> None:
        """Merge ephemeral live text up to 64 KB per ``(session_id, stream)``."""
        if session_id not in self.cursors:
            return
        key = (session_id, stream)
        if key in self._finished_streams:
            return
        buf = self._live.get(key)
        if buf is None:
            while len(self._live) >= MAX_LIVE_BUFFERS:
                self._live.popitem(last=False)
            buf = _LiveBuf(off)
            self._live[key] = buf
        else:
            self._live.move_to_end(key)
        buf.append(text)
        self._wake.set()

    def subscribe(self, session_id: str, after: int) -> None:
        initial_state: State | None = None
        if self._session_info is not None:
            info = self._session_info(session_id)
            if info is None:
                self._pending_errors.append(
                    Error(
                        code="not_found",
                        message=f"Session {session_id!r} not found.",
                        session_id=session_id,
                    )
                )
                self._wake.set()
                return
            last_seq, initial_state = info
            if after > last_seq:
                self._pending_errors.append(
                    Error(
                        code="cursor_ahead",
                        message=f"Cursor {after} is ahead of session last_seq {last_seq}.",
                        session_id=session_id,
                    )
                )
                self._wake.set()
                return
        self._next_gen += 1
        self._sub_gen[session_id] = self._next_gen
        self.cursors[session_id] = max(0, after)
        self._caught_up.discard(session_id)
        self._dirty.add(session_id)
        if initial_state is not None:
            self.push_state(initial_state)
        self._wake.set()

    def unsubscribe(self, session_id: str) -> None:
        self._sub_gen.pop(session_id, None)
        self.cursors.pop(session_id, None)
        self._caught_up.discard(session_id)
        self._dirty.discard(session_id)
        self._latest_state.pop(session_id, None)
        for key in [k for k in self._live if k[0] == session_id]:
            self._live.pop(key, None)
        for key in [k for k in self._finished_streams if k[0] == session_id]:
            self._finished_streams.pop(key, None)

    async def _send_frame(self, frame: ServerFrame) -> bool:
        if self._closed:
            return False
        payload = SERVER_FRAME_ENCODER.encode(frame).decode("utf-8")
        try:
            await asyncio.wait_for(
                self.transport.send_text(payload),
                timeout=self.send_timeout_s,
            )
        except asyncio.TimeoutError:
            await self._close(CLOSE_TIMEOUT, "send timeout")
            return False
        return True

    async def _close(self, code: int, reason: str = "") -> None:
        if self._closed:
            return
        self._closed = True
        self._close_code = code
        await self.transport.close(code, reason)

    async def handshake(
        self, *, authenticated: bool, origin_allowed: bool
    ) -> bool:
        """Validate auth/origin and require ``Hello(proto=2)`` within ``hello_timeout_s``."""
        if not authenticated:
            await self._close(CLOSE_UNAUTHORIZED, "not signed in")
            return False
        if not origin_allowed:
            await self._close(CLOSE_FORBIDDEN_ORIGIN, "wrong origin")
            return False
        try:
            raw = await asyncio.wait_for(
                self.transport.receive_text(),
                timeout=self.hello_timeout_s,
            )
        except asyncio.TimeoutError:
            await self._close(CLOSE_TIMEOUT, "hello timeout")
            return False
        try:
            frame = CLIENT_FRAME_DECODER.decode(raw)
        except (msgspec.DecodeError, msgspec.ValidationError):
            await self._close(CLOSE_BAD_FRAME, "bad hello frame")
            return False
        if not isinstance(frame, Hello):
            await self._close(CLOSE_BAD_FRAME, "expected hello")
            return False
        await self._send_frame(
            Welcome(
                proto=2,
                boot_id=self.boot_id,
                hb_ms=int(self.hb_interval_s * 1000),
            )
        )
        for cur in frame.subs:
            self.subscribe(cur.session_id, cur.after)
        self._last_ping_at = self._clock()
        return not self._closed

    def handle_client_text(self, raw: str) -> bool:
        """Decode and apply one client frame. Returns False on protocol error."""
        try:
            frame = CLIENT_FRAME_DECODER.decode(raw)
        except (msgspec.DecodeError, msgspec.ValidationError):
            return False
        if isinstance(frame, Sub):
            self.subscribe(frame.session_id, frame.after)
        elif isinstance(frame, Unsub):
            self.unsubscribe(frame.session_id)
        elif isinstance(frame, Pong):
            if self._awaiting_pong is not None and frame.n == self._awaiting_pong:
                self._awaiting_pong = None
                self._wake.set()
        else:
            return False
        return True

    async def flush_once(self) -> int:
        """Send pending errors, one round-robin page of durable events per session, plus state/live."""
        sent = 0
        while self._pending_errors:
            if self._closed:
                return sent
            err = self._pending_errors.popleft()
            if not await self._send_frame(err):
                return sent
            sent += 1

        # Durable events: round-robin one page of up to page_size per session.
        for sid in list(self.cursors):
            if self._closed:
                return sent
            gen = self._sub_gen.get(sid)
            if gen is None:
                continue
            if sid in self._caught_up and sid not in self._dirty:
                continue
            self._dirty.discard(sid)
            after = self.cursors.get(sid, 0)
            page = self._fetch_items(sid, after, self.page_size)
            stale = False
            for item in page:
                if self._sub_gen.get(sid) != gen:
                    stale = True
                    break
                if item.turn_id and isinstance(item.data, TurnEnd):
                    self.finish_live(sid, item.turn_id)
                elif item.turn_id and isinstance(item.data, AssistantMsg):
                    self._live.pop((sid, item.turn_id), None)
                ev = Event(session_id=sid, seq=item.seq, item=item)
                if not await self._send_frame(ev):
                    return sent
                if self._sub_gen.get(sid) != gen:
                    stale = True
                    break
                self.cursors[sid] = item.seq
                sent += 1
            if stale or self._sub_gen.get(sid) != gen:
                continue
            if len(page) < self.page_size:
                self._caught_up.add(sid)
                if not await self._send_frame(
                    CaughtUp(session_id=sid, seq=self.cursors.get(sid, after))
                ):
                    return sent
                sent += 1
            else:
                self._dirty.add(sid)

        # Ephemeral state: newest wins per session.
        for sid in list(self._latest_state):
            if self._closed:
                return sent
            if sid not in self.cursors:
                self._latest_state.pop(sid, None)
                continue
            state = self._latest_state.pop(sid)
            if not await self._send_frame(state):
                return sent
            sent += 1

        # Ephemeral live text: merged up to 64 KB, dropping finished streams.
        for key in list(self._live):
            if self._closed:
                return sent
            if key in self._finished_streams or key[0] not in self.cursors:
                self._live.pop(key, None)
                continue
            buf = self._live.get(key)
            if buf is None:
                continue
            drained = buf.drain()
            if drained is None:
                continue
            off, text = drained
            if not await self._send_frame(
                Live(session_id=key[0], stream=key[1], off=off, text=text)
            ):
                return sent
            sent += 1
        return sent

    async def check_heartbeat(self) -> bool:
        """Emit periodic ``Ping`` and close with ``4408`` if ``Pong`` times out."""
        if self._closed:
            return False
        now = self._clock()
        if self._awaiting_pong is not None:
            if now - self._ping_sent_at >= self.hb_timeout_s:
                await self._close(CLOSE_TIMEOUT, "pong timeout")
                return False
            return True
        if now - self._last_ping_at >= self.hb_interval_s:
            self._ping_seq += 1
            self._awaiting_pong = self._ping_seq
            self._ping_sent_at = now
            self._last_ping_at = now
            return await self._send_frame(Ping(n=self._ping_seq))
        return True

    async def run(
        self, *, authenticated: bool = True, origin_allowed: bool = True
    ) -> None:
        """Drive handshake, replay, client frames, and heartbeat until closed."""
        if not await self.handshake(
            authenticated=authenticated, origin_allowed=origin_allowed
        ):
            return

        async def _reader() -> None:
            while not self._closed:
                try:
                    raw = await self.transport.receive_text()
                except Exception:
                    self._closed = True
                    self._wake.set()
                    return
                if not self.handle_client_text(raw):
                    await self._close(CLOSE_BAD_FRAME, "bad frame")
                    self._wake.set()
                    return

        reader_task = asyncio.create_task(_reader())
        try:
            while not self._closed:
                await self.flush_once()
                if not await self.check_heartbeat():
                    break
                if (
                    self._closed
                    or self._dirty
                    or self._pending_errors
                    or self._latest_state
                    or any(b.chunks for b in self._live.values())
                ):
                    continue
                self._wake.clear()
                now = self._clock()
                if self._awaiting_pong is not None:
                    wait_s = max(0.0, (self._ping_sent_at + self.hb_timeout_s) - now)
                else:
                    wait_s = max(0.0, (self._last_ping_at + self.hb_interval_s) - now)
                if wait_s <= 0.0:
                    continue
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=wait_s)
                except asyncio.TimeoutError:
                    pass
        finally:
            reader_task.cancel()
            try:
                await reader_task
            except (asyncio.CancelledError, Exception):
                pass
