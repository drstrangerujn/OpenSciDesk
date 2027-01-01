"""Store-backed SSH host notes, remote residency, and detached job scripts."""

from __future__ import annotations

import contextlib
import fnmatch
import json
import re
import shlex
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

_RUNBOOK_LOCK = threading.RLock()

_SCHEDULERS = {"ssh_detached", "at", "slurm", "pbs"}
_SETTING = "osd.compute.runbooks"
_ALIAS = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_MB = 1024 * 1024
_SSH_FIELDS = {
    "hostname": "hostname",
    "user": "user",
    "port": "port",
    "proxyjump": "proxy_jump",
}


def _matches_host(alias: str, patterns: list[str]) -> bool:
    positive = False
    for pattern in patterns:
        excluded = pattern.startswith("!")
        if fnmatch.fnmatchcase(alias.lower(), pattern.removeprefix("!").lower()):
            if excluded:
                return False
            positive = True
    return positive


def discover_ssh_hosts(config_path: Path | str | None = None) -> list[dict]:
    """Read concrete aliases and selected options from the specified config.

    OpenSSH uses the first applicable value. Match blocks and includes are
    left to OpenSSH when it actually connects. No IdentityFile is opened.
    """
    path = (
        Path(config_path).expanduser()
        if config_path is not None
        else (Path.home() / ".ssh" / "config")
    )
    try:
        lines = path.read_text("utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []
    aliases: dict[str, None] = {}
    blocks: list[tuple[list[str], dict]] = []
    options: dict = {}
    blocks.append((["*"], options))
    for line in lines:
        match = re.fullmatch(r"\s*([A-Za-z]+)(?:\s*=\s*|\s+)(.*)", line)
        if not match:
            continue
        key, raw = match.groups()
        key = key.lower()
        if key not in {"host", "match", *_SSH_FIELDS}:
            continue
        try:
            values = shlex.split(raw, comments=True)
        except ValueError:
            continue
        if key in {"host", "match"}:
            options = {}
            patterns = values if key == "host" else []
            blocks.append((patterns, options))
            for name in patterns:
                if _ALIAS.fullmatch(name):
                    aliases.setdefault(name, None)
        elif len(values) == 1:
            value: str | int = values[0]
            if key == "port":
                if (
                    not re.fullmatch(r"[0-9]{1,5}", value)
                    or not 1 <= int(value) <= 65535
                ):
                    continue
                value = int(value)
            options.setdefault(_SSH_FIELDS[key], value)

    hosts = []
    for alias in aliases:
        selected: dict = {}
        for patterns, options in blocks:
            if _matches_host(alias, patterns):
                for key, value in options.items():
                    selected.setdefault(key, value)
        hosts.append(
            {
                "alias": alias,
                "provider": f"ssh:{alias}",
                "hostname": selected.get("hostname", alias).replace("%h", alias),
                "user": selected.get("user"),
                "port": selected.get("port", 22),
                "proxy_jump": selected.get("proxy_jump"),
            }
        )
    return hosts


@contextlib.contextmanager
def _runbook_tx(store: Any) -> Iterator[None]:
    raw_store = getattr(store, "raw_store", None)
    if raw_store is not None and callable(getattr(raw_store, "tx", None)):
        with _RUNBOOK_LOCK, raw_store.tx():
            yield
        return
    lock = getattr(store, "_lock", None)
    conn = getattr(store, "_conn", None)
    if lock is not None and conn is not None:
        with lock, conn:
            conn.execute("BEGIN IMMEDIATE")
            yield
        return
    with _RUNBOOK_LOCK:
        yield


def _runbooks(store: Any) -> dict:
    raw = store.get_setting(_SETTING)
    if isinstance(raw, dict):
        return dict(raw)
    return json.loads(raw or "{}")


def list_runbooks(store: Any) -> list[dict]:
    """Return saved runbooks, including those whose alias is no longer local."""
    return [row for _, row in sorted(_runbooks(store).items())]


def delete_runbook(store: Any, provider: str) -> bool:
    """Delete the saved runbook for an SSH provider if it exists."""
    _validate_provider(provider)
    with _runbook_tx(store):
        books = _runbooks(store)
        if provider not in books:
            return False
        del books[provider]
        store.set_setting(_SETTING, json.dumps(books, ensure_ascii=False))
    return True


def _defaults(provider: str) -> dict:
    return {
        "provider": provider,
        "memory_md": "",
        "memory_rev": 0,
        "environments": [],
        "data_roots": [],
        "scheduler": "ssh_detached",
        "remote_residency_threshold_mb": 100,
    }


def _validate_provider(provider: str) -> None:
    if (
        not isinstance(provider, str)
        or not provider.startswith("ssh:")
        or not (_ALIAS.fullmatch(provider[4:]))
    ):
        raise ValueError("provider must be ssh:<host-alias>")


def _size_limit(threshold_mb: int) -> int:
    if type(threshold_mb) is not int or threshold_mb <= 0:
        raise ValueError("remote residency threshold must be a positive integer")
    return threshold_mb * _MB


def _save_runbook(
    store: Any,
    provider: str,
    mode: str,
    changes: dict,
    *,
    expected_revision: int | None = None,
) -> dict:
    _validate_provider(provider)
    if not isinstance(mode, str) or mode not in {"update", "append"}:
        raise ValueError("write mode must be update or append")
    allowed = {
        "environments",
        "data_roots",
        "memory_md",
        "scheduler",
        "remote_residency_threshold_mb",
    }
    if changes.keys() - allowed:
        raise ValueError("unknown runbook field")
    if expected_revision is not None and (
        type(expected_revision) is not int or expected_revision < 0
    ):
        raise ValueError("expected_revision must be a nonnegative integer")
    for key in ("environments", "data_roots"):
        if key in changes and (
            not isinstance(changes[key], list)
            or not all(isinstance(item, str) for item in changes[key])
        ):
            raise ValueError(f"{key} must be a list of strings")
    if "memory_md" in changes and not isinstance(changes["memory_md"], str):
        raise ValueError("memory_md must be a string")
    if "scheduler" in changes and (
        not isinstance(changes["scheduler"], str)
        or changes["scheduler"] not in _SCHEDULERS
    ):
        raise ValueError("unsupported scheduler")
    if "remote_residency_threshold_mb" in changes:
        _size_limit(changes["remote_residency_threshold_mb"])

    with _runbook_tx(store):
        books = _runbooks(store)
        old = books.get(provider, _defaults(provider))
        if expected_revision is not None and expected_revision != old["memory_rev"]:
            raise ValueError(
                f"runbook revision conflict: current revision {old['memory_rev']}"
            )
        row = {**old, **changes, "memory_rev": old["memory_rev"] + 1}
        if mode == "append" and "memory_md" in changes:
            row["memory_md"] = "\n\n".join(
                text for text in (old["memory_md"], changes["memory_md"]) if text
            )
        books[provider] = row
        store.set_setting(_SETTING, json.dumps(books, ensure_ascii=False))
    return row


def compute_details(
    store: Any,
    provider: str,
    mode: Literal["read", "update", "append"] = "read",
    memory_md: str = "",
    environments: list[str] | None = None,
    data_roots: list[str] | None = None,
    scheduler: str = "ssh_detached",
    remote_residency_threshold_mb: int = 100,
) -> dict:
    """Read, replace, or append notes and return their persisted revision.

    Append carries forward settings when called with the default arguments.
    Use update to reset scheduler or size settings to their defaults.
    """
    _validate_provider(provider)
    if mode == "read":
        return _runbooks(store).get(provider, _defaults(provider))
    changes: dict = {"memory_md": memory_md}
    if environments is not None:
        changes["environments"] = environments
    if data_roots is not None:
        changes["data_roots"] = data_roots
    if mode != "append" or scheduler != "ssh_detached":
        changes["scheduler"] = scheduler
    if mode != "append" or remote_residency_threshold_mb != 100:
        changes["remote_residency_threshold_mb"] = remote_residency_threshold_mb
    return _save_runbook(store, provider, mode, changes)


class HostRunbookManager:
    def __init__(self, store: Any):
        self.store = store

    def read_runbook(self, provider: str) -> dict:
        return compute_details(self.store, provider)

    def update_runbook(
        self, provider: str, *, expected_revision: int, mode: str = "update", **changes
    ) -> dict:
        if expected_revision is None:
            raise ValueError("expected_revision is required")
        return _save_runbook(
            self.store, provider, mode, changes, expected_revision=expected_revision
        )


def classify_remote_outputs(
    files_with_sizes: list[dict],
    threshold_mb: int = 100,
    explicit_remote_globs: list[str] | None = None,
) -> dict:
    """Partition remote paths before transfer. AnnData always stays remote."""
    limit = _size_limit(threshold_mb)
    harvest, remote = [], []
    for file in files_with_sizes:
        path, size = file["path"], file["size_bytes"]
        if not isinstance(path, str) or not path or type(size) is not int or size < 0:
            raise ValueError("remote outputs need a path and a nonnegative byte size")
        normalized = path.removeprefix("./")
        if (
            size > limit
            or path.lower().endswith(".h5ad")
            or any(
                fnmatch.fnmatchcase(normalized, pattern.removeprefix("./"))
                or fnmatch.fnmatchcase(normalized.rsplit("/", 1)[-1], pattern)
                for pattern in explicit_remote_globs or ()
            )
        ):
            uri = file.get("remote_uri")
            if not uri:
                alias = file.get("host") or file.get("provider", "").removeprefix(
                    "ssh:"
                )
                uri = (
                    f"ssh://{alias}/{quote(path.lstrip('/'))}"
                    if alias
                    else f"ssh:{quote(path)}"
                )
            remote.append({"remote_uri": uri, "path": path, "size_bytes": size})
        else:
            harvest.append(file)
    return {"harvest_files": harvest, "left_on_remote_files": remote}


def build_detached_ssh_script(
    command: str, workdir: str, scheduler: str = "ssh_detached"
) -> str:
    """Build a POSIX-shell submission for an existing, job-specific directory."""
    if scheduler not in _SCHEDULERS:
        raise ValueError("unsupported scheduler")
    if not command.strip() or not workdir or "\0" in command or "\0" in workdir:
        raise ValueError("a command and working directory are required")
    worker = (
        "#!/bin/sh\n"
        'cd -- "$1" || exit 1\n'
        'printf "%s\\n" "$$" > .pid.tmp && mv -f .pid.tmp .pid || exit 1\n'
        f"sh -c {shlex.quote(command)}\n"
        "rc=$?\n"
        'printf "%s\\n" "$rc" > .exit_code.tmp && mv -f .exit_code.tmp .exit_code || exit 1\n'
        'exit "$rc"\n'
    )
    wrapper = '"$job_dir/.osd-job/run.sh"'
    job_dir = '"$job_dir"'
    if scheduler == "ssh_detached":
        launch = (
            "if command -v setsid >/dev/null 2>&1; then\n"
            f"  nohup setsid sh {wrapper} {job_dir} </dev/null >.osd-job/output.log 2>&1 &\n"
            "else\n"
            f"  nohup sh {wrapper} {job_dir} </dev/null >.osd-job/output.log 2>&1 &\n"
            "fi\n"
        )
    else:
        if scheduler == "at":
            submit = "at now < .osd-job/at.sh"
            # at preserves its submission directory when starting the job.
            at_script = 'exec sh .osd-job/run.sh "$(pwd -P)"\n'
        else:
            submit = (
                f"sbatch {wrapper} {job_dir}"
                if scheduler == "slurm"
                else f"qsub {wrapper}"
            )
            at_script = ""
        if scheduler == "pbs":
            worker = worker.replace('"$1"', '"${PBS_O_WORKDIR:?}"', 1)
        launch = (
            (
                f"printf '%s' {shlex.quote(at_script)} > .osd-job/at.sh || exit 1\n"
                if at_script
                else ""
            )
            + f"if {submit} >.osd-job/submission.tmp 2>&1; then\n"
            "  mv -f .osd-job/submission.tmp .osd-job/submission\n"
            "else\n"
            "  cat .osd-job/submission.tmp >&2\n"
            "  rm -f .osd-job/run.sh .osd-job/at.sh .osd-job/submission.tmp\n"
            "  rmdir .osd-job\n"
            "  exit 1\n"
            "fi\n"
        )
    return (
        "umask 077\n"
        f"cd -- {shlex.quote(workdir)} || exit 1\n"
        "job_dir=$(pwd -P) || exit 1\n"
        "mkdir .osd-job || exit 1\n"
        f"printf '%s' {shlex.quote(worker)} > .osd-job/run.sh || exit 1\n" + launch
    )
