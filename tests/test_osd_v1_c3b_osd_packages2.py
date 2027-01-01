"""Tests for OpenSciDesk v1.0 Cutover Lane C3-B: zero-openai4s /osd packages & full mount."""

from __future__ import annotations

import ast
import hashlib
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

import openscidesk
from openscidesk.api.routes.artifacts import persist_project_artifact
from openscidesk.api.security import SecurityConfig
from openscidesk.osd.mount import _LAZY_C3B_MODULES
from openscidesk.product_updates import UpdateError, _require_idle
from openscidesk.research_toolkit_routes import _workspace_roots
from openscidesk.store import StoreDB
from openscidesk.v1_app import build_v1_app

REPO_ROOT = Path(__file__).resolve().parents[1]
BASE_URL = "http://127.0.0.1:8765"
ORIGIN = "http://127.0.0.1:8765"

OWNED_PATHS: tuple[str, ...] = (
    "openscidesk/domain_packs",
    "openscidesk/skills_hub",
    "openscidesk/aside",
    "openscidesk/activity_routes.py",
    "openscidesk/usage_stats.py",
    "openscidesk/artifacts_routes.py",
    "openscidesk/research_toolkit_routes.py",
    "openscidesk/product_updates.py",
    "openscidesk/env_doctor.py",
    "openscidesk/lab_profile.py",
    "openscidesk/research_templates.py",
    "openscidesk/osd/mount.py",
)

OWNED_MODULES: tuple[str, ...] = (
    "openscidesk.domain_packs",
    "openscidesk.domain_packs.builtin_packs",
    "openscidesk.domain_packs.registry",
    "openscidesk.domain_packs.routes",
    "openscidesk.domain_packs.skill_importer",
    "openscidesk.skills_hub",
    "openscidesk.skills_hub.github_import",
    "openscidesk.skills_hub.routes",
    "openscidesk.aside",
    "openscidesk.aside.store",
    "openscidesk.aside.routes",
    "openscidesk.activity_routes",
    "openscidesk.usage_stats",
    "openscidesk.artifacts_routes",
    "openscidesk.research_toolkit_routes",
    "openscidesk.product_updates",
    "openscidesk.env_doctor",
    "openscidesk.lab_profile",
    "openscidesk.research_templates",
    "openscidesk.osd.mount",
)


def _iter_owned_py_files() -> list[Path]:
    files: list[Path] = []
    for rel in OWNED_PATHS:
        p = REPO_ROOT / rel
        if p.is_dir():
            files.extend(sorted(p.rglob("*.py")))
        elif p.is_file():
            files.append(p)
    return files


def _sec() -> SecurityConfig:
    return SecurityConfig(
        auth_token="c3b-test-bearer-tok",
        launch_token="c3b-test-launch-tok",
    )


def _headers(sec: SecurityConfig, *, mutate: bool = False) -> dict[str, str]:
    hdr = {"Authorization": f"Bearer {sec.auth_token}", "Origin": ORIGIN}
    if mutate:
        hdr["X-OSD"] = "1"
    return hdr


def _make_app(tmp_path: Path, *, auto_drive: bool = False):
    data_dir = tmp_path / "data"
    ws_dir = tmp_path / "ws"
    data_dir.mkdir(parents=True, exist_ok=True)
    ws_dir.mkdir(parents=True, exist_ok=True)
    sec = _sec()
    app = build_v1_app(
        data_dir=data_dir,
        workspace=ws_dir,
        security=sec,
        auto_drive=auto_drive,
        lock_data_dir=False,
    )
    return app, sec, data_dir, ws_dir


def _seed_project_session(app: Any, ws_dir: Path, name: str = "proj-a") -> tuple[str, str]:
    store: StoreDB = app.state.store
    now = int(time.time() * 1000)
    pid = f"p-{name}"
    sid = f"s-{name}"
    root = str(ws_dir.resolve())
    with store.tx() as db:
        db.execute(
            "INSERT INTO project (id, name, root_path, data_class, created_at) VALUES (?, ?, ?, 'normal', ?)",
            (pid, name, root, now),
        )
        db.execute(
            "INSERT INTO session (id, project_id, title, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (sid, pid, f"Session {name}", now, now),
        )
    return pid, sid


# ---------------------------------------------------------------------------
# 1. Zero-openai4s AST + isolated runtime import tests
# ---------------------------------------------------------------------------


def test_openscidesk_resolves_inside_repo_root() -> None:
    resolved = Path(openscidesk.__file__).resolve()
    assert resolved.is_relative_to(REPO_ROOT), f"Unexpected openscidesk.__file__: {resolved}"


def test_zero_openai4s_imports_ast_all_owned_files() -> None:
    files = _iter_owned_py_files()
    assert len(files) >= 18
    violations: list[str] = []
    for py_file in files:
        tree = ast.parse(py_file.read_text("utf-8"), filename=str(py_file))
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "openai4s" or alias.name.startswith("openai4s."):
                        violations.append(f"{rel}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "openai4s" or mod.startswith("openai4s."):
                    violations.append(f"{rel}:{node.lineno}: from {mod} import ...")
    assert violations == [], f"Forbidden openai4s imports: {violations}"


def test_runtime_import_all_owned_modules_without_openai4s() -> None:
    script = (
        "import importlib, sys\n"
        "sys.modules['openai4s'] = None\n"
        f"mods = {list(OWNED_MODULES)!r}\n"
        "for name in mods:\n"
        "    importlib.import_module(name)\n"
        "print('OK', len(mods))\n"
    )
    import subprocess

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(REPO_ROOT),
        env={**dict(__import__("os").environ), "PYTHONPATH": str(REPO_ROOT)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert proc.stdout.strip() == f"OK {len(OWNED_MODULES)}"


def test_mount_lazy_table_covers_all_c3b_prefixes() -> None:
    expected = {
        "packs",
        "skills",
        "aside",
        "activity",
        "usage",
        "artifacts",
        "toolkit",
        "updates",
        "doctor",
        "lab-profile",
        "templates",
    }
    assert expected.issubset(set(_LAZY_C3B_MODULES))


# ---------------------------------------------------------------------------
# 2. End-to-end HTTP tests through build_v1_app
# ---------------------------------------------------------------------------


def test_osd_activity_usage_artifacts_v1_tables(tmp_path: Path) -> None:
    app, sec, _data_dir, ws_dir = _make_app(tmp_path)
    store: StoreDB = app.state.store
    ctx = app.state.ctx
    pid, sid = _seed_project_session(app, ws_dir, "alpha")
    now = int(time.time() * 1000)
    today_str = time.strftime("%Y-%m-%d", time.localtime(now / 1000.0))

    # Seed turn, run, item (user_msg, tool_call, assistant_msg), and artifact
    code_bytes = b"print('hi')\n"
    code_sha = hashlib.sha256(code_bytes).hexdigest()
    env_bytes = b"{}"
    env_sha = hashlib.sha256(env_bytes).hexdigest()
    store.put_blob(code_bytes)
    store.put_blob(env_bytes)

    with store.tx() as db:
        db.execute(
            """INSERT INTO turn (id, session_id, ordinal, origin, status, model, tokens_in, tokens_out, tokens_cache, cost_uusd, started_at, ended_at)
               VALUES ('t1', ?, 1, 'user', 'done', 'gpt-5', 1000, 250, 100, 5000, ?, ?)""",
            (sid, now, now + 50),
        )
        db.execute(
            """INSERT INTO run (id, project_id, ledger_no, session_id, turn_id, title, lang, target, code_sha256, env_sha256, status, result_digest, created_at, ended_at)
               VALUES ('r1', ?, 1, ?, 't1', 'Run 1', 'python', 'local', ?, ?, 'ok', 'digest-1', ?, ?)""",
            (pid, sid, code_sha, env_sha, now, now + 20),
        )
        db.execute(
            """INSERT INTO item (session_id, seq, turn_id, ts, actor, kind, text, data)
               VALUES (?, 1, 't1', ?, 'user', 'user_msg', 'hello', '{"kind":"user_msg"}')""",
            (sid, now),
        )
        db.execute(
            """INSERT INTO item (session_id, seq, turn_id, ts, actor, kind, text, data, run_id)
               VALUES (?, 2, 't1', ?, 'assistant', 'tool_call', 'run python', '{"kind":"tool_call"}', 'r1')""",
            (sid, now + 5),
        )
        db.execute(
            """INSERT INTO item (session_id, seq, turn_id, ts, actor, kind, text, data)
               VALUES (?, 3, 't1', ?, 'assistant', 'assistant_msg', 'done', '{"kind":"assistant_msg"}')""",
            (sid, now + 10),
        )

    art = persist_project_artifact(
        ctx,
        project_id=pid,
        rel_path="results/table1.csv",
        raw=b"a,b\n1,2\n",
        kind="table",
        title="Table 1",
        mime="text/csv",
        run_id="r1",
        session_id=sid,
    )
    aid = art["id"]
    vid = art["version"]["id"]

    with TestClient(app, base_url=BASE_URL) as client:
        # /osd/activity/heatmap
        r = client.get("/osd/activity/heatmap?weeks=12", headers=_headers(sec))
        assert r.status_code == 200, r.text
        hm = r.json()
        assert hm["ok"] is True
        assert hm["summary"]["total_messages"] == 2
        assert hm["summary"]["total_actions"] == 1
        assert hm["summary"]["total_steps"] == 1
        assert hm["summary"]["total_artifacts"] == 1
        assert hm["top_projects"][0]["project_id"] == pid

        # /osd/activity/day
        r = client.get(f"/osd/activity/day?date={today_str}", headers=_headers(sec))
        assert r.status_code == 200, r.text
        day = r.json()
        assert day["ok"] is True
        assert len(day["sessions"]) == 1
        assert day["sessions"][0]["root_frame_id"] == sid
        assert len(day["files"]) == 1
        assert day["files"][0]["artifact_id"] == aid

        # /osd/usage (falls back to v1 turn table when osd_usage.db has 0 rows)
        r = client.get("/osd/usage/summary?window=month", headers=_headers(sec))
        assert r.status_code == 200, r.text
        us = r.json()
        assert us["input_tokens"] == 1000
        assert us["output_tokens"] == 250
        assert us["cached_tokens"] == 100
        assert us["estimated_cost_usd"] == pytest.approx(0.005)

        r = client.get(f"/osd/usage/session?session_id={sid}", headers=_headers(sec))
        assert r.status_code == 200, r.text
        assert r.json()["total_tokens"] == 1250

        r = client.get("/osd/usage/session?session_id=missing-sid", headers=_headers(sec))
        assert r.status_code == 404

        r = client.get("/osd/usage/pricing", headers=_headers(sec))
        assert r.status_code == 200
        assert "default_pricing" in r.json()

        r = client.put(
            "/osd/usage/pricing",
            json={"custom_pricing": {"my-model": {"input": 1.0, "cached_input": 0.1, "output": 2.0}}},
            headers=_headers(sec, mutate=True),
        )
        assert r.status_code == 200
        assert "my-model" in r.json()["custom_pricing"]

        # /osd/artifacts/resolve
        r = client.get(f"/osd/artifacts/resolve?ref={vid}", headers=_headers(sec))
        assert r.status_code == 200
        assert r.json()["matched_by"] == "version"
        assert r.json()["artifact_id"] == aid

        r = client.get(f"/osd/artifacts/resolve?ref={aid}", headers=_headers(sec))
        assert r.status_code == 200
        assert r.json()["matched_by"] == "artifact"
        assert r.json()["version_id"] == vid

        r = client.get("/osd/artifacts/resolve?ref=no-such-art", headers=_headers(sec))
        assert r.status_code == 404


def test_osd_toolkit_and_path_safety_and_v063_filter(tmp_path: Path) -> None:
    app, sec, data_dir, ws_dir = _make_app(tmp_path)
    store: StoreDB = app.state.store
    pid, sid = _seed_project_session(app, ws_dir, "tk")
    # Also insert a synthetic v063:// project that must be ignored
    now = int(time.time() * 1000)
    with store.tx() as db:
        db.execute(
            "INSERT INTO project (id, name, root_path, data_class, created_at) VALUES ('p-v063', 'Old', 'v063://legacy/root', 'normal', ?)",
            (now,),
        )

    roots = _workspace_roots(None, app.state.osd_cfg, store=app.state.osd_store)
    assert all("v063://" not in str(r) for r in roots)
    assert ws_dir.resolve() in roots

    fig = ws_dir / "fig1.png"
    fig.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    outside = tmp_path / "secret.txt"
    outside.write_text("nope", encoding="utf-8")

    with TestClient(app, base_url=BASE_URL) as client:
        r = client.get("/osd/toolkit/journals", headers=_headers(sec))
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert len(r.json()["journals"]) >= 1

        r = client.get("/osd/toolkit/checklists", headers=_headers(sec))
        assert r.status_code == 200
        assert r.json()["ok"] is True

        r = client.post(
            "/osd/toolkit/sample-size",
            json={"method": "two_means", "mean_diff": 0.5, "sd": 1.0, "alpha": 0.05, "power": 0.8},
            headers=_headers(sec, mutate=True),
        )
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True

        # Path traversal must be rejected
        r = client.post(
            "/osd/toolkit/journals/audit",
            json={"path": "../secret.txt", "session_id": sid},
            headers=_headers(sec, mutate=True),
        )
        assert r.status_code == 400
        assert r.json()["code"] == "invalid_path"

        # Valid session-scoped file inside workspace
        r = client.post(
            "/osd/toolkit/journals/audit",
            json={"path": "fig1.png", "session_id": sid},
            headers=_headers(sec, mutate=True),
        )
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True

        # Absolute path must be rejected
        r = client.post(
            "/osd/toolkit/journals/audit",
            json={"path": str(outside), "session_id": sid},
            headers=_headers(sec, mutate=True),
        )
        assert r.status_code == 400
        assert r.json()["code"] == "invalid_path"


def test_osd_doctor_lab_profile_templates_updates(tmp_path: Path) -> None:
    app, sec, data_dir, _ws_dir = _make_app(tmp_path)

    with TestClient(app, base_url=BASE_URL) as client:
        # /osd/doctor & /osd/doctor/translate-error
        r = client.get("/osd/doctor", headers=_headers(sec))
        assert r.status_code == 200, r.text
        doc = r.json()
        assert doc["ok"] is True
        assert len(doc["lights"]) == 4

        r = client.post(
            "/osd/doctor/translate-error",
            json={"error": "ModuleNotFoundError: No module named 'scanpy'", "lang": "en"},
            headers=_headers(sec, mutate=True),
        )
        assert r.status_code == 200
        assert r.json()["code"] == "missing_python_module"

        # /osd/lab-profile full round-trip including removeSystemPrompt on OsdStore
        r = client.get("/osd/lab-profile/export", headers=_headers(sec))
        assert r.status_code == 200
        bundle = r.json()
        assert bundle["format"] == "openscidesk-lab-profile"

        r = client.post(
            "/osd/lab-profile/import",
            json={
                "format": "openscidesk-lab-profile",
                "schema_version": 1,
                "name": "Test Lab",
                "custom_system_prompt": "Always cite effect sizes.",
            },
            headers=_headers(sec, mutate=True),
        )
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True

        r = client.get("/osd/lab-profile/system-prompt", headers=_headers(sec))
        assert r.status_code == 200
        assert r.json()["custom_system_prompt"] == "Always cite effect sizes."

        r = client.post(
            "/osd/lab-profile/system-prompt/remove",
            json={},
            headers=_headers(sec, mutate=True),
        )
        assert r.status_code == 200
        assert r.json()["removed"] is True

        r = client.get("/osd/lab-profile/system-prompt", headers=_headers(sec))
        assert r.status_code == 200
        assert r.json()["custom_system_prompt"] == ""

        # /osd/templates
        r = client.get("/osd/templates", headers=_headers(sec))
        assert r.status_code == 200
        templates = r.json()["templates"]
        assert len(templates) >= 1
        tpl_id = templates[0]["id"]

        r = client.post(
            "/osd/templates/render",
            json={"template_id": tpl_id, "lang": "en"},
            headers=_headers(sec, mutate=True),
        )
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert r.json()["template_id"] == tpl_id

        # /osd/updates/status
        r = client.get("/osd/updates/status", headers=_headers(sec))
        assert r.status_code == 200
        assert "running_version" in r.json()


def test_product_updates_require_idle_checks_v1_tables(tmp_path: Path) -> None:
    db_path = tmp_path / "openscidesk.db"
    # Idle database passes
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE turn (id TEXT PRIMARY KEY, status TEXT);
            CREATE TABLE run (id TEXT PRIMARY KEY, status TEXT);
            CREATE TABLE auto_run (id TEXT PRIMARY KEY, state TEXT);
            INSERT INTO turn VALUES ('t1', 'done');
            INSERT INTO run VALUES ('r1', 'ok');
            INSERT INTO auto_run VALUES ('a1', 'done');
            """
        )
    _require_idle(tmp_path)

    for table, col, val in (
        ("turn", "status", "waiting"),
        ("run", "status", "running"),
        ("auto_run", "state", "running"),
    ):
        with sqlite3.connect(db_path) as conn:
            conn.execute(f"DELETE FROM {table}")
            conn.execute(f"INSERT INTO {table} VALUES ('live', ?)", (val,))
        with pytest.raises(UpdateError, match="work_in_progress"):
            _require_idle(tmp_path)
        with sqlite3.connect(db_path) as conn:
            conn.execute(f"DELETE FROM {table}")


def test_osd_packs_skills_and_aside_end_to_end(tmp_path: Path) -> None:
    app, sec, _data_dir, ws_dir = _make_app(tmp_path)
    pid, sid = _seed_project_session(app, ws_dir, "psa")
    art = persist_project_artifact(
        app.state.ctx,
        project_id=pid,
        rel_path="notes.md",
        raw=b"# Finding\nOR = 1.42 (95% CI 1.10-1.83)\n",
        kind="document",
        title="Notes",
        mime="text/markdown",
        session_id=sid,
    )
    aid = art["id"]

    with TestClient(app, base_url=BASE_URL) as client:
        # /osd/packs
        r = client.get("/osd/packs", headers=_headers(sec))
        assert r.status_code == 200
        assert r.json()["ok"] is True

        r = client.get("/osd/packs/list", headers=_headers(sec))
        assert r.status_code == 200
        assert len(r.json()["packs"]) >= 1

        r = client.post(
            "/osd/packs/custom",
            json={"id": "my_lab_pack", "name_en": "My Lab", "name_zh": "我的实验室"},
            headers=_headers(sec, mutate=True),
        )
        assert r.status_code == 200, r.text
        assert r.json()["pack"]["id"] == "my_lab_pack"

        r = client.put(
            "/osd/packs/active",
            json={"pack_id": "my_lab_pack"},
            headers=_headers(sec, mutate=True),
        )
        assert r.status_code == 200
        assert r.json()["binding"]["pack_id"] == "my_lab_pack"

        # /osd/skills/github/bundles
        r = client.get("/osd/skills/github/bundles", headers=_headers(sec))
        assert r.status_code == 200
        assert r.json() == {"ok": True, "bundles": []}

        # /osd/aside/threads
        r = client.post(
            "/osd/aside/threads",
            json={
                "session_id": sid,
                "anchor_key": "note:1",
                "title": "Notes",
                "artifact_id": aid,
                "excerpt": "OR = 1.42",
            },
            headers=_headers(sec, mutate=True),
        )
        assert r.status_code == 200, r.text
        aside_id = r.json()["thread"]["aside_id"]

        r = client.get(f"/osd/aside/threads?session_id={sid}", headers=_headers(sec))
        assert r.status_code == 200
        assert len(r.json()["threads"]) == 1

        # Without a configured LLM, Aside message returns clean 503
        r = client.post(
            f"/osd/aside/threads/{aside_id}/messages",
            json={"question": "Explain OR 1.42"},
            headers=_headers(sec, mutate=True),
        )
        assert r.status_code == 503, r.text
        assert r.json()["code"] == "aside_model_unavailable"

        # With a stub v1 runner.llm, Aside message succeeds
        class _StubLlm:
            def complete(self, messages, *, max_tokens=1200):
                del messages, max_tokens
                return "Odds ratio 1.42 indicates higher odds in the exposed group."

        app.state.osd_runner.llm = _StubLlm()
        r = client.post(
            f"/osd/aside/threads/{aside_id}/messages",
            json={"question": "Explain OR 1.42", "request_id": "req-1"},
            headers=_headers(sec, mutate=True),
        )
        assert r.status_code == 200, r.text
        assert len(r.json()["messages"]) == 2
        assert "1.42" in r.json()["messages"][1]["content"]
