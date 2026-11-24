"""Offline source and activity projections through the session turn."""

import json
from types import SimpleNamespace

from openai4s.config import Config, LLMConfig
from openai4s.host.science import ScienceConnectorService
from openai4s.host_dispatch import _step_end
from openai4s.server.gateway import SessionRunner, make_handler
from openai4s.research_trace import TurnResearchTrace, message_research_trace


def test_science_step_preserves_identifiers_and_tri_state_status():
    output, _ = _step_end(
        "science_search",
        "search",
        {
            "database": "openalex",
            "results": [
                {
                    "id": "W10",
                    "title": "Observed study",
                    "type": "work",
                    "url": "https://openalex.org/W10",
                    "attributes": {
                        "doi": "https://doi.org/10.1234/ABC",
                        "authors": ["Q. Hu"],
                        "publication_year": 2025,
                        "private": "discard",
                    },
                },
                {
                    "id": "W11",
                    "title": "Retracted study",
                    "type": "work",
                    "attributes": {"is_retracted": True},
                },
                {
                    "id": "W12",
                    "title": "Indexed study",
                    "type": "work",
                    "attributes": {"is_retracted": False},
                },
            ],
        },
        True,
    )
    papers = output["research_sources"]
    assert [paper["is_retracted"] for paper in papers] == [None, True, False]
    assert papers[0]["doi"] == "10.1234/abc"
    assert papers[0]["authors"] == ["Q. Hu"]
    assert papers[0]["year"] == "2025"
    assert papers[0]["database"] == "openalex"
    assert "private" not in papers[0]


def test_live_trace_is_snapshotted_on_the_exact_turn_message(monkeypatch, tmp_path):
    events = []

    class Hub:
        def emitter(self, _fid):
            return events.append

        def broadcast(self, _fid, event):
            events.append(event)

    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(
            provider="deepseek",
            api_key="test-key",
            model="fake",
            base_url="http://127.0.0.1:1",
        ),
    )
    hub = Hub()
    runner = SessionRunner(cfg, hub, start_idle_sweeper=False)
    fid = runner.store.new_frame(
        kind="turn", project_id="default", status="ready", name="Offline trace fixture"
    )
    monkeypatch.setattr(runner, "_auto_review_enabled", lambda _fid: False)

    turn = 0

    def loop(state, emit, visible):
        nonlocal turn
        turn += 1
        if turn == 1:
            sink = runner._make_step_sink(state)
            sink(dict(phase="begin", kind="search", step_id="search-1"))
            output, _ = _step_end(
                "web_search",
                "search",
                [
                    {"title": "Observed page", "url": "https://example.org/paper"},
                ],
                True,
            )
            sink(dict(phase="end", step_id="search-1", status="done", output=output))
            emit(
                dict(
                    type="notebook_cell_start",
                    producing_cell_id="cell-1",
                    origin="agent",
                    language="python",
                )
            )
            emit(
                dict(
                    type="notebook_cell_finished",
                    producing_cell_id="cell-1",
                    origin="agent",
                    status="error",
                )
            )
            emit(dict(type="step", kind="review", step_id="review-1", status="running"))
            emit(dict(type="step_update", step_id="review-1", status="cancelled"))
        visible.append({"text": f"Answer {turn}"})
        return "done"

    monkeypatch.setattr(runner, "_loop", loop)
    monkeypatch.setattr(
        runner,
        "_ensure_runtime",
        lambda state: setattr(state, "dispatcher", SimpleNamespace(last_output=None)),
    )
    first = runner.run_message(fid, "default", "First")
    second = runner.run_message(fid, "default", "Second")
    assert first["status"] == second["status"] == "completed"
    rows = [
        row
        for row in runner.store.list_branch_message_boundaries(fid)
        if row["role"] == "assistant"
    ]
    answer = next(row for row in rows if row["content"] == "Answer 1")
    other = next(row for row in rows if row["content"] == "Answer 2")
    snapshot = message_research_trace(answer)
    assert snapshot["execution_id"] == first["execution_id"]
    assert [item["status"] for item in snapshot["activity"]] == [
        "completed",
        "failed",
        "cancelled",
    ]
    assert snapshot["sources"][0]["url"] == "https://example.org/paper"
    terminal = next(
        event
        for event in events
        if event.get("status") == "completed" and event.get("research_trace")
    )
    assert terminal["research_trace"] == snapshot
    assert message_research_trace(other) is None

    handler = object.__new__(make_handler(cfg, hub, runner))
    handler.headers = {}
    handler.path = f"/api/v1/frames/{fid}/messages?newest_first=1"
    bodies = []
    handler._json = lambda body, code=200: bodies.append(body)
    handler._api("GET", f"/frames/{fid}/messages")
    restored = {row["content"]: row for row in bodies[-1]["messages"]}
    assert restored["Answer 1"]["research_trace"] == snapshot
    assert "research_trace" not in restored["Answer 2"]
    runner.close()


def test_turn_cancellation_preserves_observed_outcomes():
    trace = TurnResearchTrace("execution-a")
    trace.observe(
        {"type": "step", "step_id": "s1", "kind": "search", "status": "running"}
    )
    trace.observe(
        {"type": "step", "step_id": "s2", "kind": "review", "status": "running"}
    )
    trace.observe({"type": "step_update", "step_id": "s1", "status": "done"})
    trace.observe({"type": "step_update", "step_id": "other-turn", "status": "done"})
    trace.observe(
        {"type": "notebook_cell_start", "producing_cell_id": "manual", "origin": "user"}
    )
    assert [row["status"] for row in trace.finish("cancelled")["activity"]] == [
        "completed",
        "cancelled",
    ]
    assert (
        trace.observe({"type": "step_update", "step_id": "s2", "status": "done"})
        is None
    )


def test_pubmed_search_keeps_observed_retraction_metadata():
    def fetch(url, *_args):
        if "esearch.fcgi" in url:
            return json.dumps(
                {"esearchresult": {"count": "3", "idlist": ["1", "2", "3"]}}
            )
        return json.dumps(
            {
                "result": {
                    "1": {
                        "title": "Retracted item",
                        "pubtype": ["Retracted Publication"],
                    },
                    "2": {"title": "Indexed item", "pubtype": ["Journal Article"]},
                    "3": {"title": "Item without publication types"},
                },
            }
        )

    search = ScienceConnectorService(fetch=fetch, stage10=True)
    result = search.search("pubmed", "synthetic research trace retraction", limit=3)
    output, _ = _step_end("science_search", "search", result, True)
    papers = output["research_sources"]
    assert [paper["is_retracted"] for paper in papers] == [True, False, None]
    assert [paper["pmid"] for paper in papers] == ["1", "2", "3"]
