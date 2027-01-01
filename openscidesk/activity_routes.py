"""Dashboard research-activity heatmap and day drill-down API routes (v1 schema)."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any

from openscidesk.osd.errors import OsdError

_DEFAULT_WEEKS = 52
_MIN_WEEKS = 12
_MAX_WEEKS = 53
_MAX_TOP_PROJECTS = 8
_DAY_LIST_LIMIT = 50


def _first(query: dict, key: str) -> str:
    values = query.get(key) or []
    return str(values[0]) if values else ""


def _parse_weeks(raw: str) -> int:
    if not raw.strip():
        return _DEFAULT_WEEKS
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise OsdError(400, "weeks must be an integer", "invalid_weeks") from exc
    return max(_MIN_WEEKS, min(_MAX_WEEKS, value))


def _normalize_scope(raw: str) -> str | None:
    clean = raw.strip()
    if not clean or clean in ("all", "__all__"):
        return None
    return clean


def _parse_day(raw: str) -> date:
    clean = raw.strip()
    if len(clean) != 10:
        raise OsdError(400, "date must be YYYY-MM-DD", "invalid_date")
    try:
        return datetime.strptime(clean, "%Y-%m-%d").date()
    except ValueError as exc:
        raise OsdError(400, "date must be YYYY-MM-DD", "invalid_date") from exc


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


def _local_day(ts_ms: int | float | None) -> str | None:
    if ts_ms is None:
        return None
    try:
        val = float(ts_ms)
        sec = val / 1000.0 if val >= 1_000_000_000_000 else val
        return datetime.fromtimestamp(sec).date().isoformat()
    except (ValueError, OSError, TypeError):
        return None


def _streak_stats(active_days_sorted: list[str], today: date) -> tuple[int, int]:
    if not active_days_sorted:
        return 0, 0
    parsed = [date.fromisoformat(d) for d in active_days_sorted]
    active_set = set(parsed)
    longest = 0
    run_len = 0
    prev: date | None = None
    for d in parsed:
        if prev is not None and (d - prev).days == 1:
            run_len += 1
        else:
            run_len = 1
        if run_len > longest:
            longest = run_len
        prev = d

    anchor = today if today in active_set else (today - timedelta(days=1))
    current = 0
    while anchor in active_set:
        current += 1
        anchor -= timedelta(days=1)
    return longest, current


def _raw_db(store: Any) -> Any:
    return getattr(store, "raw_store", store)


def _fetchall(store: Any, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> list[Any]:
    raw = _raw_db(store)
    if raw is None:
        return []
    fn = getattr(raw, "fetchall", None)
    if callable(fn):
        return list(fn(sql, tuple(params)))
    lock = getattr(raw, "_lock", None)
    conn = getattr(raw, "_conn", None)
    if conn is not None:
        if lock is not None:
            with lock:
                return list(conn.execute(sql, tuple(params)).fetchall())
        return list(conn.execute(sql, tuple(params)).fetchall())
    return []


def _heatmap_window_start_ms(weeks: int) -> int:
    start_day = date.today() - timedelta(days=max(1, weeks) * 7 + 2)
    return int(datetime(start_day.year, start_day.month, start_day.day).timestamp()) * 1000


def _heatmap_payload(
    store: Any,
    *,
    scope_pid: str | None,
    weeks: int,
) -> dict[str, Any]:
    days_map: dict[str, dict[str, int]] = {}
    proj_totals: dict[str, dict[str, Any]] = {}

    def bump_day(day_str: str | None, field: str, count: int) -> None:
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

    start_ms = _heatmap_window_start_ms(weeks)

    project_names: dict[str, str] = {}
    for row in _fetchall(store, "SELECT id, name FROM project WHERE archived_at IS NULL"):
        project_names[str(row[0])] = str(row[1] or row[0])

    # Sessions per project (top projects ranking)
    for row in _fetchall(
        store,
        """SELECT s.project_id, p.name, COUNT(*) AS c
           FROM session s
           JOIN project p ON p.id = s.project_id
           WHERE s.deleted_at IS NULL AND s.parent_id IS NULL AND p.archived_at IS NULL
           GROUP BY s.project_id""",
    ):
        bump_proj(str(row[0]), str(row[1] or row[0]), "sessions", int(row[2] or 0))

    # Messages & tool actions from `item`
    item_day_counts: dict[tuple[str, str], int] = Counter()
    item_proj_counts: dict[tuple[str, str], int] = Counter()
    for row in _fetchall(
        store,
        """SELECT s.project_id, i.kind, i.ts
           FROM item i
           JOIN session s ON s.id = i.session_id
           WHERE s.deleted_at IS NULL AND i.ts >= ?
             AND i.kind IN ('user_msg', 'assistant_msg', 'tool_call')""",
        (start_ms,),
    ):
        pid = str(row[0])
        kind = str(row[1])
        field = "actions" if kind == "tool_call" else "messages"
        item_proj_counts[(pid, field)] += 1
        if scope_pid is None or pid == scope_pid:
            day_str = _local_day(row[2])
            if day_str:
                item_day_counts[(day_str, field)] += 1

    for (day_str, field), cnt in item_day_counts.items():
        bump_day(day_str, field, cnt)
    for (pid, field), cnt in item_proj_counts.items():
        if pid in project_names:
            bump_proj(pid, project_names[pid], field, cnt)

    # Code steps from `run`
    run_day_counts: Counter[str] = Counter()
    run_proj_counts: Counter[str] = Counter()
    for row in _fetchall(
        store,
        "SELECT project_id, created_at FROM run WHERE created_at >= ?",
        (start_ms,),
    ):
        pid = str(row[0])
        run_proj_counts[pid] += 1
        if scope_pid is None or pid == scope_pid:
            day_str = _local_day(row[1])
            if day_str:
                run_day_counts[day_str] += 1

    for day_str, cnt in run_day_counts.items():
        bump_day(day_str, "steps", cnt)
    for pid, cnt in run_proj_counts.items():
        if pid in project_names:
            bump_proj(pid, project_names[pid], "steps", cnt)

    # Artifacts from `artifact`
    art_day_counts: Counter[str] = Counter()
    art_proj_counts: Counter[str] = Counter()
    for row in _fetchall(
        store,
        "SELECT project_id, created_at FROM artifact WHERE deleted_at IS NULL AND created_at >= ?",
        (start_ms,),
    ):
        pid = str(row[0])
        art_proj_counts[pid] += 1
        if scope_pid is None or pid == scope_pid:
            day_str = _local_day(row[1])
            if day_str:
                art_day_counts[day_str] += 1

    for day_str, cnt in art_day_counts.items():
        bump_day(day_str, "artifacts", cnt)
    for pid, cnt in art_proj_counts.items():
        if pid in project_names:
            bump_proj(pid, project_names[pid], "artifacts", cnt)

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


def _day_payload(
    store: Any,
    *,
    day: date,
    scope_pid: str | None,
) -> dict[str, Any]:
    day_start = datetime(day.year, day.month, day.day)
    day_end = day_start + timedelta(days=1)
    start_ms = int(day_start.timestamp()) * 1000
    end_ms = int(day_end.timestamp()) * 1000

    pid_clause = " AND s.project_id = ?" if scope_pid is not None else ""
    pid_params = [scope_pid] if scope_pid is not None else []

    sessions_map: dict[str, dict[str, Any]] = {}

    def merge_session(
        *,
        sid: str,
        pid: str | None,
        proj_name: str | None,
        sess_title: str | None,
        status: str | None,
        field: str,
        cnt: int,
        last_ts: float | None,
    ) -> None:
        if not sid or cnt <= 0:
            return
        cur = sessions_map.get(sid)
        if cur is None:
            cur = {
                "root_frame_id": sid,
                "project_id": pid or "",
                "project_name": proj_name or "",
                "session_name": sess_title or "",
                "status": status or "idle",
                "messages": 0,
                "steps": 0,
                "actions": 0,
                "total": 0,
                "_last_ts": float(last_ts or 0),
            }
            sessions_map[sid] = cur
        elif last_ts and float(last_ts) > cur["_last_ts"]:
            cur["_last_ts"] = float(last_ts)
        cur[field] += int(cnt)
        cur["total"] += int(cnt)

    # Messages & actions per session from `item`
    for row in _fetchall(
        store,
        f"""SELECT s.id, s.project_id, p.name, s.title,
                   (SELECT t.status FROM turn t WHERE t.session_id = s.id ORDER BY t.ordinal DESC LIMIT 1) AS st,
                   CASE WHEN i.kind = 'tool_call' THEN 'actions' ELSE 'messages' END AS fld,
                   COUNT(*) AS c,
                   MAX(i.ts) AS last_ts
            FROM item i
            JOIN session s ON s.id = i.session_id
            LEFT JOIN project p ON p.id = s.project_id
            WHERE s.deleted_at IS NULL
              AND i.ts >= ? AND i.ts < ?
              AND i.kind IN ('user_msg', 'assistant_msg', 'tool_call'){pid_clause}
            GROUP BY s.id, fld""",
        [start_ms, end_ms, *pid_params],
    ):
        merge_session(
            sid=str(row[0] or ""),
            pid=row[1],
            proj_name=row[2],
            sess_title=row[3],
            status=row[4],
            field=str(row[5]),
            cnt=int(row[6] or 0),
            last_ts=row[7],
        )

    # Code steps per session from `run`
    for row in _fetchall(
        store,
        f"""SELECT s.id, s.project_id, p.name, s.title,
                   (SELECT t.status FROM turn t WHERE t.session_id = s.id ORDER BY t.ordinal DESC LIMIT 1) AS st,
                   COUNT(*) AS c,
                   MAX(r.created_at) AS last_ts
            FROM run r
            JOIN session s ON s.id = r.session_id
            LEFT JOIN project p ON p.id = s.project_id
            WHERE s.deleted_at IS NULL
              AND r.created_at >= ? AND r.created_at < ?{pid_clause}
            GROUP BY s.id""",
        [start_ms, end_ms, *pid_params],
    ):
        merge_session(
            sid=str(row[0] or ""),
            pid=row[1],
            proj_name=row[2],
            sess_title=row[3],
            status=row[4],
            field="steps",
            cnt=int(row[5] or 0),
            last_ts=row[6],
        )

    # Files from `artifact` + latest `artifact_version` + `blob`
    art_pid_clause = " AND a.project_id = ?" if scope_pid is not None else ""
    files: list[dict[str, Any]] = []
    for row in _fetchall(
        store,
        f"""SELECT a.id, a.path, av.mime, b.size,
                   av.id AS version_id, av.sha256,
                   a.project_id, p.name, r.session_id,
                   a.pinned, a.created_at
            FROM artifact a
            LEFT JOIN artifact_version av ON av.artifact_id = a.id
              AND av.version_no = (
                SELECT MAX(version_no) FROM artifact_version WHERE artifact_id = a.id
              )
            LEFT JOIN blob b ON b.sha256 = av.sha256
            LEFT JOIN run r ON r.id = av.run_id
            LEFT JOIN project p ON p.id = a.project_id
            WHERE a.deleted_at IS NULL
              AND a.created_at >= ? AND a.created_at < ?{art_pid_clause}
            ORDER BY a.created_at DESC, a.id DESC
            LIMIT ?""",
        [start_ms, end_ms, *pid_params, _DAY_LIST_LIMIT],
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
                "priority": int(row[9] or 0),
                "created_at": _iso_utc(row[10]),
                "is_user_upload": False,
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
    del cfg, runner
    if method != "GET":
        return False
    scope_pid = _normalize_scope(_first(query, "project_id"))

    if rest in ("/", "/heatmap"):
        weeks = _parse_weeks(_first(query, "weeks"))
        handler._json(
            _heatmap_payload(
                store,
                scope_pid=scope_pid,
                weeks=weeks,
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
            ),
            200,
        )
        return True
    return False
