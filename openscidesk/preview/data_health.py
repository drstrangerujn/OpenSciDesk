"""Zero-token local clinical PII pre-check, reversible anonymizer and data health cards.

The module is pure standard library at import time.  Optional third-party
workers (``openpyxl``) are imported lazily and never required for the basic
CSV/TSV or stdlib XLSX paths.

Privacy invariant: results returned by :func:`scan_file_pii`,
:func:`anonymize_tabular_file`, :func:`deanonymize_table` and
:func:`inspect_data_health` never contain raw unmasked PII values.  Reversible
mapping files are written only to the caller-supplied ``mapping_dir``.
"""

from __future__ import annotations

import codecs
import csv
import hashlib
import itertools
import json
import math
import os
import posixpath
import re
import statistics
import tempfile
import unicodedata
import zipfile
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Iterator
from xml.etree import ElementTree as ET

__all__ = [
    "anonymize_tabular_file",
    "deanonymize_table",
    "inspect_data_health",
    "is_valid_prc_id_18",
    "scan_file_pii",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_PRC_ID_RE = re.compile(
    r"^[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])"
    r"(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]$"
)
_PRC_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_PRC_CHECK_CHARS = "10X98765432"

_HIGH_RISK_CATEGORIES = frozenset(
    {"prc_national_id", "phone", "mrn", "patient_name"}
)
_CATEGORY_PRIORITY = (
    "prc_national_id",
    "phone",
    "mrn",
    "patient_name",
    "email",
    "address",
    "dob",
    "date",
)
_CATEGORY_PREFIX = {
    "patient_name": "PAT",
    "prc_national_id": "ID",
    "phone": "TEL",
    "mrn": "MRN",
    "email": "EML",
    "address": "ADR",
    "dob": "DOB",
    "date": "DATE",
    "anon": "ANON",
}

_PRC_TEXT_RE = re.compile(r"(?<![0-9A-Za-z])[1-9]\d{16}[\dXx](?![0-9A-Za-z])")
_SSN_RE = re.compile(
    r"(?<![\d-])(?!000|666|9)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\d-])"
)
# "0.13812345678" and "13812345678.5" are measurements, not phone numbers.
_PHONE_CN_RE = re.compile(
    r"(?<![\d.])(?:\+?86[-\s]?)?1[3-9]\d[-\s]?\d{4}[-\s]?\d{4}(?!\d|\.\d)"
)
_PHONE_US_RE = re.compile(
    r"(?<![\d.-])(?:\([2-9]\d{2}\)\s?|[2-9]\d{2}[-.\s])[2-9]\d{2}[-.\s]\d{4}(?![\d-]|\.\d)"
)
_PHONE_INTL_RE = re.compile(r"(?<!\d)\+\d{1,3}(?:[-\s]?\d){7,14}(?!\d)")
# The lookbehind starts each attempt at a word start, which keeps a long
# "ACGT..." cell linear instead of quadratic.
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"
)
#: Matches somewhere in a string exactly when ``_EMAIL_RE`` does. ``_EMAIL_RE``
#: rescans a run of word characters from each of its positions, so one 5,000
#: base sequence cell cost 12 million steps. One character before the ``@``
#: proves the same thing.
_EMAIL_HINT_RE = re.compile(r"[A-Za-z0-9._%+-]@[A-Za-z0-9-]+\.[A-Za-z0-9-]")
#: Every phone, street-number and date pattern needs at least one digit.
_DIGIT_RE = re.compile(r"\d")
_DATE_VALUE_RE = re.compile(
    r"^(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}"
    r"(?:[T\s]+\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?"
    r"|\d{1,2}([-/.])\d{1,2}\1(?:1[89]|2[01])\d{2}"
    r"|\d{4}年\d{1,2}月\d{1,2}日"
    r"|\d{8})$"
)
_CJK_NAME_RE = re.compile(r"^[\u4e00-\u9fff·]{2,4}$")
_WESTERN_NAME_RE = re.compile(
    r"^[A-Za-z][A-Za-z'\-]*(?:\s+[A-Za-z][A-Za-z'\-]*)+$"
)
_WESTERN_ADDRESS_RE = re.compile(
    r"(?i)\b\d{1,5}\s+[A-Za-z][A-Za-z0-9.\-]*"
    r"(?:\s+[A-Za-z][A-Za-z0-9.\-]*){0,4}\s+"
    r"(?:street|st|road|rd|avenue|ave|boulevard|blvd|lane|ln|drive|dr)\b"
)
_DATA_CN_ADDR_RE = re.compile(
    r"(?:路|街|巷|弄|大厦|小区)\s*\d|\d+\s*(?:号|弄|栋|室)"
)
_INT_RE = re.compile(r"^[+-]?(?:0|[1-9]\d*)$")
_LEADING_ZERO_RE = re.compile(r"^[+-]?0\d+$")
_ISO_DATE_RE = re.compile(
    r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})"
    r"(?:[T\s]+\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$"
)
_DMY_DATE_RE = re.compile(r"^(\d{1,2})([-/.])(\d{1,2})\2((?:1[89]|2[01])\d{2})$")
_CN_DATE_RE = re.compile(r"^(\d{4})年(\d{1,2})月(\d{1,2})日$")
_COMPACT_DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")

_ZIP_MAX_ENTRIES = 2048
_ZIP_MAX_TOTAL = 128 * 1024 * 1024
_XML_MAX_PART = 32 * 1024 * 1024
_XML_MAX_TOTAL = 64 * 1024 * 1024
_XLSX_MAX_COLUMNS = 16_384  # "XFD", the last column Excel can address

#: Spellings of "no value" that pandas and R read as missing. Case matters:
#: "Na" is sodium.
_MISSING_MARKERS = frozenset(
    {"NA", "N/A", "n/a", "NaN", "nan", "NULL", "null", "<NA>", "#N/A", "#NA"}
)

_PDF_PAGE_RE = re.compile(rb"/Type\s*/Page(?![A-Za-z])")
_HDF5_MAGIC = b"\x89HDF\r\n\x1a\n"

# ---------------------------------------------------------------------------
# PRC Resident ID validation
# ---------------------------------------------------------------------------


def is_valid_prc_id_18(value: str) -> bool:
    """Strictly validate 18-character PRC Resident ID (date + ISO 7064 Mod 11-2)."""

    if not isinstance(value, str):
        return False
    if _PRC_ID_RE.fullmatch(value) is None:
        return False
    try:
        date(int(value[6:10]), int(value[10:12]), int(value[12:14]))
    except ValueError:
        return False
    total = sum(int(value[i]) * _PRC_WEIGHTS[i] for i in range(17))
    expected = _PRC_CHECK_CHARS[total % 11]
    return value[17].upper() == expected


# ---------------------------------------------------------------------------
# Masking helpers (results must never contain the raw value)
# ---------------------------------------------------------------------------


def _mask_generic(value: str) -> str:
    s = str(value)
    n = len(s)
    if n <= 6:
        return "*" * max(4, n)
    keep = min(2, n // 4)
    stars = max(3, n - 2 * keep)
    return s[:keep] + "*" * stars + s[-keep:]


def _is_western_letter(ch: str) -> bool:
    code = ord(ch)
    if 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF:
        return False
    return unicodedata.category(ch).startswith("L")


def _is_western_name_word(word: str) -> bool:
    if not word or not _is_western_letter(word[0]):
        return False
    return all(_is_western_letter(ch) or ch in "'-" for ch in word)


def _looks_like_western_name(value: str) -> bool:
    s = value.strip()
    if not s or any(ch.isdigit() for ch in s):
        return False
    if "," in s:
        if s.count(",") != 1:
            return False
        last, rest = (part.strip() for part in s.split(",", 1))
        last_words = last.split()
        rest_words = rest.split()
        return bool(last_words and rest_words) and all(
            _is_western_name_word(w) for w in (*last_words, *rest_words)
        )
    words = s.split()
    return len(words) >= 2 and all(_is_western_name_word(w) for w in words)


def _mask_name(value: str) -> str:
    s = str(value).strip()
    if not s:
        return ""
    if _CJK_NAME_RE.fullmatch(s):
        if len(s) == 1:
            return "*"
        return s[0] + "*" * (len(s) - 1)
    if _looks_like_western_name(s):
        tokens = re.split(r"(\s+|,\s*)", s)
        out: list[str] = []
        for token in tokens:
            if not token or token[0].isspace() or token.startswith(","):
                out.append(token)
            elif len(token) <= 1:
                out.append(token[0] + "*")
            else:
                out.append(token[0] + "*" * (len(token) - 1))
        return "".join(out)
    return _mask_generic(s)


def _mask_phone(value: str) -> str:
    s = str(value).strip()
    # In free text only the number itself may shape the mask; the last four
    # characters of the cell could be somebody's surname.
    phone = _find_phone(s)
    if phone is None and re.fullmatch(r"[\d\s()+.\-]+", s):
        phone = s
    if phone is None:
        return _mask_generic(s)
    if len(phone) >= 8:
        phone = phone[:3] + "*" * (len(phone) - 7) + phone[-4:]
    else:
        phone = _mask_generic(phone)
    return phone


def _mask_id(value: str) -> str:
    s = str(value).strip()
    if len(s) >= 12:
        return s[:4] + "*" * (len(s) - 8) + s[-4:]
    return _mask_generic(s)


def _mask_email(value: str) -> str:
    s = str(value).strip()
    # Never echo what surrounds the address: "a@b.org, John Smith, MRN 123".
    match = _EMAIL_RE.search(s)
    if match:
        local, _sep, domain = match.group(0).partition("@")
        return f"{local[:1]}***@{domain}"
    return _mask_generic(s)


def _mask_mrn(value: str) -> str:
    s = str(value).strip()
    if len(s) >= 7:
        return s[:2] + "*" * (len(s) - 4) + s[-2:]
    return _mask_generic(s)


def _mask_address(value: str) -> str:
    s = str(value).strip()
    if not s:
        return ""
    keep = 2 if len(s) >= 5 else 1
    return s[:keep] + "***"


def _mask_dob(value: str) -> str:
    s = str(value).strip()
    m = _ISO_DATE_RE.fullmatch(s)
    if m:
        return f"{m.group(1)}-**-**"
    m = _DMY_DATE_RE.fullmatch(s)
    if m:
        return f"{m.group(4)}-**-**"
    m = _CN_DATE_RE.fullmatch(s)
    if m:
        return f"{m.group(1)}年**月**日"
    m = _COMPACT_DATE_RE.fullmatch(s)
    if m:
        return f"{m.group(1)}-**-**"
    return _mask_generic(s)


def _mask_value(value: Any, category: str) -> str:
    raw = "" if value is None else str(value)
    if category == "patient_name":
        return _mask_name(raw)
    if category == "prc_national_id":
        return _mask_id(raw)
    if category == "phone":
        return _mask_phone(raw)
    if category == "mrn":
        return _mask_mrn(raw)
    if category == "email":
        return _mask_email(raw)
    if category == "address":
        return _mask_address(raw)
    if category in ("dob", "date"):
        return _mask_dob(raw)
    return _mask_generic(raw)


# ---------------------------------------------------------------------------
# PII detection
# ---------------------------------------------------------------------------


def _norm_header(value: str) -> str:
    s = str(value).strip().lstrip("\ufeff").lower()
    return re.sub(r"[\s_\-./\\()\[\]{}（）【】:：]+", "", s)


def _header_category(header: str) -> tuple[str, bool] | None:
    """Return ``(category, strong)`` for a header signal, or ``None``.

    ``strong=False`` is used only for the ambiguous bare header ``name``,
    which requires cell values that actually look like person names.
    """

    raw = str(header).strip().lstrip("\ufeff")
    n = _norm_header(header)
    if not n:
        return None
    if (
        "身份证" in raw
        or "证件号" in raw
        or "证件号码" in raw
        or "idcard" in n
        or "nationalid" in n
        or "identitycard" in n
        or n in {"idnumber", "nationalidnumber", "ssn", "passport"}
        or n.startswith(("socialsecurity", "passportn"))
    ):
        return ("prc_national_id", True)
    if (
        "手机" in raw
        or "电话" in raw
        or "联系方式" in raw
        or re.search(r"phone(?!me|mic|tic)", n)
        # not mobile_phase, immobile_fraction, automobile ...
        or re.search(r"(?<!im)(?<!auto)mobile(?:no|num|number|tel)?\d*$", n)
        or "telephone" in n
        or n in {"tel", "contactnumber"}
    ):
        return ("phone", True)
    if (
        "住院号" in raw
        or "门诊号" in raw
        or "病案号" in raw
        or "就诊号" in raw
        or "病历号" in raw
        or re.search(r"mrn(?!a)|(?<![a-z])mrn(?![a-z])", raw.lower())  # not mRNA
        or "medicalrecord" in n
        or n in {"patientid", "patientidnumber", "hospitalnumber", "nhsnumber"}
    ):
        return ("mrn", True)
    if "邮箱" in raw or "电子邮件" in raw or "email" in n or n == "mail":
        return ("email", True)
    if (
        "出生日期" in raw
        or "生日" in raw
        or "出生年月" in raw
        or re.search(r"birth(?:date|day|dt)|date(?:of)?birth", n)
        or re.search(r"(?<![a-z])dob(?![a-z])", raw.lower())
        or n.endswith("dob")
    ):
        return ("dob", True)
    if "住址" in raw or "地址" in raw or "address" in n:
        return ("address", True)
    if "姓名" in raw:
        return ("patient_name", True)
    if re.fullmatch(
        r"(?:patient|subject|participant)?"
        r"(?:first|last|full|middle|given|family|sur|fore)names?"
        r"|(?:patient|subject|participant)names?",
        n,
    ):
        return ("patient_name", True)
    if (
        n in {"name", "patient", "subject", "participant", "contact", "contactname"}
        or "联系人" in raw
        or raw in {"患者", "受试者"}
    ):
        return ("patient_name", False)
    return None


def _parse_date_like(value: str) -> date | None:
    s = value.strip()
    m = _ISO_DATE_RE.fullmatch(s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = _DMY_DATE_RE.fullmatch(s)
    if m:
        first, second, year = int(m.group(1)), int(m.group(3)), int(m.group(4))
        for month, day in ((first, second), (second, first)):
            try:
                return date(year, month, day)
            except ValueError:
                continue
        return None
    m = _CN_DATE_RE.fullmatch(s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = _COMPACT_DATE_RE.fullmatch(s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


def _looks_like_name(value: str) -> bool:
    s = value.strip()
    if not s:
        return False
    return bool(_CJK_NAME_RE.fullmatch(s) or _looks_like_western_name(s))


def _looks_like_address(value: str, *, has_digit: bool = True) -> bool:
    s = value.strip()
    if len(s) < 4:
        return False
    if has_digit and _WESTERN_ADDRESS_RE.search(s):
        return True
    markers = ("路", "街", "道", "号", "村", "镇", "巷", "弄", "小区", "大厦")
    if any(marker in s for marker in markers):
        return True
    if ("省" in s and ("市" in s or "县" in s or "区" in s)) or (
        "市" in s and "区" in s
    ):
        return True
    return False


def _find_phone(value: str) -> str | None:
    for pattern in (_PHONE_CN_RE, _PHONE_INTL_RE, _PHONE_US_RE):
        match = pattern.search(value)
        if match:
            return match.group(0)
    return None


def _cell_categories(value: str) -> set[str]:
    s = value.strip()
    # Shorter than "a@b.c", "1 A St" and every number checked below.
    if len(s) < 5 and s.isascii():
        return set()
    cats: set[str] = set()
    has_digit = _DIGIT_RE.search(s) is not None
    if has_digit:
        if _SSN_RE.search(s) or any(
            is_valid_prc_id_18(match) for match in _PRC_TEXT_RE.findall(s)
        ):
            cats.add("prc_national_id")
        if _find_phone(s) is not None:
            cats.add("phone")
    if "@" in s and _EMAIL_HINT_RE.search(s):
        cats.add("email")
    if _looks_like_address(s, has_digit=has_digit):
        cats.add("address")
    if has_digit and _DATE_VALUE_RE.fullmatch(s) and _parse_date_like(s) is not None:
        cats.add("dob")
    return cats


def _scan_columns(
    columns: list[str], rows: list[list[str]]
) -> tuple[list[dict[str, Any]], list[list[str]]]:
    """Scan columns for PII, returning findings and per-index categories."""

    ncols = len(columns)
    header_info = [_header_category(col) for col in columns]
    col_cats: list[set[str]] = [set() for _ in range(ncols)]
    col_matches = [0] * ncols
    col_sample: list[str | None] = [None] * ncols

    for idx, info in enumerate(header_info):
        if info is not None and info[1]:
            col_cats[idx].add(info[0])

    for row in rows:
        upto = min(ncols, len(row))
        for idx in range(upto):
            raw = row[idx]
            s = raw.strip() if isinstance(raw, str) else str(raw).strip()
            if not s or s in _MISSING_MARKERS:
                continue
            cats = _cell_categories(s)
            info = header_info[idx]
            # A date is only a birth date when the column says so; visit and
            # laboratory dates are reported as what they are.
            if "dob" in cats and (info is None or info[0] != "dob"):
                cats.discard("dob")
                cats.add("date")
            if info is not None:
                cat, strong = info
                if strong:
                    cats.add(cat)
                elif cat == "patient_name" and _looks_like_name(s):
                    cats.add("patient_name")
            if not cats:
                continue
            col_cats[idx].update(cats)
            col_matches[idx] += 1
            if col_sample[idx] is None:
                primary = next(c for c in _CATEGORY_PRIORITY if c in cats)
                col_sample[idx] = _mask_value(raw, primary)

    findings: list[dict[str, Any]] = []
    ordered_by_col: list[list[str]] = []
    for idx in range(ncols):
        cats = [c for c in _CATEGORY_PRIORITY if c in col_cats[idx]]
        ordered_by_col.append(cats)
        if not cats:
            continue
        findings.append(
            {
                "column": columns[idx],
                "categories": cats,
                "match_count": col_matches[idx],
                "sample_masked": col_sample[idx] or "",
            }
        )
    return findings, ordered_by_col


def _looks_like_data_address(value: str) -> bool:
    """Stricter address check for headerless first-row detection.

    Chinese headers such as ``身份证号`` or ``电话号码`` contain ``号`` and have
    length >= 4, so bare marker matching would reject valid clinical headers.
    """
    s = value.strip()
    if len(s) < 4:
        return False
    has_digit = _DIGIT_RE.search(s) is not None
    if has_digit and (_WESTERN_ADDRESS_RE.search(s) or _DATA_CN_ADDR_RE.search(s)):
        return True
    if ("省" in s and ("市" in s or "县" in s or "区" in s)) or (
        "市" in s and "区" in s
    ):
        return True
    return False


def _first_row_is_data(header: list[str]) -> bool:
    """Whether the "column names" are really the first patient's record."""

    for name in header:
        if _header_category(name) is not None:
            continue
        cats = _cell_categories(name)
        if cats & {"prc_national_id", "phone", "email", "dob"}:
            return True
        if "address" in cats and _looks_like_data_address(name):
            return True
    return False


def _display_columns(header: list[str]) -> list[str]:
    """Column names for results, without echoing PII from a missing header."""

    if _first_row_is_data(header):
        return [f"column_{idx + 1}" for idx in range(len(header))]
    return [name.strip() or f"column_{idx + 1}" for idx, name in enumerate(header)]


def _pii_payload(
    findings: list[dict[str, Any]], scanned_rows: int
) -> dict[str, Any]:
    actual_cats: set[str] = set()
    for finding in findings:
        if finding["match_count"] > 0:
            actual_cats.update(finding["categories"])
    if any(cat in _HIGH_RISK_CATEGORIES for cat in actual_cats):
        risk = "high"
    elif findings:
        risk = "low"
    else:
        risk = "none"

    if risk == "high":
        warning_zh = (
            "检测到高风险个人身份信息（PII），请先在工作区本地匿名化后再上传、共享"
            "或发送给模型。"
        )
        warning_en = (
            "High-risk personal identifying information (PII) detected. Anonymize "
            "locally before uploading, sharing, or sending to a model."
        )
    elif risk == "low":
        warning_zh = (
            "检测到低风险个人身份信息或敏感字段提示，建议在共享或发送给模型前确认"
            "并本地匿名化。"
        )
        warning_en = (
            "Low-risk personal identifying information or a sensitive-field hint "
            "was detected. Review and anonymize locally before sharing or sending "
            "to a model."
        )
    else:
        warning_zh = "未检测到明显个人身份信息（PII）。"
        warning_en = "No obvious personal identifying information (PII) detected."

    return {
        "has_pii": bool(findings),
        "risk_level": risk,
        "scanned_rows": scanned_rows,
        "findings": findings,
        "warning_zh": warning_zh,
        "warning_en": warning_en,
    }


def _sheet_label(name: str, position: int) -> str:
    """A worksheet name for results, unless the name itself is personal."""

    if not name.strip() or _cell_categories(name):
        return f"sheet_{position}"
    return name


def _other_sheet_findings(sheets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """PII findings for every worksheet after the first."""

    findings: list[dict[str, Any]] = []
    for sheet in sheets:
        header, rows = sheet["header"], sheet["rows"]
        if _first_row_is_data(header):
            rows = [header, *rows]
        for finding in _scan_columns(_display_columns(header), rows)[0]:
            findings.append(
                {
                    **finding,
                    "column": f"{sheet['name']}!{finding['column']}",
                    "sheet": sheet["name"],
                }
            )
    return findings


def _build_pii_result(
    columns: list[str], rows: list[list[str]], scanned_rows: int
) -> dict[str, Any]:
    findings, _per_col = _scan_columns(columns, rows)
    return _pii_payload(findings, scanned_rows)


def scan_file_pii(path: Path | str, *, max_rows: int = 500) -> dict[str, Any]:
    """Scan a CSV/TSV/XLSX file for clinical PII without returning raw values.

    ``max_rows`` applies to each worksheet of a workbook.
    """

    table = _read_table(Path(path), max_rows=max_rows, count_all=False)
    header = table["header"]
    rows = table["rows"]
    if _first_row_is_data(header):
        rows = [header, *rows]
    result = _build_pii_result(_display_columns(header), rows, len(rows))
    if table["format"] != "xlsx":
        return result
    others = _read_other_sheets(Path(path), max_rows=max_rows, count_all=False)
    if not others:
        return result
    return _pii_payload(
        [*result["findings"], *_other_sheet_findings(others)],
        result["scanned_rows"] + sum(len(sheet["rows"]) for sheet in others),
    )


# ---------------------------------------------------------------------------
# Encoding / tabular readers
# ---------------------------------------------------------------------------


def _file_decodes(path: Path, encoding: str) -> bool:
    """Check the whole file: legacy bytes often start long after row one."""

    decoder = codecs.getincrementaldecoder(encoding)("strict")
    try:
        with path.open("rb") as fh:
            while block := fh.read(1 << 20):
                decoder.decode(block)
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return False
    return True


def _detect_csv_format(path: Path, *, suffix: str | None = None) -> tuple[str, str]:
    ext = (suffix if suffix is not None else path.suffix).lower()
    with path.open("rb") as fh:
        sample = fh.read(65536)
    if sample.startswith(b"\xef\xbb\xbf"):
        encoding = "utf-8-sig"
    elif _file_decodes(path, "utf-8"):
        encoding = "utf-8"
    elif _file_decodes(path, "gb18030"):
        encoding = "gb18030"
    else:
        raise ValueError("Unable to decode tabular text as UTF-8 or GB18030")

    text = sample.decode(encoding, errors="replace")
    lines = [line for line in text.splitlines() if line.strip()]
    first = lines[0] if lines else ""
    if ext == ".tsv":
        delimiter = "\t"
    else:
        delimiter = ","
        best_count = 0
        for candidate in (",", "\t", ";", "|"):
            count = first.count(candidate)
            if count > best_count:
                best_count = count
                delimiter = candidate
    return encoding, delimiter


def _iter_csv_rows(
    path: Path, encoding: str, delimiter: str
) -> Iterator[list[str]]:
    with path.open("r", encoding=encoding, errors="strict", newline="") as fh:
        reader = csv.reader(fh, delimiter=delimiter)
        try:
            for row in reader:
                if not row:
                    continue
                yield [str(cell) if cell is not None else "" for cell in row]
        except UnicodeDecodeError as exc:
            raise ValueError(
                "Unable to decode tabular text as UTF-8 or GB18030"
            ) from exc
        except csv.Error as exc:  # e.g. a field above csv.field_size_limit()
            raise ValueError(f"Unable to parse tabular text: {exc}") from exc


def _reject_unsafe_xml(data: bytes) -> None:
    """Refuse DTDs in whatever encoding the XML parser would accept them."""

    # Expat also reads UTF-16, where "<!DOCTYPE" is spelled with NUL bytes;
    # dropping NULs exposes it.  Other encodings only work if declared.
    plain = data.replace(b"\x00", b"")
    declared = re.match(
        rb"[^<]{0,4}<\?xml[^>]*?encoding\s*=\s*[\"']([^\"']*)", plain
    )
    if declared and declared.group(1).lower() not in (
        b"utf-8", b"utf8", b"us-ascii", b"ascii", b"iso-8859-1",
        b"utf-16", b"utf-16le", b"utf-16be",
    ):
        raise ValueError("XLSX XML encoding is unsupported")
    upper = plain.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        raise ValueError("XLSX XML DTD/ENTITY declarations are unsupported")


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _validate_xlsx_zip(path: Path) -> None:
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > _ZIP_MAX_ENTRIES:
                raise ValueError("XLSX archive contains too many entries")
            total = 0
            xml_total = 0
            for info in infos:
                total += max(0, info.file_size)
                if total > _ZIP_MAX_TOTAL:
                    raise ValueError("XLSX expanded size exceeds the safety limit")
                if not info.filename.lower().endswith((".xml", ".rels")):
                    # A relationship may point at XML under any other name.
                    with zf.open(info) as stream:
                        head = stream.read(256).replace(b"\x00", b"")
                    if not head.lstrip(b"\xef\xbb\xbf\xff\xfe \t\r\n").startswith(b"<"):
                        continue
                if info.file_size > _XML_MAX_PART:
                    raise ValueError("XLSX XML part exceeds the safety limit")
                with zf.open(info) as stream:
                    data = stream.read(_XML_MAX_PART + 1)
                if len(data) > _XML_MAX_PART:
                    raise ValueError("XLSX XML part exceeds the safety limit")
                xml_total += len(data)
                if xml_total > _XML_MAX_TOTAL:
                    raise ValueError("XLSX expanded XML exceeds the safety limit")
                _reject_unsafe_xml(data)
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid XLSX workbook archive") from exc


def _xlsx_xml(zf: zipfile.ZipFile, name: str) -> ET.Element:
    try:
        info = zf.getinfo(name)
    except KeyError as exc:
        raise ValueError("XLSX workbook part is missing") from exc
    if info.file_size > _XML_MAX_PART:
        raise ValueError("XLSX XML part exceeds the safety limit")
    with zf.open(info) as stream:
        data = stream.read(_XML_MAX_PART + 1)
    if len(data) > _XML_MAX_PART:
        raise ValueError("XLSX XML part exceeds the safety limit")
    _reject_unsafe_xml(data)
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError("Invalid XLSX workbook XML") from exc


def _load_shared_strings(zf: zipfile.ZipFile, names: set[str]) -> list[str]:
    if "xl/sharedStrings.xml" not in names:
        return []
    root = _xlsx_xml(zf, "xl/sharedStrings.xml")
    strings: list[str] = []
    for si in root:
        if _local_name(si.tag) != "si":
            continue
        parts = [
            el.text or "" for el in si.iter() if _local_name(el.tag) == "t"
        ]
        strings.append("".join(parts))
    return strings


def _worksheet_parts(zf: zipfile.ZipFile, names: set[str]) -> list[tuple[str, str]]:
    """``(sheet name, archive part)`` for every worksheet, in workbook order."""

    first = _first_worksheet_name(zf, names)
    if not {"xl/workbook.xml", "xl/_rels/workbook.xml.rels"} <= names:
        return [("", first)]
    targets: dict[str, str] = {}
    for rel in _xlsx_xml(zf, "xl/_rels/workbook.xml.rels").iter():
        target = rel.attrib.get("Target", "")
        if _local_name(rel.tag) != "Relationship" or not rel.attrib.get(
            "Type", "/worksheet"
        ).endswith("/worksheet"):
            continue
        targets[rel.attrib.get("Id", "")] = (
            target.lstrip("/")
            if target.startswith("/")
            else posixpath.normpath(posixpath.join("xl", target))
        )
    parts: list[tuple[str, str]] = []
    for sheet in _xlsx_xml(zf, "xl/workbook.xml").iter():
        if _local_name(sheet.tag) != "sheet":
            continue
        for key, value in sheet.attrib.items():
            if _local_name(key) == "id" and targets.get(value) in names:
                parts.append((sheet.attrib.get("name", ""), targets[value]))
    if first not in [part for _name, part in parts]:
        parts.insert(0, ("", first))
    return parts


def _first_worksheet_name(zf: zipfile.ZipFile, names: set[str]) -> str:
    if "xl/workbook.xml" in names:
        workbook = _xlsx_xml(zf, "xl/workbook.xml")
        sheet_el = None
        for el in workbook.iter():
            if _local_name(el.tag) == "sheet":
                sheet_el = el
                break
        if sheet_el is not None and "xl/_rels/workbook.xml.rels" in names:
            rid = None
            for key, value in sheet_el.attrib.items():
                if _local_name(key) == "id":
                    rid = value
                    break
            if rid:
                rels = _xlsx_xml(zf, "xl/_rels/workbook.xml.rels")
                for rel in rels.iter():
                    if (
                        _local_name(rel.tag) == "Relationship"
                        and rel.attrib.get("Id") == rid
                    ):
                        target = rel.attrib.get("Target", "")
                        if target.startswith("/"):
                            candidate = target.lstrip("/")
                        else:
                            candidate = posixpath.normpath(
                                posixpath.join("xl", target)
                            )
                        if candidate in names:
                            return candidate
    candidates = [
        name
        for name in names
        if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", name)
    ]
    if candidates:
        candidates.sort(
            key=lambda item: int(
                re.search(r"sheet(\d+)", item).group(1)  # type: ignore[union-attr]
            )
        )
        return candidates[0]
    raise ValueError("XLSX workbook has no worksheet")


def _iter_xlsx_stdlib_rows(path: Path) -> Iterator[list[str]]:
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        shared = _load_shared_strings(zf, names)
        yield from _iter_worksheet_part(zf, _first_worksheet_name(zf, names), shared)


def _iter_worksheet_part(
    zf: zipfile.ZipFile, sheet_name: str, shared: list[str]
) -> Iterator[list[str]]:
    root = _xlsx_xml(zf, sheet_name)
    for row_el in root.iter():
        if _local_name(row_el.tag) != "row":
            continue
        cells: dict[int, str] = {}
        next_col = 0
        max_col = 0
        for cell in row_el:
            if _local_name(cell.tag) != "c":
                continue
            ref = cell.attrib.get("r", "")
            match = re.match(r"([A-Za-z]+)", ref)
            if match:
                col = 0
                for char in match.group(1).upper():
                    col = col * 26 + (ord(char) - 64)
                col -= 1
            else:
                col = next_col
            if col >= _XLSX_MAX_COLUMNS:
                raise ValueError("XLSX cell reference is out of range")
            next_col = col + 1
            ctype = cell.attrib.get("t", "")
            text = ""
            if ctype == "inlineStr":
                text = "".join(
                    el.text or ""
                    for el in cell.iter()
                    if _local_name(el.tag) == "t"
                )
            else:
                v_el = None
                for child in cell:
                    if _local_name(child.tag) == "v":
                        v_el = child
                        break
                raw = (
                    v_el.text
                    if v_el is not None and v_el.text is not None
                    else ""
                )
                if ctype == "s":
                    try:
                        text = shared[int(raw)]
                    except (ValueError, IndexError):
                        text = ""
                elif ctype == "b":
                    if raw.strip() == "1":
                        text = "TRUE"
                    elif raw.strip() == "0":
                        text = "FALSE"
                    else:
                        text = raw
                else:
                    text = raw
            cells[col] = text
            if col + 1 > max_col:
                max_col = col + 1
        if max_col <= 0:
            yield []
            continue
        row = [cells.get(i, "") for i in range(max_col)]
        while row and row[-1] == "":
            row.pop()
        yield row


def _cell_to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return str(value)
    return str(value)


def _iter_xlsx_openpyxl_rows(path: Path) -> Iterator[list[str]]:
    from openpyxl import load_workbook

    book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
    try:
        if not book.worksheets:
            return
        sheet = book.worksheets[0]
        yield from _iter_openpyxl_sheet(sheet)
    finally:
        book.close()


def _iter_openpyxl_sheet(sheet: Any) -> Iterator[list[str]]:
    sheet.reset_dimensions()
    for values in sheet.iter_rows(values_only=True):
        row = [_cell_to_text(value) for value in values]
        while row and row[-1] == "":
            row.pop()
        yield row


def _collect_sheet(
    position: int, name: str, rows: Iterator[list[str]], max_rows: int, count_all: bool
) -> dict[str, Any] | None:
    """Header, first rows and row count of one worksheet; ``None`` when empty."""

    filled = (row for row in rows if row)
    header = next(filled, None)
    if header is None:
        return None
    kept = list(itertools.islice(filled, max(0, max_rows)))
    total = len(kept) + (sum(1 for _row in filled) if count_all else 0)
    width = max(map(len, [header, *kept]))
    header = header + [f"column_{i + 1}" for i in range(len(header), width)]
    return {
        "name": _sheet_label(name, position),
        "header": header,
        "rows": kept,
        "row_count": total,
    }


def _read_other_sheets(
    path: Path, *, max_rows: int, count_all: bool
) -> list[dict[str, Any]]:
    """Every non-empty worksheet after the first, hidden ones included.

    Call it after :func:`_read_table`, which checks the archive's limits.
    """

    try:
        from openpyxl import load_workbook

        book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
        try:
            found = [
                _collect_sheet(
                    number, sheet.title, _iter_openpyxl_sheet(sheet), max_rows, count_all
                )
                for number, sheet in enumerate(book.worksheets[1:], start=2)
            ]
        finally:
            book.close()
    except Exception:  # noqa: BLE001 — same fallback as _iter_xlsx_rows
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            shared = _load_shared_strings(zf, names)
            found = [
                _collect_sheet(
                    number, name, _iter_worksheet_part(zf, part, shared), max_rows, count_all
                )
                for number, (name, part) in enumerate(
                    _worksheet_parts(zf, names)[1:], start=2
                )
            ]
    return [sheet for sheet in found if sheet is not None]


def _iter_xlsx_rows(path: Path) -> Iterator[list[str]]:
    _validate_xlsx_zip(path)
    yielded = False
    try:
        for row in _iter_xlsx_openpyxl_rows(path):
            yielded = True
            yield row
    except ImportError:
        if not yielded:
            yield from _iter_xlsx_stdlib_rows(path)
        else:
            raise
    except Exception as exc:
        if yielded:
            raise ValueError("Unable to parse XLSX workbook") from exc
        yield from _iter_xlsx_stdlib_rows(path)


def _iter_table_rows(
    path: Path,
    encoding: str | None,
    delimiter: str | None,
    *,
    suffix: str | None = None,
) -> Iterator[list[str]]:
    ext = (suffix if suffix is not None else path.suffix).lower()
    if ext in (".csv", ".tsv"):
        assert encoding is not None and delimiter is not None
        yield from _iter_csv_rows(path, encoding, delimiter)
    elif ext == ".xlsx":
        yield from _iter_xlsx_rows(path)
    else:
        raise ValueError(
            f"Unsupported tabular format: {ext or '<none>'}"
        )


def _read_table(
    path: Path, *, max_rows: int, count_all: bool, filename: str | None = None
) -> dict[str, Any]:
    suffix = Path(filename).suffix.lower() if filename else path.suffix.lower()
    encoding: str | None
    delimiter: str | None
    fmt: str
    if suffix in (".csv", ".tsv"):
        encoding, delimiter = _detect_csv_format(path, suffix=suffix)
        fmt = "csv"
    elif suffix == ".xlsx":
        encoding, delimiter = None, None
        fmt = "xlsx"
    else:
        raise ValueError(f"Unsupported tabular format: {suffix or '<none>'}")

    header: list[str] | None = None
    rows: list[list[str]] = []
    total = 0
    width = 0
    row_iter = _iter_table_rows(path, encoding, delimiter, suffix=suffix)
    try:
        for row in row_iter:
            if not row:
                continue
            if header is None:
                header = list(row)
                if len(header) > width:
                    width = len(header)
                if not count_all and max_rows <= 0:
                    break
                continue
            total += 1
            if len(row) > width:
                width = len(row)
            if len(rows) < max_rows:
                rows.append(list(row))
                if not count_all and len(rows) >= max_rows:
                    break
    finally:
        close = getattr(row_iter, "close", None)
        if close is not None:
            close()

    if header is None:
        header = []
        rows = []
        total = 0
    else:
        if width < len(header):
            width = len(header)
        if width > len(header):
            for i in range(len(header), width):
                header.append(f"column_{i + 1}")
        normalized: list[list[str]] = []
        for row in rows:
            item = list(row)
            if len(item) < width:
                item.extend([""] * (width - len(item)))
            elif len(item) > width:
                item = item[:width]
            normalized.append(item)
        rows = normalized

    sampled = bool(count_all and total > len(rows))
    return {
        "format": fmt,
        "encoding": encoding,
        "delimiter": delimiter,
        "header": header,
        "rows": rows,
        "row_count": total,
        "sampled": sampled,
    }


# ---------------------------------------------------------------------------
# Atomic writers
# ---------------------------------------------------------------------------


def _fsync_fd(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError:
        pass


def _write_rows_atomic(
    out_path: Path,
    header: list[str],
    rows: Iterable[list[str]],
    *,
    delimiter: str | None,
) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.suffix.lower() == ".xlsx":
        _write_xlsx_atomic(out_path, header, rows)
        return
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{out_path.name}.", suffix=".tmp", dir=out_path.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fd = -1
            writer = csv.writer(
                fh,
                delimiter=delimiter or ",",
                lineterminator="\n",
            )
            writer.writerow(header)
            for row in rows:
                writer.writerow(row)
            fh.flush()
            _fsync_fd(fh.fileno())
        os.replace(tmp_name, out_path)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _write_xlsx_atomic(
    out_path: Path, header: list[str], rows: Iterable[list[str]]
) -> None:
    try:
        from openpyxl import Workbook
    except ImportError as exc:
        raise ValueError(
            "Writing .xlsx output requires the optional openpyxl package; "
            "write to .csv or .tsv instead"
        ) from exc
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{out_path.name}.", suffix=".xlsx", dir=out_path.parent
    )
    os.close(fd)
    try:
        book = Workbook(write_only=True)
        sheet = book.create_sheet()
        sheet.append([str(value) for value in header])
        for row in rows:
            sheet.append([str(value) for value in row])
        book.save(tmp_name)
        os.replace(tmp_name, out_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _write_mapping_atomic(
    mapping_path: Path, payload: dict[str, Any]
) -> tuple[Path, str]:
    """Write a mapping without ever replacing a different one.

    An older mapping is the only way back for the copy it belongs to, and two
    folders may both hold a ``data_anonymized.csv``.
    """

    mapping_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, indent=2
    ).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{mapping_path.name}.",
        suffix=".tmp",
        dir=mapping_path.parent,
    )
    try:
        if hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(data)
            fh.flush()
            _fsync_fd(fh.fileno())
        mapping_path = _publish_new(Path(tmp_name), mapping_path, data)
        if hasattr(os, "chmod"):
            try:
                os.chmod(mapping_path, 0o600)
            except OSError:
                pass
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return mapping_path, hashlib.sha256(data).hexdigest()


def _publish_new(tmp: Path, wanted: Path, data: bytes) -> Path:
    """Move *tmp* to *wanted*, or to the first free ``name.N.mapping.json``."""

    stem = wanted.name[: -len(".mapping.json")]
    number = 1
    target = wanted
    while True:
        if target.exists():
            if target.read_bytes() == data:
                tmp.unlink()
                return target
        else:
            try:
                os.link(tmp, target)  # fails, unlike replace, if it now exists
            except FileExistsError:
                continue
            except OSError:  # no hard links on this filesystem
                os.replace(tmp, target)
                return target
            tmp.unlink()
            return target
        number += 1
        target = wanted.with_name(f"{stem}.{number}.mapping.json")


def _check_output_safety(
    src_path: Path, out_path: Path, mapping_dir: Path | None
) -> None:
    resolved_out = out_path.expanduser().resolve()
    resolved_src = src_path.expanduser().resolve()
    if resolved_out == resolved_src:
        raise ValueError("out_path must not overwrite the source file")
    if mapping_dir is not None:
        resolved_map = mapping_dir.expanduser().resolve()
        out_parent = resolved_out.parent
        if resolved_map == out_parent or resolved_map.is_relative_to(out_parent):
            raise ValueError(
                "mapping_dir must be outside the output workspace directory so "
                "re-identification keys cannot be uploaded with outputs"
            )


# ---------------------------------------------------------------------------
# Reversible anonymization
# ---------------------------------------------------------------------------


def _scan_every_row(
    src: Path, first: dict[str, Any], *, chunk_rows: int = 5000
) -> tuple[list[str], list[list[str]]]:
    """Return the full-width header and PII categories found in *any* row.

    A sample is not enough here: whatever it misses is published under the
    name "anonymized".
    """

    header = list(first["header"])
    found: list[set[str]] = [set() for _ in header]

    def scan(chunk: list[list[str]]) -> None:
        for idx in range(len(header), max(map(len, chunk), default=0)):
            header.append(f"column_{idx + 1}")
            found.append(set())
        for categories, new in zip(found, _scan_columns(header, chunk)[1]):
            categories.update(new)

    rows = (
        row
        for row in _iter_table_rows(src, first["encoding"], first["delimiter"])
        if row
    )
    next(rows, None)  # the header
    chunk: list[list[str]] = []
    for row in rows:
        chunk.append(row)
        if len(chunk) >= chunk_rows:
            scan(chunk)
            chunk = []
    scan(chunk)
    return header, [
        [category for category in _CATEGORY_PRIORITY if category in categories]
        for categories in found
    ]


def _select_category(columns: list[str], cats_by_idx: list[list[str]], idx: int) -> str:
    if cats_by_idx[idx]:
        return cats_by_idx[idx][0]
    info = _header_category(columns[idx])
    if info is not None:
        return info[0]
    return "anon"


def anonymize_tabular_file(
    src_path: Path | str,
    out_path: Path | str,
    mapping_dir: Path | str,
    *,
    columns: list[str] | None = None,
) -> dict[str, Any]:
    """Write an anonymized copy and a reversible 0o600 mapping file.

    The copy holds the first worksheet of a workbook; ``skipped_sheets`` names
    the others. Date columns that are not birth dates stay readable and are
    listed in ``date_columns_kept``, because replacing them would destroy
    follow-up times. Name them in ``columns`` to replace them as well.
    """

    src = Path(src_path)
    out = Path(out_path)
    map_dir = Path(mapping_dir)
    _check_output_safety(src, out, map_dir)

    first = _read_table(src, max_rows=0, count_all=False)
    if _first_row_is_data(first["header"]):
        raise ValueError(
            "The first row contains personal data instead of column names; "
            "add a header row before anonymizing"
        )
    header, cats_by_idx = _scan_every_row(src, first)
    display_columns = _display_columns(header)

    target_indices: list[int]
    if columns is None:
        target_indices = [
            idx for idx in range(len(header)) if set(cats_by_idx[idx]) - {"date"}
        ]
    else:
        target_indices = []
        missing: list[str] = []
        seen_indices: set[int] = set()
        for requested in columns:
            # A name can head several columns; all of them were requested.
            found = [i for i, name in enumerate(header) if name == requested] or [
                i
                for i, name in enumerate(header)
                if name.lower() == requested.lower()
            ]
            if not found:
                missing.append(str(requested))
                continue
            for found_idx in found:
                if found_idx not in seen_indices:
                    seen_indices.add(found_idx)
                    target_indices.append(found_idx)
        if missing:
            raise ValueError(
                "Unknown anonymization columns: " + ", ".join(missing)
            )
    target_indices.sort()

    category_by_idx: dict[int, str] = {}
    for idx in target_indices:
        category_by_idx[idx] = _select_category(
            display_columns, cats_by_idx, idx
        )

    state: dict[str, dict[str, Any]] = {}

    def _pseudonym(category: str, raw: str) -> str:
        bucket = state.get(category)
        if bucket is None:
            bucket = {
                "prefix": _CATEGORY_PREFIX.get(
                    category, _CATEGORY_PREFIX["anon"]
                ),
                "reverse": {},
                "values": {},
            }
            state[category] = bucket
        reverse = bucket["reverse"]
        if raw in reverse:
            return reverse[raw]
        seq = len(reverse) + 1
        pseudo = f"{bucket['prefix']}_{seq:04d}"
        reverse[raw] = pseudo
        bucket["values"][pseudo] = raw
        return pseudo

    encoding = first["encoding"]
    delimiter = first["delimiter"]
    fmt = first["format"]
    if fmt == "xlsx":
        out_delimiter = "\t" if out.suffix.lower() == ".tsv" else ","
    else:
        out_delimiter = delimiter or ","
        if out.suffix.lower() == ".tsv" and out_delimiter != "\t":
            out_delimiter = "\t"

    row_count = 0
    header_len = len(header)

    def _transform_rows() -> Iterator[list[str]]:
        nonlocal row_count
        row_iter = _iter_table_rows(src, encoding, delimiter)
        try:
            seen_header = False
            for row in row_iter:
                if not row:
                    continue
                if not seen_header:
                    seen_header = True
                    continue
                row_count += 1
                item = list(row)
                if len(item) < header_len:
                    item.extend([""] * (header_len - len(item)))
                for idx in target_indices:
                    if idx >= len(item):
                        continue
                    cell = item[idx]
                    if cell.strip() == "" or cell.strip() in _MISSING_MARKERS:
                        continue
                    item[idx] = _pseudonym(category_by_idx[idx], cell)
                yield item
        finally:
            close = getattr(row_iter, "close", None)
            if close is not None:
                close()

    _write_rows_atomic(out, header, _transform_rows(), delimiter=out_delimiter)

    out_digest = hashlib.sha256()
    with out.open("rb") as out_fh:
        for chunk in iter(lambda: out_fh.read(1 << 20), b""):
            out_digest.update(chunk)

    mapping_payload: dict[str, Any] = {
        "version": 1,
        "mapping_kind": "openscidesk_anonymization",
        "source_name": src.name,
        "output_path": str(out.expanduser().resolve()),
        "output_sha256": out_digest.hexdigest(),
        "columns": [],
    }
    for idx in target_indices:
        category = category_by_idx[idx]
        bucket = state.get(category)
        values = dict(sorted(bucket["values"].items())) if bucket else {}
        mapping_payload["columns"].append(
            {
                "column": display_columns[idx],
                "index": idx,
                "category": category,
                "prefix": _CATEGORY_PREFIX.get(
                    category, _CATEGORY_PREFIX["anon"]
                ),
                "values": values,
            }
        )
    mapping_path, mapping_sha256 = _write_mapping_atomic(
        map_dir / f"{out.name}.mapping.json", mapping_payload
    )

    unique_values_mapped = sum(len(b["values"]) for b in state.values())
    return {
        "out_path": str(out),
        "mapping_path": str(mapping_path),
        "mapping_sha256": mapping_sha256,
        "anonymized_columns": [display_columns[i] for i in target_indices],
        # Columns that look personal but were not in an explicit ``columns``.
        "remaining_pii_columns": [
            name
            for i, name in enumerate(display_columns)
            if set(cats_by_idx[i]) - {"date"} and i not in category_by_idx
        ],
        "date_columns_kept": [
            name
            for i, name in enumerate(display_columns)
            if cats_by_idx[i] == ["date"] and i not in category_by_idx
        ],
        "skipped_sheets": (
            [
                sheet["name"]
                for sheet in _read_other_sheets(src, max_rows=0, count_all=False)
            ]
            if fmt == "xlsx"
            else []
        ),
        "row_count": row_count,
        "unique_values_mapped": unique_values_mapped,
    }


def find_unverified_text_columns(
    path: Path | str,
    *,
    excluded: set[str] | None = None,
    max_rows: int = 500,
) -> list[str]:
    """Return non-numeric text columns that were not anonymized or kept as dates."""

    skip = excluded or set()
    table = _read_table(Path(path), max_rows=max_rows, count_all=False)
    header = _display_columns(table["header"])
    rows = table["rows"]
    unverified: list[str] = []
    for idx, name in enumerate(header):
        if name in skip:
            continue
        has_text = False
        for row in rows:
            if idx >= len(row):
                continue
            s = row[idx].strip() if isinstance(row[idx], str) else str(row[idx]).strip()
            if not s or s in _MISSING_MARKERS:
                continue
            if _parse_number(s) is not None:
                continue
            has_text = True
            break
        if has_text:
            unverified.append(name)
    return unverified


def deanonymize_table(
    src_path: Path | str,
    mapping_path: Path | str,
    out_path: Path | str,
) -> dict[str, Any]:
    """Restore an anonymized table locally using its mapping JSON."""

    src = Path(src_path)
    out = Path(out_path)
    mapping_file = Path(mapping_path)
    resolved_out = out.expanduser().resolve()
    resolved_src = src.expanduser().resolve()
    if resolved_out == resolved_src:
        raise ValueError("out_path must not overwrite the source file")

    payload = json.loads(mapping_file.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("mapping_kind") != (
        "openscidesk_anonymization"
    ):
        raise ValueError("Invalid anonymization mapping file")

    first = _read_table(src, max_rows=1, count_all=False)
    header = list(first["header"])
    display_columns = [
        name.strip() or f"column_{i + 1}" for i, name in enumerate(header)
    ]
    maps_by_idx: dict[int, dict[str, str]] = {}
    restored_columns: list[str] = []
    for entry in payload.get("columns", []):
        if not isinstance(entry, dict):
            continue
        name = entry.get("column")
        idx = entry.get("index")
        if not isinstance(idx, int) or idx < 0 or idx >= len(display_columns):
            if isinstance(name, str) and name in display_columns:
                idx = display_columns.index(name)
            else:
                continue
        elif isinstance(name, str) and display_columns[idx] != name:
            if name in display_columns:
                idx = display_columns.index(name)
            else:
                continue
        values = entry.get("values")
        if not isinstance(values, dict):
            continue
        cleaned = {
            str(k): str(v) for k, v in values.items() if isinstance(v, str)
        }
        maps_by_idx.setdefault(idx, {}).update(cleaned)
        restored_columns.append(display_columns[idx])

    encoding = first["encoding"]
    delimiter = first["delimiter"]
    fmt = first["format"]
    if fmt == "xlsx":
        out_delimiter = "\t" if out.suffix.lower() == ".tsv" else ","
    else:
        out_delimiter = delimiter or ","
        if out.suffix.lower() == ".tsv" and out_delimiter != "\t":
            out_delimiter = "\t"

    row_count = 0
    restored_values = 0
    header_len = len(header)

    def _restore_rows() -> Iterator[list[str]]:
        nonlocal row_count, restored_values
        row_iter = _iter_table_rows(src, encoding, delimiter)
        try:
            seen_header = False
            for row in row_iter:
                if not row:
                    continue
                if not seen_header:
                    seen_header = True
                    continue
                row_count += 1
                item = list(row)
                if len(item) < header_len:
                    item.extend([""] * (header_len - len(item)))
                for idx, mapping in maps_by_idx.items():
                    if idx >= len(item):
                        continue
                    cell = item[idx]
                    if cell in mapping:
                        item[idx] = mapping[cell]
                        restored_values += 1
                yield item
        finally:
            close = getattr(row_iter, "close", None)
            if close is not None:
                close()

    _write_rows_atomic(out, header, _restore_rows(), delimiter=out_delimiter)
    return {
        "out_path": str(out),
        "mapping_path": str(mapping_file),
        "row_count": row_count,
        "restored_values": restored_values,
        "restored_columns": restored_columns,
    }


# ---------------------------------------------------------------------------
# Data health cards
# ---------------------------------------------------------------------------


def _parse_number(value: str) -> float | None:
    s = value.strip()
    if not s or _LEADING_ZERO_RE.fullmatch(s):
        return None
    try:
        number = float(s)
    except ValueError:
        return None
    if not math.isfinite(number):
        return None
    return number


def _infer_column(values: list[str]) -> tuple[str, list[Any] | None, bool]:
    if not values:
        return ("empty", None, False)

    if all(_INT_RE.fullmatch(v) for v in values):
        return ("integer", [int(v) for v in values], False)

    numbers: list[float] = []
    numeric_count = 0
    for value in values:
        parsed = _parse_number(value)
        if parsed is not None:
            numeric_count += 1
            numbers.append(parsed)
    if numeric_count == len(values):
        return ("numeric", numbers, False)

    if all(_parse_date_like(value) is not None for value in values):
        return ("date", None, False)

    unique_count = len(set(values))
    if unique_count <= 20 and unique_count <= max(2, len(values) // 2):
        inferred = "categorical"
    else:
        inferred = "text"
    mixed_numeric = 0 < numeric_count < len(values) and numeric_count > 0
    return (inferred, None, mixed_numeric)


def _clean_number(value: Any) -> Any:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _column_stats(
    columns: list[str],
    rows: list[list[str]],
    redacted_indices: set[int] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    nrows = len(rows)
    redacted = redacted_indices or set()
    stats: list[dict[str, Any]] = []
    warnings: list[str] = []
    for idx, name in enumerate(columns):
        values = [
            row[idx] if idx < len(row) else "" for row in rows
        ]
        nonmissing = [
            text
            for text in (str(v).strip() for v in values)
            if text and text not in _MISSING_MARKERS
        ]
        missing_count = nrows - len(nonmissing)
        missing_pct = (
            round((missing_count / nrows) * 100.0, 2) if nrows else 0.0
        )
        unique_count = len(set(nonmissing))
        inferred, numbers, mixed_numeric = _infer_column(nonmissing)
        # A PII column's numeric extrema/median would echo raw identifiers;
        # keep the summary shape without exposing cell values.
        if inferred in ("integer", "numeric") and numbers and idx not in redacted:
            min_val = _clean_number(min(numbers))
            max_val = _clean_number(max(numbers))
            median_val = _clean_number(statistics.median(numbers))
        else:
            min_val = max_val = median_val = None
        stats.append(
            {
                "name": name,
                "inferred_type": inferred,
                "missing_count": missing_count,
                "missing_pct": missing_pct,
                "unique_count": unique_count,
                "min": min_val,
                "max": max_val,
                "median": median_val,
            }
        )
        if nrows and missing_pct > 30:
            warnings.append(
                f"Column '{name}' has {missing_pct}% missing values (above 30%)."
            )
        if nonmissing and unique_count == 1:
            warnings.append(f"Column '{name}' is constant.")
        if mixed_numeric:
            warnings.append(
                f"Column '{name}' mixes numeric and string values."
            )
    return stats, warnings


def _inspect_table(
    path: Path, size_bytes: int, max_rows: int, *, filename: str | None = None
) -> dict[str, Any]:
    table = _read_table(path, max_rows=max_rows, count_all=True, filename=filename)
    header = table["header"]
    rows = table["rows"]
    columns = _display_columns(header)
    headerless = _first_row_is_data(header)
    findings, per_column_categories = _scan_columns(
        columns, [header, *rows] if headerless else rows
    )
    redacted_indices = {
        idx for idx, cats in enumerate(per_column_categories) if cats
    }
    stats, warnings = _column_stats(columns, rows, redacted_indices)
    if table["encoding"] == "gb18030":
        warnings.insert(
            0, "File decoded as GB18030/GBK (legacy Chinese encoding)."
        )
    if headerless:
        warnings.append(
            "The first row contains personal data instead of column names; "
            "add a header row before anonymizing."
        )
    if table["sampled"]:
        warnings.append(
            f"The privacy check read only the first {len(rows)} of "
            f"{table['row_count']} rows; later rows may still contain "
            "personal data. Local anonymization always checks every row."
        )
        warnings.append(
            f"Column statistics use the first {len(rows)} of "
            f"{table['row_count']} rows."
        )
    others = (
        _read_other_sheets(path, max_rows=max_rows, count_all=True)
        if table["format"] == "xlsx"
        else []
    )
    if others:
        names = ", ".join(sheet["name"] for sheet in others)
        warnings.append(
            "Column statistics describe the first worksheet only. The privacy "
            f"check also read: {names}."
        )
        warnings.append(
            "Local anonymization writes only the first worksheet; save the "
            "others as separate files to keep them."
        )
        warnings.extend(
            f"The privacy check read only the first {len(sheet['rows'])} of "
            f"{sheet['row_count']} rows of worksheet '{sheet['name']}'."
            for sheet in others
            if sheet["row_count"] > len(sheet["rows"])
        )
    dates = [
        columns[idx]
        for idx, cats in enumerate(per_column_categories)
        if cats == ["date"]
    ]
    if dates:
        warnings.append(
            "Calendar dates can help identify a patient. Local anonymization "
            f"leaves these date columns unchanged: {', '.join(dates)}."
        )
    if rows:
        missing_total = sum(col["missing_count"] for col in stats)
        denom = len(rows) * len(columns)
        missing_cells_pct = (
            round((missing_total / denom) * 100.0, 2) if denom else 0.0
        )
        duplicate_rows_sampled = len(rows) - len(
            {tuple(row) for row in rows}
        )
    else:
        missing_cells_pct = 0.0
        duplicate_rows_sampled = 0
    if duplicate_rows_sampled > 0:
        warnings.append(
            f"{duplicate_rows_sampled} duplicate data row(s) in the sampled rows."
        )
    pii = _pii_payload(
        [*findings, *_other_sheet_findings(others)],
        len(rows) + sum(len(sheet["rows"]) for sheet in others),
    )
    return {
        "kind": "table",
        "size_bytes": size_bytes,
        "encoding": table["encoding"],
        "delimiter": table["delimiter"],
        "row_count": table["row_count"],
        "sampled": table["sampled"],
        "col_count": len(columns),
        "other_sheets": [
            {
                "name": sheet["name"],
                "row_count": sheet["row_count"],
                "col_count": len(sheet["header"]),
            }
            for sheet in others
        ],
        "missing_cells_pct": missing_cells_pct,
        "duplicate_rows_sampled": duplicate_rows_sampled,
        "columns": stats,
        "warnings": warnings,
        "pii": pii,
    }


def _inspect_bib(path: Path, size_bytes: int) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8", errors="replace")
    counts: Counter[str] = Counter()
    for match in re.finditer(
        r"(?im)^[^\S\n]*@([A-Za-z][A-Za-z0-9_-]*)[^\S\n]*[{(]", text
    ):
        entry_type = match.group(1).lower()
        if entry_type in {"comment", "string", "preamble"}:
            continue
        counts[entry_type] += 1
    entry_count = sum(counts.values())
    warnings: list[str] = []
    if entry_count == 0:
        warnings.append("No BibTeX entries found.")
    return {
        "kind": "bibliography",
        "entry_count": entry_count,
        "entry_types": dict(sorted(counts.items())),
        "size_bytes": size_bytes,
        "warnings": warnings,
    }


def _inspect_ris(path: Path, size_bytes: int) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8", errors="replace")
    entry_count = len(re.findall(r"(?m)^TY\s{1,}-\s*", text))
    warnings: list[str] = []
    if entry_count == 0:
        warnings.append("No RIS records found.")
    return {
        "kind": "bibliography",
        "entry_count": entry_count,
        "size_bytes": size_bytes,
        "warnings": warnings,
    }


def _inspect_pdf(path: Path, size_bytes: int) -> dict[str, Any]:
    page_count = 0
    has_text_hint = False
    tail = b""
    with path.open("rb") as fh:
        while True:
            block = fh.read(1024 * 1024)
            if not block:
                break
            buf = tail + block
            offset = len(tail)
            for match in _PDF_PAGE_RE.finditer(buf):
                if match.end() > offset:
                    page_count += 1
            if (
                b"/Font" in buf
                or b"/Text" in buf
                or b"/ToUnicode" in buf
            ):
                has_text_hint = True
            tail = buf[-64:]
    warnings: list[str] = []
    if page_count == 0:
        warnings.append(
            "No uncompressed /Type /Page objects found; page count is an estimate."
        )
    else:
        warnings.append(
            "Page count is a heuristic scan of uncompressed PDF objects."
        )
    if not has_text_hint:
        warnings.append(
            "No embedded text hints detected; the PDF may be image-only and "
            "require OCR."
        )
    return {
        "kind": "pdf",
        "size_bytes": size_bytes,
        "page_count": page_count,
        "page_count_estimate": page_count,
        "has_text_hint": has_text_hint,
        "warnings": warnings,
    }


def _rds_header_valid(head: bytes) -> bool:
    if head.startswith(b"\x1f\x8b"):
        return True
    if head[:2] in (b"X\n", b"A\n", b"B\n"):
        if len(head) >= 6:
            version = head[2:6]
            if version in (
                b"\x00\x00\x00\x02",
                b"\x00\x00\x00\x03",
                b"\x00\x00\x00\x00",
            ):
                return True
        return len(head) >= 2 and head[:2] == b"X\n"
    if head.startswith(b"BZh") or head.startswith(b"\xfd7zXZ\x00"):
        return True
    return False


def _inspect_matrix(path: Path, size_bytes: int, fmt: str) -> dict[str, Any]:
    with path.open("rb") as fh:
        head = fh.read(8)
    if fmt == "h5ad":
        valid = head.startswith(_HDF5_MAGIC)
        if size_bytes == 0:
            warnings = ["Matrix file is empty."]
        elif not valid:
            warnings = [
                "File header does not match the HDF5 signature; this may not "
                "be a valid .h5ad file."
            ]
        else:
            warnings = []
        hint_zh = (
            ".h5ad 是 HDF5/AnnData 矩阵：建议在 Python 中用 "
            "scanpy.read_h5ad 按需/抽样读取；大文件请使用远端计算，避免将"
            "整表载入本机内存。"
        )
        hint_en = (
            ".h5ad is an HDF5/AnnData matrix: read lazily or sample with "
            "Python scanpy.read_h5ad; for large files use remote compute "
            "instead of loading the whole matrix locally."
        )
    else:
        valid = _rds_header_valid(head)
        if size_bytes == 0:
            warnings = ["Matrix file is empty."]
        elif not valid:
            warnings = [
                "File header does not match a gzip or RDS serialization "
                "signature; this may not be a valid .rds file."
            ]
        else:
            warnings = []
        hint_zh = (
            ".rds 是 R 序列化矩阵/对象：建议在 R 中用 readRDS 读取（如为 "
            "Seurat 对象则用 readRDS/Seurat 流程）；大文件请使用远端计算，"
            "避免将整表载入本机内存。"
        )
        hint_en = (
            ".rds is an R serialized matrix/object: load with R readRDS (or the "
            "Seurat workflow); for large files use remote compute instead of "
            "loading the whole object locally."
        )
    if size_bytes > 100 * 1024 * 1024:
        warnings.append(
            "Matrix file is large; prefer remote compute or sampled reads."
        )
    return {
        "kind": "matrix",
        "format": fmt,
        "size_bytes": size_bytes,
        "header_valid": valid,
        "magic_ok": valid,
        "hint_zh": hint_zh,
        "hint_en": hint_en,
        "warnings": warnings,
    }


def inspect_data_health(
    path: Path | str, *, max_rows: int = 2000, filename: str | None = None
) -> dict[str, Any]:
    """Return a zero-token health card for a clinical data file."""

    p = Path(path)
    size_bytes = p.stat().st_size
    suffix = Path(filename).suffix.lower() if filename else p.suffix.lower()
    if suffix in (".csv", ".tsv", ".xlsx"):
        return _inspect_table(p, size_bytes, max_rows, filename=filename)
    if suffix == ".bib":
        return _inspect_bib(p, size_bytes)
    if suffix == ".ris":
        return _inspect_ris(p, size_bytes)
    if suffix == ".pdf":
        return _inspect_pdf(p, size_bytes)
    if suffix == ".h5ad":
        return _inspect_matrix(p, size_bytes, "h5ad")
    if suffix == ".rds":
        return _inspect_matrix(p, size_bytes, "rds")
    return {
        "kind": "unknown",
        "size_bytes": size_bytes,
        "warnings": [
            "Unsupported file type for data health inspection: "
            f"{suffix or '<no extension>'}."
        ],
    }
