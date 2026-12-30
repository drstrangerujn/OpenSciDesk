"""Regression tests for the 2026-12-29 Wave 1 backend P1 audit fixes."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

from openai4s.bash_capability import CAPABILITY_VERSION
from openai4s.config import Config
from openai4s.kernel.manager import Kernel
from openai4s.sdk.bash import BashExecutor
from openai4s.security import biosecurity, sandbox
from openai4s.share import protocol as share_proto
from openai4s.share.tunnel import TunnelClient
from openai4s.storage.checkpoint_state import CheckpointStateRepository
from openai4s.store import Store
from openai4s.tools.registry import _render_result_body
from openscidesk.compute.ssh_setup import _install_command
from openscidesk.connectors.pubmed_pmc import _resolve_pmcid
from openscidesk.connectors.unified_search import UnifiedScienceConnector
from openscidesk.migration.operon_importer import _link_or_copy_blob


def test_operon_importer_copies_and_blocks_traversal(tmp_path: Path):
    blobs = tmp_path / "blobs"
    blobs.mkdir()
    src = blobs / "data.csv"
    src.write_text("original", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("outside-secret", encoding="utf-8")
    dest_dir = tmp_path / "snaps"

    snap, missing, _size, _sha = _link_or_copy_blob(
        "data.csv", blobs, dest_dir, "v1", None, 8
    )
    assert missing == 0 and snap is not None
    # Copying must NOT share the inode with the source archive.
    assert Path(snap).stat().st_ino != src.stat().st_ino
    Path(snap).write_text("mutated", encoding="utf-8")
    assert src.read_text(encoding="utf-8") == "original"

    # Relative path traversal and absolute escape outside blobs dir are refused.
    for bad in ("../secret.txt", str(outside)):
        out, miss, _, _ = _link_or_copy_blob(bad, blobs, dest_dir, "v2", None, 0)
        assert out is None and miss == 1


def test_pubmed_resolve_pmcid_ignores_reference_list():
    xml = (
        "<PubmedArticleSet><PubmedArticle>"
        "<MedlineCitation><PMID>111</PMID></MedlineCitation>"
        "<PubmedData>"
        "<ArticleIdList><ArticleId IdType='pubmed'>111</ArticleId></ArticleIdList>"
        "<ReferenceList><Reference><ArticleIdList>"
        "<ArticleId IdType='pmc'>PMC9999999</ArticleId>"
        "</ArticleIdList></Reference></ReferenceList>"
        "</PubmedData>"
        "</PubmedArticle></PubmedArticleSet>"
    )

    class _Resp:
        status = 200
        headers: dict[str, str] = {}
        text = xml

    assert _resolve_pmcid("111", lambda *_a, **_kw: _Resp(), 5.0) == "111"


def test_unified_search_rejects_non_numeric_pmid():
    called = []

    def _boom(*_a, **_kw):
        called.append(True)
        raise AssertionError("network must not be called for non-numeric PMID")

    res = UnifiedScienceConnector(transport=_boom).verify_citation("pmid", "cancer biology")
    assert res["exists"] is False and res["verified"] is False
    assert res.get("error") == "invalid_pmid"
    assert called == []


def test_ssh_setup_install_command_appends_missing_newline(tmp_path: Path):
    fake_home = tmp_path / "home"
    ssh_dir = fake_home / ".ssh"
    ssh_dir.mkdir(parents=True)
    ak = ssh_dir / "authorized_keys"
    ak.write_text("ssh-ed25519 AAAOLD old-key", encoding="utf-8")  # no trailing newline
    new_key = "ssh-ed25519 AAANEW new-key"
    cmd = _install_command(new_key)
    env = {**os.environ, "HOME": str(fake_home)}
    res = subprocess.run(["sh", "-c", cmd], env=env, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    lines = ak.read_text(encoding="utf-8").splitlines()
    assert lines == ["ssh-ed25519 AAAOLD old-key", new_key]


def test_checkpoint_revert_preserves_shared_and_other_session_memories(tmp_path: Path):
    store = Store(tmp_path / "openai4s.db")
    try:
        store.create_project(name="P", project_id="proj")
        sess_a = store.new_frame(project_id="proj", kind="turn", status="ready")
        sess_b = store.new_frame(project_id="proj", kind="turn", status="ready")
        shared_before = store.add_memory(project_id="proj", content="shared before")
        a_before = store.add_memory(
            project_id="proj", content="session A before", root_frame_id=sess_a
        )
        cp = store.create_session_checkpoint(
            root_frame_id=sess_a,
            branch_id=sess_a,
            reason="cp",
            workspace_tree_id="a" * 64,
            capability_state={"version": 1, "states": []},
            permission_state={"conversation": []},
        )
        repo = CheckpointStateRepository(
            store._conn, store._lock, clock_ms=lambda: int(time.time() * 1000)
        )
        repo.capture_checkpoint(
            checkpoint_id=cp["checkpoint_id"], root_frame_id=sess_a, branch_id=sess_a
        )

        shared_after = store.add_memory(project_id="proj", content="shared added in Settings")
        b_after = store.add_memory(
            project_id="proj", content="session B memory", root_frame_id=sess_b
        )
        store.add_memory(project_id="proj", content="session A later", root_frame_id=sess_a)

        repo.restore_checkpoint(
            checkpoint_id=cp["checkpoint_id"], root_frame_id=sess_a, project_id="proj"
        )
        contents = {row["content"] for row in store.list_memories(project_id="proj")}
        assert shared_before["content"] in contents
        assert shared_after["content"] in contents
        assert b_after["content"] in contents
        assert a_before["content"] in contents
        assert "session A later" not in contents
    finally:
        store.close()


def test_sdk_bash_handles_non_utf8_bytes_without_dropping_stdout(tmp_path: Path):
    audit_calls = []

    def _auth(method, args):
        if method == "authorize_bash":
            spec = args[0]
            now_ms = int(time.time() * 1000)
            return {
                "version": CAPABILITY_VERSION,
                "token": "t" * 32,
                "command_sha256": spec["command_sha256"],
                "cwd": spec["cwd"],
                "workspace": str(tmp_path.resolve()),
                "allowed_root": str(tmp_path.resolve()),
                "generation": spec["generation"],
                "challenge": spec["challenge"],
                "issued_at_ms": now_ms,
                "expires_at_ms": now_ms + 60_000,
            }
        if method == "consume_bash_authorization":
            return {"ok": True}
        if method == "record_bash_result":
            audit_calls.append(args[0])
            return {"ok": True}
        return {"ok": True}

    bash = BashExecutor(host_call=_auth, generation="test-gen")
    res = bash.run(
        f"{sys.executable} -c \"import sys; sys.stdout.buffer.write(b'ok\\xffafter\\n')\"",
        workdir=str(tmp_path),
    )
    assert res["exit_code"] == 0
    assert "ok" in res["stdout"] and "after" in res["stdout"]
    assert audit_calls


def test_biosecurity_keeps_current_code_at_tail_of_long_history():
    history = [{"role": "assistant", "content": "x" * 15000}]
    user_text, actions = biosecurity.gather_trajectory(history, "MARKER_CODE()")
    assert "MARKER_CODE()" in actions
    assert "MARKER_CODE()" in actions[-12000:]
    assert user_text == ""


def test_render_result_body_surfaces_truncation_metadata():
    rendered = _render_result_body(
        {"content": "partial data", "truncated": True, "total_lines": 500, "dropped": 120}
    )
    assert "truncated=true" in rendered
    assert "total_lines=500" in rendered
    assert "dropped=120" in rendered


def test_bwrap_hides_run_sockets_on_linux(tmp_path: Path, monkeypatch):
    bwrap = sandbox.shutil.which("bwrap")
    if sys.platform != "linux" or not bwrap:
        return
    monkeypatch.setattr(sandbox.wsl, "is_wsl", lambda: False)
    ws = tmp_path / "ws"
    ws.mkdir()
    td = tmp_path / "tmp"
    td.mkdir()
    cmd = sandbox.wrap_bwrap_command(
        ["/bin/true"], executable=bwrap, workspace=ws, temp_dir=td
    )
    assert "--tmpfs" in cmd
    idx = cmd.index("/run")
    assert cmd[idx - 1] == "--tmpfs"


def test_kernel_demux_survives_lingering_background_thread(tmp_path: Path):
    from openai4s.host_dispatch import HostDispatcher

    ws = tmp_path / "ws"
    ws.mkdir()
    store = Store(tmp_path / "openai4s.db")
    try:
        store.create_project(name="K", project_id="default")
        fid = store.new_frame(project_id="default", kind="turn", status="ready")
        cfg = Config(host="127.0.0.1", port=0, data_dir=tmp_path)
        disp = HostDispatcher(cfg=cfg, frame_id=fid, workspace=ws)
        with Kernel(dispatcher=disp, cwd=str(ws)) as kernel:
            seed = (
                "import threading, time\n"
                "def bg():\n"
                "    for _ in range(15):\n"
                "        time.sleep(0.01)\n"
                "        try:\n"
                "            host.get_frame_info()\n"
                "        except Exception:\n"
                "            pass\n"
                "threading.Thread(target=bg, daemon=True).start()\n"
                "print('seeded')\n"
            )
            r0 = kernel.execute(seed, cell_id="seed")
            assert not r0.get("error"), r0
            for i in range(25):
                r = kernel.execute(f"print({i})", cell_id=f"c-{i}")
                assert not r.get("error"), r
                assert r["stdout"].strip() == str(i)
    finally:
        store.close()


def test_tunnel_dispatch_registers_pending_before_early_cancel():
    client = TunnelClient("wss://example.invalid", "tok", lambda _r: {"status": 200, "headers": {}, "body": b""})
    started = threading.Event()

    class _SlowPool:
        def submit(self, fn, msg, req):
            # Cancel arrives before the pool thread runs `_serve`.
            client._cancel(7)
            assert req.cancelled.is_set()
            started.set()

    client._pool = _SlowPool()  # type: ignore[assignment]
    client._dispatch({"type": share_proto.HTTP_REQUEST, "id": 7, "method": "GET", "path": "/"})
    assert started.is_set()
