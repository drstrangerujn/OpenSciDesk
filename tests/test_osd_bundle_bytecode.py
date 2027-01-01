"""Every shipped .pyc is checked, and our own modules match their source."""

from __future__ import annotations

import importlib.util
import os
import py_compile
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import bundle_contract as contract  # noqa: E402

UNCHECKED = py_compile.PycInvalidationMode.UNCHECKED_HASH


def _module(root: Path, name: str, mode=UNCHECKED, text: str = "VALUE = 1\n") -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if mode is not None:
        py_compile.compile(str(path), invalidation_mode=mode, doraise=True)
    return path


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    monkeypatch.setattr(contract, "MIN_PYC", 100)
    lib, src = tmp_path / "lib", tmp_path / "src"
    for index in range(100):
        _module(lib, f"site-packages/dep/m{index:03}.py")
    _module(src, "openscidesk/__init__.py")
    _module(src, "openscidesk/v1_app.py")
    return lib, src


def test_a_good_bundle_passes(bundle):
    assert contract.check_bytecode(list(bundle)) == 102


@pytest.mark.parametrize(
    ("mode", "kind"),
    [
        (py_compile.PycInvalidationMode.TIMESTAMP, "timestamp"),
        (py_compile.PycInvalidationMode.CHECKED_HASH, "checked-hash"),
    ],
)
@pytest.mark.parametrize("where", ["lib", "src"])
def test_one_bad_file_among_many_is_found(bundle, mode, kind, where):
    lib, src = bundle
    name = "site-packages/dep/m077.py" if where == "lib" else "openscidesk/late.py"
    _module(lib if where == "lib" else src, name, mode)
    with pytest.raises(contract.BundleCheckError, match=kind) as error:
        contract.check_bytecode([lib, src])
    assert "__pycache__" in str(error.value)


def test_a_truncated_file_is_refused(bundle):
    lib, src = bundle
    cached = importlib.util.cache_from_source(str(lib / "site-packages/dep/m050.py"))
    Path(cached).write_bytes(b"\x00" * 6)
    with pytest.raises(contract.BundleCheckError, match="m050"):
        contract.check_bytecode([lib, src])


def test_a_project_module_without_bytecode_is_refused(bundle):
    _module(bundle[1], "openscidesk/review/new_gate.py", mode=None)
    with pytest.raises(
        contract.BundleCheckError, match="openscidesk/review/new_gate.py was not"
    ):
        contract.check_bytecode(list(bundle))


def test_bytecode_of_an_older_source_is_refused(bundle):
    module = bundle[1] / "openscidesk/v1_app.py"
    # The size and the time stay the same; only the content tells.
    before = module.stat()
    module.write_text("VALUE = 2\n")
    os.utime(module, ns=(before.st_atime_ns, before.st_mtime_ns))
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    ran = subprocess.run(
        [sys.executable, "-c", "from openscidesk.v1_app import VALUE; print(VALUE)"],
        cwd=bundle[1],
        env=env,
        capture_output=True,
        text=True,
    )
    assert ran.stdout.strip() == "1", f"python itself runs the old code: {ran.stderr}"
    with pytest.raises(contract.BundleCheckError, match="another source version"):
        contract.check_bytecode(list(bundle))


def test_third_party_sources_without_bytecode_are_left_alone(bundle):
    _module(bundle[0], "site-packages/dep/broken_template.py", None, "not python {{ }}")
    assert contract.check_bytecode(list(bundle)) == 102


def test_bytecode_of_another_python_is_judged_by_its_own_magic(bundle):
    module = _module(bundle[1], "openscidesk/other.py")
    cached = Path(importlib.util.cache_from_source(str(module)))
    data = bytearray(cached.read_bytes())
    data[:4] = (3495).to_bytes(2, "little") + b"\r\n"
    data[8:16] = contract._imp.source_hash(
        int.from_bytes(data[:4], "little"), module.read_bytes()
    )
    cached.write_bytes(data)
    contract.check_bytecode(list(bundle))
