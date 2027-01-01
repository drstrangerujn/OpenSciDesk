"""openscidesk/api/ws.py - JSON text frames on the one socket, GET /v2/ws."""

from __future__ import annotations

from typing import Literal

import msgspec
from msgspec import Struct

from openscidesk.control.events import Item

CLOSE_BAD_FRAME = 4400
CLOSE_UNAUTHORIZED = 4401
CLOSE_FORBIDDEN_ORIGIN = 4403
CLOSE_TIMEOUT = 4408


class Cursor(Struct, frozen=True):
    session_id: str
    after: int


# client -> server
class Hello(Struct, tag="hello", tag_field="t"):
    proto: Literal[2]
    subs: list[Cursor] = []


class Sub(Struct, tag="sub", tag_field="t"):
    session_id: str
    after: int


class Unsub(Struct, tag="unsub", tag_field="t"):
    session_id: str


class Pong(Struct, tag="pong", tag_field="t"):
    n: int


ClientFrame = Hello | Sub | Unsub | Pong


# server -> client
class Welcome(Struct, tag="welcome", tag_field="t"):
    proto: int
    boot_id: str
    hb_ms: int


class Event(Struct, tag="ev", tag_field="t"):
    session_id: str
    seq: int
    item: Item


class CaughtUp(Struct, tag="caught_up", tag_field="t"):
    session_id: str
    seq: int


class Live(Struct, tag="live", tag_field="t"):
    session_id: str
    stream: str
    off: int
    text: str


class State(Struct, tag="state", tag_field="t"):
    session_id: str
    turn: str | None
    auto: str | None
    kernel: str | None
    pending: int


class Ping(Struct, tag="ping", tag_field="t"):
    n: int


class Error(Struct, tag="err", tag_field="t"):
    code: str
    message: str
    session_id: str | None = None


ServerFrame = Welcome | Event | CaughtUp | Live | State | Ping | Error

CLIENT_FRAME_DECODER = msgspec.json.Decoder(ClientFrame)
SERVER_FRAME_DECODER = msgspec.json.Decoder(ServerFrame)
SERVER_FRAME_ENCODER = msgspec.json.Encoder()
