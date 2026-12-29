"""Equivalence and regression tests for Round 3 10x Hidden Wins optimizations."""

from __future__ import annotations

import zipfile
from pathlib import Path
from types import SimpleNamespace

from openai4s.store import Store
from openscidesk.connectors.cache import ConnectorResultCache
from openscidesk.connectors.unified_search import UnifiedScienceConnector
from openscidesk.documents import docx_service


def _make_minimal_docx(path: Path, paragraphs: list[str]) -> None:
    body = "".join(
        f'<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>{text}</w:t></w:r></w:p>'
        for text in paragraphs
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("word/document.xml", doc_xml)


def test_messages_page_direct_matches_linear_and_refuses_reverted_or_forked(tmp_path: Path):
    store = Store(tmp_path / "store.db")
    try:
        proj = store.create_project(name="p-msg")
        rfid = store.new_frame(project_id=proj["project_id"], name="linear")
        branch_id = store.ensure_active_session_branch(rfid)
        msg_ids: list[str] = []
        parent_cp: str | None = None
        for i in range(40):
            mid = store.add_message(
                root_frame_id=rfid,
                role="user" if i % 2 == 0 else "assistant",
                content=f"message {i}",
                branch_id=branch_id,
            )["message_id"]
            msg_ids.append(mid)
            cp = store.create_session_checkpoint(
                root_frame_id=rfid,
                branch_id=branch_id,
                parent_checkpoint_id=parent_cp,
                reason="message",
                source_kind="message",
                source_id=mid,
                workspace_tree_id=None,
                message_cursor=i + 1,
                artifact_versions=[],
                environment_pins={},
                generation_refs={},
                capability_state={},
                permission_state={},
                recovery_recipe={},
                metadata={},
            )
            parent_cp = cp["checkpoint_id"]

        assert store.get_session_branch(branch_id)["head_checkpoint_id"] == parent_cp
        assert store._is_linear_root_branch(rfid, branch_id) is True

        # Paginate newest-first and verify exact sequence + get_message_preview
        page1 = store.list_branch_message_boundaries(
            rfid, branch_id=branch_id, limit=11, newest_first=True
        )
        assert len(page1) == 11
        assert [m["seq"] for m in page1] == list(range(39, 28, -1))
        page2 = store.list_branch_message_boundaries(
            rfid, branch_id=branch_id, before_seq=page1[9]["seq"], limit=10, newest_first=True
        )
        assert [m["seq"] for m in page2] == list(range(29, 19, -1))
        prev = store.get_message_preview(rfid, msg_ids[0], branch_id=branch_id)
        assert prev is not None and prev["content"] == "message 0"

        # Inject a reverted_to checkpoint -> guard must immediately reject fast path
        rev_cp = store.create_session_checkpoint(
            root_frame_id=rfid,
            branch_id=branch_id,
            parent_checkpoint_id=parent_cp,
            reason="revert",
            workspace_tree_id=None,
            message_cursor=10,
            artifact_versions=[],
            environment_pins={},
            generation_refs={},
            capability_state={},
            permission_state={},
            recovery_recipe={},
            metadata={"reverted_to": parent_cp},
        )
        assert store.get_session_branch(branch_id)["head_checkpoint_id"] == rev_cp["checkpoint_id"]
        assert store._is_linear_root_branch(rfid, branch_id) is False

        # Forked session also disables fast path
        rfid2 = store.new_frame(project_id=proj["project_id"], name="forked")
        root2 = store.ensure_active_session_branch(rfid2)
        m0 = store.add_message(
            root_frame_id=rfid2, role="user", content="root msg", branch_id=root2
        )["message_id"]
        cp0 = store.create_session_checkpoint(
            root_frame_id=rfid2,
            branch_id=root2,
            parent_checkpoint_id=None,
            reason="message",
            source_kind="message",
            source_id=m0,
            workspace_tree_id=None,
            message_cursor=1,
            artifact_versions=[],
            environment_pins={},
            generation_refs={},
            capability_state={},
            permission_state={},
            recovery_recipe={},
            metadata={},
        )
        assert store._is_linear_root_branch(rfid2, root2) is True
        store.fork_session_branch(
            root_frame_id=rfid2,
            from_checkpoint_id=cp0["checkpoint_id"],
        )
        assert store._is_linear_root_branch(rfid2, root2) is False
    finally:
        store.close()


def test_pmid_gate_batch_prefetch_seeds_cache_and_falls_back_on_missing(tmp_path: Path):
    calls: list[str] = []

    def fake_transport(url: str, timeout: float = 10.0, **_kwargs):
        calls.append(url)
        if "efetch.fcgi" in url and "11111111" in url and "22222222" in url:
            xml = (
                "<PubmedArticleSet>"
                "<PubmedArticle><MedlineCitation><PMID>11111111</PMID>"
                "<Article><ArticleTitle>Study One</ArticleTitle>"
                "<Journal><Title>J1</Title></Journal>"
                "<PublicationTypeList><PublicationType>Journal Article</PublicationType></PublicationTypeList>"
                "</Article></MedlineCitation></PubmedArticle>"
                "<PubmedArticle><MedlineCitation><PMID>22222222</PMID>"
                "<Article><ArticleTitle>Retracted Study</ArticleTitle>"
                "<Journal><Title>J2</Title></Journal>"
                "<PublicationTypeList><PublicationType>Retracted Publication</PublicationType></PublicationTypeList>"
                "</Article></MedlineCitation></PubmedArticle>"
                "</PubmedArticleSet>"
            )
            return SimpleNamespace(status=200, text=xml, headers={})
        if "esearch.fcgi" in url and "99999999" in url:
            return SimpleNamespace(
                status=200,
                text='{"esearchresult": {"idlist": []}}',
                headers={},
            )
        raise AssertionError(f"Unexpected URL: {url}")

    cache = ConnectorResultCache(tmp_path / "cache.db")
    conn = UnifiedScienceConnector(transport=fake_transport, cache=cache)
    seeded = conn.prefetch_pmids(["11111111", "22222222", "99999999"])
    assert seeded == 2
    assert len(calls) == 1  # Single batched efetch for all 3 PMIDs

    # Cached hits require 0 additional network calls
    r1 = conn.verify_citation("pmid", "11111111")
    r2 = conn.verify_citation("pmid", "22222222")
    assert r1["exists"] is True and r1["is_retracted"] is False and r1["cached"] is True
    assert r2["exists"] is True and r2["is_retracted"] is True and r2["cached"] is True
    assert len(calls) == 1

    # Missing PMID was NOT cached as nonexistent by batch; falls through cleanly to single lookup
    r3 = conn.verify_citation("pmid", "99999999")
    assert r3["exists"] is False
    assert len(calls) == 2


def test_docx_inspect_and_preview_share_content_hash_cache_and_detect_edits(tmp_path: Path):
    doc = tmp_path / "paper.docx"
    _make_minimal_docx(doc, [f"Paragraph {i}" for i in range(50)])

    insp1 = docx_service.inspect_docx(doc)
    html1 = docx_service.render_docx_preview_html(doc)
    assert len(insp1["paragraphs"]) == 50
    assert "Paragraph 49" in html1

    # Mutating caller's returned dict must NOT corrupt cached copy
    insp1["paragraphs"][0]["text"] = "MUTATED"
    insp2 = docx_service.inspect_docx(doc)
    assert insp2["paragraphs"][0]["text"] == "Paragraph 0"

    # Overwriting the same path with new content produces a fresh SHA-256 miss
    _make_minimal_docx(doc, ["Updated title", "Second line"])
    insp3 = docx_service.inspect_docx(doc)
    html3 = docx_service.render_docx_preview_html(doc)
    assert [p["text"] for p in insp3["paragraphs"]] == ["Updated title", "Second line"]
    assert "Updated title" in html3
