#!/usr/bin/env python3
"""Audit tracked source and reachable Git history without printing matches.

Owner-supplied blocklist regexes ($OSD_AUDIT_BLOCKLIST_FILE, else
~/.openscidesk/owner-audit-blocklist.txt when it exists) are reloaded from
disk on every scan. Findings and errors carry rule names only — never
pattern values.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_TEXT_RULES = {
    "provider-key": r"(sk-(ant|proj)-|nvapi-|tvly-)[a-z0-9_-]{12,}|AIzaSy[a-z0-9_-]{20,}",
    "private-key": r"-----BEGIN (OPENSSH |RSA |EC |DSA |ENCRYPTED )?" r"PRIVATE KEY-----",
    "bearer-token": r"Bearer[ \t]+[a-z0-9_+=./~-]{20,}",
    "private-ip": (
        r"(^|[^a-z0-9_.])"
        r"(10\.0\.3|100\.100\.[0-9]{1,3})"
        r"\.[0-9]{1,3}([^a-z0-9_.]|$)"
    ),
    "private-domain": (
        r"[a-z0-9-]\.(internal|lan|corp|home\.arpa)([^a-z0-9_.-]|$)"
    ),
    "personal-email": (
        r"[a-z0-9_%+-]@(gmail\.com|outlook\.com|hotmail\.com|qq\.com"
        r"|163\.com|126\.com|icloud\.com|proton\.me|protonmail\.com)([^a-z0-9_.-]|$)"
    ),
    "proprietary-skill": r"""^[ \t]*license[ \t]*:[ \t]*["']?Proprietary([^a-z0-9_-]|$)""",
    "upstream-telemetry": r"https?://log\.openai4s\.org([/:]|$)",
}
for _idx, _extra in enumerate(filter(None, os.environ.get("OSD_AUDIT_EXTRA_PATTERNS", "").splitlines()), 1):
    _TEXT_RULES[f"custom-{_idx}"] = _extra
# Git and Python use the same ASCII patterns. Expand tabs for Git's ERE.
_TEXT_RULES = {name: pattern.replace(r"\t", "\t") for name, pattern in _TEXT_RULES.items()}
_MATCH = {
    name: re.compile(pattern, re.IGNORECASE | re.ASCII)
    for name, pattern in _TEXT_RULES.items()
}
_GREP_RECORD = re.compile(rb"([^\0]+)\0([0-9]+)\0([^\n]*)\n")
_REMOVED_MODULES = {"mhs_lab", "mhs_lab_routes", "typesafe"}
_OPAQUE_SUFFIXES = {
    ".a", ".apk", ".bin", ".deb", ".dll", ".dmg", ".dylib", ".exe",
    ".jar", ".msi", ".rpm", ".so", ".wasm", ".whl", ".zip",
}
_SECRET_SUFFIXES = {".key", ".p12", ".pfx"}
_REQUIRED = ("LICENSE", "NOTICE", "README.md", "README_zh.md")
_SECURITY_CANDIDATES = (".github/SECURITY.md", "SECURITY.md")
_ATTRIBUTIONS = (
    "PKU-YuanGroup/OpenAI4S",
    "zotero-docx",
    "K-Dense-AI/k-dense-byok",
    "synthetic-sciences/openscience",
)


_HOST_DOCKER_INTERNAL_RE = re.compile(
    r"(?<![a-z0-9_.-])host\.docker\.internal(?![a-z0-9_.-])",
    re.IGNORECASE | re.ASCII,
)


def _line_has_non_docker_internal(
    root: Path, path: str, line_no: int, *, staged: bool
) -> bool:
    try:
        if staged:
            raw = _git(root, "show", f":{path}")
        else:
            raw = (root / path).read_bytes()
        lines = raw.decode("utf-8", errors="replace").split("\n")
        if 1 <= line_no <= len(lines):
            stripped = _HOST_DOCKER_INTERNAL_RE.sub("", lines[line_no - 1])
            return bool(_MATCH["private-domain"].search(stripped))
    except (AuditError, OSError):
        pass
    return True


@dataclass(frozen=True)
class Finding:
    path: str
    rule: str
    line: int = 0
    revision: str | None = None


class AuditError(Exception):
    """The requested Git data could not be audited."""


_BLOCKLIST_ENV = "OSD_AUDIT_BLOCKLIST_FILE"
_BLOCKLIST_DEFAULT = Path("~/.openscidesk/owner-audit-blocklist.txt")


def _owner_blocklist_rules() -> dict[str, re.Pattern[str]]:
    """Owner blocklist regexes, reloaded from disk on every scan.

    Reads $OSD_AUDIT_BLOCKLIST_FILE when set, else the default
    ``~/.openscidesk/owner-audit-blocklist.txt`` when it exists. Blank lines
    and ``#``-comment lines are skipped; every remaining line is one regex,
    named ``owner-blocklist-N`` in file order. A malformed line aborts the
    audit naming the file and line number only — pattern values never reach
    findings, errors, or output.
    """
    env_path = os.environ.get(_BLOCKLIST_ENV, "").strip()
    path = Path(env_path).expanduser() if env_path else _BLOCKLIST_DEFAULT.expanduser()
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        if not env_path:
            return {}
        raise AuditError("configured owner blocklist file was not found") from None
    except (OSError, UnicodeError):
        raise AuditError("could not read owner blocklist file") from None
    rules: dict[str, re.Pattern[str]] = {}
    for number, raw in enumerate(lines, 1):
        pattern = raw.strip().replace(r"\t", "\t")
        if not pattern or pattern.startswith("#"):
            continue
        try:
            compiled = re.compile(pattern, re.IGNORECASE | re.ASCII)
        except re.error:
            raise AuditError(
                f"invalid owner blocklist regex at {path}:{number}"
            ) from None
        rules[f"owner-blocklist-{len(rules) + 1}"] = compiled
    return rules


def _git(
    root: Path, *args: str, allow_no_matches: bool = False, input_data: bytes | None = None
) -> bytes:
    result = subprocess.run(
        ["git", "--no-replace-objects", *args],
        cwd=root,
        env={**os.environ, "LC_ALL": "C"},
        input=input_data,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0 and not (allow_no_matches and result.returncode == 1):
        raise AuditError(f"git {args[0]} exited with status {result.returncode}")
    return result.stdout


def _text_findings(
    root: Path,
    revision: str | None,
    owner_rules: dict[str, re.Pattern[str]],
    *,
    staged: bool = False,
):
    matches = _git(
        root,
        "grep",
        "--threads=2",
        "--no-textconv",
        "--no-color",
        "-IinzoE",
        *(["--cached"] if staged else []),
        "-e",
        "|".join(f"({pattern})" for pattern in _TEXT_RULES.values()),
        *([revision] if revision else []),
        "--",
        allow_no_matches=True,
    )
    for record in _GREP_RECORD.finditer(matches):
        name, line, match = record.groups()
        path = os.fsdecode(name).split(":", 1)[1] if revision else os.fsdecode(name)
        value = match.decode("utf-8", errors="replace")
        for rule, pattern in _MATCH.items():
            if not pattern.search(value):
                continue
            if rule == "proprietary-skill" and Path(path).name != "SKILL.md":
                continue
            if rule in {"provider-key", "bearer-token", "private-ip", "private-domain"} and (
                path.startswith("tests/")
                or path.endswith((".test.ts", ".test.tsx", ".env.example"))
            ):
                continue
            if rule == "private-domain" and (
                path.startswith(("docs/", "openai4s/server/webui/", "frontend/src/features/timeline/"))
                or path in {
                    "openai4s/doctor.py",
                    "openai4s/endpoint_identity.py",
                    "openai4s/llm/capabilities.py",
                    "openai4s/server/package_runtime.py",
                    "openai4s/server/session_branching.py",
                }
            ):
                continue
            if (
                rule == "private-domain"
                and revision is None
                and value.lower().startswith("r." + "internal")
                and not _line_has_non_docker_internal(
                    root, path, int(line), staged=staged
                )
            ):
                continue
            if rule == "personal-email" and path in {
                ".github/CODE_OF_CONDUCT.md",
                "scripts/update_contributors.py",
            }:
                continue
            if rule == "upstream-telemetry" and (
                revision is not None
                or path.startswith(("tests/", "docs/"))
                or Path(path).suffix == ".md"
            ):
                continue
            if revision is not None and path.startswith("openai4s/mhs_lab/"):
                continue
            if rule == "private-ip":
                octets = re.search(r"[0-9]+(?:\.[0-9]+){3}", value)
                if octets is None or any(int(part) > 255 for part in octets[0].split(".")):
                    continue
            yield Finding(path, rule, int(line), revision)


    if owner_rules:
        matches = _git(
            root,
            "grep",
            "--threads=2",
            "--no-textconv",
            "--no-color",
            "-IinzP",
            *(["--cached"] if staged else []),
            "-f",
            "-",
            *([revision] if revision else []),
            "--",
            allow_no_matches=True,
            input_data="".join(f"{pattern.pattern}\n" for pattern in owner_rules.values()).encode(),
        )
        for record in _GREP_RECORD.finditer(matches):
            name, line, match = record.groups()
            path = os.fsdecode(name).split(":", 1)[1] if revision else os.fsdecode(name)
            value = match.decode("utf-8", errors="replace")
            for rule, pattern in owner_rules.items():
                if pattern.search(value):
                    yield Finding(path, rule, int(line), revision)


def _path_findings(paths: bytes, revision: str | None):
    for raw_path in paths.split(b"\0"):
        if not raw_path:
            continue
        path = Path(os.fsdecode(raw_path))
        if revision is None and (
            _REMOVED_MODULES.intersection(path.parts[:-1]) or path.stem in _REMOVED_MODULES
        ):
            yield Finding(path.as_posix(), "removed-module", revision=revision)
        if path.suffix.lower() in _OPAQUE_SUFFIXES or ".so." in path.name.lower():
            yield Finding(path.as_posix(), "opaque-binary", revision=revision)
        if path.suffix.lower() in _SECRET_SUFFIXES or path.name in {
            ".env", "credentials.json", "service-account.json"
        }:
            yield Finding(path.as_posix(), "credential-file", revision=revision)


def _document_findings(root: Path):
    for name in _REQUIRED:
        path = root / name
        if not path.is_file() or path.is_symlink():
            yield Finding(name, "required-document")
            continue
        body = path.read_text(encoding="utf-8").strip()
        if not body:
            yield Finding(name, "required-document")
        elif name == "LICENSE" and not (
            body.startswith("MIT License") and "Permission is hereby granted" in body
        ):
            yield Finding(name, "mit-license")
        elif name == "NOTICE" and any(source not in body for source in _ATTRIBUTIONS):
            yield Finding(name, "required-attribution")


    security_path = next(
        (
            root / candidate
            for candidate in _SECURITY_CANDIDATES
            if (root / candidate).is_file() and not (root / candidate).is_symlink()
        ),
        None,
    )
    if security_path is None or not security_path.read_text(encoding="utf-8").strip():
        yield Finding(_SECURITY_CANDIDATES[0], "required-document")


_HISTORY_LITERAL_GATES: dict[str, tuple[bytes, ...]] = {
    "provider-key": (b"sk-ant-", b"sk-proj-", b"nvapi-", b"tvly-", b"aizasy"),
    "private-key": (b"private key-----",),
    "bearer-token": (b"bearer ", b"bearer\t"),
    "private-ip": (b"10.0.3.", b"100.100."),
    "private-domain": (b".internal", b".lan", b".corp", b".home.arpa"),
    "personal-email": (
        b"@gmail.com",
        b"@outlook.com",
        b"@hotmail.com",
        b"@qq.com",
        b"@163.com",
        b"@126.com",
        b"@icloud.com",
        b"@proton.me",
        b"@protonmail.com",
    ),
    "proprietary-skill": (b"proprietary",),
}
_PRIVATE_DOMAIN_ALLOWLIST = frozenset(
    {
        "openai4s/doctor.py",
        "openai4s/endpoint_identity.py",
        "openai4s/llm/capabilities.py",
        "openai4s/server/package_runtime.py",
        "openai4s/server/session_branching.py",
    }
)
_OCTET_RE = re.compile(r"[0-9]+(?:\.[0-9]+){3}")


def _rule_exempt(path: str, rule: str, revision: str | None) -> bool:
    if rule == "proprietary-skill" and Path(path).name != "SKILL.md":
        return True
    if rule in {"provider-key", "bearer-token", "private-ip", "private-domain"} and (
        path.startswith("tests/")
        or path.endswith((".test.ts", ".test.tsx", ".env.example"))
    ):
        return True
    if rule == "private-domain" and (
        path.startswith(
            ("docs/", "openai4s/server/webui/", "frontend/src/features/timeline/")
        )
        or path in _PRIVATE_DOMAIN_ALLOWLIST
    ):
        return True
    if rule == "personal-email" and path in {
        ".github/CODE_OF_CONDUCT.md",
        "scripts/update_contributors.py",
    }:
        return True
    if rule == "upstream-telemetry" and (
        revision is not None
        or path.startswith(("tests/", "docs/"))
        or Path(path).suffix == ".md"
    ):
        return True
    if revision is not None and path.startswith("openai4s/mhs_lab/"):
        return True
    return False


def _parse_tree(body: bytes) -> list[tuple[bytes, str, str]]:
    entries: list[tuple[bytes, str, str]] = []
    pos = 0
    total = len(body)
    while pos < total:
        sp = body.index(b" ", pos)
        nul = body.index(b"\0", sp + 1)
        mode = body[pos:sp]
        name = os.fsdecode(body[sp + 1 : nul])
        sha = body[nul + 1 : nul + 21].hex()
        entries.append((mode, name, sha))
        pos = nul + 21
    return entries


def _cat_file_read(proc: subprocess.Popen[bytes], sha: str) -> tuple[str, bytes] | None:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(sha.encode("ascii") + b"\n")
    proc.stdin.flush()
    header = proc.stdout.readline()
    if not header:
        raise AuditError("git cat-file exited unexpectedly")
    parts = header.rstrip(b"\n").split()
    if len(parts) >= 2 and parts[1] == b"missing":
        return None
    if len(parts) != 3:
        raise AuditError("git cat-file returned an invalid header")
    obj_type = parts[1].decode("ascii")
    size = int(parts[2])
    body = proc.stdout.read(size)
    if len(body) != size:
        raise AuditError("git cat-file returned truncated object data")
    proc.stdout.read(1)  # trailing newline
    return obj_type, body


def _scan_blob_history_rules(
    body: bytes,
    owner_multiline: dict[str, re.Pattern[str]],
    history_rules: list[tuple[str, re.Pattern[str], tuple[bytes, ...] | None]],
) -> list[tuple[str, int, bool]]:
    if b"\0" in body[:8000]:
        return []
    lowered = body.lower()
    active_builtin: list[tuple[str, re.Pattern[str]]] = []
    for rule, pattern, gates in history_rules:
        if gates is None or any(g in lowered for g in gates):
            active_builtin.append((rule, pattern))
    if not active_builtin and not owner_multiline:
        return []
    text = body.decode("utf-8", errors="replace")
    matched_builtin = [
        (rule, pattern) for rule, pattern in active_builtin if pattern.search(text)
    ]
    matched_owner = [
        (rule, pattern)
        for rule, pattern in owner_multiline.items()
        if pattern.search(text)
    ]
    if not matched_builtin and not matched_owner:
        return []
    hits: list[tuple[str, int, bool]] = []
    seen_hits: set[tuple[str, int, bool]] = set()
    for line_no, line in enumerate(text.split("\n"), 1):
        for rule, pattern in matched_builtin:
            m = pattern.search(line)
            if not m:
                continue
            if rule == "private-domain":
                stripped = _HOST_DOCKER_INTERNAL_RE.sub("", line)
                if not pattern.search(stripped):
                    continue
            if rule == "private-ip":
                octets = _OCTET_RE.search(m.group(0))
                if octets is None or any(int(p) > 255 for p in octets[0].split(".")):
                    continue
            key = (rule, line_no, False)
            if key not in seen_hits:
                seen_hits.add(key)
                hits.append(key)
        for rule, pattern in matched_owner:
            if pattern.search(line):
                key = (rule, line_no, True)
                if key not in seen_hits:
                    seen_hits.add(key)
                    hits.append(key)
    return hits


def _scan_history_blobs(
    root: Path,
    snapshots: list[tuple[str, str]],
    owner_rules: dict[str, re.Pattern[str]],
) -> dict[tuple[str, str, int], Finding]:
    # Preserve exact revision attribution across duplicate trees and multi-path
    # blobs via a subtree-cached single git cat-file --batch session.
    proc = subprocess.Popen(
        ["git", "--no-replace-objects", "cat-file", "--batch"],
        cwd=root,
        env={**os.environ, "LC_ALL": "C"},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    tree_cache: dict[str, list[tuple[bytes, str, str]]] = {}
    visited_subtrees: set[tuple[str, str]] = set()
    seen_root_trees: set[str] = set()
    path_checked: set[str] = set()
    blob_first_paths: dict[str, dict[str, str]] = {}
    history: dict[tuple[str, str, int], Finding] = {}
    try:
        for revision, root_tree in snapshots:
            if root_tree in seen_root_trees:
                continue
            seen_root_trees.add(root_tree)
            stack: list[tuple[str, str]] = [(root_tree, "")]
            while stack:
                tree_sha, prefix = stack.pop()
                visit_key = (tree_sha, prefix)
                if visit_key in visited_subtrees:
                    continue
                visited_subtrees.add(visit_key)
                entries = tree_cache.get(tree_sha)
                if entries is None:
                    obj = _cat_file_read(proc, tree_sha)
                    if obj is None or obj[0] != "tree":
                        raise AuditError(f"could not read tree object {tree_sha}")
                    entries = _parse_tree(obj[1])
                    tree_cache[tree_sha] = entries
                for mode, name, sha in entries:
                    full_path = f"{prefix}{name}" if prefix else name
                    if mode == b"40000":
                        stack.append((sha, f"{full_path}/"))
                        continue
                    if full_path not in path_checked:
                        path_checked.add(full_path)
                        for finding in _path_findings(os.fsencode(full_path), revision):
                            history.setdefault(
                                (finding.path, finding.rule, finding.line), finding
                            )
                    if mode in (b"100644", b"100755", b"120000"):
                        blob_first_paths.setdefault(sha, {}).setdefault(
                            full_path, revision
                        )

        history_rules: list[tuple[str, re.Pattern[str], tuple[bytes, ...] | None]] = [
            (
                name,
                re.compile(pattern, re.IGNORECASE | re.ASCII | re.MULTILINE),
                _HISTORY_LITERAL_GATES.get(name),
            )
            for name, pattern in _TEXT_RULES.items()
            if name != "upstream-telemetry"
        ]
        owner_multiline = {
            name: re.compile(pat.pattern, re.IGNORECASE | re.ASCII | re.MULTILINE)
            for name, pat in owner_rules.items()
        }
        # Pre-order revision ranks so multi-path blobs retain the earliest
        # commit in `git log --all HEAD --format=%H %T` order.
        rev_rank = {rev: idx for idx, (rev, _tree) in enumerate(snapshots)}
        for blob_sha, path_revs in blob_first_paths.items():
            obj = _cat_file_read(proc, blob_sha)
            if obj is None or obj[0] != "blob":
                continue
            raw_hits = _scan_blob_history_rules(
                obj[1], owner_multiline, history_rules
            )
            if not raw_hits:
                continue
            for path, first_rev in path_revs.items():
                for rule, line_no, is_owner in raw_hits:
                    if not is_owner and _rule_exempt(path, rule, first_rev):
                        continue
                    key = (path, rule, line_no)
                    existing = history.get(key)
                    if existing is None or (
                        existing.revision is not None
                        and rev_rank.get(first_rev, 0)
                        < rev_rank.get(existing.revision, 0)
                    ):
                        history[key] = Finding(path, rule, line_no, first_rev)
    finally:
        if proc.stdin is not None:
            proc.stdin.close()
        proc.wait()
    if proc.returncode != 0:
        raise AuditError(f"git cat-file exited with status {proc.returncode}")
    return history


def scan(root: Path) -> list[Finding]:
    if _git(root, "rev-parse", "--show-prefix").strip():
        raise AuditError("run the audit at the repository root")
    if _git(root, "rev-parse", "--is-shallow-repository").strip() == b"true":
        raise AuditError("a shallow checkout cannot supply complete history")

    owner_rules = _owner_blocklist_rules()

    findings = set(_document_findings(root))
    findings.update(_path_findings(_git(root, "ls-files", "-z"), None))
    findings.update(_text_findings(root, None, owner_rules))
    findings.update(_text_findings(root, None, owner_rules, staged=True))

    # Scan each unique blob once while preserving per-path exemptions and
    # earliest commit attribution in reachable history (excluding ephemeral
    # local refs/t3/* checkpoints).
    snapshots_raw = _git(
        root, "log", "--exclude=refs/t3/*", "--all", "HEAD", "--format=%H %T"
    )
    snapshots = [
        (parts[0], parts[1])
        for row in snapshots_raw.decode("ascii").splitlines()
        if (parts := row.split()) and len(parts) == 2
    ]
    history = _scan_history_blobs(root, snapshots, owner_rules)
    findings.update(history.values())
    return sorted(
        findings,
        key=lambda item: (item.revision is not None, item.path, item.line, item.rule),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print structured results")
    args = parser.parse_args()
    try:
        findings = scan(ROOT)
    except (AuditError, OSError, UnicodeError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "findings": [], "error": str(exc)}))
        else:
            print(f"Audit could not complete: {exc}")
        return 2

    if args.json:
        print(json.dumps({
            "ok": not findings,
            "findings": [asdict(item) for item in findings],
        }))
    else:
        for item in findings:
            location = f"{item.revision}:{item.path}" if item.revision else item.path
            if item.line:
                location += f":{item.line}"
            print(f"{location!r}: {item.rule}")
        print(f"Open-source audit: {len(findings)} finding(s).")
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
