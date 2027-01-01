#!/usr/bin/env python3
"""Generate deterministic TypeScript types for the OpenSciDesk v1.0 /v2 contract.

Inspects all public ``msgspec.Struct`` classes in:
- ``openscidesk.control.events``
- ``openscidesk.api.ws``
- ``openscidesk.api.bodies``

Emits TypeScript interfaces and discriminated unions (``ItemPayload``, ``Item``,
``ClientFrame``, ``ServerFrame``, ``ConflictCode``, and all request/error body
structs) to ``frontend/src/api/types.gen.ts``.

Run with ``--check`` to verify the committed file is up to date (non-zero exit on drift).
"""

from __future__ import annotations

import argparse
import difflib
import json
import sys
import types
from pathlib import Path
from typing import Any, get_args, get_origin

import msgspec
import msgspec.inspect as mi

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_OUT = ROOT / "frontend" / "src" / "api" / "types.gen.ts"


def _union_members(tp: Any) -> tuple[type[msgspec.Struct], ...]:
    origin = get_origin(tp)
    if origin is types.UnionType or str(origin) == "typing.Union":
        members: list[type[msgspec.Struct]] = []
        for arg in get_args(tp):
            if isinstance(arg, type) and issubclass(arg, msgspec.Struct):
                members.append(arg)
        return tuple(members)
    if isinstance(tp, type) and issubclass(tp, msgspec.Struct):
        return (tp,)
    return ()


def _module_structs(mod: types.ModuleType) -> list[type[msgspec.Struct]]:
    found: list[type[msgspec.Struct]] = []
    seen: set[type[msgspec.Struct]] = set()
    for name, obj in vars(mod).items():
        if name.startswith("_"):
            continue
        if (
            isinstance(obj, type)
            and issubclass(obj, msgspec.Struct)
            and obj is not msgspec.Struct
            and obj.__module__ == mod.__name__
            and obj not in seen
        ):
            seen.add(obj)
            found.append(obj)
    return found


def _format_literal(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


def _format_key(name: str) -> str:
    if name.isidentifier() and not name.startswith("$"):
        return name
    return json.dumps(name, ensure_ascii=False)


def _ts_type(
    tp: mi.Type,
    union_aliases: dict[frozenset[type[msgspec.Struct]], str],
) -> str:
    if isinstance(tp, mi.StrType):
        return "string"
    if isinstance(tp, (mi.IntType, mi.FloatType)):
        return "number"
    if isinstance(tp, mi.BoolType):
        return "boolean"
    if isinstance(tp, mi.NoneType):
        return "null"
    if isinstance(tp, mi.AnyType):
        return "unknown"
    if isinstance(tp, mi.BytesType):
        return "string"
    if isinstance(tp, mi.LiteralType):
        return " | ".join(_format_literal(v) for v in tp.values)
    if isinstance(tp, mi.StructType):
        return tp.cls.__name__
    if isinstance(tp, (mi.ListType, mi.SetType, mi.FrozenSetType, mi.VarTupleType)):
        inner = _ts_type(tp.item_type, union_aliases)
        if " | " in inner:
            return f"({inner})[]"
        return f"{inner}[]"
    if isinstance(tp, mi.TupleType):
        elems = ", ".join(_ts_type(it, union_aliases) for it in tp.item_types)
        return f"[{elems}]"
    if isinstance(tp, mi.DictType):
        k = _ts_type(tp.key_type, union_aliases)
        v = _ts_type(tp.value_type, union_aliases)
        return f"Record<{k}, {v}>"
    if isinstance(tp, mi.UnionType):
        if tp.types and all(isinstance(t, mi.StructType) for t in tp.types):
            key = frozenset(t.cls for t in tp.types if isinstance(t, mi.StructType))
            alias = union_aliases.get(key)
            if alias is not None:
                return alias
        parts: list[str] = []
        has_null = False
        for sub in tp.types:
            if isinstance(sub, mi.NoneType):
                has_null = True
                continue
            rendered = _ts_type(sub, union_aliases)
            if rendered not in parts:
                parts.append(rendered)
        if has_null:
            parts.append("null")
        return " | ".join(parts)
    return "unknown"


def _emit_interface(
    cls: type[msgspec.Struct],
    union_aliases: dict[frozenset[type[msgspec.Struct]], str],
) -> str:
    info = mi.type_info(cls)
    assert isinstance(info, mi.StructType)
    lines: list[str] = [f"export interface {cls.__name__} {{"]
    if info.tag_field is not None and info.tag is not None:
        lines.append(f"  {_format_key(info.tag_field)}: {_format_literal(info.tag)};")
    for field in info.fields:
        opt = "?" if not field.required else ""
        ts_t = _ts_type(field.type, union_aliases)
        lines.append(f"  {_format_key(field.encode_name)}{opt}: {ts_t};")
    lines.append("}")
    return "\n".join(lines)


def _emit_union(name: str, members: tuple[type[msgspec.Struct], ...]) -> str:
    joined = "\n  | ".join(m.__name__ for m in members)
    return f"export type {name} =\n  | {joined};"


def render_typescript() -> str:
    """Inspect v2 msgspec structs and return deterministic TypeScript definitions."""
    from openscidesk.api import bodies as bodies_mod
    from openscidesk.api import ws as ws_mod
    from openscidesk.control import events as events_mod

    payload_members = _union_members(events_mod.Payload)
    client_members = _union_members(ws_mod.ClientFrame)
    server_members = _union_members(ws_mod.ServerFrame)

    union_aliases: dict[frozenset[type[msgspec.Struct]], str] = {}
    if payload_members:
        union_aliases[frozenset(payload_members)] = "ItemPayload"
    if client_members:
        union_aliases[frozenset(client_members)] = "ClientFrame"
    if server_members:
        union_aliases[frozenset(server_members)] = "ServerFrame"

    ev_structs = _module_structs(events_mod)
    ws_structs = _module_structs(ws_mod)
    body_structs = _module_structs(bodies_mod)

    sections: list[str] = [
        "/* eslint-disable */\n"
        "// AUTO-GENERATED by scripts/gen_v2_types.py — DO NOT EDIT MANUALLY.\n"
        "// Sources: openscidesk.control.events, openscidesk.api.ws, openscidesk.api.bodies"
    ]

    # 1. Control ledger events
    ev_blocks: list[str] = ["// --- openscidesk.control.events ---"]
    for cls in ev_structs:
        if cls.__name__ == "Item":
            continue
        ev_blocks.append(_emit_interface(cls, union_aliases))
    if payload_members:
        ev_blocks.append(_emit_union("ItemPayload", payload_members))
    for cls in ev_structs:
        if cls.__name__ == "Item":
            ev_blocks.append(_emit_interface(cls, union_aliases))
    sections.append("\n\n".join(ev_blocks))

    # 2. WebSocket protocol frames
    ws_blocks: list[str] = ["// --- openscidesk.api.ws ---"]
    for cls in ws_structs:
        ws_blocks.append(_emit_interface(cls, union_aliases))
    if client_members:
        ws_blocks.append(_emit_union("ClientFrame", client_members))
    if server_members:
        ws_blocks.append(_emit_union("ServerFrame", server_members))
    sections.append("\n\n".join(ws_blocks))

    # 3. HTTP /v2 request & error bodies
    body_blocks: list[str] = ["// --- openscidesk.api.bodies ---"]
    conflict_codes = sorted(str(c) for c in bodies_mod.CONFLICT_CODES)
    if conflict_codes:
        joined_codes = "\n  | ".join(_format_literal(c) for c in conflict_codes)
        body_blocks.append(f"export type ConflictCode =\n  | {joined_codes};")
    for cls in body_structs:
        body_blocks.append(_emit_interface(cls, union_aliases))
    sections.append("\n\n".join(body_blocks))

    return "\n\n".join(sections) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify output matches file on disk without modifying it.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT,
        help=f"Output TypeScript file (default: {DEFAULT_OUT})",
    )
    args = parser.parse_args(argv)
    generated = render_typescript()
    out_path: Path = args.out

    if args.check:
        if not out_path.is_file():
            sys.stderr.write(f"gen_v2_types: missing generated file {out_path}\n")
            return 1
        existing = out_path.read_text(encoding="utf-8")
        if existing != generated:
            diff = "".join(
                difflib.unified_diff(
                    existing.splitlines(keepends=True),
                    generated.splitlines(keepends=True),
                    fromfile=str(out_path),
                    tofile="<generated>",
                )
            )
            sys.stderr.write(
                f"gen_v2_types: {out_path} is out of date. Run scripts/gen_v2_types.py.\n{diff}"
            )
            return 1
        return 0

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(generated, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
