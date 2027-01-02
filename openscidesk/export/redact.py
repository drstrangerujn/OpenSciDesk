"""Strictly linear O(n) pre-flight secret and PII redaction gate."""

from __future__ import annotations

import functools
import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal

Action = Literal["block", "ask", "auto"]
_ACTION_PRIORITY: dict[Action, int] = {"block": 0, "ask": 1, "auto": 2}

_WORD_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
_IDENT_CHARS = _WORD_CHARS | frozenset("-")
_EMAIL_LEFT_CHARS = _WORD_CHARS | frozenset(".+-")
_EMAIL_RIGHT_CHARS = _WORD_CHARS | frozenset(".-")
_URL_AUTH_STOP = frozenset(" \t\r\n/\"'<>`")
_URL_USER_BAD = frozenset(" \t\r\n/:@\"'<>`")
_DIGITS = frozenset("0123456789")
_UPPER_IDENT = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
_KEY_LABEL = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ ")
_B64URL_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")

# Whole-word secret key vocabulary (avoids "tokenizer", "secreted", bare "KEY").
_STRONG_SECRET_WORDS = frozenset(
    {
        "secret",
        "secrets",
        "token",
        "tokens",
        "password",
        "passwd",
        "pwd",
        "apikey",
        "passphrase",
        "credential",
        "credentials",
        "authkey",
        "privatekey",
    }
)
_PASSWORD_WORDS = frozenset({"password", "passwd", "pwd", "passphrase", "pass"})
_KEY_SECRET_PREFIXES = frozenset(
    {
        "api",
        "access",
        "secret",
        "private",
        "auth",
        "signing",
        "client",
        "app",
        "master",
        "encryption",
        "service",
        "bearer",
        "oauth",
        "session",
        "webhook",
        "stripe",
        "openai",
        "anthropic",
        "gemini",
        "aws",
        "gcp",
        "azure",
        "github",
        "gitlab",
        "hf",
        "db",
    }
)
_PASS_PREFIXES = frozenset(
    {
        "db",
        "pg",
        "postgres",
        "mysql",
        "mariadb",
        "mongo",
        "redis",
        "smtp",
        "imap",
        "auth",
        "ssh",
        "ftp",
        "sftp",
        "admin",
        "root",
        "user",
        "proxy",
        "login",
        "sql",
        "app",
        "api",
        "mail",
        "ldap",
        "vpn",
        "basic",
    }
)
_NON_SECRET_SUFFIXES = frozenset(
    {
        "name",
        "names",
        "type",
        "kind",
        "mode",
        "field",
        "col",
        "column",
        "path",
        "file",
        "dir",
        "url",
        "uri",
        "len",
        "length",
        "size",
        "count",
        "limit",
        "max",
        "min",
        "timeout",
        "ttl",
        "expiry",
        "expires",
        "format",
        "encoding",
        "alg",
        "algorithm",
        "header",
        "prefix",
        "suffix",
        "label",
        "title",
        "desc",
        "description",
        "enabled",
        "required",
        "valid",
        "status",
        "state",
        "class",
        "model",
        "version",
        "id",
        "ids",
        "idx",
        "index",
        "filter",
    }
)
_NON_SECRET_VALUES = frozenset(
    {
        "true",
        "false",
        "none",
        "null",
        "undefined",
        "nan",
        "inf",
        "placeholder",
        "changeme",
        "example",
        "default",
        "unknown",
        "redacted",
        "removed",
        "your_api_key",
        "your-api-key",
        "your_secret",
        "your-secret",
        "your_token",
        "your-token",
    }
)
_NON_EMAIL_TLDS = frozenset(
    {
        "data",
        "ident",
        "frame",
        "table",
        "matrix",
        "counts",
        "scale",
        "slot",
        "slots",
        "list",
        "vec",
        "df",
        "csv",
        "tsv",
        "json",
        "yaml",
        "yml",
        "txt",
        "md",
        "py",
        "rds",
        "rda",
        "h5ad",
        "png",
        "jpg",
        "jpeg",
        "pdf",
        "svg",
        "xml",
        "html",
        "css",
        "js",
        "ts",
        "sql",
        "log",
        "gz",
        "zip",
        "tar",
        "bak",
        "tmp",
        "cfg",
        "ini",
        "env",
        "lock",
        "assay",
        "assays",
        "genes",
        "cells",
        "exprs",
        "pheno",
        "feature",
        "features",
    }
)
_SEURAT_SLOTS = frozenset(
    {
        "meta.data",
        "active.ident",
        "active.assay",
        "project.name",
        "scale.data",
        "raw.data",
        "var.genes",
        "cell.names",
        "dr.list",
    }
)
_SNAKE_OR_KEBAB_WORDS_RE = re.compile(r"\A[a-z]{2,}(?:[_-][a-z]{2,})+\Z")
_ASSIGN_KEY_RE = re.compile(r"(?<![A-Za-z0-9_-])([A-Za-z0-9_-]{3,64})(?:\\?[\"'])?\]?[ \t]*([:=])(?!=)")
_CAMEL_SPLIT_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|[0-9]+")
_MAX_ASSIGN_VALUE_LEN = 16_384
_UNQUOTED_VAL_RE = re.compile(r"[^\s\"'`,;})\]#]+")
_DQ_VAL_RE = re.compile(r'[^"\\\r\n]*(?:\\[^\r\n][^"\\\r\n]*)*')
_SQ_VAL_RE = re.compile(r"[^'\\\r\n]*(?:\\[^\r\n][^'\\\r\n]*)*")

# Fixed-prefix disjoint patterns with zero nested quantifiers or backtracking traps.
_PROVIDER_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"sk-(?:ant-|proj-|svcacct-)?[A-Za-z0-9_-]{20,}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|gh[pousr]_[A-Za-z0-9]{36,}"
    r"|github_pat_[A-Za-z0-9_]{40,}"
    r"|glpat-[A-Za-z0-9_-]{20,}"
    r"|npm_[A-Za-z0-9]{20,}"
    r"|SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"
    r"|hf_[A-Za-z0-9]{30,}"
    r"|xox[abprs]-[A-Za-z0-9_-]{10,}"
    r"|A(?:KIA|SIA)[0-9A-Z]{16}"
    r"|(?:sk|rk)_live_[0-9A-Za-z]{20,}"
    r")(?![A-Za-z0-9_])"
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])Authorization(?:\\?[\"'])?[ \t]*:[ \t]*(?:\\?[\"'])?"
    r"(?:Bearer|Token|Basic)[ \t]+([A-Za-z0-9._~+/=-]{8,})"
)
_RECORD_ID_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(?:MRN|NHS|SSN|patient[ _-]?id)(?![A-Za-z0-9_])[^A-Za-z0-9_]{0,3}([A-Za-z0-9_-]{5,})"
)
_BIRTH_DATE_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(?:DOB|date of birth|born)(?![A-Za-z0-9_])[^A-Za-z0-9_]{0,3}\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}"
)
_PHONE_RE = re.compile(
    r"(?<![A-Za-z0-9_.])\+\d{1,3}[ .-]?\(?\d{2,4}\)?(?:[ .-]?\d{2,4}){2,4}(?![A-Za-z0-9_.])"
)
_PRIVATE_HOST_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}(?![A-Za-z0-9_.])"
)
_HOME_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\+Users\\+|/mnt/[a-z]/Users/)[^/\\\"':\r\n]+|(?:/home/|/Users/)[^/\s\"':]+"
)


@dataclass(frozen=True)
class Hit:
    """One redacted or flagged span; never exposes the raw matched value."""

    file: str
    offset: int
    length: int
    rule: str
    action: Action
    preview: str
    value_sha256: str
    replace_offset: int
    replace_length: int


@dataclass(frozen=True)
class PreflightReport:
    """Pre-flight scan result returned before writing any export bytes."""

    hits: tuple[Hit, ...]
    preflight_sha256: str
    counts: dict[str, int]
    not_scanned: tuple[str, ...]


@dataclass(frozen=True)
class RedactionResult:
    """Redacted text together with non-sensitive hit metadata."""

    text: str
    hits: tuple[Hit, ...]
    counts: dict[str, int]
    replaced: int


def _make_hit(
    file: str,
    offset: int,
    length: int,
    rule: str,
    action: Action,
    raw_value: str,
    *,
    replace_offset: int | None = None,
    replace_length: int | None = None,
) -> Hit:
    ro = offset if replace_offset is None else replace_offset
    rl = length if replace_length is None else replace_length
    head = raw_value[:2] if len(raw_value) >= 2 else raw_value[:1]
    preview = f"{head}... ({len(raw_value)} chars)"
    val_hash = hashlib.sha256(raw_value.encode("utf-8", "replace")).hexdigest()
    return Hit(file, offset, length, rule, action, preview, val_hash, ro, rl)


def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    counts = Counter(s)
    n = float(len(s))
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _char_classes(s: str) -> int:
    has_lo = any("a" <= c <= "z" for c in s)
    has_hi = any("A" <= c <= "Z" for c in s)
    has_dg = any("0" <= c <= "9" for c in s)
    has_sp = any(not c.isalnum() and c not in "_-" for c in s)
    return int(has_lo) + int(has_hi) + int(has_dg) + int(has_sp)


def _ident_words(ident: str) -> list[str]:
    words: list[str] = []
    for part in re.split(r"[_-]+", ident):
        if not part:
            continue
        if part.isupper() or part.islower() or part.isdigit():
            words.append(part.lower())
        else:
            words.extend(w.lower() for w in _CAMEL_SPLIT_RE.findall(part))
    return words


@functools.lru_cache(maxsize=4096)
def _classify_secret_key(ident: str, *, is_env_upper: bool = False) -> Literal["none", "password", "strong", "weak"]:
    words = _ident_words(ident)
    if not words:
        return "none"
    last = words[-1]
    if last in _NON_SECRET_SUFFIXES:
        return "none"
    if last in ("password", "passwd", "pwd", "passphrase"):
        return "password"
    if last == "pass" and (len(words) >= 2 and (words[-2] in _PASS_PREFIXES or is_env_upper)):
        return "password"
    if last in _STRONG_SECRET_WORDS:
        return "strong"
    if last == "key" and len(words) >= 2:
        if words[-2] in _KEY_SECRET_PREFIXES or any(w in _STRONG_SECRET_WORDS for w in words[:-1]):
            return "strong"
        if is_env_upper and words[-2] not in {"primary", "sort", "merge", "foreign", "join", "group", "column", "gene", "row", "cache"}:
            return "weak"
        return "none"
    if any(w in _STRONG_SECRET_WORDS for w in words) and last not in _NON_SECRET_SUFFIXES:
        # e.g. aws_secret_access_key (already matched above), secret_val, api_token_v2
        if any(w in ("secret", "token", "password", "passwd", "pwd", "apikey", "passphrase") for w in words):
            return "strong"
    return "none"


def _looks_like_secret_value(val: str, key_kind: Literal["password", "strong", "weak"]) -> bool:
    if not val or val.startswith("[removed"):
        return False
    low = val.lower()
    if low in _NON_SECRET_VALUES:
        return False
    min_len = 6 if key_kind == "password" else 8
    if len(val) < min_len:
        return False
    if len(set(val)) < 4:
        return False
    if _SNAKE_OR_KEBAB_WORDS_RE.match(val):
        # Harmless scientific identifiers like "ensembl_gene_id" or "bert-base-uncased".
        if key_kind != "password":
            return False
    classes = _char_classes(val)
    ent = _shannon_entropy(val)
    if key_kind == "weak":
        return classes >= 2 and ent >= 2.5
    if key_kind == "password":
        return classes >= 2 or ent >= 2.5
    # strong key (secret, token, api_key, aws_secret_access_key, ...)
    if classes >= 2:
        return ent >= 2.0
    return ent >= 2.6 and len(val) >= 10


def _is_false_sk_provider_key(val: str) -> bool:
    if not val.startswith("sk-"):
        return False
    if val.startswith(("sk-ant-", "sk-proj-", "sk-svcacct-")):
        return False
    low = val.lower()
    if low.startswith("sk-learn"):
        return True
    # Reject lowercase hyphenated English/ML identifiers like "sk-model-pipeline-v-final"
    if _SNAKE_OR_KEBAB_WORDS_RE.match(val):
        return True
    return False


def _scan_private_keys(text: str, file: str, out: list[Hit]) -> None:
    n = len(text)
    pos = 0
    begin_marker = "-----BEGIN "
    key_markers = ("PRIVATE KEY-----", "PRIVATE KEY BLOCK-----")
    while pos < n:
        start = text.find(begin_marker, pos)
        if start < 0:
            break
        label_start = start + len(begin_marker)
        suffix_pos = -1
        matched_suffix = ""
        for ks in key_markers:
            cand = text.find(ks, label_start, min(n, label_start + 64))
            if cand >= 0 and (suffix_pos < 0 or cand < suffix_pos):
                suffix_pos = cand
                matched_suffix = ks
        if suffix_pos < 0:
            pos = label_start
            continue
        label = text[label_start:suffix_pos]
        if not all(ch in _KEY_LABEL for ch in label):
            pos = label_start
            continue
        after_header = suffix_pos + len(matched_suffix)
        end_pos = text.find("-----END ", after_header)
        end_match = n
        while end_pos >= 0:
            el_start = end_pos + len("-----END ")
            es_pos = -1
            es_suffix = ""
            for ks in key_markers:
                cand = text.find(ks, el_start, min(n, el_start + 64))
                if cand >= 0 and (es_pos < 0 or cand < es_pos):
                    es_pos = cand
                    es_suffix = ks
            if es_pos >= 0 and all(ch in _KEY_LABEL for ch in text[el_start:es_pos]):
                end_match = es_pos + len(es_suffix)
                break
            end_pos = text.find("-----END ", el_start)
        raw = text[start:end_match]
        out.append(_make_hit(file, start, end_match - start, "private_key", "block", raw))
        pos = end_match


def _scan_jwts(text: str, file: str, out: list[Hit]) -> None:
    n = len(text)
    pos = 0
    while pos < n:
        start = text.find("eyJ", pos)
        if start < 0:
            break
        if start > 0 and text[start - 1] in _WORD_CHARS:
            pos = start + 3
            continue
        i = start + 3
        while i < n and text[i] in _B64URL_CHARS:
            i += 1
        if i - start < 13 or i >= n or text[i] != ".":
            pos = i if i > start + 3 else start + 3
            continue
        seg2 = i + 1
        if not text.startswith("eyJ", seg2):
            pos = seg2
            continue
        j = seg2 + 3
        while j < n and text[j] in _B64URL_CHARS:
            j += 1
        if j - seg2 < 13 or j >= n or text[j] != ".":
            pos = j if j > seg2 else seg2 + 1
            continue
        seg3 = j + 1
        k = seg3
        while k < n and text[k] in _B64URL_CHARS:
            k += 1
        if k - seg3 < 10:
            pos = k if k > seg3 else seg3 + 1
            continue
        raw = text[start:k]
        out.append(_make_hit(file, start, k - start, "jwt", "block", raw))
        pos = k


def _scan_url_passwords(text: str, file: str, out: list[Hit]) -> None:
    """Scan scheme://[user]:password@host URLs, including empty user and '@' inside password."""
    n = len(text)
    pos = 0
    while pos < n:
        sep = text.find("://", pos)
        if sep < 0:
            break
        start = sep + 3
        i = start
        colon = -1
        last_at = -1
        bad_user = False
        while i < n and text[i] not in _URL_AUTH_STOP:
            ch = text[i]
            if ch == "@":
                last_at = i
            elif ch == ":" and colon < 0 and last_at < 0:
                if i - start > 64 or bad_user:
                    bad_user = True
                colon = i
            elif colon < 0 and last_at < 0 and ch in _URL_USER_BAD:
                bad_user = True
            i += 1
        # Require non-empty host after last '@' and a colon before '@' (allowing empty user for redis://:pw@host).
        if last_at > colon >= start and last_at + 1 < i and not bad_user:
            pass_len = last_at - colon - 1
            if pass_len >= 2:
                raw = text[start:last_at]
                pw = text[colon + 1 : last_at]
                if not pw.startswith("[removed"):
                    out.append(
                        _make_hit(
                            file,
                            start,
                            last_at - start,
                            "url_password",
                            "block",
                            raw,
                            replace_offset=colon + 1,
                            replace_length=len(pw),
                        )
                    )
        pos = i + 1 if i >= start else start


def _scan_assigned_secrets(text: str, file: str, out: list[Hit]) -> None:
    """Scan quoted, JSON-escaped, subscripted (os.environ['X_TOKEN']), and unquoted secret assignments."""
    n = len(text)
    min_pos = 0
    for m in _ASSIGN_KEY_RE.finditer(text):
        start = m.start(1)
        if start < min_pos:
            continue
        ident = m.group(1)
        key_kind = _classify_secret_key(ident, is_env_upper=ident.isupper())
        if key_kind == "none":
            continue
        j = m.end()
        while j < n and text[j] in " \t":
            j += 1
        if j >= n or text[j] in "\r\n":
            continue

        # Parse value with generous linear bound (<= 16,384 chars) for guaranteed O(n).
        max_k = min(n, j + _MAX_ASSIGN_VALUE_LEN)
        val_start = j
        val_end = j
        next_pos = j
        cap_reached = False
        if j + 1 < n and text[j] == "\\" and text[j + 1] in "\"'":
            # JSON-escaped quoted string: \"secret value\" (may include spaces and escaped quotes).
            quote = text[j + 1]
            val_start = j + 2
            k = val_start
            while k < max_k:
                if text[k] in "\r\n":
                    break
                if text[k] == "\\":
                    if k + 1 < max_k and text[k + 1] == quote:
                        break
                    if (
                        k + 3 < max_k
                        and text[k + 1] == "\\"
                        and text[k + 2] == "\\"
                        and text[k + 3] == quote
                    ):
                        k += 4
                        continue
                    if k + 1 < max_k:
                        k += 2
                        continue
                    k = max_k
                    break
                k += 1
            if k + 1 < max_k and text[k] == "\\" and text[k + 1] == quote:
                val_end = k
                next_pos = k + 2
            elif k >= max_k:
                cap_reached = True
                val_end = max_k
                next_pos = max_k
            else:
                val_end = k
                next_pos = k
        elif text[j] in "\"'":
            quote = text[j]
            if text[j : j + 3] == quote * 3:
                val_start = j + 3
                end_tq = text.find(quote * 3, val_start, max_k)
                if end_tq >= 0:
                    val_end = end_tq
                    next_pos = end_tq + 3
                else:
                    cap_reached = j + _MAX_ASSIGN_VALUE_LEN <= n
                    val_end = max_k
                    next_pos = max_k
            else:
                val_start = j + 1
                vm = (_DQ_VAL_RE if quote == '"' else _SQ_VAL_RE).match(text, val_start, max_k)
                k = vm.end() if vm is not None else val_start
                if k < max_k and text[k] == quote:
                    val_end = k
                    next_pos = k + 1
                elif k >= max_k or (k == max_k - 1 and text[k] == "\\" and j + _MAX_ASSIGN_VALUE_LEN <= n):
                    cap_reached = j + _MAX_ASSIGN_VALUE_LEN <= n
                    val_end = max_k
                    next_pos = max_k
                else:
                    val_end = k
                    next_pos = k
        else:
            # Unquoted assignment (YAML `password: ...`, INI `aws_secret_access_key = ...`, env `DB_PASS=...`)
            val_start = j
            vm = _UNQUOTED_VAL_RE.match(text, val_start, max_k)
            k = vm.end() if vm is not None else val_start
            cap_reached = (
                k >= max_k
                and k < n
                and not text[k].isspace()
                and text[k] not in "\"'`,;})]#"
            )
            val_end = k
            next_pos = k

        val_len = val_end - val_start
        if val_len > 0:
            val = text[val_start:val_end]
            if not val.startswith("[removed") and (cap_reached or _looks_like_secret_value(val, key_kind)):
                span_start = start - 1 if start > 0 and text[start - 1] in "\"'" else start
                out.append(
                    _make_hit(
                        file,
                        span_start,
                        val_end - span_start,
                        "assigned_secret",
                        "block",
                        val,
                        replace_offset=val_start,
                        replace_length=val_len,
                    )
                )
                min_pos = max(min_pos, next_pos)
            elif val_len >= 512 and "=" not in val and ":" not in val:
                min_pos = max(min_pos, next_pos)


def _scan_env_secrets(text: str, file: str, out: list[Hit]) -> None:
    n = len(text)
    line_start = 0
    while line_start < n:
        nl = text.find("\n", line_start)
        line_end = n if nl < 0 else nl
        j = line_start
        while j < line_end and text[j] in " \t":
            j += 1
        if text.startswith("export", j) and j + 6 < line_end and text[j + 6] in " \t":
            j += 6
            while j < line_end and text[j] in " \t":
                j += 1
        if j < line_end and "A" <= text[j] <= "Z":
            name_start = j
            while j < line_end and text[j] in _UPPER_IDENT:
                j += 1
            name = text[name_start:j]
            key_kind = _classify_secret_key(name, is_env_upper=True)
            if key_kind != "none":
                while j < line_end and text[j] in " \t":
                    j += 1
                if j < line_end and text[j] == "=" and not (j + 1 < line_end and text[j + 1] == "="):
                    j += 1
                    while j < line_end and text[j] in " \t":
                        j += 1
                    val_start = j
                    while j < line_end and not text[j].isspace():
                        j += 1
                    val = text[val_start:j]
                    if val and not val.startswith("[removed"):
                        ro, rl = val_start, len(val)
                        if len(val) >= 6 and val[:3] in ('"""', "'''"):
                            if len(val) >= 8 and val.endswith(val[:3]):
                                ro, rl = val_start + 3, len(val) - 6
                                raw_secret = val[3:-3]
                            else:
                                ro, rl = val_start + 3, len(val) - 3
                                raw_secret = val[3:]
                        elif len(val) >= 2 and val[0] in "\"'":
                            if len(val) >= 3 and val[-1] == val[0]:
                                ro, rl = val_start + 1, len(val) - 2
                                raw_secret = val[1:-1]
                            else:
                                ro, rl = val_start + 1, len(val) - 1
                                raw_secret = val[1:]
                        else:
                            raw_secret = val
                        if _looks_like_secret_value(raw_secret, key_kind):
                            out.append(
                                _make_hit(
                                    file,
                                    name_start,
                                    j - name_start,
                                    "env_secret",
                                    "block",
                                    raw_secret,
                                    replace_offset=ro,
                                    replace_length=rl,
                                )
                            )
        line_start = n if nl < 0 else nl + 1


def _scan_emails(text: str, file: str, out: list[Hit]) -> None:
    n = len(text)
    pos = 0
    while pos < n:
        at = text.find("@", pos)
        if at < 0:
            break
        left = at
        while left > 0 and text[left - 1] in _EMAIL_LEFT_CHARS:
            left -= 1
        right = at + 1
        while right < n and text[right] in _EMAIL_RIGHT_CHARS:
            right += 1
        # Trim trailing dots from sentence punctuation.
        while right > at + 1 and text[right - 1] == ".":
            right -= 1
        pos = right if right > at + 1 else at + 1
        if left == at or right <= at + 3:
            continue
        domain = text[at + 1 : right]
        if "." not in domain or domain.startswith(".") or ".." in domain:
            continue
        parts = domain.split(".")
        if any(not part or part.startswith("-") or part.endswith("-") for part in parts):
            continue
        tld = parts[-1].lower()
        if not (2 <= len(tld) <= 16 and tld.isascii() and tld.isalpha()):
            continue
        if domain.lower() in _SEURAT_SLOTS or tld in _NON_EMAIL_TLDS:
            continue
        # R S4 slot access followed by $col or [idx] is never an email.
        if right < n and text[right] in "$[":
            continue
        if left > 0 and text[left - 1] in _WORD_CHARS:
            continue
        raw = text[left:right]
        out.append(_make_hit(file, left, right - left, "email", "ask", raw))


def _valid_ipv4(ip: str) -> bool:
    parts = ip.split(".")
    return len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts)


_RULE_PRIORITY: dict[str, int] = {
    "private_key": 0,
    "provider_key": 1,
    "jwt": 2,
    "url_password": 3,
    "auth_header": 4,
    "env_secret": 5,
    "assigned_secret": 6,
}


def _resolve_overlaps(hits: list[Hit]) -> tuple[Hit, ...]:
    """Union overlapping spans so a shorter hit never drops the tail of a longer secret."""
    ordered = sorted(
        hits,
        key=lambda h: (
            h.replace_offset,
            _ACTION_PRIORITY[h.action],
            -h.replace_length,
            _RULE_PRIORITY.get(h.rule, 99),
            h.rule,
        ),
    )
    kept: list[Hit] = []
    last_end = -1
    for hit in ordered:
        end = hit.replace_offset + hit.replace_length
        if hit.replace_offset < last_end:
            prev = kept[-1]
            stricter_action = min(prev.action, hit.action, key=_ACTION_PRIORITY.__getitem__)
            merged_end = max(last_end, end)
            if _ACTION_PRIORITY[hit.action] < _ACTION_PRIORITY[prev.action]:
                merged_rule = hit.rule
            elif _ACTION_PRIORITY[hit.action] == _ACTION_PRIORITY[prev.action] and _RULE_PRIORITY.get(
                hit.rule, 99
            ) < _RULE_PRIORITY.get(prev.rule, 99):
                merged_rule = hit.rule
            else:
                merged_rule = prev.rule
            if merged_end > last_end or stricter_action != prev.action or merged_rule != prev.rule:
                kept[-1] = replace(
                    prev,
                    rule=merged_rule,
                    action=stricter_action,
                    replace_length=merged_end - prev.replace_offset,
                    length=max(prev.offset + prev.length, hit.offset + hit.length) - prev.offset,
                )
                last_end = merged_end
            continue
        kept.append(hit)
        last_end = end
    return tuple(kept)


def scan_text(text: str, file: str = "<text>") -> list[Hit]:
    """Scan text in linear O(n) time and return non-overlapping redaction hits."""
    hits: list[Hit] = []
    _scan_private_keys(text, file, hits)
    for m in _PROVIDER_KEY_RE.finditer(text):
        raw = m.group(0)
        if _is_false_sk_provider_key(raw):
            continue
        hits.append(_make_hit(file, m.start(), m.end() - m.start(), "provider_key", "block", raw))
    for m in _AUTH_HEADER_RE.finditer(text):
        tok = m.group(1)
        if not tok.startswith("[removed"):
            hits.append(
                _make_hit(
                    file,
                    m.start(),
                    m.end() - m.start(),
                    "auth_header",
                    "block",
                    tok,
                    replace_offset=m.start(1),
                    replace_length=len(tok),
                )
            )
    _scan_jwts(text, file, hits)
    _scan_url_passwords(text, file, hits)
    _scan_env_secrets(text, file, hits)
    _scan_assigned_secrets(text, file, hits)
    _scan_emails(text, file, hits)
    for m in _RECORD_ID_RE.finditer(text):
        if any(ch in _DIGITS for ch in m.group(1)):
            hits.append(_make_hit(file, m.start(), m.end() - m.start(), "record_id", "ask", m.group(0)))
    for m in _BIRTH_DATE_RE.finditer(text):
        hits.append(_make_hit(file, m.start(), m.end() - m.start(), "birth_date", "ask", m.group(0)))
    for m in _PHONE_RE.finditer(text):
        hits.append(_make_hit(file, m.start(), m.end() - m.start(), "phone", "ask", m.group(0)))
    for m in _PRIVATE_HOST_RE.finditer(text):
        if _valid_ipv4(m.group(0)):
            hits.append(_make_hit(file, m.start(), m.end() - m.start(), "private_host", "ask", m.group(0)))
    for m in _HOME_PATH_RE.finditer(text):
        hits.append(_make_hit(file, m.start(), m.end() - m.start(), "home_path", "auto", m.group(0)))
    return list(_resolve_overlaps(hits))


def _count_hits(hits: Sequence[Hit]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for hit in hits:
        counts[hit.rule] = counts.get(hit.rule, 0) + 1
        akey = f"action:{hit.action}"
        counts[akey] = counts.get(akey, 0) + 1
    return dict(sorted(counts.items()))


def group_hits_by_file(hits: Sequence[Hit]) -> dict[str, tuple[Hit, ...]]:
    """Group ordered preflight hits by exact ``Hit.file`` key."""
    grouped: dict[str, list[Hit]] = {}
    for hit in hits:
        grouped.setdefault(hit.file, []).append(hit)
    return {k: tuple(v) for k, v in grouped.items()}


def apply_hits(
    text: str,
    hits: Sequence[Hit],
    *,
    file: str = "<text>",
    keep: Collection[tuple[str, int]] = (),
) -> RedactionResult:
    """Apply pre-scanned ordered non-overlapping hits. Only `ask` hits in `keep` may remain."""
    if not hits:
        return RedactionResult(text=text, hits=(), counts={}, replaced=0)
    hits_tuple = tuple(hits)
    keep_set = frozenset(keep)
    parts: list[str] = []
    cursor = 0
    replaced = 0
    text_len = len(text)
    for hit in hits_tuple:
        if hit.file != file:
            raise ValueError(f"Hit file mismatch: expected {file!r}, got {hit.file!r}")
        end = hit.replace_offset + hit.replace_length
        if hit.replace_length < 0 or hit.replace_offset < cursor or end > text_len:
            raise ValueError(f"Invalid or overlapping hit span for {file!r}")
        if hit.action == "ask" and (file, hit.offset) in keep_set:
            continue
        parts.append(text[cursor : hit.replace_offset])
        parts.append(f"[removed:{hit.rule}]")
        cursor = end
        replaced += 1
    parts.append(text[cursor:])
    return RedactionResult(
        text="".join(parts),
        hits=hits_tuple,
        counts=_count_hits(hits_tuple),
        replaced=replaced,
    )


def redact_text(
    text: str,
    *,
    file: str = "<text>",
    keep: Collection[tuple[str, int]] = (),
) -> RedactionResult:
    """Replace matched spans. Only `ask` hits listed in `keep` may remain."""
    return apply_hits(text, scan_text(text, file=file), file=file, keep=keep)


def preflight(
    texts: Mapping[str, str],
    binary_files: Sequence[str] = (),
) -> PreflightReport:
    """Run linear pre-flight scan across all text payloads before export."""
    all_hits: list[Hit] = []
    file_hashes: dict[str, str] = {}
    for name in sorted(texts):
        content = texts[name]
        file_hashes[name] = hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()
        all_hits.extend(scan_text(content, file=name))
    not_scanned = tuple(sorted(set(binary_files)))
    digest_payload = {
        "files": file_hashes,
        "hits": [
            [h.file, h.offset, h.length, h.rule, h.action, h.value_sha256]
            for h in all_hits
        ],
        "not_scanned": list(not_scanned),
    }
    digest = hashlib.sha256(
        json.dumps(digest_payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).hexdigest()
    return PreflightReport(
        hits=tuple(all_hits),
        preflight_sha256=digest,
        counts=_count_hits(all_hits),
        not_scanned=not_scanned,
    )


def redaction_summary(
    report: PreflightReport,
    keep: Collection[tuple[str, int]] = (),
) -> dict[str, object]:
    """Build a secret-free summary dictionary suitable for `share_export.redaction`."""
    keep_set = set(keep)
    by_rule: dict[str, int] = {}
    by_action: dict[str, int] = {"block": 0, "ask": 0, "auto": 0}
    kept = 0
    replaced = 0
    for hit in report.hits:
        by_rule[hit.rule] = by_rule.get(hit.rule, 0) + 1
        by_action[hit.action] = by_action.get(hit.action, 0) + 1
        if hit.action == "ask" and (hit.file, hit.offset) in keep_set:
            kept += 1
        else:
            replaced += 1
    return {
        "preflight_sha256": report.preflight_sha256,
        "by_rule": dict(sorted(by_rule.items())),
        "by_action": by_action,
        "kept": kept,
        "replaced": replaced,
        "not_scanned": list(report.not_scanned),
    }
