"""Dashboard research-activity heatmap and day drill-down API routes."""

from __future__ import annotations

from bisect import bisect_left
from collections import Counter
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from typing import Any

from openai4s.server.errors import GatewayError
from openai4s.storage.frames import visible_session_clause

_DEFAULT_WEEKS = 52
_MIN_WEEKS = 12
_MAX_WEEKS = 53
_MAX_TOP_PROJECTS = 8
_DAY_LIST_LIMIT = 50
#: Rows read under one hold of the store lock. The dashboard counts every
#: message, step and action of a year, and anything else that needs the store
#: waits while it does.
_ROWS_PER_HOLD = 10_000
#: Local midnight falls on a quarter hour in every time zone, so all moments of
#: one quarter hour share a date.
_QUARTER_MS = 900_000


def _first(query: dict, key: str) -> str:
    values = query.get(key) or []
    return str(values[0]) if values else ""


def _parse_weeks(raw: str) -> int:
    if not raw.strip():
        return _DEFAULT_WEEKS
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise GatewayError(400, "weeks must be an integer", "invalid_weeks") from exc
    return max(_MIN_WEEKS, min(_MAX_WEEKS, value))


def _normalize_scope(raw: str) -> str | None:
    clean = raw.strip()
    if not clean or clean in ("all", "__all__"):
        return None
    return clean


def _parse_day(raw: str) -> date:
    clean = raw.strip()
    if len(clean) != 10:
        raise GatewayError(400, "date must be YYYY-MM-DD", "invalid_date")
    try:
        return datetime.strptime(clean, "%Y-%m-%d").date()
    except ValueError as exc:
        raise GatewayError(400, "date must be YYYY-MM-DD", "invalid_date") from exc


def _iso_utc(ms_or_sec: int | float | None) -> str | None:
    if ms_or_sec is None:
        return None
    try:
        val = float(ms_or_sec)
        sec = val / 1000.0 if val >= 1_000_000_000_000 else val
        return (
            datetime.fromtimestamp(sec, tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.%f"
            )[:-3]
            + "Z"
        )
    except (ValueError, OSError, TypeError):
        return None


def _norm_sec_expr(col: str) -> str:
    return f"CASE WHEN {col} >= 1000000000000 THEN {col} / 1000.0 ELSE {col} END"


def _day_expr(col: str) -> str:
    return f"strftime('%Y-%m-%d', {_norm_sec_expr(col)}, 'unixepoch', 'localtime')"


def _streak_stats(active_days_sorted: list[str], today: date) -> tuple[int, int]:
    if not active_days_sorted:
        return 0, 0
    parsed = [date.fromisoformat(d) for d in active_days_sorted]
    active_set = set(parsed)
    longest = 0
    run = 0
    prev: date | None = None
    for d in parsed:
        if prev is not None and (d - prev).days == 1:
            run += 1
        else:
            run = 1
        if run > longest:
            longest = run
        prev = d

    anchor = today if today in active_set else (today - timedelta(days=1))
    current = 0
    while anchor in active_set:
        current += 1
        anchor -= timedelta(days=1)
    return longest, current


def _count_rows(
    store: Any,
    table: str,
    owner: str,
    frame_projects: dict[str, str | None],
    scope_pid: str | None,
    start_ms: int,
    start_s: int,
) -> tuple[Counter[str | None], Counter[Any]]:
    """Count the window's rows of visible frames, by project and by moment.

    The store lock is released between slices of the table, so a request that
    arrives meanwhile waits for one slice and not for the whole count.
    """

    pred, pred_params = _window_start_pred("created_at", start_ms, start_s)
    rows_sql = (
        f"SELECT {owner}, {_quarter_expr('created_at')} FROM {table} "
        f"WHERE rowid > ? AND rowid <= ? AND created_at IS NOT NULL AND {pred}"
    )
    shown = {
        frame_id
        for frame_id, pid in frame_projects.items()
        if scope_pid is None or pid == scope_pid
    }
    per_frame: Counter[str] = Counter()
    per_moment: Counter[Any] = Counter()
    after = -(1 << 63)
    while True:
        with store._lock:
            last, size = store._conn.execute(
                f"SELECT MAX(rowid), COUNT(*) FROM (SELECT rowid FROM {table} "
                "WHERE rowid > ? ORDER BY rowid LIMIT ?)",
                (after, _ROWS_PER_HOLD),
            ).fetchone()
            rows = (
                store._conn.execute(rows_sql, (after, last, *pred_params)).fetchall()
                if size
                else []
            )
        per_frame.update([frame_id for frame_id, _ in rows])
        per_moment.update([moment for frame_id, moment in rows if frame_id in shown])
        if size < _ROWS_PER_HOLD:
            break
        after = last
    per_project: Counter[str | None] = Counter()
    for frame_id, count in per_frame.items():
        if frame_id in frame_projects:
            per_project[frame_projects[frame_id]] += count
    return per_project, per_moment


def _quarter_expr(col: str) -> str:
    """The start of the quarter hour, in the unit the row uses."""

    unit = f"CASE WHEN {col} >= 1000000000000 THEN {_QUARTER_MS} ELSE {_QUARTER_MS // 1000} END"
    return f"CASE typeof({col}) WHEN 'integer' THEN {col} - {col} % ({unit}) ELSE {col} END"


def _local_dates(store: Any, moments: Iterable[Any]) -> dict[Any, str | None]:
    """The date SQLite gives each moment in local time.

    Two moments less than a day apart that share a date share it with all
    moments between them, so most of a year needs no conversion of its own.
    """

    sql = f"SELECT {_day_expr('v.t')} FROM (SELECT ? AS t) v"
    dates: dict[Any, str | None] = {}

    def convert(moment: Any) -> str | None:
        if moment not in dates:
            dates[moment] = store._conn.execute(sql, (moment,)).fetchone()[0]
        return dates[moment]

    ordered = sorted(moment for moment in moments if type(moment) is int)
    seconds = bisect_left(ordered, 1_000_000_000_000)
    with store._lock:
        for moment in moments:
            if type(moment) is not int:
                convert(moment)
        for part, day in ((ordered[:seconds], 86_400), (ordered[seconds:], 86_400_000)):
            pending = [(0, len(part) - 1)] if part else []
            while pending:
                low, high = pending.pop()
                first, last = convert(part[low]), convert(part[high])
                if first == last and part[high] - part[low] < day:
                    dates.update(dict.fromkeys(part[low : high + 1], first))
                elif high - low > 1:
                    middle = (low + high) // 2
                    pending += [(low, middle), (middle, high)]
    return dates


def _heatmap_payload(
    store: Any,
    *,
    scope_pid: str | None,
    weeks: int,
    visible_to: str | None,
) -> dict[str, Any]:
    days_map: dict[str, dict[str, int]] = {}

    def bump(day_str: str | None, field: str, count: int) -> None:
        if not day_str or count <= 0:
            return
        bucket = days_map.get(day_str)
        if bucket is None:
            bucket = {
                "total": 0,
                "messages": 0,
                "steps": 0,
                "artifacts": 0,
                "actions": 0,
            }
            days_map[day_str] = bucket
        bucket[field] += int(count)
        bucket["total"] += int(count)

    vis_clause = ""
    vis_params: list[Any] = []
    if visible_to is not None:
        clause, vis_params = visible_session_clause(visible_to, table="f")
        vis_clause = f" AND {clause}"

    art_vis_clause = ""
    art_vis_params: list[Any] = []
    if visible_to is not None:
        clause, art_vis_params = visible_session_clause(
            visible_to,
            session_expr="COALESCE(f.root_frame_id, f.frame_id, a.root_frame_id)",
        )
        art_vis_clause = f" AND {clause}"

    pid_clause = " AND f.project_id = ?" if scope_pid is not None else ""
    pid_params = [scope_pid] if scope_pid is not None else []
    art_pid_clause = (
        " AND COALESCE(a.project_id, f.project_id) = ?" if scope_pid is not None else ""
    )

    # The dashboard answers a bounded window (``weeks``, at most 53), so the
    # aggregation queries get the same lower bound the day drill-down already
    # applies: without it every heatmap render scanned all-time history.
    start_ms, start_s = _heatmap_window_start(weeks)

    # Top projects always reflect all visible projects so the ranking drawer works
    # regardless of which project filter is active in the heatmap.
    proj_totals: dict[str, dict[str, Any]] = {}

    def bump_proj(pid: str | None, name: str | None, field: str, count: int) -> None:
        if not pid or count <= 0:
            return
        entry = proj_totals.get(pid)
        if entry is None:
            entry = {
                "project_id": pid,
                "name": name or pid,
                "total": 0,
                "messages": 0,
                "steps": 0,
                "artifacts": 0,
                "actions": 0,
                "sessions": 0,
            }
            proj_totals[pid] = entry
        elif name and entry["name"] == pid:
            entry["name"] = name
        entry[field] += int(count)
        if field != "sessions":
            entry["total"] += int(count)

    with store._lock:
        conn = store._conn
        frame_projects: dict[str, str | None] = dict(
            conn.execute(
                f"SELECT f.frame_id, f.project_id FROM frames f WHERE 1=1{vis_clause}",
                vis_params,
            ).fetchall()
        )
        project_names: dict[str, str | None] = dict(
            conn.execute("SELECT project_id, name FROM projects").fetchall()
        )
    for table, owner, field in (
        ("messages", "root_frame_id", "messages"),
        ("frame_steps", "frame_id", "steps"),
        ("action_groups", "root_frame_id", "actions"),
    ):
        per_project, per_moment = _count_rows(
            store, table, owner, frame_projects, scope_pid, start_ms, start_s
        )
        dates = _local_dates(store, per_moment)
        for moment, count in per_moment.items():
            bump(dates[moment], field, count)
        # In the order SQL would group them: it decides between equal projects.
        for pid in sorted(pid for pid in per_project if pid in project_names):
            bump_proj(pid, project_names[pid], field, per_project[pid])

    with store._lock:
        conn = store._conn
        art_pred, art_pred_params = _window_start_pred(
            "a.created_at", start_ms, start_s
        )
        art_sql = (
            f"SELECT {_day_expr('a.created_at')} AS d, COUNT(*) AS c "
            f"FROM artifacts a LEFT JOIN frames f ON f.frame_id = a.root_frame_id "
            f"WHERE a.created_at IS NOT NULL AND {art_pred}{art_pid_clause}{art_vis_clause} GROUP BY d"
        )
        for row in conn.execute(art_sql, [*art_pred_params, *pid_params, *art_vis_params]):
            bump(row[0], "artifacts", row[1])

    with store._lock:
        conn = store._conn
        sessions_proj_sql = (
            f"SELECT p.project_id, p.name, COUNT(DISTINCT f.frame_id) AS c "
            f"FROM frames f "
            f"JOIN projects p ON p.project_id = f.project_id "
            f"WHERE f.parent_id IS NULL{vis_clause} "
            f"GROUP BY p.project_id"
        )
        for row in conn.execute(sessions_proj_sql, vis_params):
            bump_proj(row[0], row[1], "sessions", row[2])

        art_pred, art_pred_params = _window_start_pred(
            "a.created_at", start_ms, start_s
        )
        art_proj_sql = (
            f"SELECT p.project_id, p.name, COUNT(*) AS c "
            f"FROM artifacts a "
            f"LEFT JOIN frames f ON f.frame_id = a.root_frame_id "
            f"JOIN projects p ON p.project_id = COALESCE(a.project_id, f.project_id) "
            f"WHERE a.created_at IS NOT NULL AND {art_pred}{art_vis_clause} "
            f"GROUP BY p.project_id"
        )
        for row in conn.execute(art_proj_sql, [*art_pred_params, *art_vis_params]):
            bump_proj(row[0], row[1], "artifacts", row[2])

    today = date.today()
    latest_day = today
    if days_map:
        max_data_day = date.fromisoformat(max(days_map.keys()))
        if max_data_day > latest_day:
            latest_day = max_data_day
    end_day = latest_day + timedelta(days=(6 - latest_day.weekday()))
    start_day = end_day - timedelta(days=weeks * 7 - 1)
    start_str = start_day.isoformat()
    end_str = end_day.isoformat()

    window_days = {
        day_k: bucket
        for day_k, bucket in sorted(days_map.items())
        if start_str <= day_k <= end_str
    }
    active_sorted = sorted(window_days.keys())
    longest_streak, current_streak = _streak_stats(active_sorted, today)

    total_messages = sum(b["messages"] for b in window_days.values())
    total_steps = sum(b["steps"] for b in window_days.values())
    total_artifacts = sum(b["artifacts"] for b in window_days.values())
    total_actions = sum(b["actions"] for b in window_days.values())
    total_count = sum(b["total"] for b in window_days.values())

    peak_day = None
    if window_days:
        best_k = max(window_days.keys(), key=lambda k: (window_days[k]["total"], k))
        peak_day = {"day": best_k, "count": window_days[best_k]["total"]}

    ranked = sorted(
        (item for item in proj_totals.values() if item["total"] > 0),
        key=lambda item: (-item["total"], -item["sessions"], item["name"]),
    )[:_MAX_TOP_PROJECTS]
    max_total = ranked[0]["total"] if ranked else 0
    for item in ranked:
        item["pct"] = max(6, round(100 * item["total"] / max_total)) if max_total else 0

    return {
        "ok": True,
        "scope": scope_pid if scope_pid is not None else "all",
        "weeks": weeks,
        "start_day": start_str,
        "end_day": end_str,
        "summary": {
            "total_count": total_count,
            "total_messages": total_messages,
            "total_steps": total_steps,
            "total_artifacts": total_artifacts,
            "total_actions": total_actions,
            "active_days": len(window_days),
            "longest_streak": longest_streak,
            "current_streak": current_streak,
            "peak_day": peak_day,
        },
        "days": window_days,
        "top_projects": ranked,
    }


def _day_range_pred(col: str, start_ms: int, end_ms: int, start_s: int, end_s: int) -> tuple[str, list[int]]:
    pred = (
        f"(({col} >= ? AND {col} < ?) OR ({col} < 1000000000000 AND {col} >= ? AND {col} < ?))"
    )
    return pred, [start_ms, end_ms, start_s, end_s]


def _window_start_pred(col: str, start_ms: int, start_s: int) -> tuple[str, list[int]]:
    """``created_at >= window_start`` in both epoch spellings.

    Mirrors ``_day_range_pred``: rows store either seconds or milliseconds,
    so the bound is expressed once per epoch. Older rows can never appear in
    the returned window (the ``window_days`` filter drops them afterwards),
    so the predicate only removes work the query was doing for nothing.
    """

    pred = f"(({col} >= ?) OR ({col} < 1000000000000 AND {col} >= ?))"
    return pred, [start_ms, start_s]


def _heatmap_window_start(weeks: int) -> tuple[int, int]:
    """Lower epoch bounds (ms, s) for the heatmap window, from today.

    Slack of two days covers the localtime conversion in ``_day_expr`` (a UTC
    midnight near a timezone edge lands on the previous or next local day)
    and a client clock slightly ahead of the server.
    """

    start_day = date.today() - timedelta(days=max(1, weeks) * 7 + 2)
    start_s = int(datetime(start_day.year, start_day.month, start_day.day).timestamp())
    return start_s * 1000, start_s


def _day_payload(
    store: Any,
    *,
    day: date,
    scope_pid: str | None,
    visible_to: str | None,
) -> dict[str, Any]:
    day_start = datetime(day.year, day.month, day.day)
    day_end = day_start + timedelta(days=1)
    start_s = int(day_start.timestamp())
    end_s = int(day_end.timestamp())
    start_ms = start_s * 1000
    end_ms = end_s * 1000

    vis_clause = ""
    vis_params: list[Any] = []
    if visible_to is not None:
        clause, vis_params = visible_session_clause(visible_to, table="f")
        vis_clause = f" AND {clause}"

    art_vis_clause = ""
    art_vis_params: list[Any] = []
    if visible_to is not None:
        clause, art_vis_params = visible_session_clause(
            visible_to,
            session_expr="COALESCE(f.root_frame_id, f.frame_id, a.root_frame_id)",
        )
        art_vis_clause = f" AND {clause}"

    pid_clause = " AND f.project_id = ?" if scope_pid is not None else ""
    pid_params = [scope_pid] if scope_pid is not None else []
    art_pid_clause = (
        " AND COALESCE(a.project_id, f.project_id) = ?" if scope_pid is not None else ""
    )

    sessions_map: dict[str, dict[str, Any]] = {}

    def merge_session(
        *,
        rf_id: str,
        pid: str | None,
        proj_name: str | None,
        sess_name: str | None,
        task_summary: str | None,
        status: str | None,
        field: str,
        cnt: int,
        last_ts: float | None,
    ) -> None:
        if not rf_id or cnt <= 0:
            return
        cur = sessions_map.get(rf_id)
        if cur is None:
            cur = {
                "root_frame_id": rf_id,
                "project_id": pid or "",
                "project_name": proj_name or "",
                "session_name": sess_name or task_summary or "",
                "status": status or "",
                "messages": 0,
                "steps": 0,
                "actions": 0,
                "total": 0,
                "_last_ts": float(last_ts or 0),
            }
            sessions_map[rf_id] = cur
        elif last_ts and float(last_ts) > cur["_last_ts"]:
            cur["_last_ts"] = float(last_ts)
        cur[field] += int(cnt)
        cur["total"] += int(cnt)

    files: list[dict[str, Any]] = []

    with store._lock:
        conn = store._conn
        for table_alias, join_on, col_expr, field in (
            (
                "messages m",
                "JOIN frames f ON f.frame_id = m.root_frame_id",
                "m.created_at",
                "messages",
            ),
            (
                "frame_steps s",
                "JOIN frames f ON f.frame_id = s.frame_id",
                "s.created_at",
                "steps",
            ),
            (
                "action_groups g",
                "JOIN frames f ON f.frame_id = g.root_frame_id",
                "g.created_at",
                "actions",
            ),
        ):
            pred, pred_params = _day_range_pred(col_expr, start_ms, end_ms, start_s, end_s)
            sql = (
                f"SELECT COALESCE(f.root_frame_id, f.frame_id) AS rf, "
                f"rf_row.project_id, p.name, rf_row.name, rf_row.task_summary, rf_row.status, "
                f"COUNT(*) AS c, MAX({_norm_sec_expr(col_expr)}) AS last_ts "
                f"FROM {table_alias} "
                f"{join_on} "
                f"LEFT JOIN frames rf_row ON rf_row.frame_id = COALESCE(f.root_frame_id, f.frame_id) "
                f"LEFT JOIN projects p ON p.project_id = COALESCE(rf_row.project_id, f.project_id) "
                f"WHERE {pred}{pid_clause}{vis_clause} "
                f"GROUP BY rf"
            )
            for row in conn.execute(sql, [*pred_params, *pid_params, *vis_params]):
                merge_session(
                    rf_id=str(row[0] or ""),
                    pid=row[1],
                    proj_name=row[2],
                    sess_name=row[3],
                    task_summary=row[4],
                    status=row[5],
                    field=field,
                    cnt=int(row[6] or 0),
                    last_ts=row[7],
                )

        art_pred, art_pred_params = _day_range_pred(
            "a.created_at", start_ms, end_ms, start_s, end_s
        )
        art_sql = (
            f"SELECT a.artifact_id, a.filename, a.content_type, v.size_bytes, "
            f"a.latest_version_id, v.checksum, COALESCE(a.project_id, f.project_id) AS pid, "
            f"p.name, a.root_frame_id, a.priority, a.created_at, a.is_user_upload "
            f"FROM artifacts a "
            f"LEFT JOIN frames f ON f.frame_id = a.root_frame_id "
            f"LEFT JOIN artifact_versions v ON v.version_id = a.latest_version_id "
            f"LEFT JOIN projects p ON p.project_id = COALESCE(a.project_id, f.project_id) "
            f"WHERE {art_pred}{art_pid_clause}{art_vis_clause} "
            f"ORDER BY a.created_at DESC, a.artifact_id DESC "
            f"LIMIT ?"
        )
        for row in conn.execute(
            art_sql, [*art_pred_params, *pid_params, *art_vis_params, _DAY_LIST_LIMIT]
        ):
            files.append(
                {
                    "id": row[0],
                    "artifact_id": row[0],
                    "filename": row[1],
                    "content_type": row[2],
                    "size_bytes": row[3],
                    "version_id": row[4],
                    "checksum": row[5],
                    "project_id": row[6],
                    "project_name": row[7] or "",
                    "root_frame_id": row[8],
                    "priority": row[9] or 0,
                    "created_at": _iso_utc(row[10]),
                    "is_user_upload": bool(row[11] or 0),
                }
            )

    sessions = sorted(
        sessions_map.values(),
        key=lambda item: (-item["_last_ts"], -item["total"], item["root_frame_id"]),
    )[:_DAY_LIST_LIMIT]
    for item in sessions:
        last_ts = item.pop("_last_ts", 0)
        item["last_at"] = _iso_utc(last_ts)

    return {
        "ok": True,
        "date": day.isoformat(),
        "scope": scope_pid if scope_pid is not None else "all",
        "sessions": sessions,
        "files": files,
    }


def handle(
    handler: Any,
    method: str,
    rest: str,
    query: dict,
    cfg: Any,
    store: Any,
    runner: Any,
) -> bool:
    if method != "GET":
        return False
    vis_fn = getattr(handler, "_team_visibility_filter", None)
    visible_to = vis_fn() if callable(vis_fn) else None
    scope_pid = _normalize_scope(_first(query, "project_id"))

    if rest == "/heatmap":
        weeks = _parse_weeks(_first(query, "weeks"))
        handler._json(
            _heatmap_payload(
                store,
                scope_pid=scope_pid,
                weeks=weeks,
                visible_to=visible_to,
            ),
            200,
        )
        return True
    if rest == "/day":
        day = _parse_day(_first(query, "date"))
        handler._json(
            _day_payload(
                store,
                day=day,
                scope_pid=scope_pid,
                visible_to=visible_to,
            ),
            200,
        )
        return True
    return False
