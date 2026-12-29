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


def test_history_blob_dedup_preserves_multi_path_exemptions_and_empty_secret(repo: Path) -> None:
    secret_body = "sk" + "-ant-" + "B" * 27 + "\n"
    (repo / "tests").mkdir()
    (repo / "src").mkdir()
    (repo / "tests" / "a.py").write_text(secret_body, encoding="utf-8")
    (repo / "src" / "a.py").write_text(secret_body, encoding="utf-8")
    (repo / "skills" / "demo").mkdir(parents=True)
    prop = "license: " + "Proprietary\n"
    (repo / "README.md").write_text(prop, encoding="utf-8")
    (repo / "skills" / "demo" / "SKILL.md").write_text(prop, encoding="utf-8")
    (repo / ".env").write_text("", encoding="utf-8")
    (repo / "empty.p12").write_text("", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Add multi-path and zero-byte fixtures")
    git(repo, "rm", "-f", "tests/a.py", "src/a.py", "skills/demo/SKILL.md", ".env", "empty.p12")
    (repo / "README.md").write_text("Clean README\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-qm", "Clean history fixtures")

    result = run_audit(repo, "--json")
    assert result.returncode == 1, result.stdout + result.stderr
    findings = {(f["path"], f["rule"]) for f in json.loads(result.stdout)["findings"]}
    assert ("src/a.py", "provider-key") in findings
    assert ("tests/a.py", "provider-key") not in findings
    assert ("skills/demo/SKILL.md", "proprietary-skill") in findings
    assert ("README.md", "proprietary-skill") not in findings
    assert (".env", "credential-file") in findings
    assert ("empty.p12", "credential-file") in findings


def test_history_owner_blocklist_still_fires_inside_mhs_lab(repo: Path, tmp_path: Path, monkeypatch) -> None:
    blocklist = tmp_path / "owner.txt"
    blocklist.write_text("INTERNAL_OWNER_TOKEN\n", encoding="utf-8")
    (repo / "openai4s" / "mhs_lab").mkdir(parents=True)
    (repo / "openai4s" / "mhs_lab" / "legacy.py").write_text(
        "x = 'INTERNAL_OWNER_TOKEN'\n", encoding="utf-8"
    )
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Add legacy file")
    git(repo, "rm", "-r", "openai4s")
    git(repo, "commit", "-qm", "Remove legacy file")

    monkeypatch.setenv("OSD_AUDIT_BLOCKLIST_FILE", str(blocklist))
    result = run_audit(repo, "--json")
    assert result.returncode == 1, result.stdout + result.stderr
    findings = json.loads(result.stdout)["findings"]
    assert any(
        f["path"] == "openai4s/mhs_lab/legacy.py"
        and f["rule"] == "owner-blocklist-1"
        and f["revision"]
        for f in findings
    )


def test_list_cells_tail_matches_list_cells_slice(tmp_path: Path) -> None:
    from openai4s.store import Store

    s = Store(tmp_path / "cells.db")
    try:
        fid = s.new_frame(project_id="p1")
        for i in range(25):
            s.log_cell(
                frame_id=fid,
                code=f"print({i})",
                result={"stdout": str(i), "stderr": "", "error": None},
                root_frame_id=fid,
                cell_index=i + 1,
            )
        full = s.list_cells(fid)
        for after in (0, 5, 13, 24, 25, 99):
            assert s.list_cells_tail(fid, after_count=after, limit=12) == full[after:][-12:]
    finally:
        s.close()


def test_docker_internal_allowed_but_other_internal_rejected(repo: Path) -> None:
    (repo / "docker_host.py").write_text('url = "http://host.docker.internal:8080"\n', encoding="utf-8")
    git(repo, "add", "docker_host.py")
    git(repo, "commit", "-qm", "Allow docker desktop loopback alias")
    ok_res = run_audit(repo, "--json")
    assert ok_res.returncode == 0, ok_res.stdout + ok_res.stderr

    (repo / "bad_host.py").write_text('url = "http://evil.host.docker.internal:8080"\n', encoding="utf-8")
    git(repo, "add", "bad_host.py")
    bad_res = run_audit(repo, "--json")
    assert bad_res.returncode == 1, bad_res.stdout + bad_res.stderr
    assert any(
        f["path"] == "bad_host.py" and f["rule"] == "private-domain"
        for f in json.loads(bad_res.stdout)["findings"]
    )


def test_ephemeral_t3_checkpoints_excluded_from_history_audit(repo: Path) -> None:
    secret_file = repo / "scratch_secret.py"
    secret_file.write_text("sk" + "-ant-" + "C" * 27 + "\n", encoding="utf-8")
    git(repo, "add", "scratch_secret.py")
    git(repo, "commit", "-qm", "Temporary checkpoint commit")
    ckpt_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    git(repo, "update-ref", "refs/t3/orchestration-v2/checkpoints/test/ordinal/0", ckpt_sha)
    git(repo, "reset", "--hard", "HEAD~1")

    res = run_audit(repo, "--json")
    assert res.returncode == 0, res.stdout + res.stderr
    assert json.loads(res.stdout) == {"ok": True, "findings": []}
