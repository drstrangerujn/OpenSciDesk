#!/usr/bin/env python3
"""Assign pre-team Skill packages, import records and version history to one account."""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from uuid import uuid4

from openai4s.storage.skills import _installation_id
from openscidesk.domain_packs.registry import LOCAL_OWNER, owner_data_dir
from openscidesk.domain_packs.skill_importer import SkillImporter

_ASSIGNMENT = "osd.skills_legacy_owner"
_LIBRARIES = ("user-skills", "imported_skills")


def _directories(root: Path, *, ignored: frozenset[str] = frozenset()) -> list[Path]:
    if root.is_symlink():
        raise ValueError("Skill library is a symlink")
    if not root.exists():
        return []
    packages = []
    for entry in root.iterdir():
        if entry.name in ignored or entry.name.startswith("."):
            continue
        if entry.is_symlink() or not entry.is_dir():
            raise ValueError("unexpected entry in Skill library")
        for child in entry.rglob("*"):
            if child.is_symlink() or not (child.is_file() or child.is_dir()):
                raise ValueError("unsupported entry inside a Skill package")
        packages.append(entry)
    return packages


def _collect_sources(
    data_dir: Path, target: Path
) -> tuple[dict[str, list[Path]], dict]:
    folders: dict[str, list[Path]] = {name: [] for name in _LIBRARIES}
    registry: dict = {"skills": {}}
    local = owner_data_dir(data_dir, LOCAL_OWNER)
    sources = (data_dir, local)
    if any(source.is_symlink() for source in (*sources, target, target.parent)):
        raise ValueError("unsafe private Skill storage")
    for name in _LIBRARIES:
        destination = target / name
        if destination.is_symlink() or (
            destination.exists()
            and (not destination.is_dir() or any(destination.iterdir()))
        ):
            raise ValueError("target Skill library must be empty")
        for source in sources:
            root = source / name
            ignored = (
                frozenset({"registry.json"})
                if name == "imported_skills"
                else frozenset()
            )
            folders[name].extend(_directories(root, ignored=ignored))
        if len({path.name.casefold() for path in folders[name]}) != len(folders[name]):
            raise ValueError("legacy Skill directories conflict")
    available = {path.name for path in folders["imported_skills"]}
    for source in sources:
        for record in SkillImporter(source).list_skills():
            name = record["name"]
            if name not in available or name in registry["skills"]:
                raise ValueError("legacy import records conflict or lack a package")
            registry["skills"][name] = {
                **record,
                "path": str(target / "imported_skills" / name),
            }
    return folders, registry


def _copy_history(
    connection: sqlite3.Connection, installations: list[sqlite3.Row], owner: str
) -> None:
    for row in installations:
        installation = dict(row)
        old_id = installation["installation_id"]
        installation_id = _installation_id(
            "personal", owner, installation["normalized_name"]
        )
        connection.execute(
            "INSERT INTO skill_installations "
            "(installation_id,scope,scope_id,name,normalized_name,slug,"
            "active_version_id,created_at,updated_at) "
            "VALUES (:installation_id,:scope,:scope_id,:name,:normalized_name,:slug,"
            ":active_version_id,:created_at,:updated_at)",
            {**installation, "installation_id": installation_id, "scope_id": owner},
        )
        events = connection.execute(
            "SELECT event,from_version_id,to_version_id,metadata,created_at "
            "FROM skill_installation_events WHERE installation_id=? ORDER BY rowid",
            (old_id,),
        ).fetchall()
        connection.executemany(
            "INSERT INTO skill_installation_events "
            "(event_id,installation_id,event,from_version_id,"
            "to_version_id,metadata,created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                (f"skill-event-{uuid4().hex}", installation_id, *event)
                for event in events
            ],
        )


def migrate(data_dir: Path, team_user_id: str, *, apply: bool = False) -> dict:
    data_dir = data_dir.expanduser().resolve()
    target = owner_data_dir(data_dir, team_user_id)
    database = data_dir / "openai4s.db"
    mode = "rw" if apply else "ro"
    with closing(sqlite3.connect(f"{database.as_uri()}?mode={mode}", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        if (
            team_user_id == LOCAL_OWNER
            or not conn.execute(
                "SELECT 1 FROM users WHERE id=? AND disabled=0", (team_user_id,)
            ).fetchone()
        ):
            raise ValueError("target team account is missing or disabled")
        assigned = conn.execute(
            "SELECT value FROM settings WHERE key=?", (_ASSIGNMENT,)
        ).fetchone()
        if assigned is not None:
            if assigned["value"] != team_user_id:
                raise ValueError(
                    "legacy Skills have already been assigned to another account"
                )
            return {"applied": False, "already_migrated": True}
        folders, registry = _collect_sources(data_dir, target)
        installations = conn.execute(
            "SELECT * FROM skill_installations WHERE scope='personal' AND scope_id=''"
        ).fetchall()
        if (
            installations
            and conn.execute(
                "SELECT 1 FROM skill_installations "
                "WHERE scope='personal' AND scope_id=?",
                (target.name,),
            ).fetchone()
        ):
            raise ValueError("target already has personal Skill version history")
        report = {
            "applied": False,
            "user_packages": len(folders["user-skills"]),
            "import_records": len(registry["skills"]),
            "versioned_installations": len(installations),
        }
        if not apply:
            return report
        target.parent.mkdir(mode=0o700, exist_ok=True)
        target.mkdir(mode=0o700, exist_ok=True)
        installed: list[Path] = []
        empty_before = {name for name in _LIBRARIES if (target / name).is_dir()}
        try:
            with TemporaryDirectory(dir=target) as temp:
                for name, packages in folders.items():
                    if not packages:
                        continue
                    stage = Path(temp) / name
                    stage.mkdir(mode=0o700)
                    for package in packages:
                        shutil.copytree(package, stage / package.name)
                    if name == "imported_skills":
                        (stage / "registry.json").write_text(
                            json.dumps(registry, ensure_ascii=False, indent=2),
                            encoding="utf-8",
                        )
                    destination = target / name
                    stage.replace(destination)
                    installed.append(destination)
                _copy_history(conn, installations, target.name)
                names = {path.name.casefold() for path in folders["user-skills"]}
                names.update(name.casefold() for name in registry["skills"])
                names.update(row["name"].casefold() for row in installations)
                conn.executemany(
                    "INSERT OR IGNORE INTO capability_states "
                    "(kind,name,normalized_name,scope,scope_id,enabled,"
                    "metadata,created_at,updated_at) "
                    "SELECT ?,name,normalized_name,scope,scope_id,enabled,"
                    "metadata,created_at,updated_at FROM capability_states "
                    "WHERE kind='skill' AND scope='global' AND normalized_name=?",
                    [(f"skill:personal:{target.name}", name) for name in names],
                )
                conn.execute(
                    "INSERT INTO settings (key,value,updated_at) VALUES (?,?,?)",
                    (_ASSIGNMENT, team_user_id, int(time() * 1000)),
                )
                conn.commit()
        except Exception:
            for destination in installed:
                shutil.rmtree(destination)
                if destination.name in empty_before:
                    destination.mkdir(mode=0o700)
            raise
        return {**report, "applied": True}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--team-user-id", required=True)
    parser.add_argument(
        "--apply", action="store_true", help="copy while the daemon is stopped"
    )
    args = parser.parse_args()
    try:
        result = migrate(args.data_dir, args.team_user_id, apply=args.apply)
    except ValueError as exc:
        parser.exit(1, f"Migration refused: {exc}\n")
    except (OSError, sqlite3.Error):
        parser.exit(
            1, "Migration failed. Check the backup and destination permissions.\n"
        )
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
