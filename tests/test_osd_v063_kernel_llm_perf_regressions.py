"""Regression tests for OpenSciDesk v0.6.3 Branch 4 (Kernel, Branching, Model Profiles, LLM P1s & O5 Perf)."""

from __future__ import annotations

import fnmatch
import json
import multiprocessing
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest

from openai4s.config import Config, LLMConfig
from openai4s.host.files import (
    _SECRET_BASENAME,
    _SECRET_BASENAMES,
    WorkspaceFileService,
    is_secret_path,
)
from openai4s.kernel import manager as kernel_manager
from openai4s.kernel import worker as kernel_worker
from openai4s.kernel.recovery import replay_safety_error
from openai4s.llm.messages import _anthropic_messages
from openai4s.llm.models import TransportError
from openai4s.llm.providers.anthropic import _chat_anthropic
from openai4s.llm.registry import provider_specs
from openai4s.llm.resolve import resolve_llm_config, store_overrides
from openai4s.server.model_profiles import ModelProfileError, ModelProfileService
from openai4s.server.session_branching import SessionBranchingService
from openai4s.store import Store
from openai4s.storage.snapshots import (
    SessionSnapshotRepository,
    WorkspaceCAS,
    revert_recovery_setting_key,
)
from openai4s.tools.base import Tool
from openai4s.tools.catalog import SessionToolCatalog
from openai4s.tools.content_search import ContentSearchTool
from openai4s.tools.dynamic import DynamicToolRegistry
from openai4s.tools.glob_files import GlobFilesTool
from openscidesk.migration.archive_search import (
    _native_fingerprint,
    _native_fingerprint_matches,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _branching_service(tmp_path: Path):
    conn = sqlite3.connect(tmp_path / "branching.sqlite")
    conn.row_factory = sqlite3.Row
    repo = SessionSnapshotRepository(conn, threading.RLock(), clock_ms=lambda: 1000)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    branch_root = tmp_path / "branches"
    state = {
        "action_cursor": 0,
        "message_cursor": 0,
        "cell_cursor": 0,
        "auto_event_cursor": 0,
        "artifact_versions": [],
        "environment_pins": {"python": "science"},
        "generation_refs": {"python": "gen-0"},
        "capability_state": {"skills": ["literature"]},
        "permission_state": {"network": "ask"},
        "recovery_recipe": {"required_symbols": ["data"]},
    }
    settings: dict[str, str] = {}
    service = SessionBranchingService(
        repo,
        WorkspaceCAS(tmp_path / "cas"),
        workspace=lambda _root, branch: (
            workspace if branch == "root" else branch_root / branch
        ),
        read_state=lambda _root, _branch: state,
        event_sink=lambda _ev: None,
        get_setting=lambda key: settings.get(key),
        set_setting=lambda key, value: settings.__setitem__(key, value),
        delete_setting=lambda key: settings.pop(key, None),
        recovery_event_sink=lambda _ev: None,
    )
    return conn, repo, service, workspace, settings


def _profile_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENAI4S_SECRET_STORE", "plaintext")
    for name in (
        "OPENAI4S_LLM_API_KEY",
        "OPENAI4S_CLAUDE_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    store = Store(tmp_path / "db.sqlite")
    service = ModelProfileService(
        store, Config(data_dir=tmp_path), providers=provider_specs
    )
    return store, service


def _create_profile(
    service: ModelProfileService,
    *,
    name: str,
    provider: str = "claude",
    base_url: str = "https://a.example/v1",
    model: str = "claude-sonnet-4-5",
    api_key: str = "sk-alpha",
) -> dict[str, Any]:
    return service.create(
        {
            "name": name,
            "provider": provider,
            "base_url": base_url,
            "model": model,
            "api_key": api_key,
        }
    )


# ---------------------------------------------------------------------------
# O3b P1-1: reconcile_revert baseline preserves untracked user files
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("legacy_marker", [False, True])
def test_o3b_p1_1_reconcile_revert_preserves_untracked_user_file(
    tmp_path: Path, legacy_marker: bool
):
    conn, repo, service, workspace, settings = _branching_service(tmp_path)
    try:
        (workspace / "tracked.txt").write_text("v1", encoding="utf-8")
        target = service.create_checkpoint("root", reason="turn_complete")
        (workspace / "tracked.txt").write_text("v2", encoding="utf-8")
        head = service.create_checkpoint(
            "root", reason="turn_complete", expected_head=target["checkpoint_id"]
        )
        # File created AFTER the last checkpoint (untracked relative to head).
        user_file = workspace / "notes.txt"
        user_file.write_text("keep me", encoding="utf-8")

        result = service.revert_and_continue(
            "root",
            branch_id="root",
            target_checkpoint_id=target["checkpoint_id"],
        )
        assert result["ok"] is True
        assert user_file.read_text(encoding="utf-8") == "keep me"

        # Simulate a crash/lock leaving the reverting marker behind.
        undo_id = result["operation"]["source_checkpoint_id"]
        revert_id = result["checkpoint"]["checkpoint_id"]
        undo_cp = repo.get_checkpoint(undo_id)
        marker: dict[str, Any] = {
            "schema_version": 1,
            "state": "reverting",
            "operation_id": result["operation"]["operation_id"],
            "branch_id": "root",
            "target_checkpoint_id": target["checkpoint_id"],
            "undo_checkpoint_id": undo_id,
            "revert_checkpoint_id": revert_id,
            "target_tree_id": target["workspace_tree_id"],
            "undo_tree_id": undo_cp["workspace_tree_id"],
        }
        if not legacy_marker:
            marker["baseline_tree_id"] = head["workspace_tree_id"]
        settings[revert_recovery_setting_key("root")] = json.dumps(marker)

        reconciled = service.reconcile_revert("root")
        assert reconciled["resolved"] is True
        assert reconciled["state"] == "committed"
        assert user_file.exists(), "reconcile_revert must not delete untracked user files"
        assert user_file.read_text(encoding="utf-8") == "keep me"
        assert (workspace / "tracked.txt").read_text(encoding="utf-8") == "v1"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# O3b P1-2 + P2-1/2/3: model_profiles atomicity, origin change, key rotation, deleted guard
# ---------------------------------------------------------------------------


def test_o3b_p1_2_activate_single_tx_and_rejects_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store, service = _profile_service(tmp_path, monkeypatch)
    try:
        p_a = _create_profile(
            service, name="A", base_url="https://a.example/v1", api_key="sk-aaa"
        )
        p_b = _create_profile(
            service, name="B", base_url="https://b.example/v1", api_key="sk-bbb"
        )
        service.activate(p_a["id"])

        # Intercept conn.commit inside activate so we know every write hits one commit.
        real_store_conn = store._conn
        commits = 0
        orig_execute = real_store_conn.execute

        class _CountingConn:
            def execute(self, *args, **kwargs):
                return orig_execute(*args, **kwargs)

            def commit(self):
                nonlocal commits
                commits += 1
                return real_store_conn.commit()

            def rollback(self):
                return real_store_conn.rollback()

            def __getattr__(self, name: str):
                return getattr(real_store_conn, name)

        monkeypatch.setattr(store, "_conn", _CountingConn())
        service.activate(p_b["id"])
        assert commits == 1, f"expected single transaction commit, got {commits}"

        monkeypatch.setattr(store, "_conn", real_store_conn)
        overrides = store_overrides(store)
        assert overrides["llm_base_url"] == "https://b.example/v1"
        assert overrides["llm_api_key"] == "sk-bbb"
        cfg = resolve_llm_config(LLMConfig(provider="claude"), store)
        assert cfg.base_url == "https://b.example/v1"
        assert cfg.api_key == "sk-bbb"

        # Race: profile deleted between resolve_profile and _write_active_llm_settings.
        service.delete(p_a["id"])
        with pytest.raises(ModelProfileError) as exc:
            service._write_active_llm_settings(p_a, check_not_deleted=True)
        assert exc.value.status_code == 404
        assert store.get_setting("active_model_profile") == p_b["id"]
    finally:
        store.close()


def test_o3b_p2_1_origin_change_clears_key_same_origin_keeps_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store, service = _profile_service(tmp_path, monkeypatch)
    try:
        p = _create_profile(
            service, name="A", base_url="https://a.example/v1", api_key="sk-keep"
        )
        # Same origin, different path: key preserved.
        service.edit(p["id"], {"base_url": "https://a.example/v2"})
        row = service._current_profile(p["id"])
        assert service.resolve_key(row) == "sk-keep"

        # Different origin without replacement key: key cleared and forgotten.
        old_ref = row["api_key"]
        service.edit(p["id"], {"base_url": "https://evil.example/v1"})
        row2 = service._current_profile(p["id"])
        assert row2["api_key"] == ""
        assert service.resolve_key(row2) == ""
        assert store.secrets.get(old_ref) in (None, "")
    finally:
        store.close()


def test_o3b_p2_2_edit_key_store_failure_preserves_old_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store, service = _profile_service(tmp_path, monkeypatch)
    try:
        p = _create_profile(service, name="A", api_key="sk-original")
        orig_ref = service._current_profile(p["id"])["api_key"]
        orig_put = store.secrets.put

        def fail_put(*args, **kwargs):
            raise RuntimeError("keychain unavailable")

        monkeypatch.setattr(store.secrets, "put", fail_put)
        with pytest.raises(RuntimeError, match="keychain unavailable"):
            service.edit(p["id"], {"api_key": "sk-replacement"})

        monkeypatch.setattr(store.secrets, "put", orig_put)
        row = service._current_profile(p["id"])
        assert row["api_key"] == orig_ref
        assert service.resolve_key(row) == "sk-original"

        # When put succeeds, row moves to new ref and old ref is forgotten.
        service.edit(p["id"], {"api_key": "sk-replacement"})
        row2 = service._current_profile(p["id"])
        assert row2["api_key"] != orig_ref
        assert service.resolve_key(row2) == "sk-replacement"
        assert store.secrets.get(orig_ref) in (None, "")
    finally:
        store.close()


def test_o3b_p2_3_edit_rejects_deleted_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store, service = _profile_service(tmp_path, monkeypatch)
    try:
        p = _create_profile(service, name="A", api_key="sk-secret")
        service.delete(p["id"])
        with pytest.raises(ModelProfileError) as exc:
            service.edit(p["id"], {"api_key": "sk-resurrected"})
        assert exc.value.status_code == 404
        row = service._current_profile(p["id"])
        assert row is None or not row.get("api_key")
    finally:
        store.close()


# ---------------------------------------------------------------------------
# O9a P1-1: worker host_call PID guard for forked children
# ---------------------------------------------------------------------------


def _child_calls_host_call(out_q) -> None:
    try:
        kernel_worker.host_call("read_file", ["x"])
    except Exception as exc:  # noqa: BLE001
        out_q.put((type(exc).__name__, str(exc)))
    else:
        out_q.put(("NO_ERROR", ""))


def test_o9a_p1_1_host_call_refuses_forked_child():
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("fork start method unavailable")
    ctx = multiprocessing.get_context("fork")
    out_q = ctx.Queue()
    proc = ctx.Process(target=_child_calls_host_call, args=(out_q,))
    proc.start()
    proc.join(timeout=5)
    assert not proc.is_alive(), "forked child hung inside host_call"
    exc_type, msg = out_q.get(timeout=2)
    assert exc_type == "RuntimeError"
    assert "forked child" in msg


# ---------------------------------------------------------------------------
# O9a P1-2: kernel manager contains on_chunk, escapes surrogates, marks desynced
# ---------------------------------------------------------------------------


class _FakeTransport:
    def __init__(self, frames: list[dict[str, Any] | None], *, fail_read: bool = False):
        self.sent: list[str] = []
        self._frames = list(frames)
        self._fail_read = fail_read
        self._alive = True

    def write_line(self, line: str) -> None:
        line.encode("utf-8")  # assert wire-encodable UTF-8
        self.sent.append(line)

    def read_line(self) -> str:
        if self._fail_read:
            raise RuntimeError("boom in reader")
        if not self._frames:
            return ""
        item = self._frames.pop(0)
        return "" if item is None else json.dumps(item) + "\n"

    def alive(self) -> bool:
        return self._alive

    def close(self, graceful: bool = True) -> None:
        self._alive = False

    def kill(self) -> None:
        self._alive = False


def _make_stub_kernel(tmp_path: Path, transport: _FakeTransport) -> kernel_manager.Kernel:
    k = object.__new__(kernel_manager.Kernel)
    k.cwd = tmp_path
    k._transport = transport
    k._protocol_transaction_lock = threading.Lock()
    k._action_context_local = threading.local()
    k._skill_sidecar_capture_failed = False
    k._desynced = False
    k._stale_stdout_chunks = 0
    k.worker_log_tail = kernel_manager.deque(maxlen=32)
    k._sinks = None
    k.dispatcher = None
    k.authorization_generation = "kernel:test"
    k.generation = 0
    k._inflight_execute_cell_id = None
    return k


def test_o9a_p1_2_on_chunk_error_contained_and_surrogates_escaped(tmp_path: Path):
    frames = [
        {"type": "stdout_chunk", "id": "c1", "text": "a"},
        {"type": "stdout_chunk", "id": "c1", "text": "b"},
        {"type": "response", "id": "c1", "ok": True, "stdout": ""},
    ]
    transport = _FakeTransport(frames)
    k = _make_stub_kernel(tmp_path, transport)
    calls = 0

    def bad_chunk(_text: str) -> None:
        nonlocal calls
        calls += 1
        raise ValueError("ui socket closed")

    resp = k.execute("print('ab')", cell_id="c1", on_chunk=bad_chunk)
    assert resp["ok"] is True
    assert resp["stdout"] == "ab"
    assert calls == 1, "on_chunk should be suppressed after first error"
    assert k.is_alive() is True
    assert any("on_chunk callback failed" in line for line in k.worker_log_tail)

    # Lone surrogate in _send must not raise UnicodeEncodeError.
    k._send({"type": "host_response", "id": "hc-1", "error": "caf\udce9.csv"})
    assert "\\udce9" in transport.sent[-1]


def test_o9a_p1_2_mid_cell_exception_marks_kernel_desynced(tmp_path: Path):
    transport = _FakeTransport([], fail_read=True)
    k = _make_stub_kernel(tmp_path, transport)
    assert k.is_alive() is True
    with pytest.raises(RuntimeError, match="boom in reader"):
        k.execute("1 + 1", cell_id="c1")
    assert k._desynced is True
    assert k.is_alive() is False


# ---------------------------------------------------------------------------
# O9b P1-2: replay safety filter blocks writes/deletes/network in Python & R
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "code",
    [
        "import importlib\nimportlib.import_module('os')",
        "__import__('os').remove('x')",
        "import io\nio.open('x', 'w')",
        "import builtins\nbuiltins.open('x', 'w')",
        "o = open\no('x', 'w')",
        "np.savetxt('out.txt', arr)",
        "np.savez('out.npz', a=arr)",
        "df.to_feather('out.feather')",
        "df.to_hdf('out.h5', 'k')",
        "import joblib\njoblib.dump(model, 'm.pkl')",
        "import sqlite3\nconn.execute('drop table t')",
        "pd.read_csv('https://example.com/data.csv')",
        "import httpx",
    ],
)
def test_o9b_p1_2_python_replay_bypasses_rejected(code: str):
    assert replay_safety_error(code, language="python") is not None


@pytest.mark.parametrize(
    "code",
    [
        "pdf('plot.pdf')",
        "sink('out.txt')",
        "cat('hi', file='out.txt')",
        "fwrite(df, 'out.csv')",
        "save(df, file='out.RData')",
        "write_tsv(df, 'out.tsv')",
        "file.create('flag')",
        "writeBin(x, 'out.bin')",
        "dir.create('tmp')",
        "httr::GET('https://example.com')",
    ],
)
def test_o9b_p1_2_r_replay_bypasses_rejected(code: str):
    assert replay_safety_error(code, language="r") is not None


def test_o9b_p1_2_safe_cells_still_allowed():
    assert replay_safety_error("scores = [x * x for x in data]", language="python") is None
    assert replay_safety_error("cat('hello\\n')", language="r") is None


# ---------------------------------------------------------------------------
# O10b P1-1 + P1-2: Anthropic empty messages and thinking-binding 400 retry
# ---------------------------------------------------------------------------


def test_o10b_p1_1_anthropic_drops_empty_assistant_and_empty_text_blocks():
    empty_wire = {"anthropic_content": []}
    mixed_wire = {
        "anthropic_content": [
            {"type": "text", "text": ""},
            {"type": "tool_use", "id": "tu_1", "name": "ping", "input": {}},
        ]
    }
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "wire_state": empty_wire},
        {"role": "assistant", "content": ""},
        {"role": "user", "content": "continue"},
        {"role": "assistant", "content": "", "wire_state": mixed_wire},
    ]
    _system, conv = _anthropic_messages(messages)
    assert len(conv) == 3
    assert conv[0]["role"] == "user"
    assert conv[1]["role"] == "user"
    assert conv[2] == {
        "role": "assistant",
        "content": [{"type": "tool_use", "id": "tu_1", "name": "ping", "input": {}}],
    }
    # Caller's wire_state must not be mutated.
    assert len(mixed_wire["anthropic_content"]) == 2


@pytest.mark.parametrize("stream", [False, True])
def test_o10b_p1_2_anthropic_retries_once_stripping_thinking_on_binding_400(
    monkeypatch: pytest.MonkeyPatch, stream: bool
):
    monkeypatch.setenv("OPENAI4S_ANTHROPIC_PROMPT_CACHE", "0")
    cfg = LLMConfig(provider="claude", api_key="sk-test", model="claude-sonnet-4-5")
    thinking_blocks = [
        {"type": "thinking", "thinking": "old thought", "signature": "sig"},
        {"type": "redacted_thinking", "data": "opaque"},
        {"type": "text", "text": "visible"},
    ]
    messages = [
        {"role": "user", "content": "q1"},
        {
            "role": "assistant",
            "content": "visible",
            "wire_state": {"anthropic_content": thinking_blocks},
        },
        {"role": "user", "content": "q2"},
    ]
    seen_payloads: list[dict[str, Any]] = []

    def fake_post_json(_url, payload, _headers, _timeout):
        seen_payloads.append(json.loads(json.dumps(payload)))
        if len(seen_payloads) == 1:
            raise TransportError(
                "thinking block bound to a different conversation",
                status=400,
                body='{"error":{"message":"Thinking block was bound to a different conversation"}}',
                output_committed=False,
            )
        return {
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 2},
        }

    def fake_post_sse(_url, payload, _headers, _timeout, on_event):
        seen_payloads.append(json.loads(json.dumps(payload)))
        if len(seen_payloads) == 1:
            raise TransportError(
                "thinking block bound to a different conversation",
                status=400,
                body='{"error":{"message":"Thinking block was bound to a different conversation"}}',
                output_committed=False,
            )
        on_event({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
        on_event({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}})
        on_event({"type": "content_block_stop", "index": 0})
        on_event({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}})
        on_event({"type": "message_stop"})

    res = _chat_anthropic(
        messages,
        cfg,
        "https://api.anthropic.com",
        "claude-sonnet-4-5",
        1024,
        None,
        None,
        on_delta=(lambda _t: None) if stream else None,
        post_json=fake_post_json,
        post_sse=fake_post_sse,
    )
    assert res["content"] == "ok"
    assert len(seen_payloads) == 2
    first_types = [b["type"] for b in seen_payloads[0]["messages"][1]["content"]]
    second_types = [b["type"] for b in seen_payloads[1]["messages"][1]["content"]]
    assert first_types == ["thinking", "redacted_thinking", "text"]
    assert second_types == ["text"]
    # Original history list untouched.
    assert len(thinking_blocks) == 3


# ---------------------------------------------------------------------------
# O5 T1: catalog builtin fast path & single events() scan in dynamic._active_ids
# ---------------------------------------------------------------------------


class _DummyTool(Tool):
    name = "dummy_builtin"
    host_method = "dummy_method"
    description = "Dummy."
    parameters: dict[str, Any] = {"type": "object", "properties": {}}


def test_o5_t1_catalog_builtin_fast_path_and_filter():
    builtin = _DummyTool()
    calls = 0

    class _CountingRegistry:
        def tools(self):
            nonlocal calls
            calls += 1
            return ()

    catalog = SessionToolCatalog(
        dynamic_registry=_CountingRegistry(),  # type: ignore[arg-type]
        builtins=(builtin,),
    )
    calls = 0  # Reset after __init__ collision check.
    assert catalog.get("dummy_builtin") is builtin
    assert catalog.get_by_host_method("dummy_method") is builtin
    assert calls == 0

    filtered = SessionToolCatalog(
        dynamic_registry=_CountingRegistry(),  # type: ignore[arg-type]
        builtins=(builtin,),
        tool_filter=lambda _t: False,
    )
    calls = 0
    assert filtered.get("dummy_builtin") is None
    assert filtered.get_by_host_method("dummy_method") is None
    assert calls == 0


def test_o5_t1_dynamic_active_ids_scans_events_once(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    registry = DynamicToolRegistry(
        "root-1",
        ws,
        tmp_path / "session",
        project_id="proj-1",
        scope_storage_dir=tmp_path / "scopes",
    )
    scope_store = registry.scope_store
    versions = []
    for i in range(5):
        m = registry.define(
            {
                "name": f"dyn_tool_{i}",
                "description": f"Tool {i}",
                "input_schema": {"type": "object", "properties": {}},
                "output_schema": {
                    "type": "object",
                    "properties": {"ok": {"type": "boolean"}},
                    "required": ["ok"],
                },
                "implementation": "def execute(args):\n    return {'ok': True}\n",
            }
        )
        promoted = registry.promote(m.name, "project", approved=True)
        versions.append(promoted)

    event_calls = 0
    orig_events = scope_store.events

    def counting_events(*args, **kwargs):
        nonlocal event_calls
        event_calls += 1
        return orig_events(*args, **kwargs)

    scope_store.events = counting_events  # type: ignore[method-assign]
    active, errors = registry._active_ids("project", "proj-1", versions)
    assert not errors
    assert event_calls == 1
    assert active == {v.name: v.manifest_id for v in versions}


# ---------------------------------------------------------------------------
# O5 T4: content_search & glob_files share one _SecretAliasSnapshot
# ---------------------------------------------------------------------------


def test_o5_t4_glob_and_grep_reuse_single_alias_snapshot(tmp_path: Path):
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "alpha.txt").write_text("needle here\n", encoding="utf-8")
    ws = WorkspaceFileService(
        data_dir=tmp_path,
        frame_id=lambda: "root",
        workspace=lambda: tmp_path,
    )

    snapshots = 0
    orig_factory = ws.secret_alias_snapshot

    def counting_snapshot():
        nonlocal snapshots
        snapshots += 1
        return orig_factory()

    ws.secret_alias_snapshot = counting_snapshot  # type: ignore[method-assign]

    glob_res = GlobFilesTool().execute(ws, {"pattern": "*.txt", "path": "sub"})
    assert glob_res["matches"] == ["sub/alpha.txt"]
    assert snapshots == 1

    snapshots = 0
    grep_res = ContentSearchTool().execute(ws, {"pattern": "needle", "path": "sub"})
    assert len(grep_res["matches"]) == 1
    assert snapshots == 1


# ---------------------------------------------------------------------------
# O5 C1: _SECRET_BASENAME.match parity with fnmatch loop
# ---------------------------------------------------------------------------


def test_o5_c1_secret_basename_regex_parity():
    samples = [
        ".env",
        ".env.local",
        ".ENV.PROD",
        "id_rsa",
        "id_ed25519.pub",
        "client_secret.json",
        "credentials.toml",
        "notes.txt",
        "alpha.csv",
        ".env\nfoo",
        "foo\n.env",
        "config.json",
        "config.json.bak",
        "server.pem",
        "server.key",
        "secrets.yaml",
        "random_file.py",
    ]
    for pattern in _SECRET_BASENAMES:
        concrete = pattern.replace("*", "xyz").replace("?", "a")
        samples.append(concrete)
        samples.append(concrete.upper())
        samples.append(f"prefix-{concrete}-suffix")

    for name in samples:
        expected = any(fnmatch.fnmatchcase(name, p) for p in _SECRET_BASENAMES)
        actual = bool(_SECRET_BASENAME.match(name))
        assert actual == expected, f"mismatch for {name!r}: regex={actual} fnmatch={expected}"
    assert is_secret_path("sub/.env") is True
    assert is_secret_path("sub/notes.txt") is False


# ---------------------------------------------------------------------------
# O5 C2: _native_fingerprint_matches skips project_id hash on count mismatch
# ---------------------------------------------------------------------------


def test_o5_c2_native_fingerprint_fast_reject_skips_project_id_scan(tmp_path: Path):
    conn = sqlite3.connect(tmp_path / "native.sqlite")
    try:
        conn.execute(
            "CREATE TABLE frames (id INTEGER PRIMARY KEY, frame_id TEXT, project_id TEXT)"
        )
        conn.executemany(
            "INSERT INTO frames(frame_id, project_id) VALUES (?, ?)",
            [(f"f-{i}", "p-1") for i in range(25)],
        )
        conn.commit()
        expected = _native_fingerprint(conn)
        assert _native_fingerprint_matches(conn, expected) is True

        # Insert one row -> count/max-id mismatch must short-circuit without ORDER BY hash query.
        conn.execute("INSERT INTO frames(frame_id, project_id) VALUES ('f-99', 'p-1')")
        conn.commit()
        traced: list[str] = []
        conn.set_trace_callback(traced.append)
        try:
            assert _native_fingerprint_matches(conn, expected) is False
        finally:
            conn.set_trace_callback(None)
        assert not any("ORDER BY" in sql for sql in traced), traced
    finally:
        conn.close()
