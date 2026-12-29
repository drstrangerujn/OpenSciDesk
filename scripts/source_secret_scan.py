#!/usr/bin/env python3
"""Fail closed on credential-shaped material in the release source tree.

The scanner is intentionally dependency-free and reports only detector names,
paths, and line numbers; it never echoes a matching secret.  Git is used only
to select tracked and non-ignored candidate files.  A deterministic filesystem
fallback keeps source archives and minimal release environments scannable.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    detector: str


_TEXT_DETECTORS: tuple[tuple[str, re.Pattern[str], tuple[bytes, ...], bool], ...] = (
    (
        "private-key",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
        (b"PRIVATE KEY-----",),
        False,
    ),
    (
        "aws-access-key",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        (b"AKIA", b"ASIA"),
        False,
    ),
    (
        "github-token",
        re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
        (b"ghp_", b"gho_", b"ghu_", b"ghs_", b"ghr_"),
        False,
    ),
    (
        "openai-api-key",
        re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{24,}\b"),
        (b"sk-",),
        False,
    ),
    (
        "ark-api-key",
        re.compile(r"\bark-[0-9a-z](?:[0-9a-z-]{30,})\b", re.IGNORECASE),
        (b"ark-",),
        True,
    ),
    (
        "google-api-key",
        re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
        (b"AIza",),
        False,
    ),
    (
        "slack-token",
        re.compile(r"\bxox(?:b|p|a|r|s)-[0-9A-Za-z-]{20,}\b"),
        (b"xoxb-", b"xoxp-", b"xoxa-", b"xoxr-", b"xoxs-"),
        False,
    ),
    (
        "stripe-live-key",
        re.compile(r"\b(?:sk|rk)_live_[0-9A-Za-z]{20,}\b"),
        (b"_live_",),
        False,
    ),
)

_FORBIDDEN_FILENAMES = frozenset(
    {".env", ".npmrc", ".pypirc", "credentials.json", "service-account.json"}
)
_ALLOWED_ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})
# Exempt only these policy settings, with closed sets of literal values.
# A credential-key denylist misses proxy/registry URL userinfo, OTPs, client
# keys and future auth options. Unknown settings and syntax must still fail
# the filename gate; extending this allowlist requires deliberate review.
_NPMRC_POLICY_LINE = re.compile(
    r"""(?:
        engine-strict\s*=\s*(?:true|false)
        |audit-level\s*=\s*(?:info|low|moderate|high|critical|none)
    )""",
    re.VERBOSE,
)


def _npmrc_has_only_policy_settings(path: Path) -> bool:
    """Allow policy-only config; unreadable or invalid text fails closed."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    if "\0" in text:
        return False
    return all(
        _NPMRC_POLICY_LINE.fullmatch(line.strip())
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith((";", "#"))
    )


_FORBIDDEN_SUFFIXES = frozenset({".key", ".p12", ".pfx"})
_EXCLUDED_PARTS = frozenset(
    {
        ".git",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        "node_modules",
    }
)
_MAX_TEXT_BYTES = 8 * 1024 * 1024
_SYNTHETIC_TOKEN = re.compile(
    r"(?:^|[-_])(?:dummy|example|fake|synthetic|test)(?:[-_]|$)",
    re.IGNORECASE,
)


def _git_candidates(root: Path) -> list[Path] | None:
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return [
        root / Path(raw.decode("utf-8", "surrogateescape"))
        for raw in result.stdout.split(b"\0")
        if raw
    ]


def candidate_files(root: Path) -> list[Path]:
    """Return regular, non-symlink release candidates in stable order."""

    root = root.resolve()
    candidates = _git_candidates(root)
    # An *empty* git listing must fall back too, not just a failed one. Scanning
    # a directory that is inside a repository but entirely ignored by it — a
    # staged release bundle under .build/, say — makes `git ls-files` exit 0 with
    # no output, and taking that at face value scans zero files and reports a
    # clean pass. This scanner has to fail closed, so treat "git told me nothing"
    # exactly like "git told me it could not help".
    if not candidates:
        candidates = list(root.rglob("*"))
    selected: list[Path] = []
    for path in candidates:
        try:
            relative = path.relative_to(root)
        except ValueError:
            continue
        if any(part in _EXCLUDED_PARTS for part in relative.parts):
            continue
        if not path.is_file() or path.is_symlink():
            continue
        selected.append(path)
    return sorted(set(selected), key=lambda value: value.as_posix())


def _scan_with_count(root: Path) -> tuple[list[Finding], int]:
    root = root.resolve()
    candidates = candidate_files(root)
    findings: list[Finding] = []
    for path in candidates:
        relative = path.relative_to(root).as_posix()
        lower_name = path.name.casefold()
        if (
            (
                lower_name in _FORBIDDEN_FILENAMES
                and (
                    lower_name != ".npmrc" or not _npmrc_has_only_policy_settings(path)
                )
            )
            or (
                lower_name.startswith(".env.")
                and lower_name not in _ALLOWED_ENV_TEMPLATES
            )
            or path.suffix.casefold() in _FORBIDDEN_SUFFIXES
        ):
            findings.append(Finding(relative, 0, "credential-file"))
        try:
            with path.open("rb") as fh:
                if os.fstat(fh.fileno()).st_size > _MAX_TEXT_BYTES:
                    continue
                payload = fh.read(_MAX_TEXT_BYTES + 1)
        except OSError:
            findings.append(Finding(relative, 0, "unreadable-file"))
            continue
        if len(payload) > _MAX_TEXT_BYTES or b"\0" in payload[:8192]:
            continue
        lowered: bytes | None = None
        active: list[tuple[str, re.Pattern[str]]] = []
        for detector, pattern, gates, case_insensitive in _TEXT_DETECTORS:
            if case_insensitive:
                if lowered is None:
                    lowered = payload.lower()
                haystack = lowered
            else:
                haystack = payload
            if any(token in haystack for token in gates):
                active.append((detector, pattern))
        if not active:
            continue
        text = payload.decode("utf-8", "replace")
        matched_detectors = [
            (detector, pattern) for detector, pattern in active if pattern.search(text)
        ]
        if not matched_detectors:
            continue
        for line_number, line in enumerate(text.splitlines(), start=1):
            for detector, pattern in matched_detectors:
                if any(
                    _SYNTHETIC_TOKEN.search(match.group(0)) is None
                    for match in pattern.finditer(line)
                ):
                    findings.append(Finding(relative, line_number, detector))
    return findings, len(candidates)


def scan(root: Path) -> list[Finding]:
    findings, _count = _scan_with_count(root)
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="repository or unpacked source root (default: project root)",
    )
    args = parser.parse_args(argv)
    findings, count = _scan_with_count(args.root)
    if findings:
        for finding in findings:
            location = (
                f"{finding.path}:{finding.line}" if finding.line else finding.path
            )
            print(f"{location}: {finding.detector}", file=sys.stderr)
        print(
            f"source secret scan failed with {len(findings)} finding(s); matched values were suppressed",
            file=sys.stderr,
        )
        return 1
    print(f"source secret scan passed ({count} files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
