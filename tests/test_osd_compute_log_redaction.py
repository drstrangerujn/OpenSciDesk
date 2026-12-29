"""The live log of a remote job must hide the same credentials as its result."""

from __future__ import annotations

import io
import json
import re
from types import SimpleNamespace

import pytest

from openai4s_compute_provider import _resident
from openai4s_compute_provider._resident import ByocResident

# Built at run time, so that no scanner takes them for real credentials.
TOKEN = "-".join(["made", "up", "value", "0123456789"])
LONGER = TOKEN + "-second-part"
KEY = "\n".join(["first line of a key", "second line of a key", "last line of a key"])
JOB_ENV = {"HF_TOKEN": TOKEN, "OTHER_API_KEY": LONGER, "SIGNING_SECRET": KEY}


class _Result:
    def __init__(self, chunks: list[bytes]) -> None:
        self.stdout = iter(chunks)

    def wait(self) -> int:
        return 0


class _Provider:
    """A sandbox with a job environment and two log files."""

    token_scrub_regex = re.compile("(?!)")

    def __init__(self, out: list[bytes], err: list[bytes] | None = None) -> None:
        self.logs = {"stdout.log": out, "stderr.log": err or []}

    def read_owner(self, _sid: str) -> str:
        return "install"

    def exec(self, _sid: str, argv: list[str]) -> _Result:
        command = " ".join(argv)
        if "env -0" in command:
            env = {"PATH": "/usr/bin", "LABEL": "plain-label", **JOB_ENV}
            return _Result([b"\0".join(f"{k}={v}".encode() for k, v in env.items())])
        if "SEP" in command:
            both = (b"".join(self.logs[name]) for name in ("stdout.log", "stderr.log"))
            return _Result([b"\0---SEP---\0".join(both)])
        return _Result(self.logs[argv[-1].rsplit("/", 1)[-1]])


@pytest.fixture()
def follow(monkeypatch):
    def run(out: list[bytes], err: list[bytes] | None = None) -> dict[str, list[str]]:
        stream = io.StringIO()
        monkeypatch.setattr(_resident.sys, "stdout", SimpleNamespace(fileno=lambda: 1))
        monkeypatch.setattr(_resident.os, "fdopen", lambda *_a, **_k: stream)
        resident = ByocResident(_Provider(out, err))
        resident._op_tail({"sandbox_id": "s", "install_id": "install"})
        records = [json.loads(line) for line in stream.getvalue().splitlines()]
        return {tag: [r["c"] for r in records if r["s"] == tag] for tag in ("out", "err")}

    return run


def test_the_live_log_hides_the_credentials_of_the_job(follow) -> None:
    lines = [f"token={TOKEN}", f"key={LONGER}", *KEY.split("\n"), "label=plain-label"]
    shown = follow(["\n".join(lines).encode() + b"\n"], [f"401 {TOKEN}\n".encode()])
    assert shown["out"] == ["token=***", "key=***", "***", "***", "***", "label=plain-label"]
    assert shown["err"] == ["401 ***"]


@pytest.mark.parametrize("cut", [1, 5, len(TOKEN) - 4])
def test_a_credential_cut_by_the_start_of_the_log_is_hidden(follow, cut) -> None:
    rest = TOKEN[cut:]
    assert follow([f"{rest} rejected\nnext {rest}\n".encode()])["out"][0] == "*** rejected"

    resident = ByocResident(_Provider([f"{rest} rejected".encode()]))
    resident._scrub_job_credentials("s")
    assert resident._tails("s")["stdout_tail"] == "*** rejected"


def test_lines_are_complete_whatever_the_chunks(follow) -> None:
    log = "first\n\nsecond ünï\nno newline at the end".encode()
    expected = ["first", "", "second ünï", "no newline at the end"]
    for size in (1, 3, 7, len(log)):
        chunks = [log[i : i + size] for i in range(0, len(log), size)]
        assert follow(chunks)["out"] == expected
