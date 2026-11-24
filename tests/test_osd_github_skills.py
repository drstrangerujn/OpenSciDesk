"""Tests for GitHub skill preview, selective install, Proprietary blocking, and update detection."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest

from openscidesk.skills_hub import (
    check_github_updates,
    install_github_skills,
    list_github_bundles,
    preview_github_repo,
)


def _tar_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for path, data in files.items():
            info = tarfile.TarInfo(name=path)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_github_skill_preview_install_and_update_flow(tmp_path: Path):
    v1_tar = _tar_bytes(
        {
            "repo-main/skills/clean-elisa/SKILL.md": (
                b"---\nname: clean-elisa\ndescription: Clean MIT ELISA helper\nlicense: MIT\n---\n\n# Body v1\n"
            ),
            "repo-main/skills/closed-prop/SKILL.md": (
                b"---\nname: closed-prop\ndescription: Proprietary skill\nlicense: Proprietary\n---\n\n# Blocked\n"
            ),
        }
    )
    v2_tar = _tar_bytes(
        {
            "repo-main/skills/clean-elisa/SKILL.md": (
                b"---\nname: clean-elisa\ndescription: Clean MIT ELISA helper v2\nlicense: MIT\n---\n\n# Body v2\n"
            ),
        }
    )

    preview = preview_github_repo("example-org/science-skills", data_dir=tmp_path, fetcher=lambda _u: v1_tar)
    by_name = {row["name"]: row for row in preview["skills"]}
    assert by_name["clean-elisa"]["permitted"] is True
    assert by_name["clean-elisa"]["blocked_reason"] is None
    assert by_name["closed-prop"]["permitted"] is False
    assert "Proprietary" in by_name["closed-prop"]["blocked_reason"]

    # Trying to install Proprietary skill fails closed
    with pytest.raises(ValueError, match="disallowed license"):
        install_github_skills(
            "example-org/science-skills",
            skill_names=["closed-prop"],
            data_dir=tmp_path,
            fetcher=lambda _u: v1_tar,
        )

    # Install MIT skill cleanly + verify user-skills mirror and origin file
    installed = install_github_skills(
        "example-org/science-skills",
        skill_names=["clean-elisa"],
        data_dir=tmp_path,
        fetcher=lambda _u: v1_tar,
    )
    assert len(installed["installed"]) == 1
    assert (tmp_path / "user-skills" / "clean-elisa" / "SKILL.md").is_file()
    origin = json.loads(
        (tmp_path / "imported_skills" / "clean-elisa" / ".osd-github-origin.json").read_text()
    )
    assert origin["repo"] == "example-org/science-skills"

    bundles = list_github_bundles(tmp_path)
    assert len(bundles) == 1 and bundles[0]["repo"] == "example-org/science-skills"

    # Without overwrite=True, re-installing same skill raises conflict
    with pytest.raises(ValueError, match="already installed"):
        install_github_skills(
            "example-org/science-skills",
            skill_names=["clean-elisa"],
            data_dir=tmp_path,
            overwrite=False,
            fetcher=lambda _u: v2_tar,
        )

    # Manual check-for-updates detects upstream content change without mutating disk
    updates = check_github_updates(tmp_path, fetcher=lambda _u: v2_tar)
    assert updates["updates_count"] == 1
    assert updates["bundles"][0]["update_available"] is True

    # Invalid repo/ref rejected cleanly
    with pytest.raises(ValueError):
        preview_github_repo("../../bad", data_dir=tmp_path, fetcher=lambda _u: v1_tar)
    with pytest.raises(ValueError):
        preview_github_repo("org/repo", ref="../main", data_dir=tmp_path, fetcher=lambda _u: v1_tar)
