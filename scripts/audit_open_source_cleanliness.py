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

    # Scan each distinct snapshot once. Keep the first revision for a repeated
    # location so a finding inherited by several commits appears only once.
    history: dict[tuple[str, str, int], Finding] = {}
    trees = set()
    snapshots = _git(root, "log", "--all", "HEAD", "--format=%H %T")
    for row in snapshots.decode("ascii").splitlines():
        revision, tree = row.split()
        if tree in trees:
            continue
        trees.add(tree)
        paths = _git(root, "ls-tree", "-rz", "--name-only", revision)
        for finding in (
            *_path_findings(paths, revision),
            *_text_findings(root, revision, owner_rules),
        ):
            history.setdefault((finding.path, finding.rule, finding.line), finding)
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
