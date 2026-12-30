"""Regression tests for OpenSciDesk v0.6.3 Branch 7C (O13c host audit)."""

from __future__ import annotations

import http.client
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s.agent.delegation import DelegationError, DelegationRunner
from openai4s.config import Config, LLMConfig
from openai4s.host import code_evidence, files as files_mod
from openai4s.host.bash import (
    BashAuthorizationService,
    _contains_secret_path,
    command_digest,
    redact_shell_text,
)
from openai4s.host.completion import collect_file_claims
from openai4s.host.data import HostDataService, rank_artifacts
from openai4s.host.delegation import DelegationService, _with_profile_overrides
from openai4s.host.delegation_policy import DelegationPolicyError
from openai4s.host.download import download_into_workspace
from openai4s.host.endpoints import EndpointService, _is_own_managed_endpoint, probe_ready
from openai4s.host.files import WorkspaceFileService, _SecretAliasSnapshot
from openai4s.host.mcp import MCPService
from openai4s.host.model_admission import ModelAdmissionError, ModelAdmissionLedger
from openai4s.host.progress import ProgressService
from openai4s.host.session import SessionControlService
from openai4s.host.skills import SkillService
from openai4s.host_dispatch import build_dispatcher
from openai4s.store import get_store


# ---------------------------------------------------------------------------
# P1-1: Daemon credentials blocked when workspace contains the data dir
# ---------------------------------------------------------------------------


def test_p1_1_daemon_credentials_blocked_when_workspace_is_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    data_dir = home / ".openai4s"
    alt_dir = home / ".openscidesk"
    (data_dir / "chatgpt-plan").mkdir(parents=True)
    (alt_dir).mkdir(parents=True)

    oauth_file = data_dir / "chatgpt-plan" / "auth.json"
    oauth_file.write_text('{"state":"sentinel-oauth"}', encoding="utf-8")
    access_file = data_dir / "access-token"
    access_file.write_text("sentinel-access", encoding="utf-8")
    db_file = data_dir / "openai4s.db"
    db_file.write_text("sentinel-db", encoding="utf-8")
    db_wal = data_dir / "openai4s.db-wal"
    db_wal.write_text("sentinel-wal", encoding="utf-8")
    alt_access = alt_dir / "access-token"
    alt_access.write_text("sentinel-alt-access", encoding="utf-8")

    notes = home / "notes.txt"
    notes.write_text("ordinary research note\n", encoding="utf-8")
    sneaky = home / "sneaky.txt"
    sneaky.symlink_to(access_file)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(data_dir))

    service = WorkspaceFileService(
        data_dir=data_dir, frame_id=lambda: None, workspace=lambda: home
    )

    # Ordinary file remains readable.
    assert service.read_file({"path": "notes.txt"})["content"] == "ordinary research note"

    # Relative, absolute, and symlinked daemon credentials are all refused.
    for target in (
        ".openai4s/chatgpt-plan/auth.json",
        str(oauth_file),
        ".openai4s/access-token",
        str(access_file),
        ".openai4s/openai4s.db",
        str(db_file),
        ".openai4s/openai4s.db-wal",
        ".openscidesk/access-token",
        str(alt_access),
        "sneaky.txt",
    ):
        with pytest.raises(ValueError, match="secret"):
            service.resolve(target)
        with pytest.raises(ValueError, match="secret"):
            service.open_verified_read(target)

    # HostDispatcher read_file must also refuse both relative and absolute paths
    # even on the interactive tier. Use a separate real SQLite data_dir so the
    # synthetic sentinel DB file above stays intact.
    cfg = Config(
        data_dir=tmp_path / "dispatcher-data",
        llm=LLMConfig(provider="deepseek", api_key="test-only"),
    )
    dispatcher = build_dispatcher(cfg, workspace=home)
    for target in (
        ".openai4s/chatgpt-plan/auth.json",
        str(oauth_file),
        ".openai4s/access-token",
        str(access_file),
    ):
        try:
            result = dispatcher("read_file", [{"path": target}])
        except ValueError as exc:
            assert "secret" in str(exc)
        else:
            assert "error" in result, f"expected refusal for {target}, got {result}"
            assert "sentinel-" not in str(result)


# ---------------------------------------------------------------------------
# P1-2, P2-2, P2-3: Delegation specialist ceiling & lookup failure handling
# ---------------------------------------------------------------------------


def test_p1_2_fanout_and_dict_items_cannot_escape_specialist_ceiling() -> None:
    captured: list[dict] = []

    class _Store:
        def get_agent(self, name: str, **_kwargs):
            return None

    service = DelegationService(
        delegate=lambda spec: captured.append(spec) or {"ok": True},
        steering={},
        store=_Store(),
    )

    # Fan-out list item attempting to widen capabilities.
    with pytest.raises(DelegationPolicyError, match="exceed specialist profile"):
        service.delegate(
            {
                "name": "EXPLORE",
                "request": [{"request": "x", "capabilities": ["bash", "write_file"]}],
            }
        )

    # Single dict request attempting to widen capabilities.
    with pytest.raises(DelegationPolicyError, match="exceed specialist profile"):
        service.delegate(
            {
                "name": "EXPLORE",
                "request": {"request": "x", "capabilities": ["bash"]},
            }
        )

    # Deeply nested dict request attempting to widen capabilities.
    with pytest.raises(DelegationPolicyError, match="exceed specialist profile"):
        service.delegate(
            {
                "name": "EXPLORE",
                "request": {"request": {"request": "x", "capabilities": ["bash"]}},
            }
        )
    assert captured == []

    # Narrowing within the ceiling + clamping unrestricted=True still succeeds.
    service.delegate(
        {
            "name": "EXPLORE",
            "request": [
                {
                    "request": "safe lookup",
                    "capabilities": ["list_dir"],
                    "unrestricted": True,
                }
            ],
        }
    )
    assert len(captured) == 1
    assert captured[0]["request"][0]["unrestricted"] is False


def test_p1_2_delegation_runner_enforces_top_level_ceiling_on_fanout_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openai4s.agent import delegation as del_mod

    seen: list[dict] = []
    monkeypatch.setattr(
        DelegationRunner,
        "_run_one",
        lambda self, child: seen.append(child.spec) or {"ok": True},
    )
    cfg = Config(llm=LLMConfig(provider="deepseek", api_key="test-only"))
    runner = DelegationRunner(cfg)

    with pytest.raises(DelegationError, match="exceed parent policy"):
        runner(
            {
                "capabilities": ["read_file"],
                "unrestricted": False,
                "request": [{"request": "x", "capabilities": ["bash", "write_file"]}],
            }
        )
    assert seen == []

    with pytest.raises(DelegationError, match="cannot widen"):
        runner(
            {
                "capabilities": ["read_file"],
                "unrestricted": False,
                "request": [{"request": "x", "unrestricted": True}],
            }
        )
    assert seen == []

    # Permission deny cannot be relaxed by a fan-out item.
    runner(
        {
            "permissions": {"bash": "deny"},
            "request": [{"request": "x", "permissions": {"bash": "allow"}}],
        }
    )
    assert len(seen) == 1
    assert seen[0]["permissions"]["bash"] == "deny"
    assert del_mod is not None


def test_p2_2_profile_lookup_error_fails_closed() -> None:
    class _BrokenStore:
        def get_agent(self, name: str, **_kwargs):
            raise RuntimeError("database is locked")

    called: list[dict] = []
    service = DelegationService(
        delegate=lambda spec: called.append(spec),
        steering={},
        store=_BrokenStore(),
    )
    with pytest.raises(RuntimeError, match="failed to load specialist profile"):
        service.delegate({"name": "EXPLORE", "request": "hello"})
    assert called == []


def test_p2_3_profile_permissions_merge_by_severity() -> None:
    merged = _with_profile_overrides(
        {"permissions": {"bash": "allow", "read_file": "ask"}},
        {"permissions": {"bash": "deny", "read_file": "allow", "write_file": "ask"}},
    )
    assert merged["permissions"] == {
        "bash": "deny",
        "read_file": "ask",
        "write_file": "ask",
    }


# ---------------------------------------------------------------------------
# P2-4 & P2-6: Workspace alias snapshot edge cases
# ---------------------------------------------------------------------------


def test_p2_4_external_and_looping_exact_secret_symlinks_do_not_break_unrelated_reads(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    (ws / "a.txt").write_text("hello\n", encoding="utf-8")
    ext_env = outside / ".env"
    ext_env.write_text("ignored=1\n", encoding="utf-8")
    (ws / ".env").symlink_to(ext_env)
    (ws / "loop.pem").symlink_to(ws / "loop.pem")

    service = WorkspaceFileService(
        data_dir=tmp_path / "data", frame_id=lambda: None, workspace=lambda: ws
    )
    assert service.read_file({"path": "a.txt"})["content"] == "hello"
    assert not service.write_file({"path": "b.txt", "content": "ok"}).get("error")
    with pytest.raises(ValueError):
        service.resolve(".env")


def test_p2_6_scan_deadline_not_enforced_after_snapshot_prepared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.txt").write_text("ok\n", encoding="utf-8")
    snapshot = _SecretAliasSnapshot(tmp_path)
    assert snapshot.contains(tmp_path / "a.txt") is False
    # Force deadline into the past after _prepared is True.
    snapshot._deadline = time.monotonic() - 100.0
    snapshot._check_time()
    assert snapshot.contains(tmp_path / "a.txt") is False


# ---------------------------------------------------------------------------
# P2-1 & P2-15: Skills version permissions and optimistic concurrency
# ---------------------------------------------------------------------------


def _skill_service(tmp_path: Path) -> SkillService:
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(exist_ok=True)
    return SkillService(Config(data_dir=tmp_path / "data", skills_dir=skills_dir))


def test_p2_1_skill_version_endpoints_enforce_allowlist(tmp_path: Path) -> None:
    service = _skill_service(tmp_path)
    for skill in ("zz-mine", "zz-secret"):
        service.edit(
            {
                "name": skill,
                "path": "SKILL.md",
                "content": f"---\nname: {skill}\ndescription: {skill}\n---\n# V1\n",
            }
        )
    v1_id = service.status("zz-secret")["active_version_id"]
    service.set_allowed_skills(["zz-mine"])

    assert service.status("zz-mine")["active_version_id"]
    for fn in (
        lambda: service.status("zz-secret"),
        lambda: service.history("zz-secret"),
        lambda: service.rollback("zz-secret", v1_id),
    ):
        with pytest.raises(KeyError, match="zz-secret"):
            fn()


def test_p2_15_skill_edit_passes_expected_active_version_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _skill_service(tmp_path)
    service.edit(
        {
            "name": "race-skill",
            "path": "SKILL.md",
            "content": "---\nname: race-skill\ndescription: d\n---\nalpha\n",
        }
    )
    original_read = service.versions.read_package
    injected = {"done": False}

    def racing_read(root: Path):
        data = original_read(root)
        if not injected["done"]:
            injected["done"] = True
            updated = dict(data)
            updated["SKILL.md"] = (
                "---\nname: race-skill\ndescription: d\n---\nconcurrent\n"
            ).encode("utf-8")
            service.versions.install(
                "race-skill",
                updated,
                event="upgraded",
                slug=root.name,
                scope="personal",
                project_id=None,
                require_sidecar_gate=False,
            )
        return data

    monkeypatch.setattr(service.versions, "read_package", racing_read)
    with pytest.raises(RuntimeError, match="changed concurrently"):
        service.edit(
            {
                "name": "race-skill",
                "path": "SKILL.md",
                "old_string": "alpha",
                "content": "beta",
            }
        )


# ---------------------------------------------------------------------------
# P2-7, P2-8, P3s: Data service
# ---------------------------------------------------------------------------


def test_p2_7_provenance_record_rejects_fifo_without_blocking(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    fifo = ws / "pipe.dat"
    os.mkfifo(fifo)
    cfg = Config(data_dir=tmp_path / "data")
    store = get_store(cfg.db_path)
    service = HostDataService(
        store=store,
        frame_id=lambda: None,
        resolve_path=lambda p, must_exist=False: ws / p,
        config=lambda: cfg,
    )
    result = service.provenance_record({"path": "pipe.dat"})
    assert "error" in result
    assert "regular file" in result["error"]


def test_p2_8_and_p3_save_artifact_freezes_and_validates_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    src = ws / "table.csv"
    src.write_text("a,b\n1,2\n", encoding="utf-8")
    cfg = Config(data_dir=tmp_path / "data")
    store = get_store(cfg.db_path)
    frame_id = store.new_frame(project_id="science")
    service = HostDataService(
        store=store,
        frame_id=lambda: frame_id,
        resolve_path=lambda p, must_exist=False: ws / p,
        config=lambda: cfg,
    )

    with pytest.raises(ValueError):
        service.save_artifact({"path": "table.csv", "priority": "not-an-int"})
    assert list(cfg.artifacts_dir.glob("v-*")) == [] if cfg.artifacts_dir.exists() else True

    called = {"freeze": 0}
    orig_freeze = HostDataService._freeze_snapshot

    @staticmethod
    def spy_freeze(source: Path, dest: Path):
        called["freeze"] += 1
        return orig_freeze(source, dest)

    monkeypatch.setattr(HostDataService, "_freeze_snapshot", spy_freeze)
    saved = service.save_artifact({"path": "table.csv", "priority": None})
    assert called["freeze"] == 1
    assert saved["version_id"]


def test_p3_data_rank_marker_and_lineage_graph(tmp_path: Path) -> None:
    # Unrelated artifact with positive priority must not match search.
    ranked = rank_artifacts(
        [
            {"filename": "protein.csv", "priority": 0},
            {"filename": "unrelated.png", "priority": 5},
        ],
        "protein",
    )
    assert [row["filename"] for row in ranked] == ["protein.csv"]

    cfg = Config(data_dir=tmp_path / "data")
    store = get_store(cfg.db_path)
    service = HostDataService(
        store=store,
        frame_id=lambda: None,
        resolve_path=lambda p, must_exist=False: tmp_path / p,
        config=lambda: cfg,
    )
    # Trailing newline rejected by fullmatch.
    with pytest.raises(ValueError, match="not a valid version id"):
        service.artifact_marker("v-0123456789\n")

    # Complete 2-node cycle at depth 1 must not be falsely flagged truncated.
    frame_id = store.new_frame(project_id="p1")
    a = store.record_cell_artifact(
        path=str(tmp_path / "a.txt"),
        filename="a.txt",
        content_type="text/plain",
        size_bytes=1,
        checksum="1" * 64,
        producing_cell_id="c1",
        frame_id=frame_id,
    )
    b = store.record_cell_artifact(
        path=str(tmp_path / "b.txt"),
        filename="b.txt",
        content_type="text/plain",
        size_bytes=1,
        checksum="2" * 64,
        producing_cell_id="c2",
        frame_id=frame_id,
        input_version_ids=[a["version_id"]],
    )
    store._conn.execute(
        "INSERT INTO lineage_edges(edge_id, input_version_id, output_version_id, frame_id, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        ("e-cycle", b["version_id"], a["version_id"], frame_id, 1),
    )
    store._conn.commit()
    cycle_service = HostDataService(
        store=store,
        frame_id=lambda: frame_id,
        resolve_path=lambda p, must_exist=False: tmp_path / p,
        config=lambda: cfg,
    )
    graph = cycle_service.lineage_graph(
        {"version_id": a["version_id"], "direction": "down", "max_depth": 1}
    )
    assert "truncated" not in graph


# ---------------------------------------------------------------------------
# P2-9 & P2-10: Completion claim extraction & code_evidence compile guards
# ---------------------------------------------------------------------------


def test_p2_9_collect_file_claims_handles_spaces_and_nested_containers() -> None:
    claims = collect_file_claims(
        {
            "output": {
                "files": [["nested.csv"], "final figure.png"],
                "figures": [{"path": "chart_fake.png"}],
                "artifacts": ["this is a long prose sentence with many words.csv"],
            }
        }
    )
    names = {claim for _key, claim in claims}
    assert "nested.csv" in names
    assert "final figure.png" in names
    assert "chart_fake.png" in names
    assert "this is a long prose sentence with many words.csv" not in names


@pytest.mark.parametrize("exc_cls", [MemoryError, RecursionError])
def test_p2_10_code_evidence_catches_compile_resource_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc_cls: type[BaseException]
) -> None:
    entry = tmp_path / "app.py"
    entry.write_text("x = 1\n", encoding="utf-8")

    def boom(*_args, **_kwargs):
        raise exc_cls("too deep")

    monkeypatch.setattr(code_evidence, "compile", boom, raising=False)
    ctx = code_evidence.CodeEvidenceContext(search_roots=(tmp_path,))
    problems: list[str] = []
    code_evidence._check_entry_points(["app.py"], ctx, problems)
    assert len(problems) == 1
    assert "does not compile" in problems[0]


# ---------------------------------------------------------------------------
# P2-11 & P2-12: Endpoint port allocation & probe resilience
# ---------------------------------------------------------------------------


def test_p2_11_two_endpoints_registered_before_start_get_distinct_ports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _MemStore:
        def __init__(self) -> None:
            self.rows: dict[str, dict] = {}

        def list_endpoints(self) -> list[dict]:
            return [dict(v) for v in self.rows.values()]

        def upsert_endpoint(self, name: str, **fields) -> None:
            row = self.rows.setdefault(name, {"name": name})
            row.update(fields)

    class _FakeSocket:
        def __init__(self, *_args):
            pass

        def setsockopt(self, *_args):
            pass

        def bind(self, _addr):
            pass

        def close(self):
            pass

    monkeypatch.setattr("openai4s.host.endpoints.socket.socket", _FakeSocket)
    service = EndpointService(_MemStore())
    first = service.register({"name": "svc-a"})
    second = service.register({"name": "svc-b"})
    assert first["port"] == 20000
    assert second["port"] == 20001


def test_p2_12_probe_ready_handles_bad_status_and_invalid_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _is_own_managed_endpoint("http://127.0.0.1:99999", 20000) is False

    def bad_status(self, _url, timeout=None):
        raise http.client.BadStatusLine("not-http")

    monkeypatch.setattr("urllib.request.OpenerDirector.open", bad_status)
    assert probe_ready("http://127.0.0.1:20000", "/health", own_port=20000) is False


# ---------------------------------------------------------------------------
# P2-14 & P3: Progress service
# ---------------------------------------------------------------------------


def test_p2_14_and_p3_progress_newest_review_and_unique_todo_ids(
    tmp_path: Path,
) -> None:
    store = get_store(Config(data_dir=tmp_path).db_path)
    frame_id = store.new_frame(project_id="science")
    service = ProgressService(
        store, get_frame_id=lambda: frame_id, get_plan_sink=lambda: None
    )

    todos = service.todo_write({"todos": [{"id": "t1", "content": "a"}, {"content": "b"}]})
    assert [item["id"] for item in todos["todos"]] == ["t1", "t2"]

    for i in range(805):
        store.add_step(
            step_id=f"s-{i}",
            frame_id=frame_id,
            kind="review" if i == 804 else "tool",
            title=f"step {i}",
            status="done",
        )
    status = service.review_status()
    assert [item["step_id"] for item in status["reviews"]] == ["s-804"]


# ---------------------------------------------------------------------------
# P2-16 & P3s: Bash service
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "cat<.env",
        "cat .env;echo hi",
        "cat $(echo .env)",
        "cat ~/.aws/credentials",
        "cat .npmrc",
    ],
)
def test_p2_16_contains_secret_path_catches_shell_tricks(command: str) -> None:
    assert _contains_secret_path(command) is True


def test_p3_bash_redaction_infinite_exit_and_abandoned_step_event(
    tmp_path: Path,
) -> None:
    redacted = redact_shell_text(
        '{"api_key": "val123"} password: pw123 https://usr:pwd@example.test/api'
    )
    assert "val123" not in redacted
    assert "pw123" not in redacted
    assert "usr:pwd" not in redacted

    events: list[dict] = []
    now = {"t": 1000.0}
    tokens = iter(
        ("tok-first-0123456789abcdef01", "tok-second-0123456789abcdef0")
    )
    service = BashAuthorizationService(
        workspace=lambda: tmp_path,
        frame_id=lambda: "f1",
        clock=lambda: now["t"],
        ttl_seconds=2,
        token_factory=lambda: next(tokens),
        step_sink=lambda: events.append,
    )
    cap = service.authorize(
        {
            "command": "echo hi",
            "command_sha256": command_digest("echo hi"),
            "cwd": str(tmp_path.resolve()),
            "workspace": str(tmp_path.resolve()),
            "generation": "g1",
            "challenge": "challenge-0123456789abcdef",
            "timeout": 5,
        }
    )
    service.attach_step(cap["token"], step_id="step-1", view=("bash", "Echo", {}))
    assert service.consume(
        {
            "token": cap["token"],
            "command_sha256": cap["command_sha256"],
            "cwd": cap["cwd"],
            "generation": cap["generation"],
            "challenge": cap["challenge"],
        }
    )["ok"] is True

    # Infinite exit code must not raise out of _safe_result.
    safe = service._safe_result(
        service._issued[cap["token"]], {"exit_code": float("inf"), "status": "failed"}
    )
    assert safe["exit_code"] == -1

    # Purging consumed-unreported command emits an outcome-unknown end event.
    now["t"] += 4000.0
    service.authorize(
        {
            "command": "echo two",
            "command_sha256": command_digest("echo two"),
            "cwd": str(tmp_path.resolve()),
            "workspace": str(tmp_path.resolve()),
            "generation": "g1",
            "challenge": "challenge-0123456789abcdef",
            "timeout": 5,
        }
    )
    assert any(
        ev.get("step_id") == "step-1" and "outcome unknown" in str(ev.get("summary"))
        for ev in events
    )


# ---------------------------------------------------------------------------
# P3s: model_admission, session, download, mcp
# ---------------------------------------------------------------------------


def test_p3_model_admission_case_insensitive_digest_and_key_verification() -> None:
    ledger = ModelAdmissionLedger("unit-test")
    digest = "a" * 64
    key = ledger.key(
        operation="predict",
        backend_revision="rev1",
        checkpoint_digest=digest,
        execution_target="local",
    )
    assert key is not None
    record = ledger.admit(
        key,
        canary_attempt_id="c1",
        operation="predict",
        backend_revision="rev1",
        requested_checkpoint_digest=digest,
        observed_checkpoint_digest=digest.upper(),
        execution_target="local",
        verified_at="2026-12-30T00:00:00+00:00",
    )
    assert record["checkpoint_digest"] == digest

    with pytest.raises(ModelAdmissionError, match="admission key does not match"):
        ledger.admit(
            "0" * 64,
            canary_attempt_id="c2",
            operation="predict",
            backend_revision="rev1",
            requested_checkpoint_digest=digest,
            observed_checkpoint_digest=digest,
            execution_target="local",
            verified_at="2026-12-30T00:00:00+00:00",
        )


def test_p3_session_non_numeric_limit_returns_soft_error() -> None:
    service = SessionControlService(
        store=SimpleNamespace(), frame_id=lambda: "f1"
    )
    assert "error" in service.status({"checkpoint_limit": "abc"})
    assert "error" in service.pending_permissions({"limit": "xyz"})


def test_p3_download_defers_parent_dir_creation_until_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    service = WorkspaceFileService(
        data_dir=tmp_path / "data", frame_id=lambda: None, workspace=lambda: ws
    )

    def fail_download(*_args, **_kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr("openai4s.webtools.web_download", fail_download)
    with pytest.raises(RuntimeError, match="network down"):
        download_into_workspace(
            service, "https://example.test/file.bin", "newdir/sub/file.bin"
        )
    assert not (ws / "newdir").exists()


def test_p3_mcp_config_errors_soft_fail_and_duplicate_names_skip_forbidden(
    tmp_path: Path,
) -> None:
    class _Store:
        def get_connector(self, _server: str):
            return None

        def list_connectors(self):
            return [
                {"connector_id": "c-forbidden", "name": "dup", "enabled": True},
                {"connector_id": "c-allowed", "name": "dup", "enabled": True},
            ]

    service = MCPService(
        store=_Store(),
        manager_factory=lambda: SimpleNamespace(),
        workspace=lambda: tmp_path,
    )
    service.set_allowed_connectors(["c-allowed"])
    chosen = service.connector("dup")
    assert chosen is not None and chosen["connector_id"] == "c-allowed"

    # Config error inside tools()/call() returns soft error dict.
    service._config = lambda _c: (_ for _ in ()).throw(RuntimeError("bad cfg"))  # type: ignore[method-assign]
    assert "error" in service.tools("dup")
    assert "error" in service.call({"server": "dup", "tool": "ping"})
