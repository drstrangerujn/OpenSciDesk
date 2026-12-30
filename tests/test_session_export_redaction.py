"""Export redaction skips strings that cannot hold a credential, and only those."""

from __future__ import annotations

import itertools
import random
import re
import sys

import pytest

from openai4s.server import session_package as package


def _every_pattern(text: str) -> str:
    """The redaction without the shortcut."""

    redacted = package._REDACTED
    text = package._redact_private_keys(text)
    text = package._BEARER_SECRET.sub(f"Bearer {redacted}", text)
    text = package._TOKEN_SECRET.sub(package._redact_token, text)
    text = package._NETRC_SECRET.sub(package._redact_netrc, text)
    text = package._ENV_SECRET.sub(package._redact_assignment, text)
    return package._JSON_SECRET.sub(lambda m: f'{m.group(1)}"{redacted}"', text)


def _check(texts) -> tuple[int, int]:
    total = changed = 0
    for text in texts:
        expected = _every_pattern(text)
        assert package._safe_text(text) == expected, repr(text)
        total += 1
        changed += expected != text
    return total, changed


_NAMES = (
    *(a + s + "key" for a in ("api", "private") for s in ("_", "-", "")),
    *(a + s + "token" for a in ("access", "auth") for s in ("_", "-", "")),
    *("token", "password", "passwd", "secret", "credential", "MY_TOKEN_2", "API_KEYS"),
)


def test_assignments_are_redacted_as_before():
    total, changed = _check(
        f"{before}{case(name)}{quote}{gap}{sign}{space}{value}"
        for name, case, quote, gap, sign, space, value, before in itertools.product(
            _NAMES,
            (str, str.upper, str.title),
            ("", '"', "'"),
            ("", " ", "\n\t", "\u00a0"),
            ("=", ":", "==", ""),
            ("", " "),
            ("v", '"a b"', "[REDACTED]", ""),
            ("", "x", "_", "蛋"),
        )
    )
    assert total > 50_000 and changed > 10_000


def test_tokens_are_redacted_as_before():
    prefixes = ("sk", "ark", "ghp", "gho", "github_pat", "hf", "xoxb", "xoxz", "Hf")
    bodies = ("abcdefg", "abcdefgh", "abcd.fgh", "abcdefgh-", "1234567_", "蛋abcdefgh")
    tokens = itertools.product(
        ("", "ta", "_", " ", "-", "/", "蛋"), prefixes, ("-", "_", "", " "), bodies
    )
    bearers = itertools.product(
        ("", "x", " ", "_"),
        ("Bearer", "bearer", "BEARER"),
        (" ", "\n", "", "\u2003"),
        ("abcdefg", "abcdefgh", "a/b+c=d~"),
    )
    # Assembled here so that no key-shaped literal appears in the repository.
    rule = "-" * 5
    keys = (
        f"{rule}BEGIN RSA PRIVATE KEY{rule}\nabc\n{rule}END RSA PRIVATE KEY{rule}",
        f"{rule}BEGIN PRIVATE KEY{rule}\nunfinished",
    )
    total, changed = _check([*map("".join, tokens), *map("".join, bearers), *keys])
    assert total > 1_500 and changed > 200


@pytest.mark.parametrize("seed", range(4))
def test_random_mixtures_are_redacted_as_before(seed):
    rng = random.Random(seed)
    words = (
        "api_key API-KEY ApiKey private-key access_token passwd PASSWORD secret "
        "credential TOKEN = : =\" :' ' \" Bearer sk- ark_ ghp_ github_pat_ hf_ "
        "xoxb- abcdefgh12345678 A.b-c_d~+/= -----BEGIN -----END PRIVATE KEY----- "
        "task- \n \t { } , ; # 蛋白质 \u017fecret to\u212aen ap\u0131_key \u0130 ß \x00 x==1"
    ).split(" ")
    _total, changed = _check(
        rng.choice(("", " ")).join(rng.choices(words, k=rng.randint(1, 14)))
        for _ in range(10_000)
    )
    assert changed > 100


def test_every_ascii_lookalike_is_known():
    """The shortcut lower-cases; these are where that and IGNORECASE differ."""

    letters = re.compile("[a-z]", re.IGNORECASE)
    found = [
        chr(code)
        for code in range(128, sys.maxunicode + 1)
        if letters.fullmatch(chr(code))
    ]
    assert tuple(found) == package._ASCII_LOOKALIKES


def test_the_shortcut_covers_these_patterns():
    """Changing a pattern means updating the literals ``_may_hold_secret`` uses."""

    assert [
        package._PRIVATE_KEY_BEGIN.pattern,
        package._PRIVATE_KEY_END.pattern,
        package._BEARER_SECRET.pattern,
        package._TOKEN_SECRET.pattern,
        package._NETRC_SECRET.pattern,
        package._ENV_SECRET.pattern,
        package._JSON_SECRET.pattern,
    ] == [
        r"-----BEGIN [^-\r\n]*PRIVATE KEY-----",
        r"-----END [^-\r\n]*PRIVATE KEY-----",
        r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}",
        r"(?i)\b(?:(?:sk|ark|ghp|gho|ghs|github_pat|hf|xox[baprs]|glpat|npm)[-_]"
        r"[A-Za-z0-9._-]{8,}|(?-i:AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{16,}))\b",
        r"(?im)(\b(?:machine\s+\S+|default\b)[^\n]*?\bpassword\s+)(\S+)",
        r"(?im)\b([A-Za-z0-9_]+)\s*=\s*"
        r"(\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|[^\s#;]+)",
        r"(?i)([\"']?(?:(?:aws[_-]?secret[_-]?)?access[_-]?key|api[_-]?key|"
        r"access[_-]?token|auth[_-]?token|password|passwd|secret|credential|"
        r"private[_-]?key)[\"']?\s*:\s*)"
        r"(\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|[^,}\]\s]+)",
    ]


def test_ordinary_source_skips_the_patterns():
    for text in (
        "df = sorted(rows, key=lambda row: row.token_count)",
        "tokens per second",
        "risk_assessment and task-scheduler-name",
    ):
        assert not package._may_hold_secret(text)


def test_repeated_strings_are_sanitized_the_same_at_every_place():
    secret = "SOME_API_KEY" + "=v"
    cell = {"source": "print(1)", "note": secret, "password": "x", "n": 1}
    value = {"checkpoints": [{"cells": (cell, dict(cell))}] * 3, "plain": "print(1)"}
    clean = {
        "source": "print(1)",
        "note": f"SOME_API_KEY={package._REDACTED}",
        "password": package._REDACTED,
        "n": 1,
    }
    assert package._sanitize(value) == {
        "checkpoints": [{"cells": [clean, clean]}] * 3,
        "plain": "print(1)",
    }
