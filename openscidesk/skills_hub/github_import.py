"""GitHub SKILL.md discovery, selective installation, and manual update checks."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from openscidesk.domain_packs.skill_importer import (
    _GITHUB_REF,
    _GITHUB_SPEC,
    _PERMITTED,
    SKILL_FILE_NAME,
    Fetcher,
    FoundSkill,
    SkillImporter,
    _safe_rel,
    _scan_github_found,
)


def _normalize_repo_and_ref(repo: str, ref: str | None = None) -> tuple[str, str]:
    match = _GITHUB_SPEC.match(str(repo or "").strip())
    if match is None:
        raise ValueError("repo must look like owner/repo[@ref]")
    owner, name, inline_ref = match.group(1), match.group(2), match.group(3)
    raw_ref = str(inline_ref or ref or "HEAD").strip()
    if (
        ".." in owner
        or ".." in name
        or ".." in raw_ref
        or _GITHUB_REF.fullmatch(raw_ref) is None
    ):
        raise ValueError("invalid GitHub repository or ref")
    return f"{owner}/{name}", raw_ref


def _compute_skill_digest(skill: FoundSkill) -> str:
    files = skill.read_files()
    nested = {
        Path(name).parent
        for name in files
        if name != SKILL_FILE_NAME and Path(name).name == SKILL_FILE_NAME
    }
    digest = hashlib.sha256()
    for rel in sorted(files):
        if any(parent in nested for parent in Path(rel).parents):
            continue
        safe = _safe_rel(rel)
        if safe is None:
            continue
        digest.update(safe.encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(files[rel]).digest())
    return digest.hexdigest()


def _license_block_reason(license_id: str) -> str | None:
    cleaned = str(license_id or "").strip()
    if cleaned.lower() in _PERMITTED:
        return None
    if cleaned:
        return f"disallowed license: {cleaned}"
    return "missing open-source license declaration"


def preview_github_repo(
    repo: str,
    ref: str | None = None,
    *,
    data_dir: Path | str,
    fetcher: Fetcher | None = None,
) -> dict[str, Any]:
    """List repository skills with license and installation state."""
    canonical_repo, ref_value = _normalize_repo_and_ref(repo, ref)
    importer = SkillImporter(data_dir)
    installed = {row["name"]: row for row in importer.list_skills()}
    found = _scan_github_found(canonical_repo, ref_value, fetcher)
    rows: list[dict[str, Any]] = []
    for skill in found:
        blocked = _license_block_reason(skill.license)
        existing = installed.get(skill.name)
        remote_sha = _compute_skill_digest(skill)
        rows.append(
            {
                "name": skill.name,
                "description": skill.description,
                "license": skill.license,
                "source_entry": skill.source_entry,
                "permitted": blocked is None,
                "blocked_reason": blocked,
                "already_installed": existing is not None,
                "installed_sha256": existing.get("imported_sha256")
                if existing
                else None,
                "remote_sha256": remote_sha,
                "update_available": bool(
                    existing and existing.get("imported_sha256") != remote_sha
                ),
            }
        )
    return {
        "ok": True,
        "repo": canonical_repo,
        "ref": ref_value,
        "skills": rows,
    }


def install_github_skills(
    repo: str,
    ref: str | None = None,
    skill_names: Iterable[str] | None = None,
    *,
    data_dir: Path | str,
    overwrite: bool = False,
    fetcher: Fetcher | None = None,
) -> dict[str, Any]:
    """Install selected open-source skills into the caller's library."""
    canonical_repo, ref_value = _normalize_repo_and_ref(repo, ref)
    importer = SkillImporter(data_dir)
    installed_map = {row["name"]: row for row in importer.list_skills()}
    found = _scan_github_found(canonical_repo, ref_value, fetcher)
    by_name = {skill.name: skill for skill in found}

    if skill_names is None:
        selected_names = [
            skill.name
            for skill in found
            if _license_block_reason(skill.license) is None
        ]
    else:
        selected_names = [
            str(name).strip() for name in skill_names if str(name).strip()
        ]
    if not selected_names:
        raise ValueError("select at least one permitted skill to install")

    to_install: list[FoundSkill] = []
    for name in selected_names:
        skill = by_name.get(name)
        if skill is None:
            raise KeyError(f"skill not found in repository: {name}")
        blocked = _license_block_reason(skill.license)
        if blocked is not None:
            raise ValueError(f"refused to install {name}: {blocked}")
        if name in installed_map and not overwrite:
            raise ValueError(
                f"skill already installed: {name} (enable overwrite to replace)"
            )
        to_install.append(skill)

    records = [importer._install(skill, overwrite=overwrite) for skill in to_install]

    return {
        "ok": True,
        "repo": canonical_repo,
        "ref": ref_value,
        "installed": records,
    }


def list_github_bundles(data_dir: Path | str) -> list[dict[str, Any]]:
    """Group installed GitHub-sourced skills by repository and ref."""
    importer = SkillImporter(data_dir)
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for row in importer.list_skills():
        source = str(row.get("source") or "")
        repo = str(row.get("source_repo") or "").strip()
        if not source.startswith("github:") and not repo:
            continue
        if not repo and source.startswith("github:"):
            repo = source[7:].partition("@")[0]
        ref = (
            str(row.get("source_ref") or source.partition("@")[2] or "HEAD").strip()
            or "HEAD"
        )
        key = (repo, ref)
        bundle = grouped.setdefault(
            key,
            {
                "repo": repo,
                "ref": ref,
                "skills": [],
                "imported_at": row.get("imported_at"),
            },
        )
        bundle["skills"].append(
            {
                "name": row["name"],
                "license": row.get("license"),
                "imported_sha256": row.get("imported_sha256"),
                "enabled": bool(row.get("enabled", True)),
            }
        )
    return sorted(grouped.values(), key=lambda item: (item["repo"], item["ref"]))


def check_github_updates(
    data_dir: Path | str,
    *,
    repo: str | None = None,
    fetcher: Fetcher | None = None,
) -> dict[str, Any]:
    """Manually check installed GitHub skill bundles against remote tarball digests."""
    bundles = list_github_bundles(data_dir)
    if repo:
        canonical_target, _ = _normalize_repo_and_ref(repo)
        bundles = [bundle for bundle in bundles if bundle["repo"] == canonical_target]

    checked: list[dict[str, Any]] = []
    updates_count = 0
    for bundle in bundles:
        preview = preview_github_repo(
            bundle["repo"],
            bundle["ref"],
            data_dir=data_dir,
            fetcher=fetcher,
        )
        remote_by_name = {item["name"]: item for item in preview["skills"]}
        skill_statuses: list[dict[str, Any]] = []
        bundle_has_update = False
        for local_skill in bundle["skills"]:
            remote = remote_by_name.get(local_skill["name"])
            update_available = bool(
                remote
                and remote.get("permitted")
                and remote.get("remote_sha256") != local_skill.get("imported_sha256")
            )
            if update_available:
                bundle_has_update = True
                updates_count += 1
            skill_statuses.append(
                {
                    **local_skill,
                    "remote_sha256": remote.get("remote_sha256") if remote else None,
                    "update_available": update_available,
                    "missing_remotely": remote is None,
                }
            )
        checked.append(
            {
                "repo": bundle["repo"],
                "ref": bundle["ref"],
                "update_available": bundle_has_update,
                "skills": skill_statuses,
            }
        )
    return {"ok": True, "bundles": checked, "updates_count": updates_count}
