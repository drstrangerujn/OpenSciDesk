"""Regression tests for OpenSciDesk v0.6.3 storage, session package, and share fixes."""

from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
import time
import zipfile
from pathlib import Path

import pytest

from openai4s.config import Config
from openai4s.server import session_package as sp
from openai4s.server.artifacts import (
    ArtifactManager,
    ArtifactOperationError,
    PromotionTarget,
)
from openai4s.server.session_domain import SessionDomainService
from openai4s.server.session_package import SessionPackageError, SessionPackageService
from openai4s.server.share_projection import ShareProjectionBuilder
from openai4s.storage import delegation as dg
from openai4s.storage.artifacts import ArtifactNameConflictError
from openai4s.storage.settings import SettingsRepository
from openai4s.store import Store


def _ws_factory(tmp_path: Path):
    base = tmp_path / "workspaces"

    def workspace(root_frame_id: str, branch_id: str) -> Path:
        path = base / root_frame_id / branch_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    return workspace


def _unpack_zip(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


# --------------------------------------------------------------------------- #
# O3a P1-1 & O4b P1-1 & O4b P2-2: idempotent redacted/escaped JSON secret gate
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text",
    [
        "API_KEY=abcd1234",
        "password: hunter22xyz please",
        "secret: none",
        "cfg = dict(token=get())",
        'db = connect(password="x")',
        "max_tokens = 4096\ny = 2",
        "tokens = text.split()\nprint(tokens)",
        "password = None\nprint(1)",
        'api_key = os.environ["K"]\nprint(1)',
        'api_key: str = ""',
        "The secret: a well-kept one",
        'password = "a\\"b c"',
    ],
)
def test_safe_text_is_idempotent(text: str) -> None:
    once = sp._safe_text(text)
    twice = sp._safe_text(once)
    assert twice == once


def test_export_import_and_share_accept_redacted_and_ordinary_json_text(tmp_path: Path):
    store = Store(tmp_path / "s.db")
    try:
        ws_fn = _ws_factory(tmp_path)
        domain = SessionDomainService(store, data_dir=tmp_path, workspace=ws_fn)
        project = store.create_project(name="Redaction roundtrip")
        root = store.new_frame(
            project_id=project["project_id"], kind="turn", status="done"
        )
        store.ensure_session_branch(root_frame_id=root, branch_id=root)
        ws = ws_fn(root, root)
        (ws / "notes.txt").write_text("ok\n", encoding="utf-8")
        samples = [
            "API_KEY=abcd1234",
            "password: hunter22xyz please",
            "secret: none",
            "The secret: a well-kept one",
            'password = "a\\"b c"',
        ]
        for msg in samples:
            store.add_message(
                root_frame_id=root,
                branch_id=root,
                frame_id=root,
                role="user",
                content=msg,
            )
        for idx, code in enumerate(
            [
                "cfg = dict(token=get())",
                'db = connect(password="x")',
                "max_tokens = 4096\ny = 2",
                "tokens = text.split()\nprint(tokens)",
                "password = None\nprint(1)",
                'api_key = os.environ["K"]\nprint(1)',
                'api_key: str = ""',
            ],
            start=1,
        ):
            store.log_cell(
                frame_id=root,
                root_frame_id=root,
                project_id=project["project_id"],
                code=code,
                result={"id": f"c-{idx}", "stdout": "API_KEY=...\n", "stderr": ""},
                cell_index=idx,
                state_revision=idx,
                visibility="scientific",
            )
        pkg_service = SessionPackageService(
            store, data_dir=tmp_path, workspace=ws_fn, cas=domain.cas
        )
        exported = pkg_service.export(root)
        assert exported["size_bytes"] > 0
        imported = pkg_service.import_bytes(exported["data"])
        assert imported["root_frame_id"] != root

        builder = ShareProjectionBuilder(
            store, data_dir=tmp_path, workspace=ws_fn, cas=domain.cas
        )
        projection = builder.build(root, root)
        bundle = builder.serialize_package(projection)
        view = builder.serialize_view(projection)
        assert bundle["size_bytes"] > 0
        assert json.loads(view)["projection_id"] == projection.projection_id
    finally:
        store.close()


def test_json_escaped_known_secret_still_fails_closed(tmp_path: Path):
    escaped_secret = 'pa"ss\\word99'
    store = Store(tmp_path / "s.db")
    try:
        ws_fn = _ws_factory(tmp_path)
        domain = SessionDomainService(store, data_dir=tmp_path, workspace=ws_fn)
        project = store.create_project(name="Escaped secret")
        root = store.new_frame(
            project_id=project["project_id"], kind="turn", status="done"
        )
        store.ensure_session_branch(root_frame_id=root, branch_id=root)
        store.add_message(
            root_frame_id=root,
            branch_id=root,
            frame_id=root,
            role="user",
            content=f"leaked {escaped_secret} here",
        )
        builder = ShareProjectionBuilder(
            store,
            data_dir=tmp_path,
            workspace=ws_fn,
            cas=domain.cas,
            extra_secret_values=lambda: (escaped_secret,),
        )
        proj = builder.build(root, root)
        with pytest.raises(SessionPackageError):
            builder.serialize_package(proj)
        with pytest.raises(SessionPackageError):
            builder.serialize_view(proj)
        assert (
            sp._json_escaped_secret_variants(escaped_secret.encode("utf-8"))[1]
            in json.dumps({"x": escaped_secret}).encode("utf-8")
        )
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# O3a P1-2 & O4b P2-8: linear-time secret scanners & search_frames ReDoS guard
# --------------------------------------------------------------------------- #


def test_secret_scanners_stay_linear_on_adversarial_inputs() -> None:
    privkey_payload = ("-----BEGIN " + "PRIVATE KEY-----") * 4400  # ~120 KB
    t0 = time.perf_counter()
    assert sp._safe_text(privkey_payload) == privkey_payload
    assert time.perf_counter() - t0 < 0.25

    token_payload = "token" * 16000  # 80 KB
    t0 = time.perf_counter()
    assert sp._safe_text(token_payload) == token_payload
    assert time.perf_counter() - t0 < 0.25

    delegation_payload = "KEY" * 14000  # ~42 KB
    t0 = time.perf_counter()
    out = dg._text(delegation_payload, 1200)
    assert out is not None and out.endswith("...[host truncated]")
    assert time.perf_counter() - t0 < 0.25


def test_search_frames_rejects_redos_patterns_quickly(tmp_path: Path) -> None:
    store = Store(tmp_path / "s.db")
    try:
        frame = store.new_frame(project_id="default", kind="turn", status="done")
        store.log_cell(
            frame_id=frame,
            root_frame_id=frame,
            project_id="default",
            code="x = '" + ("a" * 30) + "!'",
            result={"id": "cell-r", "stdout": "PROTEIN alpha", "stderr": ""},
            cell_index=1,
            state_revision=1,
        )
        for bad in ("(a+)+$", "(a|aa)+$", "a" * 600):
            t0 = time.perf_counter()
            with pytest.raises(re.error):
                store.search_frames(bad, project_id="default", limit=5)
            assert time.perf_counter() - t0 < 0.1
        hits = store.search_frames("PROTEIN|DNA", project_id="default", limit=5)
        assert [row["frame_id"] for row in hits] == [frame]
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# O3a P2-1: missing credential shapes, env names, and secret paths
# --------------------------------------------------------------------------- #


def test_additional_credential_shapes_env_names_and_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shapes = [
        "AKIA" + "IOSFODNN7EXAMPLE",
        "glpat-" + "1234567890abcdef",
        "AIzaSy" + "DummyKey1234567890",
        "ghs_" + "1234567890abcdef",
        "npm_" + "1234567890abcdef",
        "machine example.com login alice password supersecret",
        '{"aws_secret_access_key": "' + 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"}',
    ]
    for sample in shapes:
        redacted = sp._safe_text(sample)
        assert redacted != sample, f"not redacted: {sample!r}"
        assert sp._safe_text(redacted) == redacted, f"not idempotent: {redacted!r}"

    for path in (".netrc", ".git-credentials", "home/.netrc"):
        assert sp._is_secret_path(path), f"path not blocked: {path!r}"

    monkeypatch.setenv("GITHUB_TOKEN", "gh_env_value_998877")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws_env_secret_112233")
    store = Store(tmp_path / "s.db")
    try:
        known = sp.known_secret_bytes(store)
        assert b"gh_env_value_998877" in known
        assert b"aws_env_secret_112233" in known
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# O3a P2-2: committed upload journal quarantines altered superseded backup
# --------------------------------------------------------------------------- #


def test_committed_upload_journal_quarantines_altered_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path / "s.db")
    try:
        ws_fn = _ws_factory(tmp_path)
        manager = ArtifactManager(
            data_dir=tmp_path,
            store=store,
            workspace_for=lambda fid: ws_fn(fid, fid),
            broadcast=lambda _fid, _ev: None,
            guess_content_type=lambda n: (
                "text/csv" if n.endswith(".csv") else "text/plain"
            ),
            checksum=lambda p: hashlib.sha256(p.read_bytes()).hexdigest(),
        )
        frame = store.new_frame(project_id="default", kind="turn", status="ready")
        first = manager.upload(
            {
                "frame_id": frame,
                "filename": "data.tsv",
                "content_text": "old\n",
            }
        )
        real_unlink = Path.unlink

        def leave_journal(self: Path, *args, **kwargs):
            if self.name.startswith(".upload-v-") and self.name.endswith(".json"):
                raise OSError("simulated leftover journal")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", leave_journal)
        second = manager.upload(
            {
                "frame_id": frame,
                "artifact_id": first["artifact_id"],
                "filename": "data.tsv",
                "content_text": "new\n",
            }
        )
        monkeypatch.undo()

        versions_dir = manager.versions_dir()
        journals = list(versions_dir.glob(".upload-v-*.json"))
        assert len(journals) == 1
        journal_data = json.loads(journals[0].read_text(encoding="utf-8"))
        # Simulate a background writer modifying the superseded backup file.
        backup = Path(journal_data["backup"])
        backup.write_bytes(b"modified-by-stale-fd\n")

        # Constructing a fresh ArtifactManager (startup) must succeed.
        reopened = ArtifactManager(
            data_dir=tmp_path,
            store=store,
            workspace_for=lambda fid: ws_fn(fid, fid),
            broadcast=lambda _fid, _ev: None,
            guess_content_type=lambda n: (
                "text/csv" if n.endswith(".csv") else "text/plain"
            ),
            checksum=lambda p: hashlib.sha256(p.read_bytes()).hexdigest(),
        )
        assert reopened.store.get_artifact(first["artifact_id"])[
            "latest_version_id"
        ] == store.get_artifact(second["artifact_id"])["latest_version_id"]
        assert not list(versions_dir.glob(".upload-v-*.json"))
        quarantined = list(backup.parent.glob(f"{backup.name}.quarantined-*"))
        assert len(quarantined) == 1
        assert quarantined[0].read_bytes() == b"modified-by-stale-fd\n"
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# O3a P2-3 & O4b P2-3: rename collision returns 409
# --------------------------------------------------------------------------- #


def test_artifact_rename_collision_raises_conflict_409(tmp_path: Path) -> None:
    store = Store(tmp_path / "s.db")
    try:
        ws_fn = _ws_factory(tmp_path)
        manager = ArtifactManager(
            data_dir=tmp_path,
            store=store,
            workspace_for=lambda fid: ws_fn(fid, fid),
            broadcast=lambda _fid, _ev: None,
            guess_content_type=lambda n: (
                "text/csv" if n.endswith(".csv") else "text/plain"
            ),
            checksum=lambda p: hashlib.sha256(p.read_bytes()).hexdigest(),
        )
        frame = store.new_frame(project_id="default", kind="turn", status="ready")
        other_frame = store.new_frame(project_id="default", kind="turn", status="ready")
        a = manager.upload(
            {"frame_id": frame, "filename": "a.csv", "content_text": "1\n"}
        )
        manager.upload(
            {"frame_id": frame, "filename": "b.csv", "content_text": "2\n"}
        )
        manager.upload(
            {"frame_id": other_frame, "filename": "c.csv", "content_text": "3\n"}
        )

        with pytest.raises(ArtifactNameConflictError):
            store.rename_artifact(a["artifact_id"], "b.csv")

        with pytest.raises(ArtifactOperationError) as exc_info:
            manager.rename(a["artifact_id"], "b.csv")
        assert exc_info.value.code == 409

        # Self-rename and non-colliding rename in same scope still succeed.
        assert manager.rename(a["artifact_id"], "a.csv")["ok"] is True
        assert manager.rename(a["artifact_id"], "c.csv")["ok"] is True
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# O3a P2-4: freeze-first capture and checksum-verified write_version_snapshot
# --------------------------------------------------------------------------- #


def test_register_file_freezes_before_record_and_rejects_mismatched_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path / "s.db")
    try:
        ws_fn = _ws_factory(tmp_path)
        manager = ArtifactManager(
            data_dir=tmp_path,
            store=store,
            workspace_for=lambda fid: ws_fn(fid, fid),
            broadcast=lambda _fid, _ev: None,
            guess_content_type=lambda n: (
                "text/csv" if n.endswith(".csv") else "text/plain"
            ),
            checksum=lambda p: hashlib.sha256(p.read_bytes()).hexdigest(),
            trusted_delivery=False,
        )
        frame = store.new_frame(project_id="default", kind="turn", status="ready")
        ws = ws_fn(frame, frame)
        target = ws / "out.csv"
        target.write_bytes(b"original-bytes\n")
        session = PromotionTarget(
            root_frame_id=frame, project_id="default", workspace=ws
        )

        seen_snapshot_paths: list[str] = []
        orig_record = store.record_cell_artifact

        def spy_record(**fields):
            seen_snapshot_paths.append(fields.get("snapshot_path") or "")
            return orig_record(**fields)

        monkeypatch.setattr(store, "record_cell_artifact", spy_record)
        rec = manager.register_file(session, target, "cell-1", lambda _e: None)
        monkeypatch.undo()
        assert rec is not None
        assert seen_snapshot_paths and Path(seen_snapshot_paths[0]).is_file()
        meta = store.version_meta(rec["version_id"])
        assert meta["checksum"] == hashlib.sha256(b"original-bytes\n").hexdigest()
        assert Path(meta["snapshot_path"]).read_bytes() == b"original-bytes\n"

        # write_version_snapshot must refuse mismatched bytes.
        saved = store.save_artifact(
            path=str(target),
            filename="drifted.csv",
            content_type="text/csv",
            size_bytes=len(b"expected\n"),
            checksum=hashlib.sha256(b"expected\n").hexdigest(),
            frame_id=frame,
            root_frame_id=frame,
            project_id="default",
        )
        target.write_bytes(b"different-content\n")
        manager.write_version_snapshot(
            saved["version_id"], "drifted.csv", src_path=target
        )
        assert store.version_meta(saved["version_id"])["snapshot_path"] is None
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# O4b P1-2: version_for_path must not leave an uncommitted temp transaction
# --------------------------------------------------------------------------- #


def test_version_for_path_commits_temp_setup_cleanly(tmp_path: Path) -> None:
    store = Store(tmp_path / "s.db")
    try:
        frame = store.new_frame(project_id="default", kind="turn", status="ready")
        assert not store._conn.in_transaction
        assert (
            store.version_for_path(
                str(tmp_path / "missing.csv"),
                root_frame_id=frame,
                project_id="default",
            )
            is None
        )
        assert not store._conn.in_transaction
        with store.record_cell_artifacts_together():
            pass
        assert not store._conn.in_transaction
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# O4b P1-3: write methods roll back on BaseException
# --------------------------------------------------------------------------- #


def test_storage_writes_roll_back_on_error(tmp_path: Path) -> None:
    store = Store(tmp_path / "s.db")
    try:
        frame = store.new_frame(project_id="default", kind="turn", status="ready")

        # save_artifact with unbindable value in second INSERT leaves no orphan version
        with pytest.raises((TypeError, ValueError, sqlite3.ProgrammingError)):
            store.save_artifact(
                path="/tmp/x.csv",
                filename="x.csv",
                content_type="text/csv",
                size_bytes=1,
                checksum="abc",
                frame_id=frame,
                root_frame_id=frame,
                project_id="default",
                priority=object(),  # type: ignore[arg-type]
            )
        assert not store._conn.in_transaction
        count = store._conn.execute(
            "SELECT COUNT(*) FROM artifact_versions"
        ).fetchone()[0]
        assert count == 0

        # delegation.persist_child rolls back child status on bad steering message
        store.restore_delegation_tree(
            root_frame_id=frame,
            owner_instance_id="owner",
            runner_instance_id="runner",
            budget_limit=5,
        )
        reserved = store.reserve_delegation_children(
            root_frame_id=frame,
            owner_instance_id="owner",
            runner_instance_id="runner",
            count=1,
            depth=1,
            parent_child_id=None,
        )
        child_id = reserved["child_ids"][0]
        child = store.delegation_child_record(frame, child_id)
        assert child is not None
        with pytest.raises(ValueError):
            store.persist_delegation_child(
                root_frame_id=frame,
                owner_instance_id="owner",
                runner_instance_id="runner",
                child={**child, "status": "done"},
                messages=[{"message_id": "", "status": "queued"}],
            )
        assert not store._conn.in_transaction
        # An unrelated write must NOT commit the failed `done` status.
        store.set_setting("unrelated", "1")
        persisted = store.delegation_child_record(frame, child_id)
        assert persisted is not None and persisted["status"] != "done"

        # add_message failure leaves no open transaction
        with pytest.raises((TypeError, sqlite3.ProgrammingError)):
            store.add_message(
                root_frame_id=frame,
                branch_id=frame,
                frame_id=frame,
                role="user",
                content=object(),  # type: ignore[arg-type]
            )
        assert not store._conn.in_transaction
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# O4b P2-1: storage/settings.py fail-closed on corrupt model_profiles JSON
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("raw", ["{corrupt-json", "{}", '"not-a-list"', "123"])
def test_mutate_model_profiles_fails_closed_on_corrupt_json(
    tmp_path: Path, raw: str
) -> None:
    store = Store(tmp_path / "s.db")
    try:
        repo = SettingsRepository(
            store._conn, store._lock, clock_ms=lambda: int(time.time() * 1000)
        )
        repo.set("model_profiles", raw)
        assert repo.list_model_profiles() == []
        with pytest.raises(ValueError, match="model_profiles"):
            repo.mutate_model_profiles(lambda items: items.append({"id": "new"}))
        assert repo.get("model_profiles") == raw
        assert not store._conn.in_transaction
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# O4b P1-4: share_projection branch isolation
# --------------------------------------------------------------------------- #


def test_share_projection_isolates_unshared_branch_artifacts_plans_annotations_steps(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "s.db")
    try:
        ws_fn = _ws_factory(tmp_path)
        domain = SessionDomainService(store, data_dir=tmp_path, workspace=ws_fn)
        project = store.create_project(name="Branch isolation")
        root = store.new_frame(
            project_id=project["project_id"], kind="turn", status="done"
        )
        store.ensure_session_branch(root_frame_id=root, branch_id=root)
        ws = ws_fn(root, root)

        main_cell = store.log_cell(
            frame_id=root,
            root_frame_id=root,
            project_id=project["project_id"],
            code="x = 1",
            result={"id": "cell-main", "stdout": "main\n", "stderr": ""},
            cell_index=1,
            state_revision=1,
            visibility="scientific",
        )
        c1 = domain.create_checkpoint(root)
        domain.fork_branch(
            root, from_checkpoint_id=c1["checkpoint_id"], branch_id="sib", name="sib"
        )
        sib_group = store.append_action_group(
            root_frame_id=root,
            branch_id="sib",
            turn_id="turn-sib",
            kind="native_tools",
            assistant_message={"role": "assistant", "content": "sib run"},
        )
        sib_cell = store.log_cell(
            frame_id=root,
            root_frame_id=root,
            project_id=project["project_id"],
            code="x = 2",
            result={"id": "cell-sib", "stdout": "sib\n", "stderr": ""},
            cell_index=2,
            state_revision=2,
            visibility="scientific",
        )
        store._conn.execute(
            "INSERT INTO execution_attempts("
            "attempt_id,group_id,producing_cell_id,attempt_ordinal,"
            "state_revision,allocated_at,terminal_state) "
            "VALUES('att-sib',?,?,0,2,1,'succeeded')",
            (sib_group["group_id"], sib_cell),
        )
        store._conn.commit()

        # Shared artifact updated by unshared sibling cell
        shared_path = ws / "shared.csv"
        shared_path.write_bytes(b"MAIN BRANCH RESULT\n")
        art = store.save_artifact(
            path=str(shared_path),
            filename="shared.csv",
            content_type="text/csv",
            size_bytes=len(b"MAIN BRANCH RESULT\n"),
            checksum=hashlib.sha256(b"MAIN BRANCH RESULT\n").hexdigest(),
            producing_cell_id=main_cell,
            frame_id=root,
            root_frame_id=root,
            project_id=project["project_id"],
        )
        sib_path = ws / "shared_sib_snap.csv"
        sib_path.write_bytes(b"UNSHARED BRANCH RESULT\n")
        sib_ver = store.save_artifact(
            path=str(sib_path),
            filename="shared.csv",
            content_type="text/csv",
            size_bytes=len(b"UNSHARED BRANCH RESULT\n"),
            checksum=hashlib.sha256(b"UNSHARED BRANCH RESULT\n").hexdigest(),
            producing_cell_id=sib_cell,
            frame_id=root,
            root_frame_id=root,
            project_id=project["project_id"],
            artifact_id=art["artifact_id"],
        )

        # Artifact created solely on unshared sibling branch
        only_sib_path = ws / "only_sib.csv"
        only_sib_path.write_bytes(b"ONLY SIBLING\n")
        only_sib_art = store.save_artifact(
            path=str(only_sib_path),
            filename="only_sib.csv",
            content_type="text/csv",
            size_bytes=len(b"ONLY SIBLING\n"),
            checksum=hashlib.sha256(b"ONLY SIBLING\n").hexdigest(),
            producing_cell_id=sib_cell,
            frame_id=root,
            root_frame_id=root,
            project_id=project["project_id"],
        )

        # Plan linked to unshared-only artifact
        store.create_plan(
            frame_id=root,
            project_id=project["project_id"],
            title="Sibling plan",
            rationale="secret sib plan",
            confidence="high",
            steps=[],
            artifact_id=only_sib_art["artifact_id"],
        )
        # Annotation pinned to unshared version
        store.add_annotation(
            root_frame_id=root,
            artifact_id=art["artifact_id"],
            artifact_name="shared.csv",
            rel_x=0.5,
            rel_y=0.5,
            body="sib note",
            version_id=sib_ver["version_id"],
        )
        # Review step naming unshared branch
        store.add_step(
            step_id="step-sib-review",
            frame_id=root,
            kind="review",
            title="Sibling review",
            input={"mode": "review_only", "stage": "final"},
            status="running",
        )
        store.update_step(
            "step-sib-review",
            status="done",
            output={"durable_review": {"branch_id": "sib", "run_id": "run-sib"}},
        )

        builder = ShareProjectionBuilder(
            store, data_dir=tmp_path, workspace=ws_fn, cas=domain.cas
        )
        proj = builder.build(root, root)
        all_bytes = b"".join(proj.artifact_bytes.values())
        assert b"MAIN BRANCH RESULT" in all_bytes
        assert b"UNSHARED BRANCH RESULT" not in all_bytes
        assert b"ONLY SIBLING" not in all_bytes
        assert all(a["filename"] != "only_sib.csv" for a in proj.artifacts)
        assert not any(
            item["reason"] == "latest_version_withheld"
            for item in proj.excluded.get("artifacts_excluded") or []
        )
        assert all(p.get("title") != "Sibling plan" for p in proj.plans)
        assert all(a.get("body") != "sib note" for a in proj.review["annotations"])
        assert all(
            s.get("step_id") != "step-sib-review"
            for s in proj.review["activity_steps"]
        )
    finally:
        store.close()
