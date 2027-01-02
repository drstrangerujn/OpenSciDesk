"""Every module that can reach the network is named here, on purpose.

Audits four surfaces across OpenSciDesk v1.0:
1. ``openscidesk/`` Python modules referencing stdlib outbound network primitives.
2. ``skills/`` bundled skill scripts and recipes (frozen raw-egress inventory).
3. ``openscidesk/webui/`` client JavaScript/HTML/CSS (no off-origin fetches).
4. Strictly offline ``openscidesk/`` subpackages (zero stdlib or HTTP client imports).
"""

from __future__ import annotations

import ast
import functools
import hashlib
import re
from pathlib import Path

import pytest

_PACKAGE = Path(__file__).resolve().parent.parent / "openscidesk"

#: Names that reach the network. Imported from the stdlib modules below, or used
#: as attributes on them.
_EGRESS_NAMES = frozenset(
    {
        "urlopen",
        "urlretrieve",
        "build_opener",
        "install_opener",
        "Request",
        "HTTPConnection",
        "HTTPSConnection",
        "create_connection",
        "getaddrinfo",
        "gethostbyname",
        "gethostbyname_ex",
    }
)

_EGRESS_MODULES = frozenset(
    {"urllib.request", "http.client", "socket", "ftplib", "smtplib", "telnetlib"}
)

#: The frozen OpenSciDesk v1.0 outbound surface: module -> justification.
_DECLARED: dict[str, str] = {
    "openscidesk/chatgpt_plan_auth.py": (
        "ChatGPT plan OAuth PKCE token exchange, refresh, and revocation against "
        "OpenAI auth endpoints; invoked only on explicit user sign-in or disconnect."
    ),
    "openscidesk/compute/bionemo_nim.py": (
        "NVIDIA BioNeMo NIM client for remote structural-biology inference; gated "
        "by the egress allowlist and active only when NVIDIA_API_KEY is configured."
    ),
    "openscidesk/connectors/__init__.py": (
        "Scientific literature and biomedical database connectors (PubMed, OpenAlex, "
        "arXiv, bioRxiv, ChEMBL, UniProt, PDB); every request passes the egress policy "
        "and SSRF guard."
    ),
    "openscidesk/runtime/egress.py": (
        "Centralized v1.0 SSRF-hardened DNS resolution and outbound HTTP transport "
        "(EgressClient) used by model providers, MCP HTTP servers, and host fetches."
    ),
}


@functools.lru_cache(maxsize=1)
def _egress_sites() -> dict[str, list[tuple[int, str]]]:
    """Every reference to an outbound primitive under ``openscidesk/``, by module."""
    sites: dict[str, list[tuple[int, str]]] = {}
    for path in sorted(_PACKAGE.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text("utf-8"))
        except (OSError, SyntaxError):  # pragma: no cover - unreadable source
            continue
        rel = path.relative_to(_PACKAGE.parent).as_posix()
        for node in ast.walk(tree):
            name = None
            if isinstance(node, ast.ImportFrom) and node.module in _EGRESS_MODULES:
                for alias in node.names:
                    if alias.name in _EGRESS_NAMES:
                        sites.setdefault(rel, []).append((node.lineno, alias.name))
                continue
            if isinstance(node, ast.Attribute) and node.attr in _EGRESS_NAMES:
                name = node.attr
            elif isinstance(node, ast.Name) and node.id in {
                "urlopen",
                "create_connection",
                "build_opener",
            }:
                name = node.id
            if name:
                sites.setdefault(rel, []).append((node.lineno, name))
    return sites


def test_no_undeclared_module_can_reach_the_network() -> None:
    """The gate. A new outbound call fails here with its file and line."""
    sites = _egress_sites()
    undeclared = sorted(set(sites) - set(_DECLARED))
    if undeclared:
        detail = "\n".join(
            f"  {mod}:{sites[mod][0][0]} uses {sites[mod][0][1]}" for mod in undeclared
        )
        pytest.fail(
            "these modules reach the network but are not in the declared egress "
            f"surface:\n{detail}\n\n"
            "If the call is intended, add the module to _DECLARED with a reason "
            "a reviewer can weigh."
        )


def test_the_declared_surface_has_no_stale_entries() -> None:
    """A declared module that no longer reaches out must be removed."""
    sites = _egress_sites()
    stale = sorted(set(_DECLARED) - set(sites))
    assert stale == [], f"declared but no longer outbound: {stale}"


def test_every_declaration_states_a_reason() -> None:
    for module, reason in _DECLARED.items():
        assert len(reason) > 30, f"{module} needs a reason, not a placeholder"


def test_the_surface_is_small_enough_to_review() -> None:
    """Keep the in-process outbound surface tiny and easy to audit."""
    assert len(_DECLARED) <= 8


def test_the_scan_finds_a_planted_call() -> None:
    """A gate nobody has watched fail is a gate nobody knows works."""
    source = (
        "import urllib.request\n\n\ndef go():\n    return urllib.request.urlopen('x')\n"
    )
    tree = ast.parse(source)
    hits = [n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)]
    assert "urlopen" in hits


# --------------------------------------------------------------------------
# Bundled Skills raw-egress inventory
# --------------------------------------------------------------------------

_SKILLS = Path(__file__).resolve().parent.parent / "skills"

_PINNED_SKILL_EGRESS_FINGERPRINT = (
    "36e2ed60ce8ee5fd33fc4c11ac1c03d0e8d794ca021a0ae177a8f5dcb4267e78"
)

_SKILL_EGRESS_PATTERNS = (
    (
        "stdlib-network",
        re.compile(
            r"\b(?:urllib\.request|urlopen\s*\(|urlretrieve\s*\(|"
            r"http\.client|socket\.create_connection\s*\()"
        ),
    ),
    (
        "python-http-client",
        re.compile(
            r"\b(?:requests|httpx|aiohttp|urllib3)\."
            r"(?:get|post|put|delete|patch|head|request|stream|Session)\b"
        ),
    ),
    ("biopython-entrez", re.compile(r"\bEntrez\.[A-Za-z_][A-Za-z0-9_]*\b")),
    (
        "shell-network-client",
        re.compile(r"(?<![A-Za-z0-9_.-])(?:curl|wget)(?![A-Za-z0-9_.-])", re.I),
    ),
    (
        "r-network-client",
        re.compile(r"\bdownload\.file\s*\(|\b(?:httr2?|RCurl|curl)::"),
    ),
)


def _scan_skill_source(text: str) -> list[tuple[int, str]]:
    hits: set[tuple[int, str]] = set()
    for lineno, line in enumerate(text.splitlines(), start=1):
        for label, pattern in _SKILL_EGRESS_PATTERNS:
            if pattern.search(line):
                hits.add((lineno, label))
    return sorted(hits)


def _skill_egress_sites() -> dict[str, list[tuple[int, str]]]:
    sites: dict[str, list[tuple[int, str]]] = {}
    if not _SKILLS.is_dir():
        return sites
    paths = (
        path
        for path in _SKILLS.rglob("*")
        if path.is_file()
        and (path.suffix in {".py", ".sh", ".R"} or path.name == "SKILL.md")
    )
    for path in sorted(paths):
        try:
            hits = _scan_skill_source(path.read_text("utf-8"))
        except OSError:  # pragma: no cover - unreadable source
            continue
        if hits:
            sites[path.relative_to(_SKILLS.parent).as_posix()] = hits
    return sites


def _skill_egress_fingerprint(sites: dict[str, list[tuple[int, str]]]) -> str:
    digest = hashlib.sha256()
    for path in sorted(sites):
        for lineno, label in sites[path]:
            digest.update(f"{path}\0{lineno}\0{label}\n".encode("utf-8"))
    return digest.hexdigest()


def test_bundled_skill_raw_egress_surface_is_frozen() -> None:
    """A change to recognized raw-network recipe code requires re-review."""
    sites = _skill_egress_sites()
    observed = _skill_egress_fingerprint(sites)
    assert observed == _PINNED_SKILL_EGRESS_FINGERPRINT, (
        "the bundled Skill raw-egress inventory changed; review these sites "
        "against guarded Host capabilities, then deliberately update the "
        f"fingerprint. observed={observed}, sites={sites}"
    )


def test_skill_egress_scan_recognizes_each_supported_client_family() -> None:
    source = "\n".join(
        (
            "urllib.request.urlopen(url)",
            "requests.get(url)",
            "Entrez.esearch(db='gene')",
            "curl -fsS https://example.test",
            "wget https://example.test/file",
            "download.file(url, dest)",
        )
    )
    labels = {label for _lineno, label in _scan_skill_source(source)}
    assert labels == {
        "stdlib-network",
        "python-http-client",
        "biopython-entrez",
        "shell-network-client",
        "r-network-client",
    }


# --------------------------------------------------------------------------
# Browser client egress surface (openscidesk/webui/)
# --------------------------------------------------------------------------

_WEBUI = _PACKAGE / "webui"

_WEBUI_NAMED_HOSTS = {
    "localhost": (
        "constructs the exact alternate loopback preview origin at the current "
        "daemon port after an authenticated artifact preview grant"
    ),
    "127.0.0.1": (
        "reverse direction of the bounded loopback preview origin selected when "
        "the app is served from localhost"
    ),
    "127.0.0.1:1455": (
        "example ChatGPT OAuth loopback callback URL displayed as help text in "
        "the manual sign-in modal; never fetched by the client"
    ),
    "127.0.0.1:...": (
        "placeholder loopback callback URL displayed in the ChatGPT manual "
        "sign-in instructions; never fetched by the client"
    ),
    "127.0.0.1:11434": (
        "default Ollama endpoint placeholder displayed in provider settings; "
        "requests are sent by the daemon, never the browser"
    ),
    "127.0.0.1:1234": (
        "default LM Studio endpoint placeholder displayed in provider settings; "
        "requests are sent by the daemon, never the browser"
    ),
    "www.w3.org": (
        "SVG, MathML, and XHTML XML namespace URIs passed to createElementNS; "
        "identifiers only, never dereferenced"
    ),
    "doi.org": (
        "external DOI citation link rendered as a user-clickable anchor in the "
        "reference ledger; never fetched by the client"
    ),
    "pubmed.ncbi.nlm.nih.gov": (
        "external PubMed citation link rendered as a user-clickable anchor in "
        "the reference ledger; never fetched by the client"
    ),
    "pmc.ncbi.nlm.nih.gov": (
        "external PMC citation link rendered as a user-clickable anchor in the "
        "reference ledger; never fetched by the client"
    ),
    "arxiv.org": (
        "external arXiv citation link rendered as a user-clickable anchor in the "
        "reference ledger; never fetched by the client"
    ),
    "api.openai.com": (
        "default OpenAI API endpoint placeholder displayed in provider settings; "
        "requests are sent by the daemon, never the browser"
    ),
    "opencode.ai": (
        "default OpenCode preset base URL placeholder displayed in provider "
        "settings; requests are sent by the daemon, never the browser"
    ),
}

_WEBUI_REQUEST_SITES = (
    "fetch(",
    ".src=",
    ".src =",
    ".href=",
    ".href =",
    "import(",
    "new Worker(",
    "XMLHttpRequest",
    "sendBeacon(",
    "new EventSource(",
    "new WebSocket(",
)

_WEBUI_SCOPED_HOSTS = {"localhost", "127.0.0.1"}


def _webui_host_accounted(path: str, host: str, near: str) -> bool:
    if host not in _WEBUI_NAMED_HOSTS:
        return False
    if host in _WEBUI_SCOPED_HOSTS:
        return path.startswith("webui/dist/assets/") and 'hostname==="' in near
    return True


def _webui_sources() -> list[Path]:
    return [
        path
        for path in sorted(_WEBUI.rglob("*"))
        if path.is_file()
        and path.suffix in {".js", ".html", ".css"}
        and "vendor" not in path.relative_to(_WEBUI).parts
    ]


def _webui_absolute_urls() -> list[tuple[str, int, str, str]]:
    """(file, line, host, nearby_text) for every absolute URL in live client code."""
    pattern = re.compile(r"""["'`](https?://[^"'`\s]+)""")
    found: list[tuple[str, int, str, str]] = []
    for path in _webui_sources():
        for lineno, line in enumerate(
            path.read_text("utf-8", errors="replace").splitlines(), 1
        ):
            stripped = line.lstrip()
            if stripped.startswith("//") or stripped.startswith("*"):
                continue
            for match in pattern.finditer(line):
                url = match.group(1)
                near = line[max(0, match.start() - 160) : match.end() + 160]
                found.append(
                    (path.relative_to(_PACKAGE).as_posix(), lineno, url.split("/")[2], near)
                )
    return found


def test_the_browser_client_fetches_nothing_off_its_own_origin() -> None:
    """No absolute URL in ``openscidesk/webui`` is passed to a browser fetch/navigation sink."""
    offenders = [
        (path, line, host)
        for path, line, host, text in _webui_absolute_urls()
        if any(site in text for site in _WEBUI_REQUEST_SITES)
    ]
    assert (
        not offenders
    ), "the browser client fetches from an external origin:\n" + "\n".join(
        f"  {path}:{line} -> {host}" for path, line, host in offenders
    )


def test_every_external_host_the_client_names_is_accounted_for() -> None:
    """Every hostname named in client code must have an explicit review entry."""
    unaccounted = sorted(
        {
            (path, line, host)
            for path, line, host, near in _webui_absolute_urls()
            if not _webui_host_accounted(path, host, near)
        }
    )
    assert not unaccounted, (
        "client code names a host with no recorded reason:\n"
        + "\n".join(f"  {path}:{line} -> {host}" for path, line, host in unaccounted)
    )


def test_the_loopback_hosts_count_only_inside_the_built_origin_resolver() -> None:
    """Loopback literals are only permitted in the compiled preview-origin resolver."""
    resolver = 'e.hostname==="127.0.0.1"?"http://localhost":'
    assert _webui_host_accounted(
        "webui/dist/assets/feature-islands-test.js", "127.0.0.1", resolver
    )
    assert not _webui_host_accounted(
        "webui/dist/assets/feature-islands-test.js",
        "127.0.0.1",
        'fetch("http://127.0.0.1" + "/v2/health")',
    )
    assert not _webui_host_accounted("webui/theme-bootstrap.js", "localhost", resolver)
    assert _webui_host_accounted("webui/style.css", "www.w3.org", "")
    assert not _webui_host_accounted("webui/style.css", "evil.example", resolver)


# --------------------------------------------------------------------------
# Strictly offline OpenSciDesk subpackages
# --------------------------------------------------------------------------


def test_openscidesk_non_connector_modules_have_no_raw_egress() -> None:
    """Offline OpenSciDesk subsystems must make zero direct outbound requests."""
    root = _PACKAGE
    third_party_clients = {"requests", "httpx", "aiohttp", "urllib3"}
    findings: list[str] = []
    for sub in ("preview", "aside", "review", "documents", "store", "control", "export"):
        subdir = root / sub
        assert subdir.is_dir(), f"expected offline subpackage missing: {sub}"
        for path in sorted(subdir.rglob("*.py")):
            tree = ast.parse(path.read_text("utf-8"))
            rel = path.relative_to(root.parent).as_posix()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if alias.name in _EGRESS_MODULES or top in third_party_clients:
                            findings.append(f"{rel}:{node.lineno} imports {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    top = mod.split(".")[0]
                    if mod in _EGRESS_MODULES or top in third_party_clients:
                        for alias in node.names:
                            if mod in _EGRESS_MODULES and alias.name not in _EGRESS_NAMES:
                                continue
                            findings.append(f"{rel}:{node.lineno} imports {mod}.{alias.name}")
                elif isinstance(node, ast.Attribute) and node.attr in _EGRESS_NAMES:
                    findings.append(f"{rel}:{node.lineno} uses {node.attr}")
    assert findings == []
