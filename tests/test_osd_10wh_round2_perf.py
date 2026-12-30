"""Equivalence and edge-case tests for Round 2 10x Hidden Wins optimizations."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s.kernel import worker as kernel_worker
from openai4s.server.artifacts import ArtifactManager
from openai4s.server.session_deletion import SessionDeletionService
from openai4s.server.session_domain import SessionDomainService
from openai4s.storage import blob_batch
from openai4s.storage.metadata import DERIVABLE_HOST_CALLS
from openai4s.storage.snapshots import WorkspaceCAS
from openai4s.store import Store


def _seed_project_and_frame(store: Store, name: str = "p1") -> tuple[str, str]:
    proj = store.create_project(name=name)
    rfid = store.new_frame(project_id=proj["project_id"], name="session")
    return proj["project_id"], rfid


def test_prov_path_index_handles_symlinks_mid_session_writes_and_scope(tmp_path: Path):
    store = Store(tmp_path / "store.db")
    try:
        p1, s1 = _seed_project_and_frame(store, "proj-a")
        p2, s2 = _seed_project_and_frame(store, "proj-b")
        ws1 = tmp_path / "ws1"
        ws2 = tmp_path / "ws2"
        real_dir = ws1 / "real"
        alias_dir = ws1 / "alias_dir"
        snaps = tmp_path / "snaps"
        for d in (real_dir, ws2, snaps):
            d.mkdir(parents=True, exist_ok=True)
        alias_dir.symlink_to(real_dir, target_is_directory=True)

        target_a = real_dir / "data_a.csv"
        target_b = real_dir / "data_b.csv"
        target_a.write_text("a\n", encoding="utf-8")
        target_b.write_text("b\n", encoding="utf-8")
        link_alias = ws1 / "different_name.csv"
        link_alias.symlink_to(target_a)

        snap_a1 = snaps / "snap_a1.csv"
        snap_a1.write_text("a1\n", encoding="utf-8")
        rec_a1 = store.save_artifact(
            filename="different_name.csv",
            path=str(link_alias),
            content_type="text/csv",
            size_bytes=2,
            checksum="chk-a1",
            frame_id=s1,
            root_frame_id=s1,
            project_id=p1,
            snapshot_path=str(snap_a1),
        )

        # Foreign session / project artifact with same physical path must stay invisible to s1
        foreign_file = ws2 / "secret.csv"
        foreign_file.write_text("secret\n", encoding="utf-8")
        store.save_artifact(
            filename="secret.csv",
            path=str(foreign_file),
            content_type="text/csv",
            size_bytes=7,
            checksum="chk-foreign",
            frame_id=s2,
            root_frame_id=s2,
            project_id=p2,
        )

        # Symlink leaf with a different basename resolves when opening the target path
        assert store.version_for_path(str(target_a), root_frame_id=s1, project_id=p1) == rec_a1["version_id"]
        # Directory symlink alias also resolves
        assert store.version_for_path(str(alias_dir / "data_a.csv"), root_frame_id=s1, project_id=p1) == rec_a1["version_id"]
        # Frozen snapshot resolves directly
        assert store.version_for_path(str(snap_a1), root_frame_id=s1, project_id=p1) == rec_a1["version_id"]
        # Untracked and foreign paths return None
        assert store.version_for_path(str(target_b), root_frame_id=s1, project_id=p1) is None
        assert store.version_for_path(str(foreign_file), root_frame_id=s1, project_id=p1) is None

        # Mid-session write (v2) invalidates cache immediately
        snap_a2 = snaps / "snap_a2.csv"
        snap_a2.write_text("a2\n", encoding="utf-8")
        rec_a2 = store.save_artifact(
            filename="different_name.csv",
            path=str(link_alias),
            content_type="text/csv",
            size_bytes=2,
            checksum="chk-a2",
            frame_id=s1,
            root_frame_id=s1,
            project_id=p1,
            artifact_id=rec_a1["artifact_id"],
            snapshot_path=str(snap_a2),
        )
        assert store.version_for_path(str(target_a), root_frame_id=s1, project_id=p1) == rec_a2["version_id"]
        # Older snapshot still resolves to v1, not v2
        assert store.version_for_path(str(snap_a1), root_frame_id=s1, project_id=p1) == rec_a1["version_id"]

        # Retargeting symlink mid-session switches resolution to target_b immediately
        link_alias.unlink()
        link_alias.symlink_to(target_b)
        assert store.version_for_path(str(target_a), root_frame_id=s1, project_id=p1) is None
        assert store.version_for_path(str(target_b), root_frame_id=s1, project_id=p1) == rec_a2["version_id"]

        # Missing file recorded at exact path still resolves by exact path
        missing_path = ws1 / "vanished.csv"
        rec_missing = store.save_artifact(
            filename="vanished.csv",
            path=str(missing_path),
            content_type="text/csv",
            size_bytes=1,
            checksum="chk-missing",
            frame_id=s1,
            root_frame_id=s1,
            project_id=p1,
        )
        assert store.version_for_path(str(missing_path), root_frame_id=s1, project_id=p1) == rec_missing["version_id"]
    finally:
        store.close()


def test_prov_resolve_path_is_derivable_and_worker_uses_raw_open(tmp_path: Path):
    assert "prov_resolve_path" in DERIVABLE_HOST_CALLS
    assert kernel_worker._RAW_OPEN is open
    store = Store(tmp_path / "store.db")
    try:
        _, rfid = _seed_project_and_frame(store)
        store.log_host_call(
            method="prov_resolve_path",
            args=["/tmp/example.csv"],
            ok=True,
            frame_id=rfid,
            result=None,
        )
        store.log_host_call(
            method="prov_record",
            args=["v1"],
            ok=True,
            frame_id=rfid,
            result={"ok": True},
        )
        rows = store._conn.execute("SELECT method FROM host_call_log").fetchall()
        methods = [r["method"] for r in rows]
        assert "prov_resolve_path" not in methods
        assert "prov_record" in methods
    finally:
        store.close()


def test_checkpoint_state_and_protect_latest_match_exact_semantics(tmp_path: Path):
    store = Store(tmp_path / "store.db")
    try:
        pid, rfid = _seed_project_and_frame(store)
        ws = tmp_path / "ws"
        sub = ws / "nested"
        outside = tmp_path / "outside"
        snaps = tmp_path / "snaps"
        for d in (sub, outside, snaps):
            d.mkdir(parents=True, exist_ok=True)
        sym_dir = ws / "sym_out"
        sym_dir.symlink_to(sub, target_is_directory=True)

        f_normal = sub / "table.csv"
        f_normal.write_text("x\n", encoding="utf-8")
        f_sym_leaf = ws / "link_table.csv"
        f_sym_leaf.symlink_to(f_normal)
        f_outside = outside / "ext.csv"
        f_outside.write_text("o\n", encoding="utf-8")
        f_unprotected = ws / "legacy_unprotected.txt"
        f_unprotected.write_text("legacy\n", encoding="utf-8")
        snap_done = snaps / "done.csv"
        snap_done.write_text("x\n", encoding="utf-8")

        store.save_artifact(
            filename="table.csv",
            path=str(sym_dir / "table.csv"),
            content_type="text/csv",
            size_bytes=2,
            checksum="chk-normal",
            frame_id=rfid,
            root_frame_id=rfid,
            project_id=pid,
            snapshot_path=str(snap_done),
        )
        store.save_artifact(
            filename="ext.csv",
            path=str(f_outside),
            content_type="text/csv",
            size_bytes=2,
            checksum="chk-outside",
            frame_id=rfid,
            root_frame_id=rfid,
            project_id=pid,
            snapshot_path=str(snap_done),
        )
        legacy_checksum = hashlib.sha256(f_unprotected.read_bytes()).hexdigest()
        rec_unprot = store.save_artifact(
            filename="legacy_unprotected.txt",
            path=str(f_unprotected),
            content_type="text/plain",
            size_bytes=7,
            checksum=legacy_checksum,
            frame_id=rfid,
            root_frame_id=rfid,
            project_id=pid,
            snapshot_path=None,
        )

        branch_id = store.ensure_active_session_branch(rfid)
        domain = SessionDomainService(
            store, data_dir=tmp_path / "data", workspace=lambda _r, _b=None: ws
        )
        state = domain._checkpoint_state(rfid, branch_id=branch_id)
        hashes = state["recovery_recipe"]["artifact_hashes"]
        assert hashes["nested/table.csv"] == "chk-normal"
        assert hashes["ext.csv"] == "chk-outside"
        assert hashes["legacy_unprotected.txt"] == legacy_checksum

        # protect_latest backfills ONLY the unprotected legacy version
        mgr = ArtifactManager(
            data_dir=tmp_path / "data",
            store=store,
            workspace_for=lambda _r: ws,
            broadcast=lambda _r, _e: None,
            guess_content_type=lambda _n: "text/plain",
            checksum=lambda p: hashlib.sha256(p.read_bytes()).hexdigest(),
        )
        sess = SimpleNamespace(root_frame_id=rfid, project_id=pid, workspace=ws)
        assert len(store.unprotected_latest_versions(rfid)) == 1
        mgr.protect_latest(sess)
        assert store.unprotected_latest_versions(rfid) == []
        meta = store.version_meta(rec_unprot["version_id"])
        assert meta and meta["snapshot_path"] and Path(meta["snapshot_path"]).is_file()
    finally:
        store.close()


def test_delete_artifact_respects_symlink_alias_and_retained_identities(tmp_path: Path):
    store = Store(tmp_path / "store.db")
    try:
        pid, rfid = _seed_project_and_frame(store)
        ws = tmp_path / "ws"
        ws.mkdir()
        real_file = ws / "shared_target.csv"
        real_file.write_text("data\n", encoding="utf-8")
        alias_link = ws / "alias_other_name.csv"
        alias_link.symlink_to(real_file)
        exclusive_file = ws / "exclusive.csv"
        exclusive_file.write_text("only\n", encoding="utf-8")

        rec_deleted = store.save_artifact(
            filename="shared_target.csv",
            path=str(real_file),
            content_type="text/csv",
            size_bytes=5,
            checksum="c1",
            frame_id=rfid,
            root_frame_id=rfid,
            project_id=pid,
        )
        # Surviving artifact points to the SAME physical file via a symlink with a different basename
        store.save_artifact(
            filename="alias_other_name.csv",
            path=str(alias_link),
            content_type="text/csv",
            size_bytes=5,
            checksum="c1",
            frame_id=rfid,
            root_frame_id=rfid,
            project_id=pid,
        )
        rec_excl = store.save_artifact(
            filename="exclusive.csv",
            path=str(exclusive_file),
            content_type="text/csv",
            size_bytes=5,
            checksum="c2",
            frame_id=rfid,
            root_frame_id=rfid,
            project_id=pid,
        )

        # Shared physical file must NOT be reported stale
        assert store.delete_artifact(rec_deleted["artifact_id"]) == []
        # Exclusive file MUST be reported stale
        assert store.delete_artifact(rec_excl["artifact_id"]) == [str(exclusive_file)]

        # _retained_path_identities handles regular, symlink, and missing paths identically
        missing = ws / "nope.csv"
        resolved, ids = SessionDeletionService._retained_path_identities(
            [str(real_file), str(alias_link), str(missing)]
        )
        assert os.path.normcase(str(real_file.resolve())) in resolved
        assert os.path.normcase(str(missing.resolve(strict=False))) in resolved
        st = real_file.stat()
        assert (int(st.st_dev), int(st.st_ino)) in ids
    finally:
        store.close()


def test_restore_grouped_sync_handles_batches_swaps_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cas = WorkspaceCAS(tmp_path / "cas")
    src = tmp_path / "src"
    src.mkdir()
    # 140 files crosses RestoreBatch.MAX_FILES (64) more than twice
    for i in range(140):
        p = src / f"g_{i % 5}" / f"file_{i:03d}.txt"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"content-{i}\n", encoding="utf-8")
        if i % 10 == 0:
            p.chmod(0o755)
    tree_id = cas.capture(src)["tree_id"]

    # Normal grouped restore + dir-to-file swap at one destination
    dst = tmp_path / "dst"
    (dst / "g_0" / "file_000.txt").mkdir(parents=True, exist_ok=True)
    res = cas.restore(tree_id, dst)
    assert res["applied"] is True
    for i in range(140):
        p = dst / f"g_{i % 5}" / f"file_{i:03d}.txt"
        assert p.read_text(encoding="utf-8") == f"content-{i}\n"
        if i % 10 == 0:
            assert (p.stat().st_mode & 0o777) == 0o755
    # Zero leftover temp files
    assert not list(dst.rglob(".*.*"))

    # Inject BlobBatchFailed mid-batch and verify fallback restores 100% cleanly
    dst_fallback = tmp_path / "dst_fallback"
    dst_fallback.mkdir()
    orig_add = blob_batch.RestoreBatch.add
    calls = {"n": 0}

    def flaky_add(self, destination, data, *, mode):
        calls["n"] += 1
        if calls["n"] == 70:
            raise blob_batch.BlobBatchFailed("simulated fd exhaustion")
        return orig_add(self, destination, data, mode=mode)

    monkeypatch.setattr(blob_batch.RestoreBatch, "add", flaky_add)
    res2 = cas.restore(tree_id, dst_fallback)
    assert res2["applied"] is True
    for i in range(140):
        p = dst_fallback / f"g_{i % 5}" / f"file_{i:03d}.txt"
        assert p.read_text(encoding="utf-8") == f"content-{i}\n"
    assert not list(dst_fallback.rglob(".*.*"))


def test_pinned_read_opener_hostile_tree_and_lru_fd_cleanup(tmp_path: Path):
    from openai4s.host.files import UnsafeWorkspaceCandidate, WorkspaceFileService
    from openai4s.tools.content_search import ContentSearchTool
    from openai4s.tools.glob_files import GlobFilesTool

    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE_SECRET\n", encoding="utf-8")

    # Ordinary files across 40 directories (> _PINNED_DIR_CACHE_MAX=32)
    for d in range(40):
        sub = ws / f"d_{d:02d}"
        sub.mkdir()
        (sub / "ok.txt").write_text(f"hello-{d}\n", encoding="utf-8")

    # Hostile entries: .env, .ssh alias, hardlink, symlinked dir
    (ws / ".env").write_text("API_KEY=SECRET_ENV\n", encoding="utf-8")
    (ws / ".ssh").mkdir()
    (ws / ".ssh" / "id_rsa").write_text("SECRET_KEY\n", encoding="utf-8")
    (ws / "hardlink.txt").hardlink_to(ws / "d_00" / "ok.txt")
    (ws / "sym_dir").symlink_to(ws / "d_01", target_is_directory=True)

    svc = WorkspaceFileService(data_dir=tmp_path, frame_id=lambda: "f1", workspace=lambda: ws)
    g = GlobFilesTool().execute(svc, {"pattern": "**/*"})
    assert "error" not in g
    assert ".env" not in g["matches"]
    assert ".ssh/id_rsa" not in g["matches"]
    assert "hardlink.txt" not in g["matches"]
    assert "sym_dir/ok.txt" not in g["matches"]
    assert "d_00/ok.txt" not in g["matches"]  # st_nlink == 2 due to hardlink
    assert "d_39/ok.txt" in g["matches"]

    c = ContentSearchTool().execute(svc, {"pattern": "SECRET|hello-39"})
    assert "error" not in c
    assert [h["file"] for h in c["matches"]] == ["d_39/ok.txt"]

    # Out-of-workspace symlink still produces ValueError (exact parity with slow path)
    (ws / "escape.txt").symlink_to(outside)
    opener = svc.verified_read_opener()
    try:
        with pytest.raises(ValueError, match="escapes the workspace"):
            opener(ws / "escape.txt")
        with pytest.raises(UnsafeWorkspaceCandidate, match="secret"):
            opener(ws / ".env")
    finally:
        opener.close()
    assert len(opener._cache) == 0

