"""A traceback in an exported notebook has one entry per line of text."""

from __future__ import annotations

import json

from openai4s.server.notebook_export import NotebookExportService

ERROR = "Traceback (most recent call last):\n  File \"cell\", line 1\n\nValueError: bad\n"


def test_joining_the_traceback_gives_the_error_text_back() -> None:
    cell = {"code": "raise ValueError('bad')", "error": ERROR, "stderr": "a\nb\n"}
    outputs = NotebookExportService._cell(cell, revision=1)["outputs"]
    error = next(item for item in outputs if item["output_type"] == "error")
    # nbformat readers put a line end between the entries.
    assert "\n".join(error["traceback"]) == ERROR.rstrip("\n")
    assert error["evalue"] == "Traceback (most recent call last):"
    stream = next(item for item in outputs if item["output_type"] == "stream")
    assert "".join(stream["text"]) == "a\nb\n"
    json.dumps(outputs)
