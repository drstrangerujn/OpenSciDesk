"""openscidesk/review/lookups.py - Stage 1 second half (G1, G8-G14, G16) and citation cache adapters.

Offline-safe: zero network calls, zero disk scans, and zero direct sqlite3/httpx imports.
SQLite integration uses a duck-typed DB-API connection Protocol so layer rules remain strict.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from typing import Any, Literal, Protocol
import msgspec
from msgspec import Struct

from openscidesk.review.gates import GateFail

MAJOR = "major_methodological"
_END = ".,;:'\"*`"
_PAIR = {")": "(", "]": "[", "}": "{", ">": "<"}

# Strictly linear-time regexes (bounded quantifiers, unambiguous anchors, ASCII digits for PMIDs).
DOI_RE = re.compile(
    r"(?<![A-Za-z0-9.])10\.[0-9]{4,9}/(?:\(SICI\)\S{1,300}|[^\s\"<>|`\u200b\u3001\u3002\uff0c\uff1b\uff09\u300b\u3011]{1,300})",
    re.I,
)
PMID_RE = re.compile(r"\bPMIDs?:?[ \t]{0,4}([0-9]{1,8}(?:[ \t]*[,;][ \t]*[0-9]{1,8}){0,20})\b", re.I)
ARXIV_RE = re.compile(
    r"(?i)(?:\barXiv:[ \t]{0,2}|arxiv\.org/(?:abs|pdf)/)([0-9]{4}\.[0-9]{4,5}(?:v[0-9]{1,3})?|[a-z-]+(?:\.[a-z]{2})?/[0-9]{7}(?:v[0-9]{1,3})?)\b"
)
LINK_RE = re.compile(r"\]\((?:osd:)?([^()\s]+)\)")
N_RE = re.compile(r"\bn[ \t]*=[ \t]*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)", re.I)
_PER_GROUP_RE = re.compile(r"(?i)\b(?:per[ \t]+(?:group|arm|cohort|cluster|site|batch|condition|stratum)|each)\b")
_SCHEME_OR_ANCHOR = re.compile(r"(?i)(?:[a-z][a-z0-9+.-]*:|#|10\.\d{4,9}/)")
_FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
_VALID_DOI_KEY = re.compile(r"\Adoi:10\.[0-9]{4,9}/\S+\Z")
_VALID_PMID_KEY = re.compile(r"\Apmid:[0-9]+\Z")
_VALID_ARXIV_KEY = re.compile(r"\Aarxiv:(?:[0-9]{4}\.[0-9]{4,5}|[a-z-]+(?:\.[a-z]{2})?/[0-9]{7})(?:v[0-9]{1,3})?\Z")

CitationLookupState = Literal["found", "not_found", "error"]
CitationNotice = Literal["none", "retracted", "concern", "corrected", "unknown"]

TTL_DAYS: dict[str, int] = {"found": 7, "not_found": 1, "error": 0}
MS_PER_DAY = 86_400_000


class ValueBinding(Protocol):
    """Duck-typed view of openscidesk.control.events.Binding."""

    @property
    def start(self) -> int: ...
    @property
    def end(self) -> int: ...
    @property
    def name(self) -> str: ...
    @property
    def value_id(self) -> int: ...
    @property
    def shown(self) -> str: ...


class SqlCursor(Protocol):
    def fetchone(self) -> Any: ...
    def fetchall(self) -> list[Any]: ...


class SqlConnection(Protocol):
    """Minimal DB-API 2.0 connection surface (e.g. sqlite3.Connection from openscidesk.store)."""

    def execute(self, sql: str, parameters: Sequence[Any] = (), /) -> SqlCursor: ...


class CitationRecord(Struct, frozen=True):
    """One row of the `citation` cache table."""

    key: str
    lookup: CitationLookupState
    notice: CitationNotice = "unknown"
    csl: dict[str, Any] | None = None
    source: str = ""
    checked_at: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "lookup": self.lookup,
            "notice": self.notice,
            "csl": self.csl,
            "source": self.source,
            "checked_at": self.checked_at,
        }


class CitationCache(Protocol):
    """Local offline cache interface for DOI/PMID/arXiv existence and retraction status."""

    def get(self, key: str) -> CitationRecord | None: ...
    def get_many(self, keys: Sequence[str]) -> dict[str, CitationRecord | None]: ...
    def put(self, record: CitationRecord) -> None: ...
    def put_many(self, records: Sequence[CitationRecord]) -> None: ...
    def delete(self, key: str) -> None: ...


class CitationResolver(Protocol):
    """Optional background resolver injected by runtime/control (never invoked by Stage 1)."""

    async def resolve(self, key: str) -> CitationRecord: ...


def normalize_citation_key(raw: str) -> str:
    """Normalize a DOI, PMID, or arXiv identifier to canonical lowercase `citation.key` format."""
    s = raw.strip()
    low = s.lower()
    if low.startswith("doi:"):
        body = s[4:].strip()
        key = "doi:" + body.lower()
    elif low.startswith("https://doi.org/") or low.startswith("http://doi.org/"):
        body = s.split("doi.org/", 1)[1].strip()
        key = "doi:" + body.lower()
    elif low.startswith("10."):
        key = "doi:" + low
    elif low.startswith("pmid:"):
        digits = s[5:].strip().lstrip("0") or "0"
        key = "pmid:" + digits
    elif low.startswith("pmid"):
        digits = s[4:].strip().lstrip("0") or "0"
        key = "pmid:" + digits
    elif low.startswith("arxiv:"):
        body = re.sub(r"v[0-9]{1,3}\Z", "", s[6:].strip().lower())
        key = "arxiv:" + body
    else:
        raise ValueError(f"Unsupported citation identifier: {raw!r}")

    if not (_VALID_DOI_KEY.match(key) or _VALID_PMID_KEY.match(key) or _VALID_ARXIV_KEY.match(key)):
        raise ValueError(f"Invalid canonical citation key: {key!r}")
    return key


class InMemoryCitationCache:
    """Offline in-memory citation cache for tests and ephemeral runs."""

    def __init__(self, initial: Sequence[CitationRecord] = ()) -> None:
        self._store: dict[str, CitationRecord] = {}
        self.put_many(initial)

    def get(self, key: str) -> CitationRecord | None:
        return self._store.get(normalize_citation_key(key))

    def get_many(self, keys: Sequence[str]) -> dict[str, CitationRecord | None]:
        out: dict[str, CitationRecord | None] = {}
        for k in keys:
            nk = normalize_citation_key(k)
            out[nk] = self._store.get(nk)
        return out

    def put(self, record: CitationRecord) -> None:
        nk = normalize_citation_key(record.key)
        self._store[nk] = CitationRecord(
            key=nk,
            lookup=record.lookup,
            notice=record.notice,
            csl=record.csl,
            source=record.source,
            checked_at=record.checked_at,
        )

    def put_many(self, records: Sequence[CitationRecord]) -> None:
        for r in records:
            self.put(r)

    def delete(self, key: str) -> None:
        self._store.pop(normalize_citation_key(key), None)


def _row_to_citation(row: Any) -> CitationRecord:
    if isinstance(row, Mapping):
        key, lookup, notice, raw_csl, source, checked_at = (
            row["key"],
            row["lookup"],
            row["notice"],
            row["csl"],
            row["source"],
            row["checked_at"],
        )
    else:
        key, lookup, notice, raw_csl, source, checked_at = (
            row[0],
            row[1],
            row[2],
            row[3],
            row[4],
            row[5],
        )
    if isinstance(raw_csl, (str, bytes)):
        csl = msgspec.json.decode(raw_csl)
    else:
        csl = raw_csl
    return CitationRecord(
        key=str(key),
        lookup=lookup,
        notice=notice,
        csl=csl,
        source=str(source),
        checked_at=int(checked_at),
    )


class SqliteCitationCache:
    """SQLite cache adapter backed by the v1.0 `citation` table (offline-safe).

    Accepts any DB-API connection (such as `openscidesk.store.db.connect(...)`).
    """

    def __init__(self, conn: SqlConnection) -> None:
        self._conn = conn

    def get(self, key: str) -> CitationRecord | None:
        nk = normalize_citation_key(key)
        row = self._conn.execute(
            "SELECT key, lookup, notice, csl, source, checked_at FROM citation WHERE key = ?",
            (nk,),
        ).fetchone()
        return _row_to_citation(row) if row is not None else None

    def get_many(self, keys: Sequence[str]) -> dict[str, CitationRecord | None]:
        norm_keys = list(dict.fromkeys(normalize_citation_key(k) for k in keys))
        out: dict[str, CitationRecord | None] = {k: None for k in norm_keys}
        if not norm_keys:
            return out
        # Batch in chunks of 500 to stay well under SQLite variable limits.
        for i in range(0, len(norm_keys), 500):
            chunk = norm_keys[i : i + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT key, lookup, notice, csl, source, checked_at FROM citation WHERE key IN ({placeholders})",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                rec = _row_to_citation(row)
                out[rec.key] = rec
        return out

    def put(self, record: CitationRecord) -> None:
        nk = normalize_citation_key(record.key)
        csl_json = msgspec.json.encode(record.csl).decode("utf-8") if record.csl is not None else None
        self._conn.execute(
            """
            INSERT INTO citation (key, lookup, notice, csl, source, checked_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                lookup = excluded.lookup,
                notice = excluded.notice,
                csl = excluded.csl,
                source = excluded.source,
                checked_at = excluded.checked_at
            """,
            (nk, record.lookup, record.notice, csl_json, record.source, int(record.checked_at)),
        )

    def put_many(self, records: Sequence[CitationRecord]) -> None:
        for r in records:
            self.put(r)

    def delete(self, key: str) -> None:
        nk = normalize_citation_key(key)
        self._conn.execute("DELETE FROM citation WHERE key = ?", (nk,))


class OfflineCitationLookup:
    """Cache-first citation lookup service. Stage 1 uses `read_cached()` strictly offline."""

    def __init__(self, cache: CitationCache, resolver: CitationResolver | None = None) -> None:
        self.cache = cache
        self.resolver = resolver

    def read_cached(self, keys: Sequence[str], now_ms: int) -> tuple[dict[str, CitationRecord | None], list[str]]:
        """Read cached citation records without any network call; also returns stale/missing keys."""
        records = self.cache.get_many(keys)
        stale: list[str] = []
        for k, rec in records.items():
            if rec is None:
                stale.append(k)
            else:
                days = (now_ms - rec.checked_at) / MS_PER_DAY
                if rec.lookup == "error" or days > TTL_DAYS[rec.lookup]:
                    stale.append(k)
        return records, stale

    async def refresh(self, keys: Sequence[str]) -> list[CitationRecord]:
        """Background refresh using the injected resolver; no-op when offline (resolver is None)."""
        if self.resolver is None:
            return []
        updated: list[CitationRecord] = []
        for k in dict.fromkeys(normalize_citation_key(x) for x in keys):
            rec = await self.resolver.resolve(k)
            self.cache.put(rec)
            updated.append(rec)
        return updated


def cited(text: str) -> tuple[list[str], list[str]]:
    """Extract (project files linked in the text, canonical citation keys)."""
    text = _FENCE.sub(" ", text)

    def _clean_doi(s: str) -> str:
        # Handle Markdown links `[10.1000/abc](https://...)`, punctuation, and preprint `.full.pdf` suffixes.
        s = s.split("](", 1)[0]
        # A closing bracket belongs to the DOI only if its matching opener appeared inside it.
        s = s.rstrip(_END)
        while s and s[-1] in _PAIR and s.count(s[-1]) > s.count(_PAIR[s[-1]]):
            s = s[:-1].rstrip(_END)
        s = re.sub(r"(?i)(?:v\d+)?\.full(?:\.pdf)?\Z", "", s)
        return "doi:" + s.lower()

    keys: list[str] = [_clean_doi(m.group(0)) for m in DOI_RE.finditer(text)]
    for m in PMID_RE.finditer(text):
        for part in re.split(r"[,;]", m.group(1)):
            digits = part.strip().lstrip("0")
            if digits:
                keys.append("pmid:" + digits)
    for m in ARXIV_RE.finditer(text):
        aid = re.sub(r"v[0-9]{1,3}\Z", "", m.group(1).lower())
        keys.append("arxiv:" + aid)

    files = [
        p
        for p in dict.fromkeys(LINK_RE.findall(text))
        if not _SCHEME_OR_ANCHOR.match(p)
    ]
    return files, list(dict.fromkeys(keys))


def _decode_meta(raw: Any) -> Mapping[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, (str, bytes)):
        decoded = msgspec.json.decode(raw)
        return decoded if isinstance(decoded, Mapping) else {}
    return {}


def _cite_fields(c: Any) -> tuple[str, str, int]:
    if isinstance(c, CitationRecord):
        return c.lookup, c.notice, c.checked_at
    return str(c["lookup"]), str(c["notice"]), int(c["checked_at"])


def lookups(
    text: str,
    bindings: Sequence[ValueBinding],
    missing: Sequence[str],
    latest: Mapping[str, Mapping[str, Any]],
    values: Mapping[int, Mapping[str, Any]],
    files: Mapping[str, Mapping[str, Any] | None],
    cites: Mapping[str, Any],
    now_ms: int,
) -> tuple[list[GateFail], list[str]]:
    """Run Stage 1 lookup gates G1, G8-G14, and G16.

    bindings, missing: from tokens.render().
    latest: name -> newest reported_value row (including rows with value=None for NaN/inf).
    values: value_id -> reported_value row + run_status.
    files: path -> artifact_version row + size, run_status; None if not in project.
    cites: canonical citation key -> CitationRecord / sqlite row / dict or None.
    Returns (failures, citation keys queued for background lookup per G14).
    """
    out: list[GateFail] = []
    queue: list[str] = []

    def bad(gate: str, sev: str, quote: str, msg: str) -> None:
        out.append(GateFail(gate, sev, quote, msg))

    for name in missing:
        r = latest.get(name)
        # A row without a finite value is G9; absent altogether is G1.
        if r is not None:
            bad("G9", "blocker", f"[no value: {name}]", f"The latest run reported {r['raw']}.")
        else:
            bad("G1", "blocker", f"[no value: {name}]", "No run has reported this value.")

    for b in bindings:
        r = values[b.value_id]
        a = max(text.rfind(". ", 0, b.start), text.rfind("\n", 0, b.start)) + 1
        end_candidates = [k for k in (text.find(". ", b.end), text.find("\n", b.end)) if k >= 0]
        z = min(end_candidates) if end_candidates else len(text)
        sent = text[a:z]
        ns = [int(x.replace(",", "")) for x in N_RE.findall(sent)]
        if r["n"] is not None and ns and r["n"] not in ns and not _PER_GROUP_RE.search(sent):
            bad("G8", MAJOR, sent.strip()[:200], f"{b.name} was computed with n = {r['n']}.")
        if r["run_status"] != "ok":
            bad("G16", MAJOR, b.shown, f"The run that reported {b.name} failed afterwards.")

    for path, f in files.items():
        meta = _decode_meta(f["meta"]) if f else {}
        if f is None:
            bad("G11", "blocker", path, "This file is not in the project.")
        elif not f["size"] or meta.get("valid") is False:
            bad("G11", "blocker", path, "This file is empty, or its content does not match its type.")
        elif meta.get("rows") == 0:
            bad("G10", MAJOR, path, "This table has no rows.")
        elif cols := [
            str(col)
            for col, null_count in meta.get("nulls", {}).items()
            if meta.get("rows") is not None and null_count == meta["rows"]
        ]:
            bad("G10", MAJOR, path, "Columns without any value: " + ", ".join(cols[:5]) + ".")
        if f and f["run_status"] not in (None, "ok"):
            bad("G16", MAJOR, path, "The run that wrote this file failed.")

    for key, c in cites.items():
        if c is None:
            queue.append(key)  # G14: uncached citation -> note "not checked", queue background lookup
            continue
        lookup_state, notice, checked_at = _cite_fields(c)
        days = (now_ms - checked_at) / MS_PER_DAY
        if notice == "retracted":
            bad("G13", "blocker", key, "This paper has been retracted.")
        elif notice == "concern":
            bad("G13", MAJOR, key, "There is an expression of concern about this paper.")
        elif lookup_state == "not_found" and days <= 1:
            bad("G12", "blocker", key, "This identifier does not exist.")
        if lookup_state == "error" or days > TTL_DAYS[lookup_state]:
            queue.append(key)  # G14: stale or failed cache entry -> queue refresh

    return out, queue
