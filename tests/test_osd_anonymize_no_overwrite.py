"""Anonymizing never replaces a file that is already in the workspace."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from openscidesk.preview import routes

TABLE = "patient_name,dose\nAda Lovelace,1\nAlan Turing,2\n"


class _Handler:
    def __init__(self, body: dict) -> None:
        self.body, self.reply = body, None

    def _body(self) -> dict:
        return self.body

    def _json(self, payload: dict, status: int = 200) -> None:
        self.reply = (status, payload)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workspace = tmp_path / "data" / "workspaces" / "s1"
    workspace.mkdir(parents=True)
    (workspace / "cohort.csv").write_text(TABLE)
    cfg = SimpleNamespace(data_dir=str(tmp_path / "data"))
    store = SimpleNamespace(get_frame=lambda fid: {"frame_id": fid, "root_frame_id": fid})
    runner = SimpleNamespace(active_workspace_for=lambda _sid: str(workspace))
    for check in ("may_use_session", "may_control_session"):
        monkeypatch.setattr(routes.team_policy, check, lambda *_: True)

    def post(**body) -> tuple[int, dict]:
        handler = _Handler({"session_id": "s1", "path": "cohort.csv", **body})
        assert routes.handle(handler, "POST", "/anonymize", {}, cfg, store, runner)
        return handler.reply

    return workspace, post


def test_a_named_output_that_exists_is_refused(world):
    workspace, post = world
    (workspace / "results.csv").write_text("my only copy\n")
    status, body = post(out_filename="results.csv")
    assert status == 409 and "results.csv" in body["error"]
    assert (workspace / "results.csv").read_text() == "my only copy\n"
    assert not (workspace.parents[1] / "pii-mappings").exists()


def test_overwriting_has_to_be_asked_for(world):
    workspace, post = world
    (workspace / "results.csv").write_text("old\n")
    assert post(out_filename="results.csv", overwrite="yes")[0] == 400
    assert (workspace / "results.csv").read_text() == "old\n"
    assert post(out_filename="results.csv", overwrite=True)[0] == 200
    assert (workspace / "results.csv").read_text().startswith("patient_name,dose\n")


def test_a_second_run_leaves_the_first_copy_alone(world):
    workspace, post = world
    status, first = post()
    assert (status, first["out_path"]) == (200, "cohort_anonymized.csv")
    (workspace / "cohort_anonymized.csv").write_text("edited by hand\n")
    status, second = post()
    assert (status, second["out_path"]) == (200, "cohort_anonymized_2.csv")
    assert (workspace / "cohort_anonymized.csv").read_text() == "edited by hand\n"
    assert "Lovelace" not in (workspace / "cohort_anonymized_2.csv").read_text()


def test_the_source_is_refused_even_with_overwrite(world):
    workspace, post = world
    assert post(out_filename="cohort.csv")[0] in (400, 409)
    assert post(out_filename="cohort.csv", overwrite=True)[0] == 400
    assert (workspace / "cohort.csv").read_text() == TABLE
