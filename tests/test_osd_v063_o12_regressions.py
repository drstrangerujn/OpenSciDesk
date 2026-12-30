"""Regression tests for OpenSciDesk v0.6.3 Branch 7A (O12a/O12b)."""

from __future__ import annotations

import json
import sqlite3
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s.store import Store
from openscidesk import chatgpt_plan_auth as auth
from openscidesk import conda_isolation
from openscidesk import product_updates as updates
from openscidesk import repro_audit
from openscidesk import sample_size as ss
from openscidesk import usage_stats
from openscidesk.migration.operon_importer import (
    _TargetWriter,
    _safe_path_component,
    import_operon_sqlite,
)


def _create_minimal_operon_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE projects(id TEXT PRIMARY KEY, name TEXT, description TEXT, context TEXT, created_at TEXT, updated_at TEXT);
        CREATE TABLE memories(id TEXT PRIMARY KEY, project_id TEXT, body TEXT, created_at TEXT, updated_at TEXT, evidence TEXT);
        CREATE TABLE frames(id TEXT PRIMARY KEY, parent_frame_id TEXT, root_frame_id TEXT, project_id TEXT, name TEXT, status TEXT, created_at TEXT, updated_at TEXT);
        CREATE TABLE frame_messages(frame_id TEXT, idx INTEGER, msg_json TEXT, msg_uuid TEXT);
        CREATE TABLE execution_log(id TEXT PRIMARY KEY, frame_id TEXT, cell_index INTEGER, language TEXT, source TEXT, conda_env TEXT, exit_status TEXT, created_at TEXT);
        CREATE TABLE artifacts(id TEXT PRIMARY KEY, project_id TEXT, root_frame_id TEXT, frame_id TEXT, filename TEXT, latest_version_id TEXT, priority INTEGER, created_at TEXT);
        CREATE TABLE artifact_versions(id TEXT PRIMARY KEY, artifact_id TEXT, version_number INTEGER, content_type TEXT, size_bytes INTEGER, checksum TEXT, storage_path TEXT, created_at TEXT);
        """
    )
    return conn


# ---------------------------------------------------------------------------
# O12a P1-1: conda_env validation & safe prefix cleanup
# ---------------------------------------------------------------------------


def test_conda_safe_prefix_under_blocks_escapes(tmp_path: Path) -> None:
    envs_root = tmp_path / "conda" / "envs"
    envs_root.mkdir(parents=True)
    for bad in ("", ".", "..", "/tmp/evil", "../outside", "a/b", "env name"):
        assert conda_isolation._safe_prefix_under(envs_root, bad) is None
    good = conda_isolation._safe_prefix_under(envs_root, "bio-env_1.0")
    assert good == (envs_root / "bio-env_1.0").resolve()


def test_install_isolated_never_deletes_preexisting_or_absolute_current_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    victim = tmp_path / "victim_dir"
    victim.mkdir()
    sentinel = victim / "keep.txt"
    sentinel.write_text("precious", encoding="utf-8")

    # Pre-existing dir under envs_root without conda-meta must not be wiped on failure.
    envs_root = tmp_path / "data" / "conda" / "envs"
    preexisting = envs_root / "existing-empty"
    preexisting.mkdir(parents=True)
    pre_sentinel = preexisting / "keep.txt"
    pre_sentinel.write_text("still-here", encoding="utf-8")

    tool = tmp_path / "bin"
    tool.mkdir()
    exe = tool / "micromamba"
    exe.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("OPENAI4S_MAMBA_EXE", str(exe))

    res_abs = conda_isolation.install_isolated(
        ["scanpy"], current_env=str(victim), data_dir=tmp_path / "data"
    )
    assert res_abs["ok"] is False
    assert sentinel.read_text(encoding="utf-8") == "precious"

    res_pre = conda_isolation.install_isolated(
        ["scanpy"], name="existing-empty", data_dir=tmp_path / "data"
    )
    assert res_pre["ok"] is False
    assert pre_sentinel.read_text(encoding="utf-8") == "still-here"


def test_operon_importer_rejects_unsafe_conda_env_in_runtime_env(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    src_db = src_dir / "operon-cli.db"
    conn = _create_minimal_operon_db(src_db)
    conn.execute("INSERT INTO projects VALUES('p1', 'Proj', '', '', '2026-01-01', '2026-01-01')")
    conn.execute(
        "INSERT INTO frames VALUES('f_bad', NULL, 'f_bad', 'p1', 'Bad Env', 'done', '2026-01-01', '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO frames VALUES('f_ok', NULL, 'f_ok', 'p1', 'Ok Env', 'done', '2026-01-01', '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO execution_log VALUES('c1', 'f_bad', 0, 'python', 'x=1', '/tmp/victim', 'ok', '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO execution_log VALUES('c2', 'f_ok', 0, 'python', 'x=2', 'bio-env_1', 'ok', '2026-01-01')"
    )
    conn.commit()
    conn.close()

    data_dir = tmp_path / "data"
    store = Store(data_dir / "openai4s.db")
    try:
        res = import_operon_sqlite(src_db, data_dir=data_dir, store=store)
        assert not res["store_bridge_errors"]
        bad_row = store._conn.execute(
            "SELECT runtime_env FROM frames WHERE frame_id = 'f_bad'"
        ).fetchone()
        ok_row = store._conn.execute(
            "SELECT runtime_env FROM frames WHERE frame_id = 'f_ok'"
        ).fetchone()
        assert bad_row[0] == "python"
        assert ok_row[0] == "bio-env_1"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# O12a P1-2: root_frame_id path sanitization
# ---------------------------------------------------------------------------


def test_operon_importer_blocks_root_frame_id_path_traversal(tmp_path: Path) -> None:
    assert _safe_path_component("1") == "1"
    assert "/" not in _safe_path_component("/abs/escape")
    assert ".." not in _safe_path_component("../../victim")

    victim = tmp_path / "victim_outside"
    victim.mkdir()
    src_dir = tmp_path / "src"
    blobs = src_dir / "artifacts"
    blobs.mkdir(parents=True)
    (blobs / "payload.txt").write_text("harmless-marker", encoding="utf-8")

    src_db = src_dir / "operon-cli.db"
    conn = _create_minimal_operon_db(src_db)
    conn.execute("INSERT INTO projects VALUES('p1', 'Proj', '', '', '2026-01-01', '2026-01-01')")
    conn.execute(
        "INSERT INTO artifacts VALUES('a1', 'p1', '../../victim_outside', 'f1', 'pwn.txt', 'v1', 0, '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO artifact_versions VALUES('v1', 'a1', 1, 'text/plain', 15, NULL, 'payload.txt', '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO artifacts VALUES('a2', 'p1', ?, 'f2', 'abs.txt', 'v2', 0, '2026-01-01')",
        (str(victim),),
    )
    conn.execute(
        "INSERT INTO artifact_versions VALUES('v2', 'a2', 1, 'text/plain', 15, NULL, 'payload.txt', '2026-01-01')"
    )
    conn.commit()
    conn.close()

    data_dir = tmp_path / "data"
    store = Store(data_dir / "openai4s.db")
    try:
        import_operon_sqlite(src_db, data_dir=data_dir, store=store)
        assert list(victim.iterdir()) == []
        ws_root = (data_dir / "agent-workspaces").resolve()
        for row in store._conn.execute("SELECT path FROM artifact_versions"):
            resolved = Path(row[0]).resolve()
            resolved.relative_to(ws_root)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# O12a P1-4: lossless import (NULL timestamps + shared msg_uuid + no silent ignore)
# ---------------------------------------------------------------------------


def test_operon_importer_preserves_null_timestamp_memories_and_shared_msg_uuids(
    tmp_path: Path,
) -> None:
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    src_db = src_dir / "operon-cli.db"
    conn = _create_minimal_operon_db(src_db)
    conn.execute("INSERT INTO projects VALUES('p1', 'Proj', '', '', '2026-01-01', '2026-01-01')")
    conn.execute("INSERT INTO memories VALUES('m1', 'p1', 'has both', '2026-01-01', '2026-01-02', 'stated')")
    conn.execute("INSERT INTO memories VALUES('m2', 'p1', 'null created', NULL, '2026-01-02', 'stated')")
    conn.execute("INSERT INTO memories VALUES('m3', 'p1', 'both null', NULL, NULL, 'observed')")
    conn.execute(
        "INSERT INTO frame_messages VALUES('frameA', 0, '{\"role\":\"user\",\"content\":\"hi A\"}', 'shared-uuid')"
    )
    conn.execute(
        "INSERT INTO frame_messages VALUES('frameB', 0, '{\"role\":\"user\",\"content\":\"hi B\"}', 'shared-uuid')"
    )
    conn.commit()
    conn.close()

    data_dir = tmp_path / "data"
    first = import_operon_sqlite(src_db, data_dir=data_dir)
    assert first["memories_imported"] == 3
    assert first["messages_imported"] == 2

    second = import_operon_sqlite(src_db, data_dir=data_dir)
    assert second["memories_imported"] == 0
    assert second["messages_imported"] == 0
    assert second["rows_updated"] == 0

    kb = sqlite3.connect(str(data_dir / "osd_knowledge.db"))
    try:
        assert kb.execute("SELECT COUNT(*) FROM osd_memories").fetchone()[0] == 3
        rows = kb.execute(
            "SELECT source_id, frame_id FROM osd_frame_messages ORDER BY frame_id"
        ).fetchall()
        assert rows == [("frameA:shared-uuid", "frameA"), ("frameB:shared-uuid", "frameB")]

        writer = _TargetWriter(kb)
        with pytest.raises(sqlite3.IntegrityError):
            writer.upsert(
                "osd_memories",
                "test-origin",
                "bad-mem",
                {"body": "missing timestamps", "created_at": None, "updated_at": None},
            )
    finally:
        kb.close()


# ---------------------------------------------------------------------------
# O12a P1-3 + P2s: chatgpt_plan_auth leeway, RFC 6749 refresh, pending expiry,
#                  atomic start, cancel before save
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_oauth(monkeypatch: pytest.MonkeyPatch):
    jwt = pytest.importorskip("jwt", minversion="2.15.1")
    rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    jwk.update(kid="k1", alg="RS256", use="sig")
    state = {"key": key, "jwk": jwk, "jwt": jwt, "refreshes": []}

    def make_access(iat: int, nbf: int, exp: int) -> str:
        return jwt.encode(
            {
                "iss": auth.ISSUER,
                "sub": "sub-1",
                "aud": auth.RESOURCE,
                "client_id": "oaiapp_test",
                "scope": " ".join(auth._SCOPES),
                "iat": iat,
                "nbf": nbf,
                "exp": exp,
            },
            key,
            algorithm="RS256",
            headers={"kid": "k1"},
        )

    def req(url: str, fields=None):
        if url == auth._JWKS:
            return {"keys": [jwk]}
        if url == auth._TOKEN:
            state["refreshes"].append(dict(fields or {}))
            now = int(time.time())
            return {
                "access_token": make_access(now, now, now + 3600),
                "expires_in": 3600,
                "token_type": "Bearer",
                # Omit refresh_token to verify RFC 6749 preservation!
            }
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(auth, "_request", req)
    state["make_access"] = make_access
    return state


def test_chatgpt_auth_leeway_and_immature_temporary(fake_oauth) -> None:
    verifier = auth._Verifier()
    now = int(time.time())
    # 10 seconds future clock skew must be accepted via leeway=60.
    tok_skew = fake_oauth["make_access"](now + 10, now + 10, now + 3600)
    claims = verifier.claims(tok_skew, auth.RESOURCE, access=True)
    assert claims["sub"] == "sub-1"

    # Far-future nbf must be flagged temporary so pending refresh token is not stranded.
    tok_future = fake_oauth["make_access"](now + 600, now + 600, now + 3600)
    with pytest.raises(auth.PlanAuthError) as exc_info:
        verifier.claims(tok_future, auth.RESOURCE, access=True)
    assert exc_info.value.temporary is True
    assert exc_info.value.code == "token_not_yet_valid"


def test_chatgpt_auth_refresh_preserves_rt_and_recovers_expired_pending(
    tmp_path: Path, fake_oauth
) -> None:
    root = tmp_path / "chatgpt-plan"
    root.mkdir(mode=0o700)
    now = int(time.time())
    old_access = fake_oauth["make_access"](now - 7200, now - 7200, now - 3600)
    record = {
        "version": 1,
        "host_id": "host-1",
        "issuer": auth.ISSUER,
        "client_id": "oaiapp_test",
        "subject": "sub-1",
        "email": "user@example.test",
        "id_token": "",
        "access_token": "",
        "refresh_token": "old-rt-value",
        "scopes": list(auth._SCOPES),
        "expires_at": now - 10,
        "refresh_after": 0,
        "refresh_expires_at": now + 86400,
        "pending": {
            "received_at": now - 3600,
            "response": {
                "access_token": old_access,
                "refresh_token": "pending-rt-value",
                "expires_in": 3600,
                "token_type": "Bearer",
            },
        },
    }
    auth._write(auth._record_path(root, "account-0123456789ab"), record)
    updated = auth._refresh(root, "account-0123456789ab", record)
    # Re-refreshed using the pending refresh token, and preserved it when omitted!
    assert fake_oauth["refreshes"][0]["refresh_token"] == "pending-rt-value"
    assert updated["refresh_token"] == "pending-rt-value"
    assert updated["scopes"] == sorted(auth._SCOPES)
    assert "pending" not in updated


def test_web_login_manager_concurrent_start_and_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if auth.os.name != "posix":
        pytest.skip("POSIX only")
    mgr = auth.WebLoginManager()
    monkeypatch.setattr(
        auth,
        "_prepare_login_context",
        lambda _d, account=None, add=False: ({"host_id": "h1", "generation": 1, "active": ""}, "", {}),
    )
    created_listeners: list[object] = []
    real_listener = auth._Listener

    class _TrackingListener(real_listener):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created_listeners.append(self)

    monkeypatch.setattr(auth, "_Listener", _TrackingListener)

    results = []
    barrier = threading.Barrier(2)

    def _start():
        barrier.wait(timeout=3)
        results.append(mgr.start(tmp_path, mode="loopback", timeout=15))

    t1 = threading.Thread(target=_start)
    t2 = threading.Thread(target=_start)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)
    mgr.cancel()
    assert len(results) == 2
    assert len(created_listeners) == 2
    for listener in created_listeners:
        assert listener.socket.fileno() == -1  # closed cleanly


def test_exchange_and_save_aborts_when_cancelled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if auth.os.name != "posix":
        pytest.skip("POSIX only")
    with auth._locked(tmp_path, create=True) as root:
        host = auth._host(root, create=True)
    monkeypatch.setattr(auth, "_Verifier", lambda: SimpleNamespace())
    monkeypatch.setattr(auth, "_request", lambda _u, _f=None: {"ok": True})
    monkeypatch.setattr(
        auth,
        "_authorization_record",
        lambda *_a, **_kw: {"client_id": "oaiapp_test", "host_id": host["host_id"]},
    )
    with pytest.raises(auth._AttemptCancelled):
        auth._exchange_and_save_attempt(
            tmp_path,
            host=host,
            selected="",
            previous={},
            client_id="oaiapp_test",
            code="c1",
            verifier_secret="v1",
            redirect_uri="http://127.0.0.1:1455/auth/callback",
            nonce="n1",
            should_abort=lambda: True,
        )
    assert not list((tmp_path / "chatgpt-plan").glob("account-*.key"))


# ---------------------------------------------------------------------------
# O12b P1-1: product_updates _require_idle
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("table", "status"),
    [
        ("frames", "processing"),
        ("compute_jobs", "staging"),
        ("compute_jobs", "submitted"),
        ("compute_jobs", "unknown"),
        ("repair_runs", "started"),
        ("review_runs", "started"),
    ],
)
def test_product_updates_require_idle_catches_all_live_states(
    tmp_path: Path, table: str, status: str
) -> None:
    with sqlite3.connect(tmp_path / "openai4s.db") as conn:
        conn.execute(f"CREATE TABLE {table}(status TEXT)")
        conn.execute(f"INSERT INTO {table} VALUES (?)", (status,))
    with pytest.raises(updates.UpdateError, match="work_in_progress"):
        updates._require_idle(tmp_path)


def test_product_updates_require_idle_uses_runner_when_provided(tmp_path: Path) -> None:
    with sqlite3.connect(tmp_path / "openai4s.db") as conn:
        conn.execute("CREATE TABLE frames(status TEXT)")
        conn.execute("INSERT INTO frames VALUES ('processing')")

    idle_runner = SimpleNamespace(running_frames=lambda: set())
    busy_runner = SimpleNamespace(running_frames=lambda: {"f1"})
    # Stale crashed frame row is ignored when live runner reports empty.
    updates._require_idle(tmp_path, runner=idle_runner)
    with pytest.raises(updates.UpdateError, match="work_in_progress"):
        updates._require_idle(tmp_path, runner=busy_runner)


# ---------------------------------------------------------------------------
# P2s: usage_stats rollback, repro_audit negation/min score, sample_size sparse
# ---------------------------------------------------------------------------


def test_usage_stats_rolls_back_on_failed_insert(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tracker = usage_stats.UsageTracker(tmp_path)
    try:
        real_conn = tracker._conn
        assert real_conn is not None
        # Add a trigger to fail one insert mid-statement after forcing transaction start.
        real_conn.execute(
            "CREATE TRIGGER fail_once BEFORE INSERT ON osd_usage_events "
            "WHEN NEW.session_id = 'boom' BEGIN SELECT RAISE(ABORT, 'simulated lock'); END"
        )
        real_conn.commit()
        with pytest.raises(sqlite3.IntegrityError, match="simulated lock"):
            tracker.record(
                session_id="boom", input_tokens=10, output_tokens=5, provider="openai", model="gpt-5"
            )
        assert real_conn.in_transaction is False
        ok = tracker.record(
            session_id="good", input_tokens=10, output_tokens=5, provider="openai", model="gpt-5"
        )
        assert ok["recorded"] is True
    finally:
        tracker.close()


def test_repro_audit_negation_and_minimum_ok_score() -> None:
    negated_py = '# cross-sectional study\nprint("This variable is NOT a causal driver")\n'
    res_py = repro_audit.audit_python_script(negated_py)
    assert [f for f in res_py["findings"] if f["code"] == "cross_sectional_causal_claim"] == []
    assert res_py["ok"] is True

    negated_r = '# cross-sectional study\nmessage("并非因果驱动因素")\n'
    res_r = repro_audit.audit_r_script(negated_r)
    assert [f for f in res_r["findings"] if f["code"] == "cross_sectional_causal_claim"] == []
    assert res_r["ok"] is True

    # Low score from many medium findings must set ok=False even with zero high findings.
    many_medium = "".join(f'p{i} = "/home/researcher/f{i}.csv"\n' for i in range(7))
    res_low = repro_audit.audit_python_script(many_medium)
    assert res_low["score"] == 0
    assert all(f["severity"] != "high" for f in res_low["findings"])
    assert res_low["ok"] is False


@pytest.mark.parametrize(
    ("p1", "p2", "expected_n", "expected_min_exp"),
    [
        (0.02, 0.98, 3, 1.5),
        (0.05, 0.95, 4, 2.0),
        (0.10, 0.70, 10, 4.0),
    ],
)
def test_sample_size_two_proportions_warns_on_sparse_designs(
    p1: float, p2: float, expected_n: int, expected_min_exp: float
) -> None:
    res = ss.sample_size_two_proportions(p1, p2)
    assert res["n_group1"] == expected_n
    assert res["sparse_design"] is True
    assert res["min_expected_count"] == pytest.approx(expected_min_exp, abs=0.01)
    assert res["warnings"]
    assert "exact_fisher" in res
    assert res["exact_fisher"]["n_group1"] >= expected_n
    text_en = ss.format_grant_justification(res, lang="en")
    text_zh = ss.format_grant_justification(res, lang="zh")
    assert "Fisher" in text_en
    assert "Fisher" in text_zh
