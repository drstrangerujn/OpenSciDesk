"""openscidesk/api/routes/reviews.py - Stage 1/2 review routes, single-IN findings, repair turns."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any, Literal

from starlette.requests import Request
from starlette.responses import Response

from openscidesk.api.bodies import FindingPatchBody, ReviewStart
from openscidesk.api.http_util import (
    decode_body,
    ensure_session_writable,
    get_ctx,
    get_session_or_404,
    row_dict,
)
from openscidesk.api.review_util import (
    compute_badge,
    gather_review_payload,
    serialize_review,
    serialize_review_row,
)
from openscidesk.api.routes.turns import launch_turn
from openscidesk.api.security import ApiHttpError, conflict_error, json_response
from openscidesk.control.events import ReviewDone
from openscidesk.control.ledger import append_item, canonical_json, now_ms, sha256_text
from openscidesk.control.turns import TurnBudget
from openscidesk.store import DbRow


async def create_review(request: Request) -> Response:
    ctx = get_ctx(request)
    if ctx.stage1_reviewer is None:
        raise ApiHttpError(
            503, "reviewer_unavailable", "Stage 1 reviewer is not configured."
        )
    sid = request.path_params["sid"]
    sess = get_session_or_404(ctx.store, sid)
    body: ReviewStart = await decode_body(request, ReviewStart, allow_empty=True)
    if body.turn_id is not None and body.artifact_version_id is not None:
        raise ApiHttpError(
            422,
            "validation_error",
            "Specify at most one of turn_id or artifact_version_id.",
        )

    subject_item_id: int | None = None
    subject_av_id: str | None = None
    subject_bindings: list[dict[str, Any]] = []
    turn_id = body.turn_id
    if body.artifact_version_id is not None:
        av = ctx.store.fetchone(
            "SELECT av.*, a.project_id FROM artifact_version av JOIN artifact a ON a.id = av.artifact_id WHERE av.id = ?",
            (body.artifact_version_id,),
        )
        # P2-11: reject cross-project artifacts with 404.
        if av is None or str(av["project_id"]) != str(sess["project_id"]):
            raise ApiHttpError(
                404,
                "not_found",
                f"Artifact version {body.artifact_version_id!r} not found.",
            )
        subject_av_id = str(av["id"])
        subject_text = ctx.store.get_blob(av["sha256"]).decode("utf-8", "replace")
    else:
        if body.turn_id is not None:
            item_row = ctx.store.fetchone(
                "SELECT id, text, turn_id, kind, data FROM item WHERE session_id = ? AND turn_id = ? AND kind = 'assistant_msg' ORDER BY seq DESC LIMIT 1",
                (sid, body.turn_id),
            ) or ctx.store.fetchone(
                "SELECT id, text, turn_id, kind, data FROM item WHERE session_id = ? AND turn_id = ? ORDER BY seq DESC LIMIT 1",
                (sid, body.turn_id),
            )
        else:
            item_row = ctx.store.fetchone(
                "SELECT id, text, turn_id, kind, data FROM item WHERE session_id = ? AND kind = 'assistant_msg' ORDER BY seq DESC LIMIT 1",
                (sid,),
            ) or ctx.store.fetchone(
                "SELECT id, text, turn_id, kind, data FROM item WHERE session_id = ? ORDER BY seq DESC LIMIT 1",
                (sid,),
            )
        if item_row is None:
            raise ApiHttpError(
                422, "validation_error", "No reviewable item found in session."
            )
        subject_item_id = int(item_row["id"])
        subject_text = str(item_row["text"] or "")
        turn_id = item_row["turn_id"]
        if item_row["kind"] == "assistant_msg" and item_row["data"]:
            try:
                parsed_data = json.loads(item_row["data"])
                raw_b = parsed_data.get("bindings")
                if isinstance(raw_b, list):
                    subject_bindings = [b for b in raw_b if isinstance(b, dict)]
            except Exception:
                pass

    run_stage2 = False
    if ctx.stage2_reviewer is not None:
        prow = ctx.store.fetchone(
            "SELECT data_class FROM project WHERE id = ?", (sess["project_id"],)
        )
        restricted = prow is not None and str(prow["data_class"]) == "restricted"
        s2_local_ok = (
            ctx.is_model_local(ctx.reviewer_model or ctx.default_model)
            if ctx.is_model_local is not None
            else False
        )
        run_stage2 = not restricted or s2_local_ok

    stage1_payload, subject_sha = gather_review_payload(
        ctx.store,
        sid=sid,
        pid=str(sess["project_id"]),
        subject_text=subject_text,
        subject_item_id=subject_item_id,
        subject_av_id=subject_av_id,
        turn_id=turn_id,
        subject_bindings=subject_bindings,
        include_stage2_context=run_stage2,
        include_known_dismissed=True,
        include_subject_sha=True,
    )
    known_dismissed = set(stage1_payload.get("known_dismissed", ()))
    stage1_out = await asyncio.to_thread(ctx.stage1_reviewer, stage1_payload)
    raw_gate_failures = list(stage1_out.get("failures", ()))
    # P2-12: apply known_dismissed fingerprint filtering to Stage 1 gate findings too.
    gate_failures: list[dict[str, Any]] = []
    dismissed_gate_drops: list[str] = []
    for gf in raw_gate_failures:
        rule = str(gf.get("rule") or gf.get("gate") or "check")
        quote = str(gf.get("quote") or subject_text[:80] or "<subject>").strip() or "<subject>"
        fp = str(gf.get("fingerprint") or sha256_text(f"gate|{rule}|{quote}")[:16])
        if fp in known_dismissed:
            dismissed_gate_drops.append("dismissed")
            continue
        gate_failures.append(gf)
    gate_status: Literal["pass", "fail"] = (
        "fail"
        if gate_failures
        or (not raw_gate_failures and stage1_out.get("gate_status") == "fail")
        else "pass"
    )

    llm_status: Literal["running", "done", "timeout", "error", "off"] = "off"
    model_name: str | None = None
    model_findings: list[dict[str, Any]] = []
    dropped: list[str] = list(dismissed_gate_drops)
    latency_ms = int(round(float(stage1_out.get("elapsed_ms", 0.0))))
    cost_uusd = 0

    if run_stage2 and ctx.stage2_reviewer is not None:
        t_s2 = time.perf_counter()
        try:
            s2_out = await ctx.stage2_reviewer(
                {**stage1_payload, "stage1": stage1_out, "subject_sha256": subject_sha}
            )
            llm_status = s2_out.get("llm_status", "done")
            model_name = s2_out.get("model")
            model_findings = list(s2_out.get("findings", ()))
            dropped.extend(str(d) for d in s2_out.get("dropped", ()))
            latency_ms = int(
                s2_out.get("latency_ms", int((time.perf_counter() - t_s2) * 1000))
            )
            cost_uusd = max(0, int(s2_out.get("cost_uusd", 0)))
        except (TimeoutError, asyncio.TimeoutError):
            llm_status = "timeout"
            latency_ms = int((time.perf_counter() - t_s2) * 1000)
        except Exception:
            llm_status = "error"
            latency_ms = int((time.perf_counter() - t_s2) * 1000)

    rid = f"rv_{uuid.uuid4().hex[:12]}"
    stamp = now_ms()
    gates_summary = [
        {
            "gate": str(f.get("gate") or f.get("rule") or "gate"),
            "severity": str(f.get("severity") or "major_methodological"),
            "quote": str(f.get("quote") or subject_text[:80] or "<subject>").strip()
            or "<subject>",
        }
        for f in gate_failures
    ]

    with ctx.store.tx() as db:
        db.execute(
            """INSERT INTO review
               (id, session_id, turn_id, subject_sha256, cause, attempt, gate_status,
                gates, llm_status, model, latency_ms, cost_uusd, dropped, created_at)
               VALUES (?, ?, ?, ?, 'click', 0, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                rid, sid, turn_id, subject_sha, gate_status,
                canonical_json(gates_summary).decode("utf-8"), llm_status, model_name,
                latency_ms, cost_uusd, canonical_json(dropped).decode("utf-8"), stamp,
            ),
        )
        seen_fps: set[str] = set()
        open_sevs: list[str] = []
        inserted_findings: list[dict[str, Any]] = []

        def _insert_finding(source: Literal["gate", "model"], raw_f: dict[str, Any]) -> None:
            rule = str(raw_f.get("rule") or raw_f.get("gate") or "check")
            sev = str(raw_f.get("severity") or "major_methodological")
            if sev not in ("blocker", "major_methodological", "advisory"):
                sev = "major_methodological"
            quote = str(raw_f.get("quote") or subject_text[:80] or "<subject>").strip() or "<subject>"
            fp = str(raw_f.get("fingerprint") or sha256_text(f"{source}|{rule}|{quote}")[:16])
            if fp in seen_fps or fp in known_dismissed:
                return
            seen_fps.add(fp)
            fid = f"f_{uuid.uuid4().hex[:12]}"
            item_id_val = subject_item_id if subject_av_id is None else None
            ev_json = canonical_json(list(raw_f.get("evidence", ()))).decode("utf-8")
            problem = str(raw_f.get("problem") or "Check failed.")
            fix = str(raw_f.get("fix") or "")
            db.execute(
                """INSERT INTO finding
                   (id, review_id, source, rule, severity, item_id, run_id,
                    artifact_version_id, quote, evidence, problem, fix, fingerprint, status)
                   VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, 'open')""",
                (
                    fid, rid, source, rule, sev,
                    item_id_val, subject_av_id,
                    quote, ev_json, problem, fix, fp,
                ),
            )
            inserted_findings.append(
                {
                    "id": fid,
                    "review_id": rid,
                    "source": source,
                    "rule": rule,
                    "severity": sev,
                    "item_id": item_id_val,
                    "run_id": None,
                    "artifact_version_id": subject_av_id,
                    "quote": quote,
                    "evidence": ev_json,
                    "problem": problem,
                    "fix": fix,
                    "fingerprint": fp,
                    "status": "open",
                }
            )
            open_sevs.append(sev)

        for gf in gate_failures:
            _insert_finding("gate", gf)
        for mf in model_findings:
            _insert_finding("model", mf)

        rev_row = db.execute("SELECT * FROM review WHERE id = ?", (rid,)).fetchone()
        badge_code, _ = compute_badge(rev_row, open_sevs, 0)
        if int(sess["readonly"]) == 0:
            append_item(
                db, sid, "reviewer",
                ReviewDone(
                    review_id=rid,
                    subject_sha256=subject_sha,
                    badge=badge_code,
                    open_findings=len(open_sevs),
                ),
                turn_id=turn_id, ts=stamp,
            )

    ctx.ws_hub.notify(sid)
    inserted_findings.sort(key=lambda r: (str(r["severity"]), str(r["rule"])))
    return json_response(serialize_review_row(rev_row, inserted_findings), status_code=201)


async def list_session_reviews(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    get_session_or_404(ctx.store, sid)
    rev_rows = ctx.store.fetchall(
        "SELECT * FROM review WHERE session_id = ? ORDER BY created_at DESC", (sid,)
    )
    if not rev_rows:
        return json_response({"items": [], "next": None})
    rids = [str(r["id"]) for r in rev_rows]
    placeholders = ",".join("?" for _ in rids)
    finding_rows = ctx.store.fetchall(
        f"SELECT * FROM finding WHERE review_id IN ({placeholders}) ORDER BY severity ASC, rule ASC",
        tuple(rids),
    )
    by_rev: dict[str, list[DbRow]] = {rid: [] for rid in rids}
    for fr in finding_rows:
        by_rev[str(fr["review_id"])].append(fr)
    items = [serialize_review_row(r, by_rev[str(r["id"])]) for r in rev_rows]
    return json_response({"items": items, "next": None})


async def get_review(request: Request) -> Response:
    ctx = get_ctx(request)
    return json_response(serialize_review(ctx.store, request.path_params["rid"]))


async def fix_review(request: Request) -> Response:
    ctx = get_ctx(request)
    rid = request.path_params["rid"]
    row = ctx.store.fetchone("SELECT * FROM review WHERE id = ?", (rid,))
    if row is None:
        raise ApiHttpError(404, "not_found", f"Review {rid!r} not found.")
    attempt = int(row["attempt"])
    if attempt >= 2:
        raise conflict_error(
            "fix_limit",
            "Maximum review auto-fix attempts (2) already reached.",
            detail={"attempt": attempt},
        )
    open_hard = ctx.store.fetchall(
        "SELECT * FROM finding WHERE review_id = ? AND status = 'open' AND severity IN ('blocker', 'major_methodological')",
        (rid,),
    )
    if not open_hard:
        raise conflict_error("fix_limit", "No open blocker or major findings to fix.")

    sid = str(row["session_id"])
    sess = get_session_or_404(ctx.store, sid)
    ensure_session_writable(sess)

    bullet_lines = [
        f"- [{f['rule']}/{f['severity']}] Quote: {f['quote']} | Problem: {f['problem']} | Fix: {f['fix']}"
        for f in open_hard
    ]
    fix_prompt = (
        f"[Review repair attempt {attempt + 1}/2 for review {rid}]\n"
        "Address each open blocker/major finding below with verified runs and osd.report():\n"
        + "\n".join(bullet_lines)
    )
    turn_out = await launch_turn(
        ctx,
        session_id=sid,
        prompt=fix_prompt,
        origin="review_fix",
        budget=TurnBudget(max_tokens=200_000, max_active_ms=5 * 60_000),
    )
    with ctx.store.tx() as db:
        db.execute("UPDATE review SET attempt = ? WHERE id = ?", (attempt + 1, rid))
    return json_response(
        {
            "review_id": rid,
            "attempt": attempt + 1,
            "findings_targeted": len(open_hard),
            "turn_id": turn_out["id"],
            "turn_status": turn_out["status"],
        },
        status_code=202,
    )


async def patch_finding(request: Request) -> Response:
    ctx = get_ctx(request)
    fid = request.path_params["fid"]
    row = ctx.store.fetchone("SELECT * FROM finding WHERE id = ?", (fid,))
    if row is None:
        raise ApiHttpError(404, "not_found", f"Finding {fid!r} not found.")
    body: FindingPatchBody = await decode_body(request, FindingPatchBody)
    with ctx.store.tx() as db:
        db.execute("UPDATE finding SET status = ? WHERE id = ?", (body.status, fid))
        updated = db.execute("SELECT * FROM finding WHERE id = ?", (fid,)).fetchone()
    out = row_dict(updated)
    out["evidence"] = json.loads(updated["evidence"])
    return json_response(out)
