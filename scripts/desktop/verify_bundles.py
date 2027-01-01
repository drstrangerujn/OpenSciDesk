#!/usr/bin/env python3
"""Verify OpenSciDesk desktop bundles (macOS DMG/.app, Linux tarball, Windows ZIP/Setup EXE)."""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import os
import plistlib
import re
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from bundle_contract import (  # noqa: E402
    BundleCheckError,
    check_bytecode,
    check_no_secrets,
    check_package_secrets,
    check_python_scripts,
    check_sources,
)

MANIFEST = Path(__file__).resolve().parent / (
    "desktop_packages_full.txt"
    if os.environ.get("BUNDLE_PROFILE") == "full"
    else "desktop_packages.txt"
)
REQUIRED_OSD_SOURCES = (
    "openscidesk/__init__.py",
    "openscidesk/cli.py",
    "openscidesk/v1_app.py",
    "openscidesk/chatgpt_plan_auth.py",
    "openscidesk/store/schema.sql",
    "openscidesk/store/v063_plan.toml",
    "openscidesk/review/prompt.txt",
    "openscidesk/webui/dist/index.html",
    "openscidesk/webui/theme-bootstrap.js",
    "openscidesk/webui/style.css",
    "openscidesk/webui/vendor/3Dmol-min.js",
    # Core runtime & research toolkit modules
    "openscidesk/usage_stats.py",
    "openscidesk/lab_profile.py",
    "openscidesk/env_doctor.py",
    "openscidesk/preview/data_health.py",
    "openscidesk/documents/deliverable_bundle.py",
    "openscidesk/compute/ssh_bootstrap.py",
    "openscidesk/compute/mirror_presets.py",
    "openscidesk/documents/text_match.py",
    "openscidesk/research_templates.py",
    "openscidesk/mcp_registry/lab_templates.py",
    "openscidesk/documents/journal_specs.py",
    "openscidesk/documents/bib_audit.py",
    "openscidesk/stat_advisor.py",
    "openscidesk/review/reporting_checklists.py",
    "openscidesk/sample_size.py",
    "openscidesk/research_toolkit_routes.py",
    "openscidesk/repro_audit.py",
)

REQUIRED_BUNDLED_SKILLS = (
    "skills/cn-academic-writing/SKILL.md",
    "skills/cn-academic-writing/scripts/cn_writing_check.py",
    "skills/cn-academic-writing/scripts/humanizer_check.py",
)

#: Core v1.0 modules the bundled runtime must import cleanly.
OSD_STDLIB_SMOKE_IMPORTS = (
    "openscidesk.v1_app",
    "openscidesk.cli",
    "openscidesk.usage_stats",
    "openscidesk.lab_profile",
    "openscidesk.env_doctor",
    "openscidesk.preview.data_health",
    "openscidesk.documents.deliverable_bundle",
    "openscidesk.compute.ssh_bootstrap",
    "openscidesk.compute.mirror_presets",
    "openscidesk.research_templates",
    "openscidesk.mcp_registry.lab_templates",
    "openscidesk.documents.journal_specs",
    "openscidesk.documents.bib_audit",
    "openscidesk.stat_advisor",
    "openscidesk.review.reporting_checklists",
    "openscidesk.sample_size",
    "openscidesk.research_toolkit_routes",
    "openscidesk.repro_audit",
)


def desktop_manifest_imports(arch: str | None = None) -> list[str]:
    if not MANIFEST.is_file():
        raise BundleCheckError(f"missing desktop manifest {MANIFEST}")
    imports: list[str] = []
    for raw in MANIFEST.read_text("utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            raise BundleCheckError(f"bad manifest line: {raw!r}")
        if arch is not None and f"skip_arch={arch}" in parts[2:]:
            continue
        imports.append(parts[1])
    return imports


def openscidesk_version(src: Path) -> str:
    tree = ast.parse((src / "openscidesk" / "__init__.py").read_text("utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id == "__version__":
                if isinstance(node.value, ast.Constant) and isinstance(
                    node.value.value, str
                ):
                    return node.value.value
    raise BundleCheckError("openscidesk.__version__ is not a literal string")


def check_bundled_skills(src: Path) -> None:
    for rel in REQUIRED_BUNDLED_SKILLS:
        path = src / rel
        if not path.is_file():
            raise BundleCheckError(f"missing bundled skill file: {rel}")
        if path.stat().st_size == 0:
            raise BundleCheckError(f"empty bundled skill file: {rel}")


def check_osd_sources(src: Path) -> None:
    check_sources(src)
    missing = [rel for rel in REQUIRED_OSD_SOURCES if not (src / rel).is_file()]
    if missing:
        raise BundleCheckError("missing OpenSciDesk sources: " + ", ".join(missing))
    check_bundled_skills(src)


def verify_runtime(
    runtime_py: Path, src: Path, cli_path: Path, expected_version: str, arch: str | None
) -> None:
    imports = desktop_manifest_imports(arch)
    script = (
        "import importlib, jwt\n"
        "from jwt.algorithms import has_crypto\n"
        "assert has_crypto, 'PyJWT crypto backend missing'\n"
        f"for name in {imports!r}:\n"
        "    importlib.import_module(name)\n"
        f"for name in {list(OSD_STDLIB_SMOKE_IMPORTS)!r}:\n"
        "    importlib.import_module(name)\n"
        "import openscidesk, openscidesk.v1_app, openscidesk.cli\n"
        "print('IMPORTS_OK', openscidesk.__version__)\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(src)
    res = subprocess.run(
        [str(runtime_py), "-P", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if res.returncode != 0 or f"IMPORTS_OK {expected_version}" not in res.stdout:
        raise BundleCheckError(
            f"bundled runtime import check failed:\n{res.stdout}\n{res.stderr}"
        )

    cli_res = subprocess.run(
        [str(cli_path), "--version"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if cli_res.returncode != 0 or expected_version not in cli_res.stdout:
        raise BundleCheckError(
            f"bundled CLI --version failed: {cli_res.stdout!r} {cli_res.stderr!r}"
        )


#: Home directories of a build machine: root and macOS users, CI on Linux.
_BUILD_HOME = re.compile(rb"/(?:(?:root|Users)/|home/[A-Za-z0-9_.-]+/)[ -~]*")


def check_linux_tree(appdir: Path, version: str) -> None:
    """Check an unpacked Linux bundle without running it.

    The same tree is what Windows installs inside WSL, so the payload of the
    Windows packages has to pass everything the Linux download has to pass.
    """
    if not appdir.is_dir():
        raise BundleCheckError(f"missing top dir {appdir.name}")
    src = appdir / "src"
    cli = appdir / "bin" / "openscidesk"
    launcher = appdir / "OpenSciDesk"
    for req in (
        appdir / "runtime" / "bin" / "python3",
        cli,
        launcher,
        appdir / "install.sh",
        appdir / "uninstall.sh",
    ):
        if not req.is_file() or not (req.stat().st_mode & 0o111):
            raise BundleCheckError(f"missing or non-executable: {req}")
    if openscidesk_version(src) != version:
        raise BundleCheckError("openscidesk.__version__ mismatch")
    scripts = [cli, appdir / "install.sh"]
    content = launcher.read_bytes()
    if content.startswith(b"\x7fELF"):
        leaked = _BUILD_HOME.search(content)
        if leaked:
            raise BundleCheckError(
                "ELF launcher embeds a build machine home path: "
                + leaked.group()[:80].decode("ascii")
            )
    elif content.startswith(b"#!"):
        scripts.append(launcher)
    else:
        raise BundleCheckError("the Linux launcher is neither an ELF file nor a script")
    check_osd_sources(src)
    check_python_scripts(appdir / "runtime")
    check_bytecode([appdir / "runtime" / "lib", src])
    check_no_secrets(appdir, src, scripts)


def _unpack_linux(tarball: Path, dest: Path) -> None:
    with tarfile.open(tarball, "r:gz") as tf:
        bad_apple = [n for n in tf.getnames() if "/._" in n or n.startswith("._")]
        if bad_apple:
            raise BundleCheckError(f"AppleDouble sidecar in tarball: {bad_apple[0]}")
        tf.extractall(dest, filter="tar")


def check_windows_payload(payload: Path, recorded: str, version: str, arch: str) -> None:
    """The Linux bundle inside a Windows package, against its recorded hash."""
    actual = hashlib.sha256(payload.read_bytes()).hexdigest()
    if actual != recorded:
        raise BundleCheckError(f"payload sha256 mismatch: {actual} != {recorded}")
    with tempfile.TemporaryDirectory(prefix="osd-verify-payload-") as tmp:
        _unpack_linux(payload, Path(tmp))
        try:
            check_linux_tree(Path(tmp) / f"OpenSciDesk-{version}-linux-{arch}", version)
        except BundleCheckError as error:
            raise BundleCheckError(f"embedded Linux payload: {error}") from error


def verify_linux(tarball: Path) -> None:
    match = re.match(
        r"^OpenSciDesk-(?P<version>[^-]+)-linux-(?P<arch>x86_64|aarch64)\.tar\.gz$",
        tarball.name,
    )
    if not match:
        raise BundleCheckError(f"unexpected Linux tarball name: {tarball.name}")
    version, arch = match.group("version"), match.group("arch")

    with tempfile.TemporaryDirectory(prefix="osd-verify-linux-") as tmp:
        _unpack_linux(tarball, Path(tmp))
        appdir = Path(tmp) / f"OpenSciDesk-{version}-linux-{arch}"
        check_linux_tree(appdir, version)
        verify_runtime(
            appdir / "runtime" / "bin" / "python3",
            appdir / "src",
            appdir / "bin" / "openscidesk",
            version,
            arch,
        )
    print(f"[OK] Linux bundle verified: {tarball.name}")


def verify_windows(zip_path: Path) -> None:
    match = re.match(
        r"^OpenSciDesk-(?P<version>[^-]+)-windows-(?P<arch>x86_64|arm64)\.zip$",
        zip_path.name,
    )
    if not match:
        raise BundleCheckError(f"unexpected Windows zip name: {zip_path.name}")
    version, winarch = match.group("version"), match.group("arch")
    linux_arch = "aarch64" if winarch == "arm64" else "x86_64"
    prefix = f"OpenSciDesk-{version}-windows-{winarch}/"

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        if any("__MACOSX" in n or "/._" in n for n in names):
            raise BundleCheckError("forbidden __MACOSX / AppleDouble entry in zip")
        forbidden = (".exe", ".dll", ".pyd", ".msi", ".com", ".scr")
        bad_bin = [n for n in names if n.lower().endswith(forbidden)]
        if bad_bin:
            raise BundleCheckError(f"forbidden native Windows binary: {bad_bin[0]}")

        required = (
            "OpenSciDesk.cmd",
            "openscidesk.ps1",
            "OpenSciDesk.ico",
            "VERSION",
            "LICENSE",
            "READ ME FIRST.txt",
            "wsl/bootstrap.sh",
            f"payload/OpenSciDesk-{version}-linux-{linux_arch}.tar.gz",
            f"payload/OpenSciDesk-{version}-linux-{linux_arch}.tar.gz.sha256",
        )
        name_set = set(names)
        for rel in required:
            if prefix + rel not in name_set:
                raise BundleCheckError(f"missing in Windows zip: {rel}")

        for crlf_rel in ("OpenSciDesk.cmd", "openscidesk.ps1", "VERSION", "READ ME FIRST.txt"):
            data = zf.read(prefix + crlf_rel)
            if b"\r\n" not in data or b"\n" in data.replace(b"\r\n", b""):
                raise BundleCheckError(f"{crlf_rel} must have CRLF line endings")

        ps1_bytes = zf.read(prefix + "openscidesk.ps1")
        if any(b > 0x7F for b in ps1_bytes):
            raise BundleCheckError("openscidesk.ps1 must be strictly ASCII-only")

        boot_bytes = zf.read(prefix + "wsl/bootstrap.sh")
        if b"\r" in boot_bytes:
            raise BundleCheckError("wsl/bootstrap.sh must have LF-only endings")

        ico_bytes = zf.read(prefix + "OpenSciDesk.ico")
        if len(ico_bytes) < 22 or ico_bytes[:4] != b"\x00\x00\x01\x00":
            raise BundleCheckError("OpenSciDesk.ico has invalid ICO header")

        payload_name = f"OpenSciDesk-{version}-linux-{linux_arch}.tar.gz"
        with tempfile.TemporaryDirectory(prefix="osd-verify-windows-") as tmp:
            zf.extractall(tmp)
            root = Path(tmp) / prefix
            payload = root / "payload" / payload_name
            recorded = payload.with_name(payload_name + ".sha256").read_text("ascii")
            check_windows_payload(payload, recorded.split()[0], version, linux_arch)
            payload.unlink()
            check_package_secrets(Path(tmp))
    print(f"[OK] Windows package verified: {zip_path.name}")


@contextlib.contextmanager
def _macos_app_from_target(target: Path) -> Iterator[Path]:
    if target.suffix != ".dmg":
        yield target
        return
    with tempfile.TemporaryDirectory(prefix="osd-dmg-verify-") as mount:
        subprocess.run(
            ["hdiutil", "attach", "-readonly", "-nobrowse", "-mountpoint", mount, str(target)],
            check=True,
            capture_output=True,
        )
        try:
            apps = sorted(Path(mount).glob("*.app"))
            if len(apps) != 1:
                raise BundleCheckError(f"expected 1 .app in DMG, found {len(apps)}")
            yield apps[0]
        finally:
            subprocess.run(["hdiutil", "detach", "-force", mount], check=False, capture_output=True)


def _check_macos_library_paths(binary: Path) -> None:
    result = subprocess.run(["otool", "-L", str(binary)], capture_output=True, text=True)
    if result.returncode:
        raise BundleCheckError(f"otool -L failed for {binary}: {result.stderr.strip()}")
    for line in result.stdout.splitlines():
        if not line.startswith((" ", "\t")):
            continue
        path = line.strip().split(" (", 1)[0]
        if path.startswith(
            ("/Users/", "/root/", "/home/", "/opt/homebrew/", "/opt/local/", "/usr/local/")
        ):
            raise BundleCheckError(f"{binary} links to a build machine library: {path}")


def verify_macos(target: Path) -> None:
    match = re.match(
        r"^OpenSciDesk-(?P<version>[^-]+)-macos-(?P<arch>arm64|x86_64)\.dmg$",
        target.name,
    )
    expected_arch = match.group("arch") if match else None
    with _macos_app_from_target(target) as app:
        contents = app / "Contents"
        launcher = contents / "MacOS" / "OpenSciDesk"
        runtime = contents / "Resources" / "runtime"
        runtime_py = runtime / "bin" / "python3"
        src = contents / "Resources" / "src"
        cli = runtime / "bin" / "openscidesk"
        icns = contents / "Resources" / "app.icns"
        plist_path = contents / "Info.plist"
        for req in (launcher, runtime_py, cli, icns, plist_path):
            if not req.is_file():
                raise BundleCheckError(f"missing macOS bundle item: {req}")
        plist = plistlib.loads(plist_path.read_bytes())
        version = openscidesk_version(src)
        if plist.get("CFBundleIdentifier") != "com.openscidesk.app":
            raise BundleCheckError(f"unexpected CFBundleIdentifier: {plist.get('CFBundleIdentifier')}")
        if plist.get("CFBundleExecutable") != "OpenSciDesk":
            raise BundleCheckError(f"unexpected CFBundleExecutable: {plist.get('CFBundleExecutable')}")
        if plist.get("CFBundleVersion") != version:
            raise BundleCheckError(f"plist version {plist.get('CFBundleVersion')} != {version}")
        if match and match.group("version") != version:
            raise BundleCheckError(f"DMG version {match.group('version')} != {version}")

        file_res = subprocess.run(["file", str(launcher)], capture_output=True, text=True)
        if "Mach-O" not in file_res.stdout:
            raise BundleCheckError(f"launcher is not a Mach-O executable: {file_res.stdout}")

        _check_macos_library_paths(launcher)
        for path in sorted(runtime.rglob("*")):
            if path.suffix in {".dylib", ".so"} and path.is_file():
                _check_macos_library_paths(path)

        sign_res = subprocess.run(["codesign", "--verify", "--deep", str(app)], capture_output=True, text=True)
        if sign_res.returncode != 0:
            raise BundleCheckError(f"codesign verify failed: {sign_res.stderr}")

        check_osd_sources(src)
        check_python_scripts(runtime)
        check_bytecode([runtime / "lib", src])
        check_no_secrets(app, src, [cli])
        verify_runtime(runtime_py, src, cli, version, expected_arch)
    print(f"[OK] macOS bundle verified: {target.name}")


def verify_windows_installer(exe_path: Path) -> None:
    match = re.match(
        r"^OpenSciDesk-(?P<version>[^-]+)-windows-(?P<arch>x86_64|arm64)-setup\.exe$",
        exe_path.name,
    )
    if not match:
        raise BundleCheckError(f"unexpected Windows setup installer name: {exe_path.name}")
    version, winarch = match.group("version"), match.group("arch")
    linux_arch = "aarch64" if winarch == "arm64" else "x86_64"
    expected_version = openscidesk_version(ROOT)
    if version != expected_version:
        raise BundleCheckError(f"installer version {version} != {expected_version}")

    head = exe_path.read_bytes()[:2]
    if head != b"MZ":
        raise BundleCheckError(f"{exe_path.name} is not a PE executable (missing MZ header)")
    file_out = subprocess.run(["file", str(exe_path)], capture_output=True, text=True).stdout
    if "PE32" not in file_out:
        raise BundleCheckError(f"unexpected file(1) output for {exe_path.name}: {file_out!r}")

    with tempfile.TemporaryDirectory(prefix="osd-verify-win-exe-") as tmp:
        res = subprocess.run(
            ["7z", "x", "-y", f"-o{tmp}", str(exe_path)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if res.returncode != 0:
            raise BundleCheckError(f"7z extract of {exe_path.name} failed:\n{res.stdout}\n{res.stderr}")
        root = Path(tmp)
        app_exe = root / "OpenSciDesk.exe"
        ico_path = root / "OpenSciDesk.ico"
        ver_path = root / "VERSION"
        lic_path = root / "LICENSE.txt"
        boot_path = root / "wsl" / "bootstrap.sh"
        rootfs_name = f"openscidesk-wsl-rootfs-{linux_arch}.tar.gz"
        rootfs_path = root / "wsl" / rootfs_name
        rootfs_sha = root / "wsl" / f"{rootfs_name}.sha256"
        payload_name = f"OpenSciDesk-{version}-linux-{linux_arch}.tar.gz"
        payload_path = root / "payload" / payload_name
        payload_sha = root / "payload" / f"{payload_name}.sha256"

        for req in (app_exe, ico_path, ver_path, lic_path, boot_path, rootfs_path, rootfs_sha, payload_path, payload_sha):
            if not req.is_file():
                raise BundleCheckError(f"missing in Windows setup.exe: {req.relative_to(root)}")

        exe_file = subprocess.run(["file", str(app_exe)], capture_output=True, text=True).stdout
        if "PE32+" not in exe_file or "GUI" not in exe_file or "x86-64" not in exe_file:
            raise BundleCheckError(f"OpenSciDesk.exe must be 64-bit GUI PE32+: {exe_file!r}")

        ico_bytes = ico_path.read_bytes()
        if len(ico_bytes) < 22 or ico_bytes[:4] != b"\x00\x00\x01\x00":
            raise BundleCheckError("OpenSciDesk.ico has invalid ICO header")

        if ver_path.read_text("utf-8").strip() != version:
            raise BundleCheckError("VERSION file mismatch in setup.exe")

        if b"\r" in boot_path.read_bytes():
            raise BundleCheckError("wsl/bootstrap.sh must have LF-only endings")

        expected_rootfs = rootfs_sha.read_text("ascii").split()[0]
        actual_rootfs = hashlib.sha256(rootfs_path.read_bytes()).hexdigest()
        if actual_rootfs != expected_rootfs:
            raise BundleCheckError(f"rootfs sha256 mismatch: {actual_rootfs} != {expected_rootfs}")

        with tarfile.open(rootfs_path, "r:gz") as tf:
            norm_members = {m.lstrip("./") for m in tf.getnames()}
            for required in ("etc/wsl.conf", "usr/bin/bwrap", "usr/bin/ssh"):
                if required not in norm_members:
                    raise BundleCheckError(f"WSL rootfs missing {required}")
            wsl_conf_member = next(m for m in tf.getmembers() if m.name.lstrip("./") == "etc/wsl.conf")
            wsl_conf_text = tf.extractfile(wsl_conf_member).read().decode("utf-8", "replace")
            if "default=openscidesk" not in wsl_conf_text:
                raise BundleCheckError("etc/wsl.conf does not set default=openscidesk")

        recorded = payload_sha.read_text("ascii").split()[0]
        check_windows_payload(payload_path, recorded, version, linux_arch)
        payload_path.unlink()
        rootfs_path.unlink()
        check_package_secrets(root)
    print(f"[OK] Windows installer verified: {exe_path.name}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--linux", type=Path)
    parser.add_argument("--windows", type=Path)
    parser.add_argument("--windows-installer", type=Path)
    parser.add_argument("--macos", type=Path)
    args = parser.parse_args()
    if not any((args.linux, args.windows, args.windows_installer, args.macos)):
        parser.error("pass at least one of --linux, --windows, --windows-installer, or --macos")
    if args.linux:
        verify_linux(args.linux)
    if args.windows:
        verify_windows(args.windows)
    if args.windows_installer:
        verify_windows_installer(args.windows_installer)
    if args.macos:
        verify_macos(args.macos)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
