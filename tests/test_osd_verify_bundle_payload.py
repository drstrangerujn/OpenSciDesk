"""The Windows packages get the same checks as the Linux bundle inside them."""

from __future__ import annotations

import hashlib
import io
import subprocess
import sys
import tarfile
import types
import zipfile
from pathlib import Path

import pytest

from scripts.desktop import verify_bundles as verify

VERSION = "9.9.9"
NAME = f"OpenSciDesk-{VERSION}-linux-x86_64"
KEY = "sk-" + "a1B2" * 10
ELF = b"\x7fELF\x02\x01\x01" + b"\0" * 64
Finding = types.SimpleNamespace


def _scan(root: Path) -> list[Finding]:
    """Stands in for the project's scanner, which is not part of this tree."""
    return [
        Finding(path=path.relative_to(root).as_posix(), line=1, detector="api-key")
        for path in sorted(root.rglob("*"))
        if path.is_file() and KEY.encode() in path.read_bytes()
    ]


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    scanner = types.ModuleType("source_secret_scan")
    scanner.scan = _scan
    scanner.candidate_files = lambda root: [None] * 100_000
    monkeypatch.setitem(sys.modules, "source_secret_scan", scanner)
    # These need the full repository; other tests cover them.
    for check in ("check_sources", "check_python_scripts", "check_bytecode"):
        monkeypatch.setattr(verify, check, lambda *_args: 0)


def _payload(changes: dict[str, bytes | None] | None = None) -> bytes:
    files: dict[str, bytes | None] = {
        rel: b"payload = True\n"
        for rel in (
            *(f"src/{name}" for name in verify.REQUIRED_OSD_SOURCES),
            *(f"src/{name}" for name in verify.REQUIRED_BUNDLED_SKILLS),
        )
    }
    files["src/openscidesk/__init__.py"] = f'__version__ = "{VERSION}"\n'.encode()
    files["OpenSciDesk"] = ELF
    for name in ("runtime/bin/python3", "bin/openscidesk", "install.sh", "uninstall.sh"):
        files[name] = b"#!/bin/sh\nexit 0\n"
    files.update(changes or {})
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in files.items():
            if data is None:
                continue
            info = tarfile.TarInfo(f"{NAME}/{name}")
            info.size, info.mode = len(data), 0o755
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _windows_zip(tmp_path: Path, payload: bytes, extra: dict[str, bytes] | None = None) -> Path:
    stem = f"OpenSciDesk-{VERSION}-windows-x86_64"
    files = {
        "OpenSciDesk.cmd": b"@echo off\r\n",
        "openscidesk.ps1": b"exit 0\r\n",
        "OpenSciDesk.ico": b"\0\0\1\0" + b"\0" * 30,
        "VERSION": f"{VERSION}\r\n".encode(),
        "LICENSE": b"licence\n",
        "READ ME FIRST.txt": b"read me\r\n",
        "wsl/bootstrap.sh": b"#!/bin/sh\n",
        f"payload/{NAME}.tar.gz": payload,
        f"payload/{NAME}.tar.gz.sha256": hashlib.sha256(payload).hexdigest().encode(),
        **(extra or {}),
    }
    target = tmp_path / f"{stem}.zip"
    with zipfile.ZipFile(target, "w") as archive:
        for name, data in files.items():
            archive.writestr(f"{stem}/{name}", data)
    return target


def test_a_sound_windows_zip_passes(tmp_path):
    verify.verify_windows(_windows_zip(tmp_path, _payload()))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({f"src/{verify.REQUIRED_OSD_SOURCES[-1]}": None}, "missing"),
        ({"src/openscidesk/__init__.py": b'__version__ = "1.0.0"\n'}, "__version__ mismatch"),
        ({"src/openscidesk/leak.py": KEY.encode()}, "credential-shaped"),
        ({"runtime/lib/dep/.env": b"A=1\n"}, "dotenv"),
        ({"uninstall.sh": None}, "uninstall.sh"),
        ({"OpenSciDesk": ELF + b"/home/alice/desktop-rs/src/main.rs\0"}, "build machine"),
    ],
)
def test_a_fault_in_the_embedded_payload_is_found(tmp_path, changes, message):
    with pytest.raises(verify.BundleCheckError, match=f"embedded Linux payload.*{message}"):
        verify.verify_windows(_windows_zip(tmp_path, _payload(changes)))


@pytest.mark.parametrize(
    ("name", "data", "message"),
    [
        ("wsl/.env", b"A=1\n", "dotenv"),
        ("openscidesk.ps1", f"$k = '{KEY}'\r\n".encode(), "openscidesk.ps1:1:api-key"),
    ],
)
def test_secrets_next_to_the_payload_are_found(tmp_path, name, data, message):
    with pytest.raises(verify.BundleCheckError, match=message):
        verify.verify_windows(_windows_zip(tmp_path, _payload(), {name: data}))


def test_a_payload_that_differs_from_its_hash_is_refused(tmp_path):
    wrong = {f"payload/{NAME}.tar.gz.sha256": b"0" * 64}
    with pytest.raises(verify.BundleCheckError, match="sha256 mismatch"):
        verify.verify_windows(_windows_zip(tmp_path, _payload(), wrong))


@pytest.mark.parametrize("home", ["/home/runner/work", "/root/build", "/Users/alice/src"])
def test_a_launcher_with_a_build_home_is_refused(home):
    assert verify._BUILD_HOME.search(ELF + home.encode())


def test_a_mention_of_the_home_directory_alone_is_fine():
    assert not verify._BUILD_HOME.search(ELF + b"/home/\0/homes/x/y\0bind /home ro\0")


@pytest.mark.parametrize(
    "library",
    ["/home/ci/lib/libssl.3.dylib", "/opt/local/lib/libssl.3.dylib", "/opt/homebrew/lib/z.dylib"],
)
def test_macos_build_machine_libraries_are_refused(monkeypatch, library):
    listing = f"app:\n\t{library} (compatibility version 1.0.0)\n"
    done = subprocess.CompletedProcess([], 0, stdout=listing, stderr="")
    monkeypatch.setattr(verify.subprocess, "run", lambda *_a, **_k: done)
    with pytest.raises(verify.BundleCheckError, match="build machine library"):
        verify._check_macos_library_paths(Path("app"))


def test_macos_system_libraries_are_fine(monkeypatch):
    listing = "app:\n\t/usr/lib/libSystem.B.dylib (x)\n\t@rpath/libpython3.12.dylib (x)\n"
    done = subprocess.CompletedProcess([], 0, stdout=listing, stderr="")
    monkeypatch.setattr(verify.subprocess, "run", lambda *_a, **_k: done)
    verify._check_macos_library_paths(Path("app"))
