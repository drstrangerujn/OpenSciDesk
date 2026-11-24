#!/usr/bin/env python3
"""Copy one instance's pre-privacy domain packs to an explicitly chosen owner."""

from __future__ import annotations

import argparse
import ast
import json
import sqlite3
from pathlib import Path

from openscidesk.domain_packs.registry import (
    LOCAL_OWNER,
    DomainPackRegistry,
    pack_from_dict,
    read_pack_state,
)


def extract_legacy_packs(path: Path) -> list[dict]:
    """Read literal constructors from the backed-up source without importing it."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    packs = []
    for node in tree.body:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        if not isinstance(call.func, ast.Name) or call.func.id != "DomainPack":
            continue
        if call.args or any(keyword.arg is None for keyword in call.keywords):
            raise ValueError("unsupported legacy pack definition")
        fields = {}
        for keyword in call.keywords:
            value = ast.literal_eval(keyword.value)
            fields[keyword.arg] = list(value) if isinstance(value, tuple) else value
        pack = pack_from_dict(fields)
        if pack.id != "general_science":
            packs.append(pack.to_dict())
    if not packs:
        raise ValueError("no specialized definitions found in the legacy source")
    return packs


def read_legacy(
    data_dir: Path, pack_source: Path, state_path: Path, team_user_id: str | None
):
    if not state_path.is_file():
        raise FileNotFoundError("legacy state backup is missing")
    definitions = {pack["id"]: pack for pack in extract_legacy_packs(pack_source)}
    state = read_pack_state(state_path)
    for pack_id, payload in state["custom"].items():
        pack = pack_from_dict(payload)
        if pack.id != pack_id or pack.id == "general_science":
            raise ValueError("invalid saved legacy definition")
        definitions[pack_id] = pack.to_dict()
    bindings = state["bindings"]
    if any(
        not isinstance(pack_id, str)
        or (pack_id != "general_science" and pack_id not in definitions)
        or (scope != "default" and not scope.startswith(("project:", "session:")))
        for scope, pack_id in bindings.items()
    ):
        raise ValueError("unresolved legacy binding")
    if team_user_id:
        db = (data_dir / "openai4s.db").resolve()
        with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
            if not conn.execute(
                "SELECT 1 FROM users WHERE id = ?", (team_user_id,)
            ).fetchone():
                raise ValueError("target team user does not exist")
            owned_sessions = {
                row[0]
                for row in conn.execute(
                    "SELECT session_id FROM session_owners WHERE user_id = ?",
                    (team_user_id,),
                )
            }
        bindings = {
            scope: pack_id
            for scope, pack_id in bindings.items()
            if not scope.startswith("session:")
            or scope.removeprefix("session:") in owned_sessions
        }
    return list(definitions.values()), {"bindings": bindings}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--legacy-builtins", type=Path, required=True)
    parser.add_argument("--legacy-state", type=Path, required=True)
    owner_group = parser.add_mutually_exclusive_group(required=True)
    owner_group.add_argument("--single-owner", action="store_true")
    owner_group.add_argument("--team-user-id")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="perform the copy while the daemon is stopped",
    )
    args = parser.parse_args()
    try:
        packs, state = read_legacy(
            args.data_dir, args.legacy_builtins, args.legacy_state, args.team_user_id
        )
        if args.apply:
            registry = DomainPackRegistry(
                args.data_dir, owner=args.team_user_id or LOCAL_OWNER
            )
            registry.import_legacy(packs, state)
            if any(registry.get(pack["id"]) is None for pack in packs):
                raise ValueError("verification failed")
        print(
            json.dumps(
                {
                    "applied": args.apply,
                    "legacy_packs": len(packs),
                    "legacy_bindings": len(state["bindings"]),
                }
            )
        )
        return 0
    except (OSError, SyntaxError, ValueError, TypeError, sqlite3.Error):
        parser.exit(
            1,
            "Migration failed. Check the backup, target owner, and data directory.\n",
        )


if __name__ == "__main__":
    raise SystemExit(main())
