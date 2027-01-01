"""Desktop bundle contract for the v0.6.0 modules, bundled skills and build scripts."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DESKTOP_DIR = ROOT / "scripts" / "desktop"

from scripts.desktop import verify_bundles as verify  # noqa: E402

V060_MODULES = (
    "openscidesk/v1_app.py",
    "openscidesk/cli.py",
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

ALLOWED_IPS = re.compile(
    r"^(?:127\.\d{1,3}\.\d{1,3}\.\d{1,3}|0\.0\.0\.0"
    r"|192\.0\.2\.\d{1,3}|198\.51\.100\.\d{1,3}|203\.0\.113\.\d{1,3})$"
)
IPV4_RE = re.compile(r"(?<![\w.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![\w.])")

SSH_CREDENTIAL_PATTERNS = (
    r"\bsshpass\b",
    r"StrictHostKeyChecking\s*=\s*no",
    r"\bIdentityFile\b",
    r"\bIdentityAgent\b",
    r"\bssh://[^\s/:@]+:[^\s/@]+@",
    r"\bid_rsa\b",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    r"\bssh\s+[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+",
)

TEXT_SUFFIXES = {
    ".sh",
    ".rs",
    ".py",
    ".ps1",
    ".cmd",
    ".bat",
    ".nsi",
    ".txt",
    ".md",
    ".toml",
    ".manifest",
}


def _minimal_source_tree(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    for rel in (*verify.REQUIRED_OSD_SOURCES, *verify.REQUIRED_BUNDLED_SKILLS):
        path = src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("payload = True\n", encoding="utf-8")
    return src


@pytest.fixture
def minimal_src(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # The full bundle contract (bioskills hashes, web assets) is exercised
    # against the real repo tree; the fake tree isolates these source checks.
    monkeypatch.setattr(verify, "check_sources", lambda _src: 0)
    return _minimal_source_tree(tmp_path)


def test_check_osd_sources_passes_on_repo_tree() -> None:
    verify.check_osd_sources(ROOT)


def test_check_osd_sources_accepts_minimal_tree(minimal_src: Path) -> None:
    verify.check_osd_sources(minimal_src)


@pytest.mark.parametrize("rel", V060_MODULES)
def test_missing_v060_module_rejected(minimal_src: Path, rel: str) -> None:
    assert rel in verify.REQUIRED_OSD_SOURCES
    (minimal_src / rel).unlink()
    with pytest.raises(verify.BundleCheckError, match=re.escape(rel)):
        verify.check_osd_sources(minimal_src)


@pytest.mark.parametrize("rel", verify.REQUIRED_BUNDLED_SKILLS)
def test_missing_bundled_skill_rejected(minimal_src: Path, rel: str) -> None:
    (minimal_src / rel).unlink()
    with pytest.raises(verify.BundleCheckError, match="missing bundled skill file"):
        verify.check_osd_sources(minimal_src)


@pytest.mark.parametrize("rel", verify.REQUIRED_BUNDLED_SKILLS)
def test_empty_bundled_skill_rejected(minimal_src: Path, rel: str) -> None:
    (minimal_src / rel).write_text("", encoding="utf-8")
    with pytest.raises(verify.BundleCheckError, match="empty bundled skill file"):
        verify.check_osd_sources(minimal_src)


def test_required_runtime_imports_cover_v060_stdlib_modules() -> None:
    assert verify.OSD_STDLIB_SMOKE_IMPORTS == (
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


def test_bundled_skills_listed() -> None:
    assert verify.REQUIRED_BUNDLED_SKILLS == (
        "skills/cn-academic-writing/SKILL.md",
        "skills/cn-academic-writing/scripts/cn_writing_check.py",
        "skills/cn-academic-writing/scripts/humanizer_check.py",
    )


def test_desktop_manifest_imports_parses_cleanly() -> None:
    imports = verify.desktop_manifest_imports()
    assert imports
    assert len(imports) == len(set(imports))
    assert "jwt" in imports


def test_verify_bundles_is_stdlib_plus_bundle_contract() -> None:
    tree = ast.parse(
        (DESKTOP_DIR / "verify_bundles.py").read_text(encoding="utf-8")
    )
    allowed = set(sys.stdlib_module_names) | {"bundle_contract"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= allowed, imported - allowed


def test_macos_and_linux_builders_package_skills_sources() -> None:
    for script in ("build_macos_app.sh", "build_linux_bundle.sh"):
        text = (DESKTOP_DIR / script).read_text(encoding="utf-8")
        assert '"$REPO_ROOT/skills"' in text, script
        assert '"$SRC/"' in text, script
        assert not re.search(r"--exclude\s+['\"]?skills", text), script


def test_slim_desktop_builds_exclude_ketcher_and_full_builds_keep_it() -> None:
    for script in ("build_macos_app.sh", "build_linux_bundle.sh"):
        text = (DESKTOP_DIR / script).read_text(encoding="utf-8")
        assert 'if [ "${BUNDLE_PROFILE:-slim}" != "full" ]; then' in text, script
        assert "--exclude '/openscidesk/webui/vendor/ketcher'" in text, script
        assert '"${EXTRA_RSYNC_EXCLUDES[@]}"' in text, script


def test_windows_scripts_wrap_the_linux_payload() -> None:
    app = (DESKTOP_DIR / "build_windows_app.sh").read_text(encoding="utf-8")
    assert "build_linux_bundle.sh" in app
    assert "$APP_NAME-$VERSION-linux-$ARCH.tar.gz" in app
    assert 'cp "$PAYLOAD" "$PKG/payload/$PAYLOAD_NAME"' in app
    # The Windows zip carries the Linux tarball rather than rsyncing sources itself.
    assert "rsync" not in app

    installer = (DESKTOP_DIR / "build_windows_installer.sh").read_text(
        encoding="utf-8"
    )
    assert "build_linux_bundle.sh" in installer
    assert "$APP_NAME-$VERSION-linux-$ARCH.tar.gz" in installer
    assert 'cp "$PAYLOAD" "$STAGE/payload/$PAYLOAD_BASENAME"' in installer
    assert "rsync" not in installer


def _strip_rust_cfg_test(text: str) -> str:
    """Drop #[cfg(test)] items: test-only fixtures are not shipped runtime code."""
    lines = text.splitlines()
    kept: list[str] = []
    i = 0
    while i < len(lines):
        if lines[i].strip() == "#[cfg(test)]":
            i += 1
            depth = 0
            started = False
            while i < len(lines):
                for ch in lines[i]:
                    if ch == "{":
                        depth += 1
                        started = True
                    elif ch == "}":
                        depth -= 1
                line = lines[i]
                i += 1
                if started and depth <= 0:
                    break
                if not started and line.strip().endswith(";"):
                    break
            continue
        kept.append(lines[i])
        i += 1
    return "\n".join(kept)


def _scan_text_files() -> list[tuple[Path, str]]:
    results: list[tuple[Path, str]] = []
    for path in sorted(DESKTOP_DIR.rglob("*")):
        if not path.is_file():
            continue
        if any(part in {"target", "__pycache__", "node_modules", ".build"} for part in path.parts):
            continue
        if path.suffix not in TEXT_SUFFIXES:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix == ".rs":
            text = _strip_rust_cfg_test(text)
        results.append((path, text))
    return results


def test_desktop_tree_has_no_private_or_hospital_ip_literals() -> None:
    offenders: list[str] = []
    for path, text in _scan_text_files():
        for line_no, line in enumerate(text.splitlines(), start=1):
            if "version" in line.lower():
                continue
            for match in IPV4_RE.finditer(line):
                if ALLOWED_IPS.match(match.group(0)):
                    continue
                offenders.append(
                    f"{path.relative_to(ROOT)}:{line_no}: {match.group(0)}"
                )
    assert offenders == []


def test_desktop_tree_has_no_hardcoded_ssh_host_credentials() -> None:
    patterns = [re.compile(p) for p in SSH_CREDENTIAL_PATTERNS]
    offenders: list[str] = []
    for path, text in _scan_text_files():
        for line_no, line in enumerate(text.splitlines(), start=1):
            for pattern in patterns:
                if pattern.search(line):
                    offenders.append(
                        f"{path.relative_to(ROOT)}:{line_no}: {pattern.pattern}"
                    )
    assert offenders == []
