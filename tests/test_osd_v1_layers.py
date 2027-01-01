"""AST import-boundary guard enforcing OpenSciDesk v1.0 O16 §6.3 rules.

Checks:
1. Zero `openai4s` imports in `openscidesk/{store,control,runtime,export,api}/`.
2. Strict layer visibility (`SEE`): zero reverse imports from `openscidesk/runtime/`
   to workbench layers, and each v1 layer sees only its declared targets.
3. Exclusive capability ownership (`ONLY`): `sqlite3` only in `openscidesk.store`;
   `httpx` (and stdlib HTTP clients `urllib.request`, `http.client`) only in
   `openscidesk.runtime.egress` (zero HTTP/SQL in leaf engines).
4. Third-party dependency allowlist (`PINS`): no unlisted external packages.
5. Pure-stdlib-only modules: `openscidesk/store/v06_migrator.py` and (when present)
   `openscidesk/runtime/kernel/cell_host.py` import stdlib ONLY (zero `openscidesk`,
   zero `openai4s`, zero third-party).
"""

from __future__ import annotations

import ast
import pathlib
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
STDLIB_MODULES: frozenset[str] = frozenset(sys.stdlib_module_names) | {"__future__"}

PINS: frozenset[str] = frozenset(
    {"starlette", "uvicorn", "websockets", "httpx", "msgspec", "truststore"}
)

SEE: dict[str, tuple[str, ...]] = {
    "openscidesk.runtime": ("openscidesk.runtime",),
    "openscidesk.store": ("openscidesk.store",),
    "openscidesk.review": ("openscidesk.review",),
    "openscidesk.export": ("openscidesk.export",),
    "openscidesk.control": (
        "openscidesk.control",
        "openscidesk.store",
        "openscidesk.review",
        "openscidesk.runtime.ports",
    ),
    "openscidesk.api": (
        "openscidesk.api",
        "openscidesk.control",
        "openscidesk.store",
        "openscidesk.export",
        "openscidesk.runtime.ports",
    ),
}

# Active Wave 1A v1 layers scanned on the live repo (openscidesk/review still holds
# v0.6.3 legacy files until Wave 1B cutover, while synthetic tests cover review too).
LIVE_V1_LAYERS: tuple[str, ...] = (
    "openscidesk.store",
    "openscidesk.control",
    "openscidesk.runtime",
    "openscidesk.export",
    "openscidesk.api",
)

ONLY: dict[str, str] = {
    "httpx": "openscidesk.runtime.egress",
    "sqlite3": "openscidesk.store",
}

FORBIDDEN_HTTP_STDLIB: frozenset[str] = frozenset({"urllib.request", "http.client"})

STDLIB_ONLY_MODULES: frozenset[str] = frozenset(
    {
        "openscidesk.store.v06_migrator",
        "openscidesk.runtime.kernel.cell_host",
    }
)


def _path_to_module(root: pathlib.Path, py_file: pathlib.Path) -> tuple[str, bool]:
    rel = py_file.relative_to(root).with_suffix("")
    parts = list(rel.parts)
    is_pkg = parts[-1] == "__init__"
    if is_pkg:
        parts = parts[:-1]
    return ".".join(parts), is_pkg


def _resolve_import_from(
    module_name: str, is_pkg: bool, node: ast.ImportFrom
) -> list[str]:
    if node.level == 0:
        base = node.module or ""
        return [base] if base else []
    pkg_parts = module_name.split(".") if is_pkg else module_name.split(".")[:-1]
    up = node.level - 1
    if up > len(pkg_parts):
        return [f"<invalid-relative:{'.' * node.level}{node.module or ''}>"]
    anchor = pkg_parts[: len(pkg_parts) - up]
    if node.module:
        return [".".join([*anchor, node.module])]
    # `from . import foo, bar` -> resolve each imported alias as anchor.alias
    out: list[str] = []
    for alias in node.names:
        if alias.name == "*":
            out.append(".".join(anchor))
        else:
            out.append(".".join([*anchor, alias.name]))
    return out


def extract_imports(root: pathlib.Path, py_file: pathlib.Path) -> list[tuple[int, str]]:
    """Return [(lineno, resolved_dotted_module)] for every import in `py_file`."""
    module_name, is_pkg = _path_to_module(root, py_file)
    tree = ast.parse(py_file.read_text("utf-8"), filename=str(py_file))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            for resolved in _resolve_import_from(module_name, is_pkg, node):
                found.append((node.lineno, resolved))
    return found


def _matches_prefix(target: str, prefix: str) -> bool:
    return target == prefix or target.startswith(prefix + ".")


def _layer_for_module(module_name: str, layers: tuple[str, ...]) -> str | None:
    for layer in layers:
        if _matches_prefix(module_name, layer):
            return layer
    return None


def check_layers(
    root: pathlib.Path,
    *,
    layers: tuple[str, ...] = LIVE_V1_LAYERS,
) -> list[str]:
    """Audit all Python files under `layers` in `root`; return list of violations."""
    violations: list[str] = []
    for layer in layers:
        layer_dir = root.joinpath(*layer.split("."))
        if not layer_dir.is_dir():
            continue
        for py_file in sorted(layer_dir.rglob("*.py")):
            mod_name, _ = _path_to_module(root, py_file)
            rel_path = py_file.relative_to(root).as_posix()
            allowed_internal = SEE[layer]
            imports = extract_imports(root, py_file)

            for lineno, target in imports:
                top = target.split(".", 1)[0]

                # 1. Pure-stdlib-only modules (v06_migrator.py, cell_host.py)
                if mod_name in STDLIB_ONLY_MODULES:
                    if top not in STDLIB_MODULES:
                        violations.append(
                            f"{rel_path}:{lineno}: stdlib-only module {mod_name} "
                            f"forbids non-stdlib import {target!r}"
                        )
                    continue

                # 2. Hard ban on legacy `openai4s` anywhere in v1 layers
                if top == "openai4s":
                    violations.append(
                        f"{rel_path}:{lineno}: forbidden openai4s import {target!r} in {layer}"
                    )
                    continue

                # 3. Exclusive capability ownership (`ONLY`: sqlite3, httpx)
                if top in ONLY:
                    owner = ONLY[top]
                    if not _matches_prefix(mod_name, owner):
                        violations.append(
                            f"{rel_path}:{lineno}: {top!r} is restricted to {owner}, "
                            f"forbidden in {mod_name}"
                        )

                # 4. No raw stdlib HTTP clients outside runtime.egress
                if any(_matches_prefix(target, http_mod) for http_mod in FORBIDDEN_HTTP_STDLIB):
                    if not _matches_prefix(mod_name, "openscidesk.runtime.egress"):
                        violations.append(
                            f"{rel_path}:{lineno}: HTTP client {target!r} is restricted "
                            f"to openscidesk.runtime.egress, forbidden in {mod_name}"
                        )

                # 5. Internal openscidesk imports must match SEE[layer]
                if top == "openscidesk":
                    if not any(_matches_prefix(target, pref) for pref in allowed_internal):
                        violations.append(
                            f"{rel_path}:{lineno}: {mod_name} ({layer}) may not import {target!r} "
                            f"(allowed: {allowed_internal})"
                        )
                    continue

                # 6. External imports must be stdlib or pinned third-party PINS
                if top not in STDLIB_MODULES and top not in PINS:
                    violations.append(
                        f"{rel_path}:{lineno}: unlisted external import {target!r} in {mod_name}"
                    )

    return violations


# --------------------------------------------------------------- Live repo tests
def test_v1_layers_clean_on_live_repo() -> None:
    violations = check_layers(REPO_ROOT, layers=LIVE_V1_LAYERS)
    assert violations == [], "Layer import violations found:\n" + "\n".join(violations)


def test_v06_migrator_is_pure_stdlib() -> None:
    migrator = REPO_ROOT / "openscidesk" / "store" / "v06_migrator.py"
    assert migrator.is_file()
    imports = extract_imports(REPO_ROOT, migrator)
    non_stdlib = [
        (ln, mod) for ln, mod in imports if mod.split(".", 1)[0] not in STDLIB_MODULES
    ]
    assert non_stdlib == [], f"v06_migrator.py must import stdlib only, found: {non_stdlib}"


def test_cell_host_is_pure_stdlib_when_present() -> None:
    cell_host = REPO_ROOT / "openscidesk" / "runtime" / "kernel" / "cell_host.py"
    if not cell_host.is_file():
        pytest.skip("cell_host.py not yet present in this wave")
    imports = extract_imports(REPO_ROOT, cell_host)
    non_stdlib = [
        (ln, mod) for ln, mod in imports if mod.split(".", 1)[0] not in STDLIB_MODULES
    ]
    assert non_stdlib == [], f"cell_host.py must import stdlib only, found: {non_stdlib}"


# ------------------------------------------------ Planted-violation guard tests
@pytest.mark.parametrize(
    ("rel_path", "code", "expected_fragment"),
    [
        (
            "openscidesk/store/bad_o4s.py",
            "import openai4s.store\n",
            "forbidden openai4s import",
        ),
        (
            "openscidesk/runtime/bad_rev.py",
            "from openscidesk.control import events\n",
            "may not import 'openscidesk.control'",
        ),
        (
            "openscidesk/runtime/bad_rel.py",
            "from ..store import db\n",
            "may not import 'openscidesk.store'",
        ),
        (
            "openscidesk/control/bad_http.py",
            "import httpx\n",
            "'httpx' is restricted to openscidesk.runtime.egress",
        ),
        (
            "openscidesk/export/bad_urllib.py",
            "import urllib.request\n",
            "HTTP client 'urllib.request' is restricted",
        ),
        (
            "openscidesk/api/bad_sql.py",
            "import sqlite3\n",
            "'sqlite3' is restricted to openscidesk.store",
        ),
        (
            "openscidesk/review/bad_sql.py",
            "import sqlite3\n",
            "'sqlite3' is restricted to openscidesk.store",
        ),
        (
            "openscidesk/control/bad_pkg.py",
            "import requests\n",
            "unlisted external import 'requests'",
        ),
        (
            "openscidesk/store/v06_migrator.py",
            "from openscidesk.store import db\n",
            "stdlib-only module openscidesk.store.v06_migrator",
        ),
        (
            "openscidesk/runtime/kernel/cell_host.py",
            "import msgspec\n",
            "stdlib-only module openscidesk.runtime.kernel.cell_host",
        ),
    ],
)
def test_planted_layer_violations_are_caught(
    tmp_path: pathlib.Path,
    rel_path: str,
    code: str,
    expected_fragment: str,
) -> None:
    target = tmp_path / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(code, encoding="utf-8")

    violations = check_layers(tmp_path, layers=tuple(SEE.keys()))
    assert any(expected_fragment in v for v in violations), (
        f"Expected violation containing {expected_fragment!r}, got: {violations}"
    )


def test_allowed_egress_and_store_imports_pass_on_synthetic_tree(
    tmp_path: pathlib.Path,
) -> None:
    files = {
        "openscidesk/store/db.py": "import sqlite3\nfrom . import schema_helper\n",
        "openscidesk/store/v06_migrator.py": "import sqlite3, json, tomllib\n",
        "openscidesk/runtime/egress/client.py": "import httpx\nimport truststore\n",
        "openscidesk/runtime/kernel/cell_host.py": "import json, sys, threading\n",
        "openscidesk/control/turns.py": (
            "import msgspec\n"
            "from openscidesk.store import db\n"
            "from openscidesk.runtime.ports import ModelPort\n"
        ),
        "openscidesk/api/routes.py": (
            "import starlette\n"
            "from openscidesk.control import turns\n"
            "from openscidesk.export import bundle\n"
            "from openscidesk.runtime.ports import ModelPort\n"
        ),
    }
    for rel, src in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src, encoding="utf-8")

    assert check_layers(tmp_path, layers=tuple(SEE.keys())) == []
