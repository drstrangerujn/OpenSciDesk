"""Output UTF-8 cannot carry must not end the kernel."""

from __future__ import annotations

import json
import os

import pytest

from openai4s.kernel.manager import Kernel

NAME = os.fsdecode(b"caf\xe9.csv")


@pytest.fixture
def kernel(tmp_path):
    worker = Kernel(cwd=str(tmp_path))
    try:
        yield worker
    finally:
        worker.shutdown()


@pytest.mark.parametrize(
    ("code", "field", "shown"),
    [
        ("print(name)", "stdout", "caf\\udce9.csv\n"),
        ("import sys; print(name, file=sys.stderr)", "stderr", "caf\\udce9.csv\n"),
        ("raise ValueError(name)", "error", "ValueError: caf\\udce9.csv"),
    ],
)
def test_the_text_is_shown_and_variables_survive(kernel, code, field, shown):
    kernel.execute(f"kept = 41\nname = {NAME!r}")
    result = kernel.execute(code)
    assert shown in result[field]
    json.dumps(result, ensure_ascii=False).encode("utf-8")
    assert kernel.execute("print(kept + 1)")["stdout"] == "42\n"


def test_printing_such_a_name_does_not_fail_the_cell(kernel):
    result = kernel.execute(f"for part in (1, {NAME!r}, 2):\n    print(part)")
    assert result["error"] is None
    assert result["stdout"] == "1\ncaf\\udce9.csv\n2\n"


def test_a_folder_with_such_a_name_can_be_listed(kernel, tmp_path):
    try:
        (tmp_path / NAME).write_bytes(b"a\n")
    except OSError:
        pytest.skip("this filesystem accepts UTF-8 names only")
    result = kernel.execute("import os\nfor name in os.listdir('.'): print(name)")
    assert result["error"] is None
    assert "caf\\udce9.csv" in result["stdout"]


def test_the_variable_list_survives(kernel):
    kernel.execute(f"name = {NAME!r}")
    listed = kernel.inspect_variables(limit=50)
    names = {row["name"]: row for row in listed["variables"]}
    assert "udce9" in names["name"]["preview"]


def test_other_text_is_unchanged(kernel):
    text = "µ ± 中文 😀 \\ud800 \" \\ tab\tend"
    assert kernel.execute(f"print({text!r})")["stdout"] == text + "\n"
