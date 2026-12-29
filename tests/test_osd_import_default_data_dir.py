"""`import-claude-science` imports into the folder `serve` opens."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from openscidesk import cli
from openscidesk.migration import cli as migration


@pytest.mark.parametrize("explicit", [False, True])
def test_the_import_uses_the_folder_that_serve_uses(
    tmp_path, monkeypatch, explicit
) -> None:
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    os.environ.pop("OPENAI4S_DATA_DIR", None)
    os.environ.pop("OPENSCIDESK_DATA_DIR", None)
    served = tmp_path / ".openscidesk"
    served.mkdir()
    (served / "openai4s.db").touch()
    # An older installation is still on disk.
    (tmp_path / ".openai4s").mkdir()
    (tmp_path / ".openai4s" / "openai4s.db").touch()
    used = []

    def run_import(*, db, data_dir):
        from openai4s.config import Config

        used.append(Path(data_dir) if data_dir else Path(Config().data_dir))
        return 0

    monkeypatch.setattr(migration, "run_import", run_import)
    argv = ["import-claude-science", "--db", str(tmp_path / "x.db")]
    if explicit:
        argv += ["--data-dir", str(tmp_path / "chosen")]
    assert cli.main(argv) == 0
    assert used == [tmp_path / "chosen" if explicit else served]
