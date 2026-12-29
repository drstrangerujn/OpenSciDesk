"""Inputs of a remote job cannot replace each other or the job itself."""

from __future__ import annotations

import tarfile
from types import SimpleNamespace

import pytest

from openai4s.compute.manager import ComputeError, ComputeManager


@pytest.fixture()
def stage(tmp_path):
    for folder, text in (("control", "healthy"), ("treated", "drug")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "counts.csv").write_text(text)
    manager = SimpleNamespace(
        _safe_local_path=lambda src, **_: tmp_path / src,
    )
    out = tmp_path / "stage"
    out.mkdir()

    def run(*inputs):
        archive = ComputeManager._stage_inputs(
            manager, out, list(inputs), "python a.py", 60
        )
        with tarfile.open(archive) as tar:
            return {
                member.name.removeprefix("./"): tar.extractfile(member).read().decode()
                for member in tar.getmembers()
                if member.isfile()
            }

    return run


def test_two_inputs_with_one_name_are_refused(stage) -> None:
    with pytest.raises(ComputeError, match="counts.csv"):
        stage({"src": "control/counts.csv"}, {"src": "treated/counts.csv"})


def test_two_inputs_with_their_own_names_both_arrive(stage) -> None:
    files = stage(
        {"src": "control/counts.csv", "dst_filename": "control.csv"},
        {"src": "treated/counts.csv", "dst_filename": "treated.csv"},
    )
    assert files["control.csv"] == "healthy"
    assert files["treated.csv"] == "drug"
    assert "python a.py" in files["run.sh"]


@pytest.mark.parametrize(
    "name", ["run.sh", "_openai4s_wrapper.sh", ".job_env", "stdout.log", "out"]
)
def test_an_input_cannot_take_a_name_the_job_uses(stage, name) -> None:
    with pytest.raises(ComputeError, match="dst_filename"):
        stage({"src": "control/counts.csv", "dst_filename": name})
