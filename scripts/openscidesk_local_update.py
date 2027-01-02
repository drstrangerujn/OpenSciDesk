#!/usr/bin/env python3
"""Apply an operator-provisioned local OpenSciDesk release outside the daemon."""
from __future__ import annotations

import ast
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

VERSION = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
BUSY = ("running", "busy", "in_progress", "starting", "queued", "executing", "streaming", "reviewing", "repairing")
PROTECTED = ("scripts/setup.sh", "scripts/openscidesk_local_update.py")


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Refusal(Exception):
    pass


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "--no-replace-objects", "-C", str(repo), *args], check=True, capture_output=True, text=True, timeout=60)
    return result.stdout.strip()


def atomic_json(path: Path, data: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        os.chmod(temp, 0o600)
        json.dump(data, out)
        out.flush()
        os.fsync(out.fileno())
    os.replace(temp, path)


def product_version(source: str) -> str:
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets):
            value = ast.literal_eval(node.value)
            if isinstance(value, str) and VERSION.fullmatch(value):
                return value
    raise Refusal("invalid_version")


def version_tuple(value: str) -> tuple[int, ...]:
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise Refusal("invalid_version")
    return tuple(map(int, value.split(".")))


def private_file(path: Path) -> None:
    if path.is_symlink() or not path.is_file():
        raise Refusal("unsafe_file")
    if path.stat().st_mode & 0o022:
        raise Refusal("unsafe_file_permissions")


def dependency_signature(text: str) -> tuple[str, ...]:
    section = ""
    lines = []
    capture = False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if line.startswith("["):
            section = line
            capture = section in {"[project.optional-dependencies]", "[build-system]"}
        if section == "[project]" and re.match(r"(?:dependencies|requires-python)\s*=", line):
            capture = True
        elif section == "[project]" and capture and re.match(r"[A-Za-z_-]+\s*=", line):
            capture = False
        if capture and line:
            lines.append(line)
        if section == "[project]" and line.endswith("]"):
            capture = False
    return tuple(lines)


class Updater:
    def __init__(self, config: dict):
        self.source = self.directory(config["source_repo"])
        self.repo = self.directory(config["install_repo"])
        self.data = self.directory(config["data_dir"])
        self.unit = config["unit"]
        self.url = config["health_url"]
        parsed = urlsplit(self.url)
        if (
            self.unit != "openscidesk.service"
            or parsed.scheme != "http"
            or parsed.hostname not in ("127.0.0.1", "::1")
            or parsed.path not in ("/osd/health", "/v2/health", "/api/v1/osd/health")
            or parsed.query
            or parsed.fragment
            or parsed.username
        ):
            raise Refusal("invalid_configuration")
        if git(self.source, "rev-parse", "--is-bare-repository") != "true":
            raise Refusal("source_not_bare")
        self.folder = self.data / "updates"
        self.folder.mkdir(mode=0o700, exist_ok=True)
        if self.folder.is_symlink():
            raise Refusal("unsafe_update_directory")

    @staticmethod
    def directory(value: str) -> Path:
        path = Path(value)
        if not path.is_absolute() or path.is_symlink() or not path.is_dir() or path.resolve() != path:
            raise Refusal("unsafe_directory")
        return path

    def service(self, action: str) -> None:
        subprocess.run(["systemctl", action, self.unit], check=True, timeout=90, capture_output=True)

    def _health_headers(self) -> dict[str, str]:
        server_json = self.data / "run" / "server.json"
        if server_json.is_file():
            try:
                data = json.loads(server_json.read_text(encoding="utf-8"))
                tok = str(data.get("bearer") or data.get("token") or "").strip()
                if tok:
                    return {"Authorization": f"Bearer {tok}"}
            except (OSError, ValueError):
                pass
        legacy_token = self.data / "access-token"
        if legacy_token.is_file():
            tok = legacy_token.read_text(encoding="utf-8").strip()
            if tok:
                return {"X-OpenAI4S-Token": tok}
        return {}

    def healthy(self, version: str) -> bool:
        headers = self._health_headers()
        opener = build_opener(ProxyHandler({}), NoRedirects())
        for _ in range(40):
            try:
                req = Request(self.url, headers=headers)
                with opener.open(req, timeout=1) as res:
                    if json.load(res).get("version") == version:
                        return True
            except (OSError, ValueError):
                pass
            time.sleep(0.25)
        return False

    def idle(self) -> None:
        checks = (
            (
                self.data / "openscidesk.db",
                (("turn", "status"), ("run", "status"), ("auto_run", "state")),
            ),
            (
                self.data / "openai4s.db",
                (
                    ("frames", "status"),
                    ("execution_log", "status"),
                    ("compute_jobs", "status"),
                    ("review_runs", "status"),
                    ("repair_runs", "status"),
                    ("auto_mode_runs", "status"),
                ),
            ),
        )
        placeholders = ",".join("?" for _ in BUSY)
        for db, expected_tables in checks:
            if not db.exists():
                continue
            with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
                tables = {r[0] for r in conn.execute("select name from sqlite_master where type='table'")}
                for table, col in expected_tables:
                    if table in tables and conn.execute(
                        f"select count(*) from {table} where lower({col}) in ({placeholders})", BUSY
                    ).fetchone()[0]:
                        raise Refusal("active_work")

    def apply(self, request: dict) -> None:
        version, commit = request["version"], request["commit"]
        version_tuple(version)
        if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise Refusal("invalid_commit")
        tag = "refs/tags/openscidesk-v" + version
        if git(self.source, "rev-parse", tag + "^{commit}") != commit:
            raise Refusal("release_mismatch")
        if product_version(git(self.source, "show", commit + ":openscidesk/__init__.py")) != version:
            raise Refusal("release_version_mismatch")
        old = git(self.repo, "rev-parse", "HEAD")
        old_version = product_version(git(self.repo, "show", "HEAD:openscidesk/__init__.py"))
        if version_tuple(version) <= version_tuple(old_version):
            raise Refusal("not_newer")
        if git(self.repo, "status", "--porcelain"):
            raise Refusal("dirty_checkout")
        git(self.repo, "fetch", "--no-tags", str(self.source), tag)
        git(self.repo, "merge-base", "--is-ancestor", old, commit)
        changed = git(self.repo, "diff", "--name-only", old, commit).splitlines()
        if any(path == prefix or path.startswith(prefix.rstrip("/") + "/") for path in changed for prefix in PROTECTED):
            raise Refusal("manual_update_required")
        if "pyproject.toml" in changed:
            before = git(self.repo, "show", old + ":pyproject.toml")
            after = git(self.repo, "show", commit + ":pyproject.toml")
            if dependency_signature(before) != dependency_signature(after):
                raise Refusal("manual_update_required")
        self.idle()
        stopped = False
        moved = False
        backups = {}
        try:
            self.service("stop")
            stopped = True
            self.idle()
            if git(self.repo, "status", "--porcelain") or git(self.repo, "rev-parse", "HEAD") != old:
                raise Refusal("checkout_changed")
            backups = self.backup_databases()
            git(self.repo, "merge", "--ff-only", commit)
            moved = True
            self.service("start")
            stopped = False
            if not self.healthy(version):
                raise Refusal("health_failed")
        except Exception:
            if moved:
                self.service("stop")
                stopped = True
                if git(self.repo, "status", "--porcelain") or git(self.repo, "rev-parse", "HEAD") != commit:
                    self.service("start")
                    raise Refusal("rollback_checkout_changed") from None
                try:
                    git(self.repo, "reset", "--hard", old)
                    self.restore_databases(backups)
                except Exception:
                    self.service("start")
                    raise
            if stopped:
                self.service("start")
            if moved and not self.healthy(old_version):
                raise Refusal("rollback_health_failed") from None
            raise

    def backup_databases(self) -> dict[Path, Path]:
        folder = Path(tempfile.mkdtemp(prefix="database-backup-", dir=self.folder))
        result = {}
        for path in self.data.iterdir():
            if path.suffix not in {".db", ".sqlite", ".sqlite3"} or not path.is_file():
                continue
            private_file(path)
            backup = folder / path.name
            with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as source, sqlite3.connect(backup) as target:
                source.backup(target)
                if target.execute("pragma quick_check").fetchone() != ("ok",):
                    raise Refusal("database_backup_failed")
            backup.chmod(0o600)
            result[path] = backup
        return result

    def restore_databases(self, backups: dict[Path, Path]) -> None:
        for path, backup in backups.items():
            # Both processes are stopped before restoring a database snapshot.
            for suffix in ("-wal", "-shm"):
                sidecar = Path(str(path) + suffix)
                if sidecar.is_symlink():
                    raise Refusal("unsafe_database_sidecar")
                sidecar.unlink(missing_ok=True)
            with sqlite3.connect(backup) as source, sqlite3.connect(path) as target:
                source.backup(target)

    def run(self) -> int:
        request_path = self.folder / "product-request.json"
        result_path = self.folder / "product-result.json"
        lock = self.folder / "product-update.lock"
        descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 1
            version = None
            try:
                private_file(request_path)
                request = json.loads(request_path.read_text())
                version = request.get("version")
                atomic_json(result_path, {"status": "applying", "version": version, "code": "applying"})
                self.apply(request)
                result = {"status": "updated", "version": version, "code": "updated"}
                exit_code = 0
            except Exception as error:
                code = str(error) if isinstance(error, Refusal) else "update_failed"
                result = {"status": "failed", "version": version, "code": code}
                exit_code = 1
            atomic_json(result_path, result)
            request_path.unlink(missing_ok=True)
            return exit_code


def main() -> int:
    path = Path("/etc/openscidesk/local-update.json")
    private_file(path)
    if path.stat().st_uid != 0:
        raise Refusal("configuration_not_owned_by_root")
    return Updater(json.loads(path.read_text())).run()


if __name__ == "__main__":
    raise SystemExit(main())
