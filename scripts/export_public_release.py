#!/usr/bin/env python3
"""Export a single clean, privacy-audited public Git repository snapshot from HEAD."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STRIP_PATHS = (
    "docs/progress",
    "docs/plans",
    "CLAUDE.md",
    "AGENTS.md",
    ".mailmap",
    ".github/dependabot.yml",
)
FORBIDDEN_METADATA_RE = re.compile(
    r"co-authored-by|claude|codex|anthropic|antigravity|gemini"
    r"|@qq\.com|@163\.com|@126\.com|\broot@|\bmyDE\b",
    re.IGNORECASE,
)


def _run(
    cmd: list[str],
    cwd: Path,
    *,
    env: dict[str, str] | None = None,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=merged_env,
        check=True,
        text=True,
        capture_output=capture,
    )


def _du_h(path: Path) -> str:
    out = _run(["du", "-sh", str(path)], cwd=path.parent, capture=True).stdout.strip()
    return out.split()[0] if out else "?"


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def export_public_release(
    *,
    source_root: Path,
    out_dir: Path,
    version: str,
    author_name: str,
    author_email: str,
    tag: str | None = None,
) -> None:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.NamedTemporaryFile(suffix=".tar") as tmp_tar:
        _run(["git", "archive", "--format=tar", "-o", tmp_tar.name, "HEAD"], cwd=source_root)
        with tarfile.open(tmp_tar.name, "r") as tar:
            tar.extractall(out_dir, filter="data")

    for rel in STRIP_PATHS:
        _remove_path(out_dir / rel)

    git_env = {
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": author_name,
        "GIT_COMMITTER_EMAIL": author_email,
    }
    _run(["git", "init", "-b", "main"], cwd=out_dir, capture=True)
    _run(["git", "config", "user.name", author_name], cwd=out_dir)
    _run(["git", "config", "user.email", author_email], cwd=out_dir)
    _run(["git", "config", "commit.gpgsign", "false"], cwd=out_dir)
    _run(["git", "config", "tag.gpgsign", "false"], cwd=out_dir)
    _run(["git", "add", "-A"], cwd=out_dir)
    _run(["git", "commit", "-q", "-m", f"OpenSciDesk v{version}"], cwd=out_dir, env=git_env)
    if tag:
        _run(["git", "tag", tag], cwd=out_dir, env=git_env)
    _run(["git", "gc", "--prune=now", "--quiet"], cwd=out_dir)

    # Mandatory verification gates inside the exported repository.
    _run([sys.executable, "scripts/source_secret_scan.py"], cwd=out_dir)
    _run([sys.executable, "scripts/audit_open_source_cleanliness.py"], cwd=out_dir)
    _run([sys.executable, "scripts/check_css_tokens.py"], cwd=out_dir)

    identities = _run(
        ["git", "log", "--all", "--format=%H\t%an\t%ae\t%cn\t%ce\t%s"],
        cwd=out_dir,
        capture=True,
    ).stdout.strip().splitlines()
    if len(identities) != 1:
        raise RuntimeError(f"Expected 1 clean commit, got {len(identities)}")
    sha, a_name, a_email, c_name, c_email, subject = identities[0].split("\t", 5)
    if (a_name, a_email, c_name, c_email) != (author_name, author_email, author_name, author_email):
        raise RuntimeError(f"Unexpected commit author/committer: {identities[0]}")

    full_meta = _run(
        ["git", "log", "--all", "--format=%B%n%an <%ae>%n%cn <%ce>"],
        cwd=out_dir,
        capture=True,
    ).stdout
    bad = FORBIDDEN_METADATA_RE.search(full_meta)
    if bad:
        raise RuntimeError(f"Forbidden identity/AI marker in commit metadata: {bad.group(0)!r}")

    ls_out = _run(["git", "ls-tree", "-r", "-l", "HEAD"], cwd=out_dir, capture=True).stdout.splitlines()
    sized = []
    for row in ls_out:
        parts = row.split(maxsplit=4)
        if len(parts) == 5 and parts[3].isdigit():
            sized.append((int(parts[3]), parts[4]))
    sized.sort(reverse=True)

    print(f"Exported clean public repository to: {out_dir}")
    print(f"Total size: {_du_h(out_dir)} (.git: {_du_h(out_dir / '.git')})")
    print(f"Commit: {sha} {a_name} <{a_email}> | {c_name} <{c_email}> | {subject}")
    if tag:
        print(f"Tag: {tag}")
    print("Top 5 largest tracked files:")
    for nbytes, path in sized[:5]:
        print(f"  {nbytes / 1048576:.2f} MiB  {path}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path, help="Output directory for clean public Git repo")
    parser.add_argument("--version", required=True, help="Release version (e.g. 0.1.0)")
    parser.add_argument("--author-name", default="drstrangerujn", help="Git commit author/committer name")
    parser.add_argument(
        "--author-email",
        default="16444402+drstrangerujn@users.noreply.github.com",
        help="Git commit author/committer email",
    )
    parser.add_argument("--tag", default="", help="Optional Git tag to create (e.g. v0.1.0)")
    args = parser.parse_args()

    export_public_release(
        source_root=ROOT,
        out_dir=args.out.expanduser().resolve(),
        version=args.version,
        author_name=args.author_name,
        author_email=args.author_email,
        tag=args.tag or None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
