"""Offline contracts for the built Vite Web UI and shared static helpers."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEBUI = ROOT / "openai4s" / "server" / "webui"
DIST_INDEX_PATH = WEBUI / "dist" / "index.html"
STYLE_PATH = WEBUI / "style.css"
SCIENTIFIC_RENDERERS_PATH = WEBUI / "scientific_renderers.js"

DIST_INDEX_HTML = DIST_INDEX_PATH.read_text(encoding="utf-8")
STYLE_CSS = STYLE_PATH.read_text(encoding="utf-8")
SCIENTIFIC_RENDERERS_JS = SCIENTIFIC_RENDERERS_PATH.read_text(encoding="utf-8")


class _DistShellParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.static_assets: set[str] = set()
        self.inline_scripts: int = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value for name, value in attrs}
        if tag.lower() == "script" and not values.get("src"):
            self.inline_scripts += 1
        for attr in ("href", "src"):
            value = values.get(attr) or ""
            if value.startswith("/static/"):
                self.static_assets.add(value.split("?", 1)[0].split("#", 1)[0])


SHELL = _DistShellParser()
SHELL.feed(DIST_INDEX_HTML)


def test_legacy_webui_escape_hatch_is_removed() -> None:
    assert not (WEBUI / "index.html").exists()
    assert not (WEBUI / "app.js").exists()


def test_dist_shell_references_only_existing_static_assets_without_inline_scripts() -> None:
    assert DIST_INDEX_PATH.is_file()
    assert SHELL.inline_scripts == 0
    assert SHELL.static_assets
    for url in sorted(SHELL.static_assets):
        rel = url.removeprefix("/static/")
        assert (WEBUI / rel).is_file(), f"dist/index.html references missing asset {url}"


def test_shared_scientific_renderers_and_core_css_classes_exist() -> None:
    for parser in (
        "parseAlignment",
        "parseGenome",
        "parseMolfile",
        "parseSequence",
        "latexPreview",
    ):
        assert f"function {parser}" in SCIENTIFIC_RENDERERS_JS

    for selector in (
        ".renderer-shell",
        ".genome-tracks",
        ".chemistry-view",
        ".latex-preview",
        ".environment-readiness-banner",
        ".standard-readiness-card",
        ".perm-continue",
        ".ctx-menu",
        ".notebook-cell.draft",
        ".nbc-state.drafting",
        ".nbc-revisions",
        ".timeline-card",
        ".timeline-ledger",
        ".timeline-inspector",
        ".timeline-ledger-scroll{max-height:clamp",
        ".timeline-ledger-row{position:absolute",
        ".timeline-ledger-row.turn-boundary td{border-top:3px",
        ".timeline-toolbar{",
        ".timeline-ledger-row.search-match td{",
        ".timeline-turn-toggle{",
        ".timeline-turn-toggle:focus-visible{",
        ".timeline-turn-summary",
        ".timeline-overview{",
        ".timeline-overview-phase.queue",
        ".timeline-overview-prefix{",
        ".timeline-overview-selection{",
        ".nb-repl-input",
        ".nbc-actions",
        ".project-research-tabs",
        ".project-lineage-node",
        ".msg-failure-meta",
        ".timeline-ledger-status",
    ):
        assert selector in STYLE_CSS, f"missing expected selector {selector} in style.css"

    ctx_rule = re.search(r"\.ctx-menu\s*\{(?P<body>[^}]+)\}", STYLE_CSS)
    assert ctx_rule is not None
    assert "overflow-y:auto" in ctx_rule.group("body") or "overflow:auto" in ctx_rule.group("body")
