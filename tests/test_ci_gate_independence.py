"""Check the OpenSciDesk job graph and its required commands."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

CI = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


@pytest.fixture(scope="module")
def ci_jobs() -> dict:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]


def _run_script(job: dict) -> str:
    return "\n".join(step["run"] for step in job["steps"] if "run" in step)


@pytest.mark.parametrize("job_id", ["backend", "frontend", "hygiene"])
def test_required_job_is_independent_and_bounded(ci_jobs: dict, job_id: str) -> None:
    assert job_id in ci_jobs, f"missing required job: {job_id}"
    job = ci_jobs[job_id]
    assert not job.get("needs"), f"{job_id} depends on {job['needs']!r}"
    timeout = job.get("timeout-minutes")
    assert type(timeout) is int and timeout > 0, (
        f"{job_id} must have a positive integer timeout-minutes"
    )


def test_backend_runs_typecheck_and_openscidesk_tests(ci_jobs: dict) -> None:
    script = _run_script(ci_jobs["backend"]).replace("\\\n", " ")
    assert re.search(r"^\s*mypy(?:[ \t].*)?$", script, re.MULTILINE)
    pytest_args = re.findall(
        r"^[ \t]*(?:PYTHONPATH=\S+[ \t]+)?(?:python3? -m )?pytest[ \t]+(.+)$",
        script,
        re.MULTILINE,
    )
    test_targets = {
        arg
        for command in pytest_args
        if not {"--collect-only", "--co"}.intersection(command.split())
        for arg in command.split()
    }
    assert {"tests/", "tests/test_osd_*.py"} & test_targets
    assert "sys.modules['openai4s']=None" in script
    assert "python -m build --wheel" in script


def test_frontend_runs_tests_build_and_dist_check(ci_jobs: dict) -> None:
    script = _run_script(ci_jobs["frontend"])
    for command in ("npm test", "npm run build"):
        assert re.search(
            rf"(?:^|&&)[ \t]*{command}(?=[ \t]*(?:$|&&))", script, re.MULTILINE
        ), f"frontend must run {command}"

    dist_check = re.search(
        r'if \[ -n "\$\(git status --porcelain -- openscidesk/webui/dist/?\)" \];'
        r" then\n(?P<body>.*?)^[ \t]*fi\b",
        script,
        re.MULTILINE | re.DOTALL,
    )
    assert dist_check and re.search(
        r"^[ \t]*exit 1$", dist_check["body"], re.MULTILINE
    ), "frontend must fail when the committed dist/ differs from the build"


@pytest.mark.parametrize(
    "script_name",
    ["source_secret_scan.py", "audit_open_source_cleanliness.py", "check_css_tokens.py"],
)
def test_hygiene_runs_required_audit(ci_jobs: dict, script_name: str) -> None:
    assert re.search(
        rf"^[ \t]*python3? scripts/{re.escape(script_name)}[ \t]*$",
        _run_script(ci_jobs["hygiene"]),
        re.MULTILINE,
    ), f"hygiene must run {script_name}"
