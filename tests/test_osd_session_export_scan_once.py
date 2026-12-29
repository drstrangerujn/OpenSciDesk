"""A session export reads and scans each saved file once, with the same result."""

from __future__ import annotations

import io
import json
import random
import zipfile
import zlib

import pytest

from openai4s.server import session_package as package
from openai4s.server.session_domain import SessionDomainService
from openai4s.store import Store

# Assembled here so that no key-shaped text stands in the source.
TOKEN_TEXT = ("s" + "k-" + "Ab3" * 12).encode()
CONFIGURED = "zq" * 9


class ScanEveryEntry(package.SessionPackageService):
    """The loop this replaced: every entry of every tree is read and scanned."""

    def _export_workspace(self, root, *, active_branch, checkpoints, known_secrets=None):
        source_ids = {
            str(item["workspace_tree_id"])
            for item in checkpoints
            if item.get("workspace_tree_id")
        }
        current = self.cas.capture(self._workspace(root, active_branch))
        source_ids.add(str(current["tree_id"]))
        files, tree_map, trees = {}, {}, []
        for source_id in sorted(source_ids):
            tree = self.cas.get_tree(source_id)
            entries, skipped = [], list(tree.get("skipped") or [])
            for entry in tree.get("entries") or []:
                relative = package._safe_relative(str(entry.get("path") or ""))
                data = self.cas.get_blob(str(entry.get("blob") or ""))
                if package._is_secret_path(relative) or self._contains_secret_bytes(
                    data
                ):
                    skipped.append(
                        {"path": relative, "reason": "session_package_secret_filter"}
                    )
                    continue
                digest = package._sha256(data)
                files[f"workspace/blobs/{digest}"] = data
                entries.append(
                    {
                        "path": relative,
                        "blob": digest,
                        "size": len(data),
                        "mode": int(entry.get("mode") or 0o600) & 0o777,
                    }
                )
            entries.sort(key=lambda item: item["path"])
            skipped = package._sanitize(skipped)
            skipped.sort(key=lambda item: (item["path"], item["reason"]))
            body = {"version": 1, "entries": entries, "skipped": skipped}
            tree_id = package._sha256(package._canonical_json(body))
            files[f"workspace/trees/{tree_id}.json"] = package._canonical_json(
                {**body, "tree_id": tree_id}
            )
            tree_map[source_id] = tree_id
            trees.append({"source_tree_id": source_id, "tree_id": tree_id})
        return files, {
            "active_branch_id": active_branch,
            "active_source_tree_id": str(current["tree_id"]),
            "tree_map": tree_map,
            "trees": trees,
        }


class Session:
    def __init__(self, tmp_path):
        self.root = tmp_path
        self.store = Store(tmp_path / "openai4s.db")
        self.project = self.store.create_project(name="P", description="", context="")[
            "project_id"
        ]
        self.frame = self.store.new_frame(
            name="S", project_id=self.project, status="completed"
        )
        self.domain = SessionDomainService(
            self.store, data_dir=tmp_path, workspace=self.workspace
        )
        self.packages = self.domain.packages
        self.cells = 0

    def workspace(self, root, _branch):
        path = self.root / f"ws-{root}"
        path.mkdir(exist_ok=True)
        return path

    def write(self, name, data):
        path = self.workspace(self.frame, "") / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def checkpoint(self):
        self.cells += 1
        cell = self.store.log_cell(
            frame_id=self.frame,
            root_frame_id=self.frame,
            project_id=self.project,
            code=f"print({self.cells})",
            result={"stdout": "ok", "id": f"c{self.cells}"},
            cell_index=self.cells,
        )
        self.domain.capture_cursor_checkpoint(
            self.frame, source_kind="cell", source_id=cell
        )

    def export(self):
        return self.packages.export(self.frame)["data"]


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI4S_SECRET_STORE", "plaintext")
    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LAB_SERVICE_PASSWORD", CONFIGURED)
    return Session(tmp_path)


def _members(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _count(monkeypatch, owner, name):
    calls = []
    original = getattr(owner, name)

    def counted(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, counted)
    return calls


@pytest.mark.parametrize("seed", range(6))
def test_package_is_byte_identical_to_scanning_every_entry(session, seed):
    rng = random.Random(seed)
    contents = [
        b"",
        b"a,b\n1,2\n",
        b"\x00" * 300_000,
        rng.randbytes(5_000),
        b"key " + TOKEN_TEXT,
        b"uses " + CONFIGURED.encode() + b" to log in",
        "gène,β\n".encode() * 50,
    ]
    names = ["a.csv", "b.csv", "sub/c.txt", ".env.local", "id.pem", "d.bin", "e.txt"]
    for _ in range(9):
        for name in rng.sample(names, 3):
            session.write(name, rng.choice(contents))
        session.checkpoint()

    data = session.export()
    session.packages.__class__ = ScanEveryEntry
    assert session.export() == data

    members = _members(data)
    assert not any(TOKEN_TEXT in body for body in members.values())
    assert not any(CONFIGURED.encode() in body for body in members.values())


def test_each_file_is_read_and_scanned_once(session, monkeypatch):
    for number in range(12):
        session.write(f"data_{number % 4}.csv", b"row %d\n" % (number % 4) * 20)
        session.checkpoint()
    reads = _count(monkeypatch, session.packages.cas, "get_blob")
    scans = _count(monkeypatch, package, "_secret_text_bytes")
    data = session.export()

    blobs = [body for name, body in _members(data).items() if "/blobs/" in name]
    assert len(blobs) == 4
    assert len(reads) == 4
    assert all([args[0] for args in scans].count(body) == 1 for body in blobs)


def test_same_bytes_under_secret_and_ordinary_names(session):
    # ".env.local" sorts first, so the bytes are first met under a secret name.
    session.write(".env.local", b"plain words")
    session.write("notes.txt", b"plain words")
    session.checkpoint()
    members = _members(session.export())
    tree = next(
        json.loads(body)
        for name, body in members.items()
        if name.startswith("workspace/trees/") and b"notes.txt" in body
    )
    assert [entry["path"] for entry in tree["entries"]] == ["notes.txt"]
    assert ".env.local" in [item["path"] for item in tree["skipped"]]
    assert members[f"workspace/blobs/{tree['entries'][0]['blob']}"] == b"plain words"


def test_credential_configured_during_the_export_is_still_found(session, monkeypatch):
    session.write("notes.txt", b"login with " + b"late" * 5)
    session.checkpoint()
    artifacts = session.packages._export_artifacts

    def configure_then_export(root):
        monkeypatch.setenv("LATE_SERVICE_PASSWORD", "late" * 5)
        return artifacts(root)

    monkeypatch.setattr(session.packages, "_export_artifacts", configure_then_export)
    with pytest.raises(package.SessionPackageError, match="still contains secret"):
        session.export()


def test_secret_outside_the_workspace_still_stops_the_export(session, monkeypatch):
    session.write("notes.txt", b"plain")
    session.checkpoint()
    monkeypatch.setattr(package, "_reproduce_notes", lambda **_: TOKEN_TEXT)
    with pytest.raises(package.SessionPackageError, match="REPRODUCE.md"):
        session.export()


@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_damaged_blob_still_stops_the_export(session, damage):
    session.write("notes.txt", b"plain")
    session.checkpoint()
    session.write("notes.txt", b"later")
    session.checkpoint()
    blob = session.packages.cas._blob_path(package._sha256(b"plain"))
    if damage == "missing":
        blob.unlink()
    else:
        blob.write_bytes(b"other")
    with pytest.raises((KeyError, ValueError)):
        session.export()


def test_export_imports_again(session):
    for number in range(4):
        session.write("table.csv", b"n\n%d\n" % number)
        session.write("zeros.bin", b"\x00" * 400_000)
        session.checkpoint()
    result = session.domain.session_import(session.export())
    assert result["root_frame_id"] != session.frame


def test_import_checks_each_file_once_more_after_the_first_scan(session, monkeypatch):
    for number in range(12):
        session.write(f"data_{number % 4}.csv", b"row %d\n" % (number % 4) * 20)
        session.checkpoint()
    data = session.export()
    blobs = [body for name, body in _members(data).items() if "/blobs/" in name]
    scans = _count(monkeypatch, package, "_secret_text_bytes")
    stored = _count(monkeypatch, session.packages.cas, "put_blob")
    result = session.domain.session_import(data)

    assert len(blobs) == 4
    assert all([args[0] for args in scans].count(body) == 2 for body in blobs)
    assert sorted(args[0] for args in stored) == sorted(blobs)
    imported = session.workspace(result["root_frame_id"], "")
    source = session.workspace(session.frame, "")
    assert {p.name: p.read_bytes() for p in imported.iterdir()} == {
        p.name: p.read_bytes() for p in source.iterdir()
    }


def _repacked(data, change):
    """The package with ``change`` applied, and its checksums made right again."""

    files = _members(data)
    del files["manifest.json"]
    change(files)
    body = {
        "format": package.PACKAGE_FORMAT,
        "schema_version": package.PACKAGE_SCHEMA_VERSION,
        "files": [
            {"path": name, "size": len(raw), "sha256": package._sha256(raw)}
            for name, raw in sorted(files.items())
        ],
    }
    digest = package._sha256(package._canonical_json(body))
    files["manifest.json"] = package._canonical_json(
        {**body, "manifest_sha256": digest}
    )
    return package._zip_bytes(files)


@pytest.mark.parametrize("damage", ["changed", "missing", "secret", "size"])
def test_import_still_refuses_a_bad_blob(session, damage):
    session.write("notes.txt", b"plain")
    session.checkpoint()
    session.write("more.txt", b"other")
    session.checkpoint()
    name = f"workspace/blobs/{package._sha256(b'plain')}"

    def change(files):
        if damage == "missing":
            del files[name]
        elif damage == "size":
            # Only the last tree lies about a blob an earlier one had right.
            snapshots = json.loads(files["snapshots.json"])
            source, tree_id = list(snapshots["workspace"]["tree_map"].items())[-1]
            tree = json.loads(files.pop(f"workspace/trees/{tree_id}.json"))
            del tree["tree_id"]
            for entry in tree["entries"]:
                entry["size"] += entry["path"] == "notes.txt"
            changed = package._sha256(package._canonical_json(tree))
            tree["tree_id"] = changed
            files[f"workspace/trees/{changed}.json"] = package._canonical_json(tree)
            snapshots["workspace"]["tree_map"][source] = changed
            files["snapshots.json"] = package._canonical_json(snapshots)
        else:
            files[name] = b"wrong" if damage == "changed" else TOKEN_TEXT

    reason = {
        "changed": "missing or corrupt",
        "missing": "missing or corrupt",
        "secret": "secret material",
        "size": "size mismatch",
    }[damage]
    with pytest.raises(package.SessionPackageError, match=reason):
        session.domain.session_import(_repacked(session.export(), change))


def test_ratio_check_agrees_with_compressing_everything():
    rng = random.Random(1)
    limit = package.MAX_COMPRESSION_RATIO / 2
    samples = [b"", b"x", b"\x00" * 100, rng.randbytes(200_000)]
    for size in (1_000, 20_000, 65_536, 65_537, 300_000, 2_000_000):
        samples.append(b"\x00" * size)
        samples.append(b"\x00" * size + rng.randbytes(size // 50))
        samples.append(rng.randbytes(size // 50) + b"\x00" * size)
        for noise in (150, 100, 90):
            # Around the limit, where a rounding slip would show.
            samples.append(b"\x00" * size + rng.randbytes(max(1, size // noise)))
    for data in samples:
        whole = len(zlib.compress(data)) if data else 0
        expected = bool(data) and len(data) / max(1, whole) > limit
        assert package._compresses_too_well(data) is expected


def test_package_of_a_session_without_files(session):
    session.checkpoint()
    members = _members(session.export())
    assert not any("/blobs/" in name for name in members)
    assert "manifest.json" in members
