"""Regression tests for OpenSciDesk v0.6.3 review engine fixes (O8 P0-1, P1-1..P1-13)."""

from __future__ import annotations

import json
import re
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s.store import Store
from openscidesk.dual_slot.profiles import ModelProfile, ModelSlotConfig
from openscidesk.review import deterministic_gates, routes as review_routes
from openscidesk.review.async_review import AsyncReviewCoordinator
from openscidesk.review.convergence import ConvergenceTracker
from openscidesk.review.deterministic_gates import (
    _ARRAY_SLICE,
    blocks_review,
    run_deterministic_gates,
)
from openscidesk.review.fast_auditor import (
    _PROBES,
    _parse_verdict,
    gate_view_for_reviewer,
    run_fast_audit,
)
from openscidesk.review.tier_policy import ReviewTierDecision, classify_review_tier
from openscidesk.review.turn_loop import (
    build_candidate_diff,
    build_conversation_context,
    run_converging_turn_review,
)


def _author() -> ModelProfile:
    return ModelProfile(
        id="author",
        provider="openai",
        base_url="http://127.0.0.1:0",
        model="author-model",
        api_key="test",
    )


def _reviewer() -> ModelProfile:
    return ModelProfile(
        id="reviewer",
        provider="openai",
        base_url="http://127.0.0.1:0",
        model="reviewer-model",
        is_fast_tier=True,
        api_key="test",
    )


def _write_minimal_docx(path: Path, paragraphs: list[str]) -> None:
    body = "".join(
        f'<w:p><w:r><w:t>{text}</w:t></w:r></w:p>' for text in paragraphs
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", xml)


def _write_minimal_xlsx(path: Path, sheets: dict[str, list[list[str]]]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        sheet_tags = []
        rel_tags = []
        for idx, (name, rows) in enumerate(sheets.items(), start=1):
            sheet_tags.append(f'<sheet name="{name}" sheetId="{idx}" r:id="rId{idx}"/>')
            rel_tags.append(
                f'<Relationship Id="rId{idx}" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                f'Target="worksheets/sheet{idx}.xml"/>'
            )
            row_xml = []
            for r_idx, row in enumerate(rows, start=1):
                cells_xml = []
                for c_idx, val in enumerate(row):
                    col = chr(ord("A") + (c_idx % 26))
                    cells_xml.append(
                        f'<c r="{col}{r_idx}" t="inlineStr"><is><t>{val}</t></is></c>'
                    )
                row_xml.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')
            zf.writestr(
                f"xl/worksheets/sheet{idx}.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(row_xml)}</sheetData></worksheet>',
            )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(sheet_tags)}</sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{"".join(rel_tags)}</Relationships>',
        )


def _write_minimal_pptx(path: Path, slides: list[list[str]]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for idx, lines in enumerate(slides, start=1):
            paras = "".join(
                f"<a:p><a:r><a:t>{line}</a:t></a:r></a:p>" for line in lines
            )
            zf.writestr(
                f"ppt/slides/slide{idx}.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                f"<p:cSld><p:spTree><p:sp><p:txBody>{paras}</p:txBody></p:sp></p:spTree></p:cSld>"
                "</p:sld>",
            )


class _DummyHandler:
    def __init__(self, body: dict):
        self._payload = body
        self.status = None
        self.response = None
        self._team_identity = None

    def _body(self) -> dict:
        return self._payload

    def _json(self, payload: dict, status: int) -> None:
        self.response = payload
        self.status = status


# ---------------------------------------------------------------------- P0-1


def test_p0_1_array_slice_regex_is_linear_on_sparse_bracket_rows():
    for empty_cells in (26, 1000, 5000):
        payload = "[Gene" + ", " * empty_cells + " 5.2]"
        start = time.monotonic()
        receipt = run_deterministic_gates(payload)
        elapsed = time.monotonic() - start
        assert elapsed < 0.2, f"ReDoS regression for {empty_cells} cells: {elapsed:.3f}s"
        assert receipt["tokens_used"] == 0

    # Preserves normal array slice / type-hint masking behavior.
    for sample in ("[0]", "[str]", "[:5]", "[a, b]", "[a, , b]", "[x:y]"):
        assert _ARRAY_SLICE.fullmatch(sample) is not None
    assert _ARRAY_SLICE.fullmatch("[Gene, , 5.2]") is None

    # Equivalent on mixed short inputs against legacy semantics (small n avoids blowup).
    legacy = re.compile(r"\[\s*(?:\d+|:\s*\d*|[A-Za-z_]\w*(?:\s*[,:]\s*[A-Za-z0-9_]*)*)\s*\]")
    cases = ["[a, b, c]", "[0]", "[:10]", "[a: ]", "[a, , ]", "[a, 5.2]", "[foo_1, bar_2]"]
    for text in cases:
        assert bool(_ARRAY_SLICE.fullmatch(text)) == bool(legacy.fullmatch(text))


# ---------------------------------------------------------------------- P1-1


def test_p1_1_failed_verdict_without_actionable_is_never_verified():
    tracker = ConvergenceTracker(max_rounds=2)
    decision = tracker.evaluate(
        round_index=0,
        verdict="fail",
        actionable=[],
        needs_user_input=[],
        l0_passed=True,
    )
    assert decision.should_continue is False
    assert decision.stop_reason == "review_failed"

    # Also verify turn_loop honors this and does NOT emit verified.
    def fail_reviewer(_profile, _messages, **_kw):
        return {
            "content": json.dumps(
                {
                    "verdict": "fail",
                    "findings": [
                        {
                            "severity": "low",
                            "category": "minor_note",
                            "claim_ref": "c1",
                            "evidence": "Minor wording note.",
                            "suggested_fix": "Clarify.",
                            "anchor": {"kind": "markdown_line", "target": "candidate", "index": 1},
                        }
                    ],
                }
            ),
            "usage": {"output_tokens": 30},
        }

    store = Store(Path(":memory:"))
    try:
        res = run_converging_turn_review(
            cfg=SimpleNamespace(data_dir=None),
            store=store,
            root_frame_id="s-p1-1",
            turn_id="t1",
            user_request="Summarize statistical results (n=20).",
            language="en",
            workspace=None,
            get_candidate=lambda: ("Observed mean=1.5 (n=20).", [], 0),
            run_repair_round=lambda *_a: {"ok": False, "stop_reason": "unexpected"},
            emit=lambda _e: None,
            cancel_check=lambda: False,
            author_tokens_fn=lambda: 2048,
            reviewer_fn=fail_reviewer,
        )
        assert res["status"] == "completed_with_issues"
        assert res["stop_reason"] == "review_failed"
        assert res["reviewed_candidate_sha256"] is None
    finally:
        store.close()


# ---------------------------------------------------------------------- P1-2


def test_p1_2_scientific_style_does_not_block_l2_and_diff_requires_baseline(tmp_path):
    # Soft style violation alone does not suppress L2 review.
    style_receipt = run_deterministic_gates("We delve into the cohort (n=25).")
    assert style_receipt["passed"] is False
    assert {f["category"] for f in style_receipt["findings"]} == {"scientific_style"}
    assert blocks_review(style_receipt) is False

    # Hard L0 defect (nonexistent citation) still blocks L2 before repair...
    store = Store(tmp_path / "p1_2.db")
    try:
        ModelSlotConfig(
            author_profile_id="author",
            reviewer_profile_id="reviewer",
            review_mode="auto_fix",
            max_repair_rounds=3,
        ).save(store)
        long_body = "\n".join(
            f"Section {i}: Observed value {i}.5 in cohort (n=50) with detailed QC notes."
            for i in range(1, 30)
        )
        state = {"text": f"{long_body}\nSee doi:10.9999/fake-does-not-exist."}
        scopes_seen: list[str] = []

        def fake_resolver(_kind, _ident):
            return {"exists": False}

        orig_gates = deterministic_gates.run_deterministic_gates

        def patched_gates(*a, **kw):
            kw.setdefault("citation_resolver", fake_resolver)
            return orig_gates(*a, **kw)

        from openscidesk.review import turn_loop as tl_mod

        old_run_gates = tl_mod.run_deterministic_gates
        tl_mod.run_deterministic_gates = patched_gates
        try:
            def reviewer(_profile, messages, **_kw):
                payload = json.loads(messages[1]["content"])
                scopes_seen.append("diff" if "prior_open_findings" in payload else "baseline")
                assert "candidate_text" in payload
                return {
                    "content": json.dumps({"verdict": "pass", "findings": []}),
                    "usage": {"output_tokens": 20},
                }

            def repair(_round, _max, _prompt, _findings):
                state["text"] = f"{long_body}\nRemoved unverified citation."
                return {"ok": True}

            res = run_converging_turn_review(
                cfg=SimpleNamespace(data_dir=None),
                store=store,
                root_frame_id="s-p1-2",
                turn_id="t1",
                user_request="Audit the long statistical summary.",
                language="en",
                workspace=None,
                get_candidate=lambda: (state["text"], [], 0),
                run_repair_round=repair,
                emit=lambda _e: None,
                cancel_check=lambda: False,
                author_tokens_fn=lambda: 4000,
                reviewer_fn=reviewer,
            )
            # ...and after repair, Round 2 MUST run full baseline L2 (not diff mode).
            assert scopes_seen == ["baseline"]
            assert res["status"] == "verified"
        finally:
            tl_mod.run_deterministic_gates = old_run_gates
    finally:
        store.close()


# ---------------------------------------------------------------------- P1-3


def test_p1_3_reviewer_unavailable_mid_loop_preserves_open_findings(tmp_path):
    store = Store(tmp_path / "p1_3.db")
    try:
        ModelSlotConfig(
            author_profile_id="author",
            reviewer_profile_id="reviewer",
            review_mode="auto_fix",
            max_repair_rounds=3,
        ).save(store)
        state = {"text": "Initial draft claims n=99 (p=0.001)."}
        calls = [0]

        def reviewer(_profile, _messages, **_kw):
            calls[0] += 1
            if calls[0] == 1:
                return {
                    "content": json.dumps(
                        {
                            "verdict": "fail",
                            "findings": [
                                {
                                    "severity": "high",
                                    "category": "artifact_number_mismatch",
                                    "claim_ref": "cohort_n",
                                    "evidence": "Claimed n=99 contradicts evidence n=12.",
                                    "suggested_fix": "Correct to n=12.",
                                    "anchor": {"kind": "markdown_line", "target": "candidate", "index": 1},
                                }
                            ],
                        }
                    ),
                    "usage": {"output_tokens": 50},
                }
            raise TimeoutError("reviewer timed out")

        def repair(_round, _max, _prompt, _findings):
            state["text"] = "Updated draft claims n=12 (p=0.001)."
            return {"ok": True}

        res = run_converging_turn_review(
            cfg=SimpleNamespace(data_dir=None),
            store=store,
            root_frame_id="s-p1-3",
            turn_id="t1",
            user_request="Check n=99.",
            language="en",
            workspace=None,
            get_candidate=lambda: (state["text"], [], 0),
            run_repair_round=repair,
            emit=lambda _e: None,
            cancel_check=lambda: False,
            author_tokens_fn=lambda: 2048,
            reviewer_fn=reviewer,
        )
        assert res["status"] == "completed_with_issues"
        assert res["stop_reason"] == "reviewer_unavailable"
        assert res["reviewed_candidate_sha256"] is None
        assert any(f["claim_ref"] == "cohort_n" for f in res["actionable"])
    finally:
        store.close()


# ---------------------------------------------------------------------- P1-4


def test_p1_4_truncated_diff_switches_to_full_rewrite_and_blocks_blind_verify(tmp_path):
    old_lines = [f"Line {i}: original baseline measurement value {i}.00." for i in range(1, 160)]
    new_lines = list(old_lines)
    for i in range(0, 140, 2):
        new_lines[i] = f"Line {i + 1}: adjusted normalized measurement value {i + 1}.50."
    new_lines.append("Final claim: drug X cures cancer (p<0.0001).")

    diff_info = build_candidate_diff("\n".join(old_lines), "\n".join(new_lines), max_chars=4000)
    assert diff_info["stats"]["truncated"] is True
    assert diff_info["mode"] == "full_rewrite"

    seen_payloads: list[dict] = []

    def reviewer(_profile, messages, **_kw):
        seen_payloads.append(json.loads(messages[1]["content"]))
        return {"content": json.dumps({"verdict": "pass", "findings": []}), "usage": {"output_tokens": 20}}

    gate = run_deterministic_gates("ok")
    run_fast_audit(
        "Audit revision",
        "\n".join(new_lines),
        author_profile=_author(),
        reviewer_profile=_reviewer(),
        author_tokens=4000,
        gate_receipt=gate,
        reviewer_fn=reviewer,
        review_delta={
            "round": 2,
            "mode": diff_info["mode"],
            "diff_truncated": True,
            "prior_open_findings": [],
            "candidate_diff": diff_info["candidate_diff"],
        },
    )
    assert seen_payloads[0].get("diff_truncated") is True
    assert "drug X cures cancer (p<0.0001)." in seen_payloads[0]["revised_candidate_text"]

    # Truncated document diff prevents marking verified in turn_loop.
    ws = tmp_path / "ws"
    ws.mkdir()
    doc = ws / "manuscript.md"
    doc_v1 = "\n".join(f"Paragraph {i}: baseline manuscript text {i}.00." for i in range(1, 160))
    doc_v2_lines = doc_v1.splitlines()
    for i in range(0, 140, 2):
        doc_v2_lines[i] = f"Paragraph {i + 1}: rewritten manuscript text {i + 1}.50."
    doc_v2_lines.append("Final line: drug X cures cancer (p<0.0001).")
    doc_v2 = "\n".join(doc_v2_lines)
    doc.write_text(doc_v1, encoding="utf-8")

    store = Store(tmp_path / "p1_4.db")
    try:
        ModelSlotConfig(
            author_profile_id="author",
            reviewer_profile_id="reviewer",
            review_mode="auto_fix",
            max_repair_rounds=3,
        ).save(store)
        calls = [0]

        def doc_reviewer(_profile, _messages, **_kw):
            calls[0] += 1
            if calls[0] == 1:
                return {
                    "content": json.dumps(
                        {
                            "verdict": "fail",
                            "findings": [
                                {
                                    "severity": "high",
                                    "category": "gap",
                                    "claim_ref": "doc_issue",
                                    "evidence": "Needs revision in manuscript.md.",
                                    "suggested_fix": "Revise manuscript.md.",
                                    "anchor": {"kind": "markdown_line", "target": "manuscript.md", "index": 1},
                                }
                            ],
                        }
                    ),
                    "usage": {"output_tokens": 40},
                }
            return {"content": json.dumps({"verdict": "pass", "findings": []}), "usage": {"output_tokens": 20}}

        def doc_repair(_round, _max, _prompt, _findings):
            doc.write_text(doc_v2, encoding="utf-8")
            return {"ok": True}

        res = run_converging_turn_review(
            cfg=SimpleNamespace(data_dir=None),
            store=store,
            root_frame_id="s-p1-4",
            turn_id="t1",
            user_request="Review manuscript.md.",
            language="en",
            workspace=ws,
            get_candidate=lambda: ("Delivered manuscript.md.", [{"filename": "manuscript.md", "version_id": f"v{calls[0]+1}"}], 0),
            run_repair_round=doc_repair,
            emit=lambda _e: None,
            cancel_check=lambda: False,
            author_tokens_fn=lambda: 4000,
            reviewer_fn=doc_reviewer,
        )
        assert res["status"] == "completed_with_issues"
        assert res["stop_reason"] == "diff_truncated"
        assert res["reviewed_candidate_sha256"] is None
    finally:
        store.close()


# ---------------------------------------------------------------------- P1-5


def test_p1_5_citations_and_placeholders_checked_in_delivered_md_and_docx(tmp_path):
    (tmp_path / "m.md").write_text(
        "# Draft\nFake ref doi:10.9999/fake-md and PMID: 99999991.\nTODO: fill methods.\n",
        encoding="utf-8",
    )
    _write_minimal_docx(
        tmp_path / "m.docx",
        ["See doi:10.9999/fake-docx and PMID: 99999992."],
    )
    (tmp_path / "fig.pdf").write_bytes(b"%PDF-1.4\n%stub\n")

    def resolver(kind, ident):
        return {"exists": False}

    receipt = run_deterministic_gates(
        "Attached are the finalized deliverables.",
        tmp_path,
        ["m.md", "m.docx"],
        citation_resolver=resolver,
    )
    assert receipt["passed"] is False
    assert receipt["coverage"]["content_inspected"] is True
    found_refs = {f["claim_ref"] for f in receipt["findings"] if f["category"] == "nonexistent_citation"}
    assert found_refs == {
        "doi:10.9999/fake-md",
        "pmid:99999991",
        "doi:10.9999/fake-docx",
        "pmid:99999992",
    }
    assert any(
        f["category"] == "unfilled_placeholder" and f["anchor"]["target"] == "m.md"
        for f in receipt["findings"]
    )

    # Uninspected binary formats (e.g., PDF) must NOT claim content_inspected=True.
    pdf_receipt = run_deterministic_gates(
        "Attached figure.", tmp_path, ["fig.pdf"], citation_resolver=resolver
    )
    assert pdf_receipt["coverage"]["content_inspected"] is False


# ---------------------------------------------------------------------- P1-6


def test_p1_6_corrupt_office_zlib_lookup_and_surrogates_never_crash_turn(tmp_path):
    # Corrupt deflate stream inside a docx zip -> ValueError handled as broken_docx_field.
    bad_zlib = tmp_path / "bad_zlib.docx"
    _write_minimal_docx(bad_zlib, ["Hello"])
    raw = bytearray(bad_zlib.read_bytes())
    # Force deflate corruption inside zip local payload area.
    marker = b"word/document.xml"
    pos = raw.find(marker) + len(marker)
    raw[pos : pos + 10] = b"\xff" * 10
    bad_zlib.write_bytes(bytes(raw))

    r1 = run_deterministic_gates("See doc.", tmp_path, ["bad_zlib.docx"])
    assert r1["passed"] is False
    assert any(f["category"] == "broken_docx_field" for f in r1["findings"])

    # Unknown XML encoding -> LookupError handled as broken_docx_field.
    bad_enc = tmp_path / "bad_enc.docx"
    with zipfile.ZipFile(bad_enc, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="no-such-encoding"?><w:document/>',
        )
    r2 = run_deterministic_gates("See doc.", tmp_path, ["bad_enc.docx"])
    assert r2["passed"] is False
    assert any(f["category"] == "broken_docx_field" for f in r2["findings"])

    # Lone surrogate in model output hashes cleanly without UnicodeEncodeError.
    surrogate_text = "Observed result \ud800 (n=15)."
    store = Store(tmp_path / "p1_6.db")
    try:
        res = run_converging_turn_review(
            cfg=SimpleNamespace(data_dir=None),
            store=store,
            root_frame_id="s-p1-6",
            turn_id="t1",
            user_request="Summarize result.",
            language="en",
            workspace=None,
            get_candidate=lambda: (surrogate_text, [], 0),
            run_repair_round=lambda *_a: {"ok": False},
            emit=lambda _e: None,
            cancel_check=lambda: False,
            author_tokens_fn=lambda: 2048,
            reviewer_fn=lambda *_a, **_kw: {
                "content": json.dumps({"verdict": "pass", "findings": []}),
                "usage": {"output_tokens": 15},
            },
        )
        assert res["status"] == "verified"
        assert res["reviewed_candidate_sha256"]

        # Unexpected exception inside review closes running step and never raises.
        def boom(*_a, **_kw):
            raise RuntimeError("unexpected review crash")

        from openscidesk.review import turn_loop as tl_mod

        orig_gates = tl_mod.run_deterministic_gates
        tl_mod.run_deterministic_gates = boom
        try:
            res_err = run_converging_turn_review(
                cfg=SimpleNamespace(data_dir=None),
                store=store,
                root_frame_id="s-p1-6-err",
                turn_id="t2",
                user_request="Audit result (n=15).",
                language="en",
                workspace=None,
                get_candidate=lambda: ("Observed n=15.", [], 0),
                run_repair_round=lambda *_a: {"ok": False},
                emit=lambda _e: None,
                cancel_check=lambda: False,
                author_tokens_fn=lambda: 2048,
                reviewer_fn=lambda *_a, **_kw: {
                    "content": json.dumps({"verdict": "pass", "findings": []}),
                    "usage": {"output_tokens": 15},
                },
            )
            assert res_err["status"] == "completed_with_issues"
            assert res_err["stop_reason"] == "review_error"
            assert res_err["reviewed_candidate_sha256"] is None
        finally:
            tl_mod.run_deterministic_gates = orig_gates
    finally:
        store.close()


# ---------------------------------------------------------------------- P1-7


def test_p1_7_parse_verdict_per_row_resilience_and_office_anchors():
    verdict, findings = _parse_verdict(
        {
            "verdict": "fail",
            "findings": [
                {
                    "severity": "critical",
                    "category": "wrong_count",
                    "claim_ref": "c_pptx",
                    "evidence": "Slide 2 reports wrong N.",
                    "suggested_fix": "",
                    "anchor": {"kind": "pptx_slide", "target": "deck.pptx", "index": 2},
                },
                {
                    "severity": "high",
                    "category": "xlsx_error",
                    "claim_ref": "c_xlsx",
                    "evidence": "Cell value contradicts text.",
                    "anchor": {"kind": "xlsx_cell", "target": "data.xlsx", "index": 4},
                },
                {"garbage": "row"},
            ],
        }
    )
    assert verdict == "fail"
    assert len(findings) == 2
    assert findings[0]["severity"] == "high"
    assert findings[0]["anchor"] == {"kind": "pptx_slide", "target": "deck.pptx", "index": 2}
    assert findings[1]["anchor"] == {"kind": "xlsx_cell", "target": "data.xlsx", "index": 4}


# ---------------------------------------------------------------------- P1-8


def test_p1_8_empty_reply_retry_accepts_own_answer_within_retry_limit():
    limits: list[int] = []

    def flaky_reasoning(_profile, _messages, *, max_tokens):
        limits.append(max_tokens)
        if len(limits) == 1:
            return {"content": "", "usage": {"output_tokens": 300}}
        return {
            "content": json.dumps(
                {
                    "verdict": "fail",
                    "findings": [
                        {
                            "severity": "high",
                            "category": "artifact_number_mismatch",
                            "claim_ref": "c1",
                            "evidence": "Mismatch detected.",
                            "suggested_fix": "Fix value.",
                            "anchor": {"kind": "markdown_line", "target": "candidate", "index": 1},
                        }
                    ],
                }
            ),
            "usage": {"output_tokens": 600},
        }

    gate = run_deterministic_gates("Mean is 3.4 (n=10).")
    out = run_fast_audit(
        "Check mean",
        "Mean is 3.4 (n=10).",
        author_profile=_author(),
        reviewer_profile=_reviewer(),
        author_tokens=2048,  # budget = 307
        gate_receipt=gate,
        reviewer_fn=flaky_reasoning,
        review_mode="review_only",
    )
    assert limits == [307, 1024]
    assert out["verdict"] == "fail"
    assert len(out["findings"]) == 1
    assert out["reviewer_tokens_reserved"] == 900


# ---------------------------------------------------------------------- P1-9


def test_p1_9_workbook_and_deck_receipts_stay_compact_and_probes_registered(tmp_path):
    assert "inspect_xlsx_sheet" in _PROBES
    assert "inspect_pptx_slide" in _PROBES

    rows = [[f"gene_{r}", f"{r * 1.23:.2f}", "note"] for r in range(1, 250)]
    _write_minimal_xlsx(tmp_path / "big.xlsx", {"Data": rows})
    _write_minimal_pptx(tmp_path / "deck.pptx", [["Title " + ("x" * 500)]])

    receipt = run_deterministic_gates("See big.xlsx and deck.pptx.", tmp_path, ["big.xlsx", "deck.pptx"])
    assert "cells" not in receipt["xlsx_checks"][0]["sheets"][0]
    assert "text" not in receipt["pptx_checks"][0]["slides"][0]
    assert receipt["xlsx_checks"][0]["sheets"][0]["rows"] == 249
    assert receipt["pptx_checks"][0]["slides"][0]["chars"] == 506

    # Defense-in-depth: gate_view_for_reviewer strips raw cells if caller passed them.
    raw_receipt = {
        **receipt,
        "xlsx_checks": [{"path": "x.xlsx", "sheets": [{"name": "S1", "rows": 2, "cells": [{"ref": "A1", "text": "huge"}]}]}],
        "pptx_checks": [{"path": "d.pptx", "slides": [{"slide": 1, "text": "long body"}]}],
    }
    compact = gate_view_for_reviewer(raw_receipt)
    assert "cells" not in compact["xlsx_checks"][0]["sheets"][0]
    assert "text" not in compact["pptx_checks"][0]["slides"][0]
    assert compact["pptx_checks"][0]["slides"][0]["chars"] == 9


# ---------------------------------------------------------------------- P1-10


def test_p1_10_conversation_context_returns_newest_messages(tmp_path):
    store = Store(tmp_path / "p1_10.db")
    try:
        sid = store.new_frame(kind="turn", project_id="default")
        for i in range(60):
            role = "user" if i % 2 == 0 else "assistant"
            store.add_message(
                root_frame_id=sid,
                branch_id="b-main",
                role=role,
                content=f"message-{i:02d}",
                frame_id=sid,
            )
        ctx, constraints = build_conversation_context(
            store=store,
            root_frame_id=sid,
            branch_id="b-main",
            current_user_request="current-question",
            max_messages=6,
        )
        assert [m["content"] for m in ctx] == [f"message-{i:02d}" for i in range(54, 60)]
        assert "message-58" in constraints[-1]
    finally:
        store.close()


# ---------------------------------------------------------------------- P1-11


def test_p1_11_stale_async_review_does_not_overwrite_newer_verified_receipt(tmp_path):
    store = Store(tmp_path / "p1_11.db")
    try:
        sid = store.new_frame(kind="turn", project_id="default")
        m1 = store.add_message(root_frame_id=sid, branch_id="b-main", role="assistant", content="Turn 1 text", frame_id=sid)
        m2 = store.add_message(root_frame_id=sid, branch_id="b-main", role="assistant", content="Turn 2 text", frame_id=sid)
        coord = AsyncReviewCoordinator(
            cfg=SimpleNamespace(data_dir=None),
            store=store,
            emit_for=lambda _fid: (lambda _e: None),
            workspace_for=lambda _fid: None,
        )
        tier = ReviewTierDecision(tier="T1", reason="test", check_scope=("reasoning",), should_run_l2=True)
        try:
            # Newer turn (gen=2) finishes verified.
            coord._emit_and_record(
                root_frame_id=sid,
                turn_id="t2",
                message_id=m2["message_id"],
                version="v1",
                tier=tier,
                status="verified",
                findings=[],
                actionable=[],
                needs_user_input=[],
                reviewed_text="Turn 2 text",
                expected_generation=2,
                generation_fn=lambda: 2,
                branch_id="b-main",
            )
            # Older turn (gen=1) finishes superseded.
            coord._emit_and_record(
                root_frame_id=sid,
                turn_id="t1",
                message_id=m1["message_id"],
                version="v1",
                tier=tier,
                status="cancelled_superseded",
                findings=[],
                actionable=[],
                needs_user_input=[],
                expected_generation=1,
                generation_fn=lambda: 2,
                branch_id="b-main",
            )
            latest = json.loads(store.get_setting(f"osd.review.latest:{sid}"))
            assert latest["turn_id"] == "t2"
            assert latest["status"] == "verified"
            assert latest["generation"] == 2
        finally:
            coord.close(wait=False)
    finally:
        store.close()


# ---------------------------------------------------------------------- P1-12


def test_p1_12_run_rejects_cross_session_message_and_mismatched_text(tmp_path):
    store = Store(tmp_path / "p1_12.db")
    try:
        pid = store.create_project(name="P")["project_id"]
        sess_a = store.new_frame(kind="turn", project_id=pid)
        sess_b = store.new_frame(kind="turn", project_id=pid)
        branch_a = store.active_session_branch(sess_a)
        branch_b = store.active_session_branch(sess_b)
        msg_a = store.add_message(root_frame_id=sess_a, branch_id=branch_a, role="assistant", content="Original A", frame_id=sess_a)
        msg_other_branch = store.add_message(root_frame_id=sess_a, branch_id="other-branch", role="assistant", content="Other branch A", frame_id=sess_a)
        msg_b = store.add_message(root_frame_id=sess_b, branch_id=branch_b, role="assistant", content="Secret B", frame_id=sess_b)

        runner = SimpleNamespace(
            async_review=None,
            hub=None,
            executions=None,
            active_workspace_for=lambda _s: tmp_path,
        )
        cfg = SimpleNamespace(data_dir=None)

        # Cross-session message_id must return 404.
        h_cross = _DummyHandler(
            {
                "project_id": pid,
                "session_id": sess_a,
                "message_id": msg_b["message_id"],
                "candidate_answer": "Clean replacement text.",
            }
        )
        assert review_routes.handle(h_cross, "POST", "/run", {}, cfg, store, runner) is True
        assert h_cross.status == 404

        # Cross-branch message_id inside the same session must also return 404.
        h_branch = _DummyHandler(
            {
                "project_id": pid,
                "session_id": sess_a,
                "message_id": msg_other_branch["message_id"],
                "candidate_answer": "Other branch A",
            }
        )
        assert review_routes.handle(h_branch, "POST", "/run", {}, cfg, store, runner) is True
        assert h_branch.status == 404

        # Same-session message_id with different candidate_answer must return 409.
        h_mismatch = _DummyHandler(
            {
                "project_id": pid,
                "session_id": sess_a,
                "message_id": msg_a["message_id"],
                "candidate_answer": "Different text.",
            }
        )
        assert review_routes.handle(h_mismatch, "POST", "/run", {}, cfg, store, runner) is True
        assert h_mismatch.status == 409

        # Direct _emit_and_record guard also refuses to stamp session B's message.
        coord = AsyncReviewCoordinator(
            cfg=cfg,
            store=store,
            emit_for=lambda _fid: (lambda _e: None),
            workspace_for=lambda _fid: None,
        )
        tier = ReviewTierDecision(tier="T1", reason="test", check_scope=("reasoning",), should_run_l2=True)
        try:
            coord._emit_and_record(
                root_frame_id=sess_a,
                turn_id="t-x",
                message_id=msg_b["message_id"],
                version="v1",
                tier=tier,
                status="verified",
                findings=[],
                actionable=[],
                needs_user_input=[],
                reviewed_text="Clean replacement text.",
            )
            b_rows = store.list_message_boundaries(sess_b, limit=None)
            assert b_rows[0]["metadata"] in (None, "", "{}")
        finally:
            coord.close(wait=False)
    finally:
        store.close()


# ---------------------------------------------------------------------- P1-13


@pytest.mark.parametrize(
    "answer",
    [
        "n = 500 patients (doi: 10.9999/fake)",
        "HR was 2.4 (P < 1e-4)",
        "p = 1.2e-5",
        "PMID: 99999999",
        "r = 0.93",
        "p < .05",
    ],
)
def test_p1_13_short_statistical_claims_trigger_l2(answer):
    decision = classify_review_tier("Summarize", answer)
    assert decision.tier != "T0"
    assert decision.should_run_l2 is True


@pytest.mark.parametrize(
    "answer",
    [
        "Sure, see the note above.",
        "Yes, or we can check later.",
    ],
)
def test_p1_13_plain_text_controls_stay_t0(answer):
    decision = classify_review_tier("Quick question", answer)
    assert decision.tier == "T0"
    assert decision.should_run_l2 is False
