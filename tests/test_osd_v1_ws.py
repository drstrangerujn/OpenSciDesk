"""Tests for OpenSciDesk v1.0 /v2/ws protocol, bodies, and resumable pump (O16 §6.5-6.6)."""

from __future__ import annotations

import asyncio
import pathlib
import random
import sqlite3

import msgspec
import pytest

from openscidesk.api.bodies import (
    AutoSet,
    AutoStart,
    Decide,
    ExportCreate,
    ExportSpec,
    TurnCreate,
)
from openscidesk.api.ws import (
    CLOSE_BAD_FRAME,
    CLOSE_FORBIDDEN_ORIGIN,
    CLOSE_TIMEOUT,
    CLOSE_UNAUTHORIZED,
    SERVER_FRAME_DECODER,
    CaughtUp,
    Cursor,
    Event,
    Hello,
    Live,
    Ping,
    Pong,
    State,
    Sub,
    Welcome,
)
from openscidesk.api.ws_pump import LIVE_MAX_BYTES, PAGE_SIZE, WsPump, apply_client_event
from openscidesk.control.events import UserMsg
from openscidesk.control.ledger import append_item

SCHEMA_PATH = pathlib.Path(__file__).resolve().parents[1] / "openscidesk" / "store" / "schema.sql"


def make_db() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA_PATH.read_text("utf-8") + "\nCOMMIT;")
    db.execute(
        "INSERT INTO project (id, name, root_path, created_at) VALUES ('p1', 'Proj', '/tmp/p1', 1000)"
    )
    for sid in ("s1", "s2"):
        db.execute(
            """INSERT INTO session (id, project_id, kind, origin, readonly, title, created_at, updated_at)
               VALUES (?, 'p1', 'chat', 'v1', 0, ?, 1000, 1000)""",
            (sid, sid),
        )
    return db


class FakeWs:
    def __init__(self, incoming: list[str] | None = None, *, send_delay_s: float = 0.0) -> None:
        self.inbox: asyncio.Queue[str] = asyncio.Queue()
        for item in incoming or ():
            self.inbox.put_nowait(item)
        self.sent: list[str] = []
        self.closed_with: tuple[int, str] | None = None
        self.send_delay_s = send_delay_s

    async def send_text(self, data: str) -> None:
        if self.send_delay_s:
            await asyncio.sleep(self.send_delay_s)
        self.sent.append(data)

    async def receive_text(self) -> str:
        return await self.inbox.get()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed_with = (code, reason)


def _hello(subs: list[Cursor]) -> str:
    return msgspec.json.encode(Hello(proto=2, subs=subs)).decode("utf-8")


# ---------------------------------------------------------------------------
# Randomized dropped-connection replay: every seq delivered exactly once
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", [1, 7, 13, 42, 99, 123, 256, 777])
def test_ws_randomized_drop_replay_exactly_once(seed: int) -> None:
    rng = random.Random(seed)
    db = make_db()
    totals = {"s1": rng.randint(205, 520), "s2": rng.randint(150, 410)}
    written = {"s1": 0, "s2": 0}
    delivered: dict[str, list[int]] = {"s1": [], "s2": []}
    client_cursors: dict[str, int] = {"s1": 0, "s2": 0}

    def write_some(n: int) -> None:
        for _ in range(n):
            choices = [sid for sid in ("s1", "s2") if written[sid] < totals[sid]]
            if not choices:
                return
            sid = rng.choice(choices)
            written[sid] += 1
            append_item(db, sid, "user", UserMsg(), text=f"{sid}-{written[sid]}")

    async def scenario() -> None:
        while written["s1"] < totals["s1"] or written["s2"] < totals["s2"] or (
            client_cursors["s1"] < totals["s1"] or client_cursors["s2"] < totals["s2"]
        ):
            write_some(rng.randint(1, 90))
            ws = FakeWs(
                [_hello([Cursor("s1", client_cursors["s1"]), Cursor("s2", client_cursors["s2"])])]
            )
            pump = WsPump(ws, boot_id="b1", db=db, page_size=PAGE_SIZE)
            assert await pump.handshake(authenticated=True, origin_allowed=True)

            # Randomly deliver 1..4 pump flushes, then drop the socket mid-stream.
            for _ in range(rng.randint(1, 4)):
                await pump.flush_once()
                if rng.random() < 0.5:
                    write_some(rng.randint(0, 35))
                    pump.notify("s1")
                    pump.notify("s2")

            # Client randomly drops the tail of the last socket buffer before reconnecting.
            frames = [SERVER_FRAME_DECODER.decode(raw) for raw in ws.sent]
            ev_frames = [f for f in frames if isinstance(f, Event)]
            if ev_frames and rng.random() < 0.7:
                cut = rng.randint(0, len(ev_frames))
                ev_frames = ev_frames[:cut]
            for ev in ev_frames:
                status = apply_client_event(client_cursors, ev)
                assert status == "applied", f"seed={seed} unexpected {status} for {ev.session_id}:{ev.seq}"
                delivered[ev.session_id].append(ev.seq)

    asyncio.run(scenario())
    for sid, total in totals.items():
        assert delivered[sid] == list(range(1, total + 1))


def test_ws_exact_page_boundary_replay() -> None:
    db = make_db()
    for i in range(400):
        append_item(db, "s1", "user", UserMsg(), text=f"m{i}")

    async def scenario() -> None:
        ws = FakeWs([_hello([Cursor("s1", 0)])])
        pump = WsPump(ws, boot_id="b1", db=db, page_size=PAGE_SIZE)
        assert await pump.handshake(authenticated=True, origin_allowed=True)
        await pump.flush_once()  # 200
        await pump.flush_once()  # 400
        await pump.flush_once()  # CaughtUp(400)
        decoded = [SERVER_FRAME_DECODER.decode(r) for r in ws.sent]
        assert isinstance(decoded[0], Welcome)
        seqs = [f.seq for f in decoded if isinstance(f, Event)]
        assert seqs == list(range(1, 401))
        caught = [f for f in decoded if isinstance(f, CaughtUp)]
        assert len(caught) == 1 and caught[0].seq == 400

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Backpressure, heartbeat, and close codes (4400 / 4401 / 4403 / 4408)
# ---------------------------------------------------------------------------


def test_ws_backpressure_state_coalesces_and_live_caps_at_64kb() -> None:
    db = make_db()

    async def scenario() -> None:
        ws = FakeWs([_hello([Cursor("s1", 0)])])
        pump = WsPump(ws, boot_id="b1", db=db)
        assert await pump.handshake(authenticated=True, origin_allowed=True)

        # State keeps newest only per session.
        pump.push_state(State("s1", "t1", "running", "k1", 0))
        pump.push_state(State("s1", "t2", "paused", "k1", 2))

        # Live merges UTF-8 chunks up to 64 KB and drops excess.
        pump.push_live("s1", "st1", "A" * 40_000)
        pump.push_live("s1", "st1", "B" * 40_000)
        pump.push_live("s1", "st1", "C" * 10_000)

        await pump.flush_once()
        decoded = [SERVER_FRAME_DECODER.decode(r) for r in ws.sent]
        states = [f for f in decoded if isinstance(f, State)]
        assert len(states) == 1
        assert states[0].turn == "t2" and states[0].auto == "paused" and states[0].pending == 2

        lives = [f for f in decoded if isinstance(f, Live)]
        assert len(lives) == 1
        assert len(lives[0].text.encode("utf-8")) == LIVE_MAX_BYTES
        assert "C" not in lives[0].text

    asyncio.run(scenario())


def test_ws_heartbeat_and_close_codes() -> None:
    db = make_db()
    now = [0.0]

    async def scenario() -> None:
        # 4401 unauthorized
        ws_u = FakeWs()
        p_u = WsPump(ws_u, boot_id="b", db=db)
        assert not await p_u.handshake(authenticated=False, origin_allowed=True)
        assert ws_u.closed_with and ws_u.closed_with[0] == CLOSE_UNAUTHORIZED == 4401

        # 4403 forbidden origin
        ws_o = FakeWs()
        p_o = WsPump(ws_o, boot_id="b", db=db)
        assert not await p_o.handshake(authenticated=True, origin_allowed=False)
        assert ws_o.closed_with and ws_o.closed_with[0] == CLOSE_FORBIDDEN_ORIGIN == 4403

        # 4400 bad frame / wrong proto / non-hello
        ws_b1 = FakeWs(["not json"])
        p_b1 = WsPump(ws_b1, boot_id="b", db=db)
        assert not await p_b1.handshake(authenticated=True, origin_allowed=True)
        assert ws_b1.closed_with and ws_b1.closed_with[0] == CLOSE_BAD_FRAME == 4400

        ws_b2 = FakeWs([msgspec.json.encode(Sub(session_id="s1", after=0)).decode("utf-8")])
        p_b2 = WsPump(ws_b2, boot_id="b", db=db)
        assert not await p_b2.handshake(authenticated=True, origin_allowed=True)
        assert ws_b2.closed_with and ws_b2.closed_with[0] == CLOSE_BAD_FRAME == 4400

        # 4408 hello timeout
        ws_ht = FakeWs([])
        p_ht = WsPump(ws_ht, boot_id="b", db=db, hello_timeout_s=0.05)
        assert not await p_ht.handshake(authenticated=True, origin_allowed=True)
        assert ws_ht.closed_with and ws_ht.closed_with[0] == CLOSE_TIMEOUT == 4408

        # 4408 slow send timeout
        ws_st = FakeWs([_hello([Cursor("s1", 0)])], send_delay_s=0.1)
        p_st = WsPump(ws_st, boot_id="b", db=db, send_timeout_s=0.02)
        assert not await p_st.handshake(authenticated=True, origin_allowed=True)
        assert ws_st.closed_with and ws_st.closed_with[0] == CLOSE_TIMEOUT == 4408

        # Heartbeat ping/pong ok then timeout -> 4408
        ws_hb = FakeWs([_hello([])])
        p_hb = WsPump(ws_hb, boot_id="b", db=db, hb_interval_s=15.0, hb_timeout_s=10.0, clock=lambda: now[0])
        assert await p_hb.handshake(authenticated=True, origin_allowed=True)
        now[0] = 15.0
        assert await p_hb.check_heartbeat()
        ping = SERVER_FRAME_DECODER.decode(ws_hb.sent[-1])
        assert isinstance(ping, Ping) and ping.n == 1
        assert p_hb.handle_client_text(msgspec.json.encode(Pong(n=1)).decode("utf-8"))
        now[0] = 30.0
        assert await p_hb.check_heartbeat()
        now[0] = 41.0
        assert not await p_hb.check_heartbeat()
        assert ws_hb.closed_with and ws_hb.closed_with[0] == CLOSE_TIMEOUT == 4408

    asyncio.run(scenario())


def test_api_bodies_strict_validation() -> None:
    tc = msgspec.json.decode(b'{"text":"hi"}', type=TurnCreate)
    assert tc.text == "hi"
    with pytest.raises(msgspec.ValidationError):
        msgspec.json.decode(b'{"text":"hi","extra":1}', type=TurnCreate)

    a = msgspec.json.decode(b'{"goal":"g","done_when":"d"}', type=AutoStart)
    assert a.caps.max_steps == 20 and a.caps.max_spend_usd == 5.0
    with pytest.raises(msgspec.ValidationError):
        msgspec.json.decode(b'{"to":"done"}', type=AutoSet)

    dec = msgspec.json.decode(
        f'{{"decision":"approved","action_sha256":"{"a"*64}","scope":"once"}}'.encode(),
        type=Decide,
    )
    assert dec.decision == "approved"
    with pytest.raises(msgspec.ValidationError):
        msgspec.json.decode(b'{"decision":"approved","action_sha256":"short"}', type=Decide)

    ec = msgspec.json.decode(
        msgspec.json.encode(ExportCreate(spec=ExportSpec(formats=["html"]), preflight_sha256="b" * 64)),
        type=ExportCreate,
    )
    assert ec.spec.formats == ["html"]
