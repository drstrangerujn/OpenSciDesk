"""openscidesk/api/routes/ws.py - single multiplexed GET /v2/ws endpoint."""

from __future__ import annotations

from starlette.websockets import WebSocket

from openscidesk.api.context import _StarletteWsTransport
from openscidesk.api.http_util import get_ctx
from openscidesk.api.ws import CLOSE_FORBIDDEN_ORIGIN, State
from openscidesk.api.ws_pump import WsPump
from openscidesk.control.events import Item
from openscidesk.control.ledger import read_items


async def ws_endpoint(websocket: WebSocket) -> None:
    ctx = get_ctx(websocket)
    host_values = websocket.headers.getlist("host")
    host_allowed = len(host_values) == 1 and ctx.security.is_host_allowed(
        host_values[0]
    )
    origin_values = websocket.headers.getlist("origin")
    has_bearer = ctx.security.has_valid_bearer(websocket.headers)
    authenticated = ctx.security.is_authenticated(
        cookies=websocket.cookies,
        headers=websocket.headers,
        port=websocket.url.port,
    )

    if len(origin_values) > 1:
        explicit_origin_bad = True
        origin_allowed = False
    elif len(origin_values) == 1:
        origin_allowed = host_allowed and ctx.security.is_origin_allowed(
            origin_values[0],
            required=True,
            request_host=host_values[0],
            request_scheme=websocket.url.scheme,
        )
        explicit_origin_bad = not origin_allowed
    else:
        # Missing Origin is allowed ONLY for native clients presenting valid Bearer auth.
        explicit_origin_bad = False
        origin_allowed = host_allowed and has_bearer

    await websocket.accept()
    if not host_allowed or explicit_origin_bad:
        await websocket.close(
            code=CLOSE_FORBIDDEN_ORIGIN, reason="wrong host or origin"
        )
        return

    def _fetch_items(sid: str, after: int, limit: int) -> list[Item]:
        with ctx.store._lock:
            return read_items(ctx.store.conn, sid, after=after, limit=limit)

    def _session_info(sid: str) -> tuple[int, State] | None:
        with ctx.store._lock:
            info = ctx.store.conn.execute(
                """SELECT
                       s.last_seq AS last_seq,
                       (SELECT id FROM turn WHERE session_id = s.id AND status IN ('running', 'waiting') LIMIT 1) AS active_turn,
                       (SELECT state FROM auto_run WHERE session_id = s.id AND state IN ('running', 'waiting', 'paused') LIMIT 1) AS active_auto,
                       (SELECT COUNT(*) FROM approval WHERE session_id = s.id AND status = 'pending') AS pending_count
                   FROM session s
                   WHERE s.id = ?""",
                (sid,),
            ).fetchone()
            if info is None:
                return None
        kernel_state = (
            "busy"
            if any(kid.startswith(f"k_{sid}_") for kid in ctx.active_kernels)
            or sid in ctx.active_cell_sessions
            else None
        )
        state = State(
            session_id=sid,
            turn=str(info["active_turn"]) if info["active_turn"] is not None else None,
            auto=str(info["active_auto"]) if info["active_auto"] is not None else None,
            kernel=kernel_state,
            pending=int(info["pending_count"]) if info["pending_count"] is not None else 0,
        )
        return int(info["last_seq"]), state

    transport = _StarletteWsTransport(websocket)
    pump = WsPump(
        transport,
        boot_id=ctx.boot_id,
        fetch_items=_fetch_items,
        session_info=_session_info,
        hello_timeout_s=ctx.ws_hello_timeout_s,
        hb_interval_s=ctx.ws_hb_interval_s,
        hb_timeout_s=ctx.ws_hb_timeout_s,
    )
    ctx.ws_hub.register(pump)
    try:
        await pump.run(authenticated=authenticated, origin_allowed=origin_allowed)
    finally:
        ctx.ws_hub.unregister(pump)
