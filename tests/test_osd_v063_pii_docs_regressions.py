"""Regression tests for OpenSciDesk v0.6.3 Branch 3 (Preview PII, Documents & Connectors P1s).

Covers:
- O6 P1-1: /deanonymize matches output_path, returns 409 on missing/ambiguous
  matches, and exposes mapping_filename/output_path/output_sha256 metadata.
- O6 P1-2: PII detection catches Last, First, Unicode names, weak headers
  (patient/subject/contact + Chinese equivalents), Excel datetime and D/M/Y
  dates, headerless address/dob rows without false-positives on Chinese headers,
  and reports unverified_text_columns on /anonymize.
- O6 P1-3: Linear-time SVG DOCTYPE, @font-face/url(), BibTeX author split, and
  BibTeX health-card scanning (no GIL freeze on adversarial inputs).
- O7 P1-1: Zotero DOCX edit aligns protected spans with TextMatcher so
  superscript numeric citations never jump into numbers, and refuses edits that
  remove/modify protected citation anchors.
- O7 P1-2: PubMed author formatting uses Last, Initials (and Last, Suffix,
  Initials), braces collective names containing "and" in BibTeX, and emits
  valid RIS AU lines.
- O7 P1-3: NCBI Bookshelf PubmedBookArticle XML is parsed and verified; if
  ESearch returns IDs that yield zero parsed records, ConnectorError is raised.
- O7 P1-4: LiteratureLedger normalizes Unicode/Chinese titles and authors and
  requires minimum length for authorless title-only keys.
- O7 P1-5: Damaged PDF fallback object scanner runs in linear time.
"""

from __future__ import annotations

import csv
import json
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s.store import Store
from openscidesk.connectors import ConnectorError, HTTPResponse
from openscidesk.connectors.crossref_retraction import bibtex_from_record
from openscidesk.connectors.literature_ledger import (
    LiteratureLedger,
    first_author,
    normalized_title,
)
from openscidesk.connectors.pubmed_pmc import fetch_pubmed_by_pmids, search_pubmed
from openscidesk.connectors.unified_search import UnifiedScienceConnector
from openscidesk.documents import docx_service, pdf_anchor, zotero_docx_core
from openscidesk.preview import data_health as dh
from openscidesk.preview import figures, references
from openscidesk.preview import routes as preview_routes

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


class _Handler:
    def __init__(self, body=None):
        self._req = body
        self.status = None
        self.payload = None

    def _body(self):
        return self._req

    def _json(self, payload, status=200):
        self.payload = payload
        self.status = status


class _Transport:
    def __init__(self, handler):
        self._handler = handler

    def __call__(self, url, *, method="GET", headers=None, body=None, timeout=30.0):
        result = self._handler(url)
        if isinstance(result, HTTPResponse):
            return result
        if isinstance(result, tuple):
            return HTTPResponse(result[0], result[1])
        return HTTPResponse(200, result)


def _write_csv(path: Path, rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows(rows)


def _read_csv(path: Path) -> list[list[str]]:
    with path.open("r", encoding="utf-8", newline="") as fh:
        return list(csv.reader(fh))


# ---------------------------------------------------------------------------
# O6 P1-1: /deanonymize output_path matching & 409 on ambiguity
# ---------------------------------------------------------------------------


def test_o6_p1_1_deanonymize_matches_output_path_and_409_on_missing_or_ambiguous(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    ws = tmp_path / "ws"
    ws.mkdir()
    _write_csv(ws / "a" / "data.csv", [["patient_name", "score"], ["Alice Able", "10"]])
    _write_csv(ws / "b" / "data.csv", [["patient_name", "score"], ["Bob Baker", "20"]])

    store = Store(data_dir / "openai4s.db")
    try:
        pid = store.create_project(name="Cohort")["project_id"]
        sid = store.new_frame(kind="turn", name="S1", project_id=pid)
        cfg = SimpleNamespace(data_dir=data_dir)
        runner = SimpleNamespace(active_workspace_for=lambda _sid: ws)

        h_a = _Handler({"session_id": sid, "path": "a/data.csv"})
        assert preview_routes.handle(h_a, "POST", "/anonymize", {}, cfg, store, runner)
        assert h_a.status == 200
        assert h_a.payload["mapping_filename"] == "data_anonymized.csv.mapping.json"
        assert Path(h_a.payload["output_path"]) == (ws / "a" / "data_anonymized.csv").resolve()

        h_b = _Handler({"session_id": sid, "path": "b/data.csv"})
        assert preview_routes.handle(h_b, "POST", "/anonymize", {}, cfg, store, runner)
        assert h_b.status == 200
        assert h_b.payload["mapping_filename"] == "data_anonymized.csv.2.mapping.json"
        assert Path(h_b.payload["output_path"]) == (ws / "b" / "data_anonymized.csv").resolve()

        # /pii-mappings exposes output_path and output_sha256 metadata.
        h_list = _Handler()
        assert preview_routes.handle(
            h_list, "GET", "/pii-mappings", {"session_id": [sid]}, cfg, store, runner
        )
        assert h_list.status == 200
        by_name = {m["mapping_filename"]: m for m in h_list.payload["mappings"]}
        assert Path(by_name["data_anonymized.csv.mapping.json"]["output_path"]) == (
            ws / "a" / "data_anonymized.csv"
        ).resolve()
        assert Path(by_name["data_anonymized.csv.2.mapping.json"]["output_path"]) == (
            ws / "b" / "data_anonymized.csv"
        ).resolve()
        assert len(by_name["data_anonymized.csv.2.mapping.json"]["output_sha256"]) == 64

        # Default deanonymize on b/data_anonymized.csv MUST restore Bob Baker, NOT Alice Able.
        h_rest_b = _Handler({"session_id": sid, "path": "b/data_anonymized.csv"})
        assert preview_routes.handle(h_rest_b, "POST", "/deanonymize", {}, cfg, store, runner)
        assert h_rest_b.status == 200
        assert h_rest_b.payload["mapping_filename"] == "data_anonymized.csv.2.mapping.json"
        assert h_rest_b.payload["output_path"] == str((ws / "b" / "data_anonymized.csv").resolve())
        assert "warnings" not in h_rest_b.payload
        assert _read_csv(ws / h_rest_b.payload["out_path"])[1][0] == "Bob Baker"

        # Delete b's mapping: default restore MUST return 409, never fall back to a's mapping.
        mapping_dir = data_dir / "pii-mappings" / sid
        b_mapping_path = mapping_dir / "data_anonymized.csv.2.mapping.json"
        b_mapping_path.unlink()
        h_missing = _Handler({"session_id": sid, "path": "b/data_anonymized.csv"})
        assert preview_routes.handle(h_missing, "POST", "/deanonymize", {}, cfg, store, runner)
        assert h_missing.status == 409

        # Duplicate mapping pointing to a/data_anonymized.csv: default restore MUST return 409.
        a_mapping = mapping_dir / "data_anonymized.csv.mapping.json"
        dup_mapping = mapping_dir / "data_anonymized.dup.mapping.json"
        dup_mapping.write_bytes(a_mapping.read_bytes())
        h_ambig = _Handler({"session_id": sid, "path": "a/data_anonymized.csv"})
        assert preview_routes.handle(h_ambig, "POST", "/deanonymize", {}, cfg, store, runner)
        assert h_ambig.status == 409

        # Modifying source file triggers SHA-256 mismatch warning on explicit restore.
        anon_a = ws / "a" / "data_anonymized.csv"
        anon_a.write_text(anon_a.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        h_warn = _Handler(
            {
                "session_id": sid,
                "path": "a/data_anonymized.csv",
                "mapping_filename": "data_anonymized.csv.mapping.json",
            }
        )
        assert preview_routes.handle(h_warn, "POST", "/deanonymize", {}, cfg, store, runner)
        assert h_warn.status == 200
        assert any("SHA-256" in w for w in h_warn.payload.get("warnings", []))
    finally:
        store.close()


# ---------------------------------------------------------------------------
# O6 P1-2: PII detection bypasses & Chinese header preservation
# ---------------------------------------------------------------------------


def test_o6_p1_2_unicode_and_comma_names_weak_headers_and_dates(tmp_path: Path) -> None:
    src = tmp_path / "cohort.csv"
    _write_csv(
        src,
        [
            ["name", "Patient", "contact", "dt_excel", "dt_slash", "dt_dot", "notes", "dose"],
            [
                "Smith, John",
                "José García",
                "Zoë Müller",
                "1980-05-12 00:00:00",
                "05/12/1980",
                "12.05.1980",
                "control",
                "10",
            ],
            [
                "Doe, Jane",
                "Anne-Marie O'Connor",
                "李明",
                "1985-11-23 14:30:00",
                "25/06/1990",
                "03.09.1977",
                "treated",
                "20",
            ],
        ],
    )
    out = tmp_path / "ws" / "out.csv"
    result = dh.anonymize_tabular_file(src, out, tmp_path / "keys")
    assert set(["name", "Patient", "contact"]).issubset(result["anonymized_columns"])
    assert set(["dt_excel", "dt_slash", "dt_dot"]).issubset(result["date_columns_kept"])
    assert result["remaining_pii_columns"] == []
    out_text = out.read_text(encoding="utf-8")
    for raw in ("Smith, John", "José García", "Zoë Müller", "Anne-Marie O'Connor", "李明"):
        assert raw not in out_text

    # Scan masking must not leak raw Unicode or comma-formatted names or full dates.
    scan = dh.scan_file_pii(src)
    blob = json.dumps(scan, ensure_ascii=False)
    for raw in ("Smith", "John", "José", "García", "Zoë", "Müller", "1980-05-12", "05/12/1980", "12.05.1980"):
        assert raw not in blob

    # Unverified text columns helper flags "notes" (free text) but not numeric "dose".
    unverified = dh.find_unverified_text_columns(
        out, excluded=set(result["anonymized_columns"]) | set(result["date_columns_kept"])
    )
    assert unverified == ["notes"]


def test_o6_p1_2_headerless_address_dob_and_chinese_headers(tmp_path: Path) -> None:
    headerless = tmp_path / "no_header.csv"
    _write_csv(
        headerless,
        [
            ["R1", "123 Main Street", "1980-05-12"],
            ["R2", "456 Oak Avenue", "1982-06-13"],
        ],
    )
    with pytest.raises(ValueError, match="header row"):
        dh.anonymize_tabular_file(headerless, tmp_path / "ws" / "out.csv", tmp_path / "keys")

    # Chinese clinical headers containing "号" (length >= 4) MUST NOT be misclassified
    # as headerless patient rows.
    cn_headers = tmp_path / "cn.csv"
    _write_csv(
        cn_headers,
        [
            ["患者姓名", "身份证号", "电话号码", "样本编号", "出生日期", "诊断"],
            ["张三", "110105198001020011", "13800138000", "S001", "1980-01-02", "高血压"],
        ],
    )
    assert dh._first_row_is_data(
        ["患者姓名", "身份证号", "电话号码", "样本编号", "出生日期", "诊断"]
    ) is False
    out = tmp_path / "ws" / "cn_anon.csv"
    res = dh.anonymize_tabular_file(cn_headers, out, tmp_path / "keys2")
    assert "患者姓名" in res["anonymized_columns"]
    assert "身份证号" in res["anonymized_columns"]
    assert "电话号码" in res["anonymized_columns"]


# ---------------------------------------------------------------------------
# O6 P1-3: Quadratic regex GIL freeze regressions
# ---------------------------------------------------------------------------


def test_o6_p1_3_svg_and_bib_linear_time(tmp_path: Path) -> None:
    # 30 KB SVG DOCTYPE with repeated spaces (previously ~3.5 s and froze other threads).
    doctype_svg = (b"<!DOCTYPE svg " + b" " * 30_000 + b"<svg width='10' height='10'></svg>")
    started = time.perf_counter()
    done = threading.Event()
    ticks = [0]

    def ticker() -> None:
        while not done.is_set():
            ticks[0] += 1
            time.sleep(0.005)

    t = threading.Thread(target=ticker)
    t.start()
    try:
        with pytest.raises(ValueError):
            figures._svg(doctype_svg)
    finally:
        done.set()
        t.join(timeout=2.0)
    elapsed_doctype = time.perf_counter() - started
    assert elapsed_doctype < 0.5, f"DOCTYPE scan took {elapsed_doctype:.2f}s"

    # 88 KB SVG @font-face without closing brace (previously ~4.0 s).
    fontface_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><style>'
        + ("@font-face   " * 6800)
        + "</style></svg>"
    ).encode("utf-8")
    started = time.perf_counter()
    figures._svg(fontface_svg)
    elapsed_fontface = time.perf_counter() - started
    assert elapsed_fontface < 0.5, f"@font-face scan took {elapsed_fontface:.2f}s"

    # 16,000 spaces in BibTeX author field (previously ~1.56 s).
    bib_spaces = tmp_path / "spaces.bib"
    bib_spaces.write_text(
        "@article{k1, title={T}, author={Alice" + " " * 16_000 + "Bob}, year={2020}}\n",
        encoding="utf-8",
    )
    started = time.perf_counter()
    refs = references.inspect_references(bib_spaces)
    elapsed_author = time.perf_counter() - started
    assert elapsed_author < 0.5, f"BibTeX author split took {elapsed_author:.2f}s"
    assert len(refs["entries"]) == 1

    # Plain <!DOCTYPE svg> without trailing whitespace is accepted (no internal subset).
    plain_doctype = figures._svg(
        b'<!DOCTYPE svg><svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>'
    )
    assert plain_doctype["width"] == 10

    # 16,000 blank lines in BibTeX data-health scan (previously ~0.43 s).
    bib_blanks = tmp_path / "blanks.bib"
    bib_blanks.write_text("\n" * 16_000 + "@article{k1, title={T}}\n", encoding="utf-8")
    started = time.perf_counter()
    card = dh.inspect_data_health(bib_blanks)
    elapsed_bib = time.perf_counter() - started
    assert elapsed_bib < 0.5, f"BibTeX health scan took {elapsed_bib:.2f}s"
    assert card["entry_count"] == 1


# ---------------------------------------------------------------------------
# O7 P1-1: Zotero DOCX superscript citation TextMatcher alignment
# ---------------------------------------------------------------------------


def _make_docx(path: Path, body_xml: str) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="{W}"><w:body>{body_xml}</w:body></w:document>',
        )
    return path


def _sup_citation(text: str) -> str:
    return (
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:instrText xml:space="preserve"> ADDIN ZOTERO_ITEM CSL_CITATION {"items":[]} </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        f'<w:r><w:rPr><w:vertAlign w:val="superscript"/></w:rPr><w:t>{text}</w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    )


def test_o7_p1_1_docx_superscript_citation_stays_anchored(tmp_path: Path) -> None:
    source = _make_docx(
        tmp_path / "sup.docx",
        '<w:p><w:r><w:t xml:space="preserve">In 2019 we saw 10 cats</w:t></w:r>'
        + _sup_citation("1")
        + '<w:r><w:t xml:space="preserve">.</w:t></w:r></w:p>',
    )
    target = tmp_path / "sup_out.docx"
    docx_service.edit_docx_paragraphs(source, target, {0: "In 2019 we saw 10 dogs1."})
    info = docx_service.inspect_docx(target)["paragraphs"][0]
    assert info["text"] == "In 2019 we saw 10 dogs1."
    assert info["citation_count"] == 1
    assert info["citations"][0] == {"text": "1", "start": 22, "end": 23}

    # Example B: "We enrolled 12 patients² in the study."
    source_b = _make_docx(
        tmp_path / "sup_b.docx",
        '<w:p><w:r><w:t xml:space="preserve">We enrolled 12 patients</w:t></w:r>'
        + _sup_citation("2")
        + '<w:r><w:t xml:space="preserve"> in the study.</w:t></w:r></w:p>',
    )
    target_b = tmp_path / "sup_b_out.docx"
    docx_service.edit_docx_paragraphs(
        source_b, target_b, {0: "We enrolled 12 subjects2 in the study."}
    )
    info_b = docx_service.inspect_docx(target_b)["paragraphs"][0]
    assert info_b["text"] == "We enrolled 12 subjects2 in the study."
    assert info_b["citations"][0] == {"text": "2", "start": 23, "end": 24}

    # Deleting a citation anchor MUST raise Refused instead of duplicating fields.
    source_c = _make_docx(
        tmp_path / "two.docx",
        '<w:p><w:r><w:t xml:space="preserve">Foo </w:t></w:r>'
        + _sup_citation("[1]")
        + '<w:r><w:t xml:space="preserve"> bar </w:t></w:r>'
        + _sup_citation("[2]")
        + '<w:r><w:t xml:space="preserve"> baz</w:t></w:r></w:p>',
    )
    target_c = tmp_path / "two_out.docx"
    with pytest.raises(zotero_docx_core.Refused):
        docx_service.edit_docx_paragraphs(source_c, target_c, {0: "Foo bar [2] baz"})
    assert not target_c.exists()


# ---------------------------------------------------------------------------
# O7 P1-2: PubMed author parsing for BibTeX and RIS
# ---------------------------------------------------------------------------


def test_o7_p1_2_pubmed_authors_bibtex_and_ris() -> None:
    xml = """<PubmedArticleSet>
      <PubmedArticle>
        <MedlineCitation>
          <PMID>999001</PMID>
          <Article>
            <Journal>
              <Title>Test Journal</Title>
              <JournalIssue><PubDate><Year>2024</Year></PubDate></JournalIssue>
            </Journal>
            <ArticleTitle>Author parsing test</ArticleTitle>
            <AuthorList>
              <Author><LastName>Smith</LastName><Initials>JA</Initials></Author>
              <Author><LastName>van der Berg</LastName><Initials>K</Initials><Suffix>Jr</Suffix></Author>
              <Author><CollectiveName>Writing Committee and Investigators</CollectiveName></Author>
            </AuthorList>
          </Article>
        </MedlineCitation>
      </PubmedArticle>
    </PubmedArticleSet>"""
    transport = _Transport(
        lambda url: json.dumps({"esearchresult": {"idlist": ["999001"]}})
        if "esearch.fcgi" in url
        else xml
    )
    records = search_pubmed("test", limit=1, transport=transport)
    assert len(records) == 1
    rec = records[0]
    assert rec["authors"] == [
        "Smith, JA",
        "van der Berg, Jr, K",
        "Writing Committee and Investigators",
    ]
    assert rec["collective_authors"] == ["Writing Committee and Investigators"]

    bib = bibtex_from_record(rec)
    assert (
        "author = {Smith, JA and van der Berg, Jr, K and {Writing Committee and Investigators}},"
        in bib
    )

    ledger = LiteratureLedger()
    ledger.add(rec)
    ris = ledger.export_ris()
    assert "AU  - Smith, JA" in ris
    assert "AU  - van der Berg, Jr, K" in ris
    assert "AU  - Writing Committee and Investigators" in ris

    # Legacy unformatted PubMed-style author string still gets comma in RIS export.
    legacy = LiteratureLedger()
    legacy.add({"title": "Legacy paper", "authors": ["Jones AB", "Writing Group and Partners"], "year": "2020"})
    legacy_ris = legacy.export_ris()
    assert "AU  - Jones, AB" in legacy_ris
    assert "AU  - Writing Group and Partners" in legacy_ris


# ---------------------------------------------------------------------------
# O7 P1-3: NCBI Bookshelf PubmedBookArticle support
# ---------------------------------------------------------------------------


def test_o7_p1_3_pubmed_bookshelf_article_and_unparsed_id_error() -> None:
    book_xml = """<PubmedArticleSet>
      <PubmedBookArticle>
        <BookDocument>
          <PMID Version="1">30020676</PMID>
          <ArticleIdList>
            <ArticleId IdType="bookaccession">NBK513261</ArticleId>
          </ArticleIdList>
          <Book>
            <Publisher><PublisherName>StatPearls Publishing</PublisherName></Publisher>
            <BookTitle>StatPearls</BookTitle>
            <PubDate><Year>2024</Year></PubDate>
          </Book>
          <ArticleTitle>Melanoma</ArticleTitle>
          <AuthorList>
            <Author><LastName>Heistein</LastName><Initials>JB</Initials></Author>
          </AuthorList>
          <Abstract><AbstractText>Melanoma overview.</AbstractText></Abstract>
          <ContributionDate><Year>2024</Year></ContributionDate>
        </BookDocument>
      </PubmedBookArticle>
    </PubmedArticleSet>"""

    transport = _Transport(
        lambda url: json.dumps({"esearchresult": {"idlist": ["30020676"]}})
        if "esearch.fcgi" in url
        else book_xml
    )
    conn = UnifiedScienceConnector(transport=transport, use_cache=False)
    verified = conn.verify_citation("pmid", "30020676")
    assert verified["exists"] is True
    assert verified["verified"] is True
    assert verified["type"] == "book"
    assert verified["title"] == "Melanoma"
    assert verified["journal"] == "StatPearls"
    assert verified["year"] == "2024"
    assert verified["authors"] == ["Heistein, JB"]

    batched = fetch_pubmed_by_pmids(["30020676"], transport=transport)
    assert "30020676" in batched
    assert batched["30020676"]["type"] == "book"

    # ESearch returned an ID, but EFetch XML contained zero parseable records:
    # MUST raise ConnectorError rather than falsely returning exists=False.
    empty_fetch = _Transport(
        lambda url: json.dumps({"esearchresult": {"idlist": ["99999999"]}})
        if "esearch.fcgi" in url
        else "<PubmedArticleSet/>"
    )
    with pytest.raises(ConnectorError, match="could not be parsed"):
        UnifiedScienceConnector(transport=empty_fetch, use_cache=False).verify_citation(
            "pmid", "99999999"
        )


# ---------------------------------------------------------------------------
# O7 P1-4: Chinese-title literature ledger false merges
# ---------------------------------------------------------------------------


def test_o7_p1_4_chinese_titles_and_authors_stay_distinct() -> None:
    assert normalized_title("基于CT的肺癌诊断") != normalized_title("CT在肝癌中的应用")
    assert first_author({"authors": ["王伟"]}) == "王伟"
    assert first_author({"authors": ["李明"]}) == "李明"

    ledger = LiteratureLedger()
    ledger.add({"title": "基于CT的肺癌诊断", "authors": ["王伟"], "year": "2021"})
    ledger.add({"title": "CT在肝癌中的应用", "authors": ["李明"], "year": "2021"})
    assert len(ledger) == 2

    # Same Chinese paper twice still merges.
    ledger.add({"title": "基于CT的肺癌诊断", "authors": ["王伟"], "year": "2021", "source": "cnki"})
    assert len(ledger) == 2

    # Short authorless titles must not merge on title alone.
    short = LiteratureLedger()
    short.add({"title": "肺癌研究", "year": "2021"})
    short.add({"title": "肺癌研究", "year": "2021"})
    assert len(short) == 2


# ---------------------------------------------------------------------------
# O7 P1-5: Damaged PDF fallback parser linear time
# ---------------------------------------------------------------------------


def test_o7_p1_5_damaged_pdf_fallback_runs_in_linear_time(tmp_path: Path) -> None:
    damaged = tmp_path / "unclosed_objs.pdf"
    damaged.write_bytes(b"%PDF-1.4\n" + b"1 0 obj\n" * 16_000)
    started = time.perf_counter()
    with pytest.raises(ValueError):
        pdf_anchor._stream_pages(damaged)
    elapsed_objs = time.perf_counter() - started
    assert elapsed_objs < 0.5, f"unclosed obj scan took {elapsed_objs:.2f}s"

    newlines = tmp_path / "newlines.pdf"
    newlines.write_bytes(b"%PDF-1.4\n" + b"\n" * 16_000 + b"1 0 obj\nendobj\n")
    started = time.perf_counter()
    with pytest.raises(ValueError):
        pdf_anchor._stream_pages(newlines)
    elapsed_nl = time.perf_counter() - started
    assert elapsed_nl < 0.5, f"blank-line PDF scan took {elapsed_nl:.2f}s"
