"""Exercise the release audit in isolated repositories."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/audit_open_source_cleanliness.py"


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True)


def run_audit(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(repo / "scripts" / SCRIPT.name), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Audit Fixture")
    git(tmp_path, "config", "user.email", "audit@example.org")
    git(tmp_path, "config", "commit.gpgsign", "false")
    (tmp_path / "scripts").mkdir()
    shutil.copyfile(SCRIPT, tmp_path / "scripts" / SCRIPT.name)
    (tmp_path / "LICENSE").write_text(
        "MIT License\n\nPermission is hereby granted\n", encoding="utf-8"
    )
    (tmp_path / "NOTICE").write_text(
        "PKU-YuanGroup/OpenAI4S\nzotero-docx\nK-Dense-AI/k-dense-byok\n"
        "synthetic-sciences/openscience\n",
        encoding="utf-8",
    )
    for name in ("README.md", "README_zh.md", "SECURITY.md"):
        (tmp_path / name).write_text(
            "https://science.example.org -> http://127.0.0.1:8760\n"
            "Contact: audit@example.org\n",
            encoding="utf-8",
        )
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "Clean fixture")
    return tmp_path


def test_clean_repository_passes_in_text_and_json(repo: Path) -> None:
    text = run_audit(repo)
    assert text.returncode == 0, text.stdout + text.stderr
    assert "0 finding(s)" in text.stdout

    structured = run_audit(repo, "--json")
    assert structured.returncode == 0, structured.stdout + structured.stderr
    assert json.loads(structured.stdout) == {"ok": True, "findings": []}


def test_staged_content_is_checked_after_worktree_is_cleaned(repo: Path) -> None:
    name = "staged.txt"
    (repo / name).write_text("tv" + "ly-" + "A" * 27, encoding="utf-8")
    git(repo, "add", name)
    (repo / name).write_text("Safe working copy\n", encoding="utf-8")

    result = run_audit(repo, "--json")
    assert result.returncode == 1, result.stdout + result.stderr
    assert json.loads(result.stdout)["findings"] == [
        {"path": name, "rule": "provider-key", "line": 1, "revision": None}
    ]


@pytest.mark.parametrize(
    ("value", "rule"),
    [
        *[
            ("".join(parts) + "A" * 27, "provider-key")
            for parts in (("sk", "-ant-"), ("sk", "-proj-"), ("nv", "api-"), ("tv", "ly-"), ("AI", "zaSy"))
        ],
        ("-----" + "BEGIN " + "OPENSSH " + "PRIVATE KEY-----", "private-key"),
        ("-----" + "BEGIN " + "RSA " + "PRIVATE KEY-----", "private-key"),
        ("Bearer " + "f" * 36, "bearer-token"),
        (".".join(("10", "0", "3", "8")), "private-ip"),
        (".".join(("100", "100", "24", "8")), "private-ip"),
        ("node" + ".internal", "private-domain"),
        ("fixture" + "@" + "gmail.com", "personal-email"),
        ("license: " + "Proprietary", "proprietary-skill"),
        ("https://" + "log." + "openai4s.org/v1/events", "upstream-telemetry"),
    ],
)
def test_finds_tracked_changes_and_redacts_matches(repo: Path, value: str, rule: str) -> None:
    name = "SKILL.md" if rule == "proprietary-skill" else "settings.py"
    path = repo / name
    path.write_text("\n", encoding="utf-8")
    git(repo, "add", name)
    path.write_text(f"{value}\n", encoding="utf-8")
    result = run_audit(repo, "--json")
    assert result.returncode == 1, result.stdout + result.stderr
    assert value not in result.stdout
    assert {"path": name, "line": 1, "rule": rule, "revision": None} in json.loads(result.stdout)["findings"]


def test_deleted_file_is_found_in_history(repo: Path) -> None:
    name = "old.py"
    (repo / name).write_text("sk" + "-ant-" + "A" * 27, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-qm", "Add credential-shaped fixture")
    git(repo, "rm", name)
    git(repo, "commit", "-qm", "Delete fixture")

    result = run_audit(repo, "--json")
    assert result.returncode == 1, result.stdout + result.stderr
    (finding,) = json.loads(result.stdout)["findings"]
    assert (finding["path"], finding["rule"]) == (name, "provider-key")
    assert finding["revision"]


def test_checks_files_modules_and_release_documents(repo: Path) -> None:
    (repo / "LICENSE").write_text("Different license\n", encoding="utf-8")
    (repo / "NOTICE").write_text("Incomplete notice\n", encoding="utf-8")
    (repo / "SECURITY.md").write_text("\n", encoding="utf-8")
    (repo / "payload.so").write_bytes(b"\x00\x01")
    (repo / ("mhs" + "_lab.py")).touch()
    (repo / "local.p12").touch()
    git(repo, "add", ".")

    result = run_audit(repo, "--json")
    assert result.returncode == 1, result.stdout + result.stderr
    assert {item["rule"] for item in json.loads(result.stdout)["findings"]} == {
        "credential-file", "mit-license", "opaque-binary", "removed-module",
        "required-attribution", "required-document",
    }
