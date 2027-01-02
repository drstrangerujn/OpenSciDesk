"""openscidesk/api/review_util.py - review payload gathering and serialization helpers."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from openscidesk.api.http_util import row_dict
from openscidesk.api.security import ApiHttpError
from openscidesk.control.ledger import canonical_json, now_ms, sha256_bytes
from openscidesk.store import DbRow, StoreDB

MAX_PACKET_RUNS = 8
MAX_PACKET_TABLES = 6
MAX_PACKET_FIGURES = 6


def compute_badge(
    review_row: Mapping[str, Any],
    open_severities: Sequence[str],
    dismissed_count: int = 0,
) -> tuple[Literal["checks_passed", "needs_attention", "not_checked"], str]:
    if any(s != "advisory" for s in open_severities):
        return "needs_attention", "See the open findings."
    note = f" Dismissed by you: {dismissed_count}." if dismissed_count else ""
    llm_status = str(review_row["llm_status"])
    if llm_status == "done":
        return (
            "checks_passed",
            f"Number, citation and method checks found no open problem.{note} This does not prove the conclusion.",
        )
    msgs = {
        "off": "Number checks passed. Model review is off.",
        "running": "Model review is running.",
        "timeout": "Number checks passed. Model review timed out.",
        "error": "Number checks passed. Model review failed.",
    }
    return "not_checked", msgs.get(llm_status, "Not checked.") + note


def serialize_review_row(row: DbRow, f_rows: Sequence[DbRow]) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    open_sevs: list[str] = []
    dismissed = 0
    for fr in f_rows:
        fd = row_dict(fr)
        fd["evidence"] = json.loads(fr["evidence"])
        findings.append(fd)
        if fr["status"] == "open":
            open_sevs.append(str(fr["severity"]))
        elif fr["status"] == "dismissed":
            dismissed += 1
    badge_code, badge_note = compute_badge(row, open_sevs, dismissed)
    out = row_dict(row)
    out["gates"] = json.loads(row["gates"])
    out["dropped"] = json.loads(row["dropped"])
    out["findings"] = findings
    out["badge"] = badge_code
    out["badge_note"] = badge_note
    return out


def serialize_review(store: StoreDB, rid: str) -> dict[str, Any]:
    row = store.fetchone("SELECT * FROM review WHERE id = ?", (rid,))
    if row is None:
        raise ApiHttpError(404, "not_found", f"Review {rid!r} not found.")
    f_rows = store.fetchall(
        "SELECT * FROM finding WHERE review_id = ? ORDER BY severity ASC, rule ASC",
        (rid,),
    )
    return serialize_review_row(row, f_rows)


def gather_review_payload(
    store: StoreDB,
    *,
    sid: str,
    pid: str,
    subject_text: str,
    subject_item_id: int | None,
    subject_av_id: str | None,
    turn_id: str | None,
    subject_bindings: Sequence[Mapping[str, Any]] = (),
    include_stage2_context: bool = True,
    include_known_dismissed: bool = False,
    include_subject_sha: bool = False,
) -> tuple[dict[str, Any], str]:
    """Build Stage 1 (& optionally Stage 2) review payload with subject-turn & newest-first ordering."""
    # N-P1-8: newest runs first, prioritizing subject turn's runs FIRST (up to 8 in packet).
    all_runs = store.fetchall(
        """SELECT id, turn_id, status, lang, code_sha256, output_sha256, result_digest, ledger_no
           FROM run WHERE session_id = ? ORDER BY ledger_no DESC""",
        (sid,),
    )
    any_ok_run = any(r["status"] == "ok" for r in all_runs)
    subject_runs = [
        r for r in all_runs if turn_id is not None and r["turn_id"] == turn_id
    ]
    other_runs = [
        r for r in all_runs if turn_id is None or r["turn_id"] != turn_id
    ]
    ordered_runs = subject_runs + other_runs

    blob_texts: dict[str, str] = {}

    def _fetch_blob_texts(shas: Sequence[str]) -> None:
        needed = list(dict.fromkeys(s for s in shas if s and s not in blob_texts))
        if not needed:
            return
        rows_by_sha: dict[str, DbRow] = {}
        for i in range(0, len(needed), 500):
            chunk = needed[i : i + 500]
            placeholders = ",".join("?" for _ in chunk)
            for brow in store.fetchall(
                f"SELECT sha256, size, inline FROM blob WHERE sha256 IN ({placeholders})",
                tuple(chunk),
            ):
                rows_by_sha[str(brow["sha256"])] = brow
        for sha in needed:
            brow = rows_by_sha.get(sha)
            if brow is None:
                raise KeyError(f"blob not found: {sha}")
            blob_texts[sha] = store.get_blob_from_row(sha, brow, verify=True).decode(
                "utf-8", "replace"
            )

    run_shas: list[str] = []
    for idx, r in enumerate(ordered_runs):
        want_out = bool(r["output_sha256"]) and (
            r["status"] == "ok" or (include_stage2_context and idx < MAX_PACKET_RUNS)
        )
        if want_out:
            run_shas.append(str(r["output_sha256"]))
        if include_stage2_context and idx < MAX_PACKET_RUNS:
            run_shas.append(str(r["code_sha256"]))
    _fetch_blob_texts(run_shas)

    source_texts: list[str] = []
    run_blocks: list[dict[str, Any]] = []
    for idx, r in enumerate(ordered_runs):
        want_out = bool(r["output_sha256"]) and (
            r["status"] == "ok" or (include_stage2_context and idx < MAX_PACKET_RUNS)
        )
        out_txt = blob_texts[str(r["output_sha256"])] if want_out else ""
        if r["status"] == "ok" and out_txt:
            source_texts.append(out_txt)
        if include_stage2_context and idx < MAX_PACKET_RUNS:
            code_txt = blob_texts[str(r["code_sha256"])]
            run_blocks.append(
                {
                    "run_id": str(r["id"]),
                    "status": str(r["status"]),
                    "lang": str(r["lang"]),
                    "code": code_txt,
                    "output": out_txt,
                }
            )

    # P2-13: include user_msg texts and ok tool_result texts in source_texts (never kind='code').
    item_src_rows = store.fetchall(
        """SELECT kind, text, data FROM item
           WHERE session_id = ? AND kind IN ('user_msg', 'tool_result')
           ORDER BY seq DESC""",
        (sid,),
    )
    for ir in item_src_rows:
        if ir["kind"] == "user_msg":
            if ir["text"]:
                source_texts.append(str(ir["text"]))
        elif ir["kind"] == "tool_result":
            try:
                tdata = json.loads(ir["data"])
            except Exception:
                tdata = {}
            if tdata.get("status") == "ok":
                preview = str(tdata.get("preview") or "")
                if preview:
                    source_texts.append(preview)
                if ir["text"]:
                    source_texts.append(str(ir["text"]))

    # N-P1-8: order reported values subject-turn first, then newest (rv.id DESC).
    rv_rows = store.fetchall(
        """SELECT rv.id, rv.run_id, rv.name, rv.raw, rv.value, rv.n,
                  r.status AS run_status, r.turn_id AS run_turn_id
           FROM reported_value rv
           JOIN run r ON r.id = rv.run_id
           WHERE r.session_id = ?
           ORDER BY rv.id DESC""",
        (sid,),
    )
    newest_id: dict[str, int] = {}
    for rv in rv_rows:
        name = str(rv["name"])
        if name not in newest_id:
            newest_id[name] = int(rv["id"])

    rv_ordered = sorted(
        rv_rows,
        key=lambda rv: (
            0 if (turn_id is not None and rv["run_turn_id"] == turn_id) else 1,
            -int(rv["id"]),
        ),
    )
    reported_list = [
        {
            "id": int(rv["id"]),
            "run_id": str(rv["run_id"]),
            "name": str(rv["name"]),
            "raw": str(rv["raw"]),
            "value": rv["value"],
            "n": rv["n"],
            "run_status": str(rv["run_status"]),
            "latest": newest_id[str(rv["name"])] == int(rv["id"]),
        }
        for rv in rv_ordered
    ]

    tables: list[dict[str, Any]] = []
    figures: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    req_item = None
    known_dismissed: list[str] = []
    subject_sha = ""
    if include_stage2_context:
        # N-P1-8: order tables & figures subject-turn first, then newest artifact_version first.
        art_rows = store.fetchall(
            """SELECT a.id, a.path, a.kind, a.title, av.id AS version_id,
                      av.sha256, av.meta, av.created_at AS av_created_at,
                      r.turn_id AS run_turn_id
               FROM artifact a
               JOIN artifact_version av ON av.artifact_id = a.id
               LEFT JOIN run r ON r.id = av.run_id
               WHERE a.project_id = ? AND a.deleted_at IS NULL
                 AND av.version_no = (SELECT MAX(version_no) FROM artifact_version WHERE artifact_id = a.id)
               ORDER BY av.created_at DESC, a.path ASC""",
            (pid,),
        )
        art_ordered = sorted(
            art_rows,
            key=lambda ar: (
                0 if (turn_id is not None and ar["run_turn_id"] == turn_id) else 1,
                -int(ar["av_created_at"]),
                str(ar["path"]),
            ),
        )
        selected_tables: list[DbRow] = []
        selected_figures: list[DbRow] = []
        for ar in art_ordered:
            if (
                len(selected_tables) >= MAX_PACKET_TABLES
                and len(selected_figures) >= MAX_PACKET_FIGURES
            ):
                break
            if ar["kind"] == "table" and len(selected_tables) < MAX_PACKET_TABLES:
                selected_tables.append(ar)
            elif ar["kind"] == "figure" and len(selected_figures) < MAX_PACKET_FIGURES:
                selected_figures.append(ar)

        _fetch_blob_texts([str(ar["sha256"]) for ar in selected_tables])
        for ar in selected_tables:
            meta = json.loads(ar["meta"]) if ar["meta"] else {}
            tables.append(
                {
                    "artifact_version_id": str(ar["version_id"]),
                    "artifact_id": str(ar["id"]),
                    "path": str(ar["path"]),
                    "rows": int(meta.get("rows", 0)),
                    "cols": int(meta.get("cols", 0)),
                    "snippet": blob_texts[str(ar["sha256"])][:1500],
                }
            )
        for ar in selected_figures:
            meta = json.loads(ar["meta"]) if ar["meta"] else {}
            figures.append(
                {
                    "artifact_version_id": str(ar["version_id"]),
                    "artifact_id": str(ar["id"]),
                    "path": str(ar["path"]),
                    "metadata_text": json.dumps(
                        {"title": ar["title"], **meta}, ensure_ascii=False
                    ),
                }
            )

        sources = [
            {
                "key": f"rv:{rv['name']}",
                "snippet": f"{rv['name']} = {rv['raw']} (run {rv['run_id']}, n={rv['n']})",
            }
            for rv in reported_list
            if rv["latest"]
        ]
        if turn_id is not None:
            urow = store.fetchone(
                "SELECT id, text FROM item WHERE session_id = ? AND turn_id = ? AND kind = 'user_msg' ORDER BY seq ASC LIMIT 1",
                (sid, turn_id),
            )
            if urow is not None and urow["text"]:
                req_item = {"item_id": int(urow["id"]), "text": str(urow["text"])}

    if include_stage2_context or include_known_dismissed:
        dismissed_rows = store.fetchall(
            """SELECT DISTINCT f.fingerprint FROM finding f
               JOIN review rev ON rev.id = f.review_id
               WHERE rev.session_id = ? AND f.status = 'dismissed'""",
            (sid,),
        )
        known_dismissed = [str(r["fingerprint"]) for r in dismissed_rows]
    if include_stage2_context or include_subject_sha:
        subject_sha = sha256_bytes(
            canonical_json(
                {
                    "text": subject_text,
                    "runs": [str(r["result_digest"] or r["id"]) for r in ordered_runs],
                    "artifact_version_id": subject_av_id,
                }
            )
        )
    payload = {
        "session_id": sid,
        "project_id": pid,
        "text": subject_text,
        "now_ms": now_ms(),
        "reported": reported_list,
        "source_texts": source_texts,
        "any_ok_run": any_ok_run,
        "subject_item_id": subject_item_id,
        "subject_artifact_version_id": subject_av_id,
        "request_item": req_item,
        "runs": run_blocks,
        "tables": tables,
        "figures": figures,
        "sources": sources,
        "bindings": [dict(b) for b in subject_bindings],
        "known_dismissed": known_dismissed,
    }
    return payload, subject_sha
