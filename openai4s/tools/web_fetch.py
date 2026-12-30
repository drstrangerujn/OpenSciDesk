"""Single-URL web-fetch control tool."""

from __future__ import annotations

import ipaddress
import re
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

from openai4s.tools.base import Tool
from openai4s.tools.taxonomy import resource_key

_NON_HTTP_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:(?!\d+(?:[/?#]|$))")
_HTTP_SCHEME_RE = re.compile(r"^https?://", re.IGNORECASE)
_FORBIDDEN_HOST_CHARS = frozenset("@\\/?#%")


def _normalize_host(raw_host: str) -> str:
    """Percent-decode and IDNA-normalize a URL hostname, or return empty string."""
    if not raw_host:
        return ""
    host = unquote(raw_host)
    if not host or any(
        ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() or ch in _FORBIDDEN_HOST_CHARS
        for ch in host
    ):
        return ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        stripped = host.rstrip(".")
        if not stripped:
            return ""
        try:
            ascii_host = stripped.encode("idna").decode("ascii").lower()
        except UnicodeError:
            return ""
        if not ascii_host or any(
            ord(ch) < 0x20
            or ord(ch) == 0x7F
            or ch.isspace()
            or ch in _FORBIDDEN_HOST_CHARS
            for ch in ascii_host
        ):
            return ""
        return ascii_host
    return str(ip).lower()


def canonical_url(url: Any) -> str:
    """Return a canonical http(s) URL (default ``https://``, decoded IDNA host).

    Returns ``""`` for empty, malformed, backslash-confused, control-char,
    protocol-relative, or non-http(s) inputs so the permission gate and request
    path agree on the exact target host.
    """
    if not isinstance(url, str):
        return ""
    raw = url.strip()
    if not raw or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return ""
    if not _HTTP_SCHEME_RE.match(raw):
        if raw.startswith("//") or "://" in raw or _NON_HTTP_SCHEME_RE.match(raw):
            return ""
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return ""
    if "\\" in parts.netloc:
        return ""
    raw_host = parts.hostname
    if not raw_host:
        return ""
    host = _normalize_host(raw_host)
    if not host:
        return ""
    try:
        port = parts.port
    except ValueError:
        return ""
    host_netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        host_netloc = f"{host_netloc}:{port}"
    userinfo = ""
    if "@" in parts.netloc:
        userinfo = parts.netloc.rsplit("@", 1)[0] + "@"
    return urlunsplit((scheme, userinfo + host_netloc, parts.path, parts.query, parts.fragment))


def url_domain(url: Any) -> str:
    """Extract a normalized hostname from a canonicalized http(s) URL."""
    canonical = canonical_url(url)
    if not canonical:
        return ""
    try:
        host = urlsplit(canonical).hostname
    except ValueError:
        return ""
    if not host:
        return ""
    host = host.lower().rstrip(".")
    if not host or host == "www":
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host


class WebFetchTool(Tool):
    """Normalize fetch arguments and preserve the host soft-fail contract."""

    name = "web_fetch"
    host_method = "web_fetch"
    description = "Fetch a URL and return its content as markdown/text/html/json."
    parameters = {
        "properties": {
            "url": {
                "type": "string",
                "minLength": 1,
                "description": "URL to fetch.",
            },
            "format": {
                "type": "string",
                "enum": ["markdown", "text", "html", "json"],
                "description": "One of markdown|text|html|json (default markdown).",
            },
            "max_chars": {
                "type": "integer",
                "minimum": 1,
                "maximum": 1000000,
                "description": "Truncate the returned content to this many characters.",
            },
            "timeout": {
                "type": "number",
                "minimum": 1,
                "maximum": 120,
                "description": "Seconds to wait before giving up (default 30).",
            },
            "method": {
                "type": "string",
                "enum": ["GET", "HEAD"],
                "description": (
                    "HEAD asks only whether the resource exists, without "
                    "downloading it."
                ),
            },
            "user_agent": {
                "type": "string",
                "description": (
                    "Override the User-Agent. Some scholarly APIs serve their "
                    "polite pool only to callers that send a contactable one."
                ),
            },
        },
        "required": ["url"],
    }
    needs_network = True
    screen_untrusted_output = True

    def permission_target(self, arguments: Any) -> str:
        if not isinstance(arguments, dict):
            return ""
        return url_domain(arguments.get("url"))

    def resource_keys(self, arguments: Any) -> tuple[str, ...]:
        return (resource_key("network", self.permission_target(arguments)),)

    def render_observation(self, result: Any) -> str | None:
        """Say how to get the rest of a page the tool result cannot hold.

        A tool result holds at most ``output_limit`` characters whatever
        ``max_chars`` asks for, and the shared renderer cut a long page with a
        bare marker. Kimi K3.1 Pro then repeated the identical call, asking for
        a million characters each time, until the progress circuit stopped the
        turn. A Python cell's ``host.web_fetch`` receives the whole content.
        """
        if not isinstance(result, dict) or not isinstance(result.get("content"), str):
            return None
        content_type = str(result.get("content_type") or "").lower()
        if content_type.startswith("application/pdf") or result["content"].startswith(
            "%PDF-"
        ):
            # The raw PDF stream, cut at the tool limit, was all the model got:
            # it spent turns trying to rebuild the file from the first 20 KB of
            # a 1.6 MB response, and went looking for another place to get it.
            size = result.get("raw_bytes")
            how = f"{size:,} bytes" if isinstance(size, int) else "binary"
            return (
                f"[PDF, {how}] web_fetch cannot read a PDF as text; what it "
                "returned is the raw file, not words. To read it, save it with "
                "web_download (needs approval) and extract the text with pypdf "
                "in a ```python cell. Otherwise look for an HTML or abstract "
                "page of the same paper."
            )
        from openai4s.tools.registry import _render_result_body

        low_content = result["content"].lower()
        final_url = str(result.get("url") or "").lower()
        has_challenge_marker = any(
            marker in low_content
            for marker in (
                "cf-browser-verification",
                "cf_chl_",
                "enable javascript and cookies to continue",
                "ray id",
            )
        )
        if "checking your browser before accessing" in low_content or (
            "just a moment" in low_content
            and "cloudflare" in low_content
            and (len(result["content"]) < 4000 or has_challenge_marker)
        ):
            extra = (
                " For PMC / EuropePMC articles, use `science_search(database=\"pmc\", query=\"PMC...\")` "
                "or `science_search(database=\"pubmed\", ...)` instead of scraping the HTML page."
                if any(h in final_url for h in ("pmc.ncbi.nlm.nih.gov", "europepmc.org", "ebi.ac.uk"))
                else ""
            )
            return (
                f"[Bot-protection interstitial from {result.get('url') or 'host'}] "
                "The site returned a browser verification page instead of article content; "
                f"do not retry the same URL.{extra}"
            )

        header = len(f"[Tool: {self.name}]\n")
        body = _render_result_body({**result, "truncated": False})
        if header + len(body) <= self.output_limit and not result.get("truncated"):
            return None
        size = result.get("raw_bytes")
        whole = f"The response is {size:,} bytes. " if isinstance(size, int) else ""
        note = (
            f"\n… [truncated. {whole}A tool result holds at most "
            f"{self.output_limit:,} characters whatever max_chars asks, so "
            "repeating this call returns the same text. To use the whole "
            "document, call host.web_fetch(url, format=..., max_chars=...) in a "
            "```python cell and parse it there.]"
        )
        overflow = header + len(body) + len(note) - self.output_limit
        if overflow > 0:
            content = result["content"]
            keep = max(0, len(content) - overflow)
            body = _render_result_body(
                {**result, "content": content[:keep], "truncated": False}
            )
        return body + note

    def execute(self, runtime: Any, arguments: dict) -> dict:
        from openai4s import egress, webtools

        canonical = canonical_url(arguments.get("url"))
        if not canonical:
            return {"error": "web_fetch: invalid or empty URL"}
        try:
            return runtime.fetch_web(
                canonical,
                fmt=arguments.get("format", "markdown"),
                timeout=float(arguments.get("timeout") or 30),
                max_chars=int(arguments.get("max_chars") or 20000),
                method=arguments.get("method") or "GET",
                user_agent=arguments.get("user_agent") or None,
            )
        except (
            webtools.NetworkDisabled,
            webtools.SSRFBlocked,
            webtools.ResponseTooLarge,
            egress.EgressBlocked,
        ) as error:
            return {"error": str(error)}
        except Exception as error:  # noqa: BLE001
            msg = f"web_fetch: {error}"
            raw_url = canonical.lower()
            if any(
                host in raw_url
                for host in ("europepmc.org", "ebi.ac.uk/europepmc", "pmc.ncbi.nlm.nih.gov")
            ) and any(code in msg for code in ("403", "404")):
                msg += (
                    " (Hint: EuropePMC/PMC web pages or non-OA fullTextXML URLs often "
                    "return 403/404; use `science_search(database=\"pmc\", query=\"PMC...\")` "
                    "for OA full-text sections or `science_search(database=\"pubmed\", ...)` "
                    "instead of retrying guessed URLs.)"
                )
            return {"error": msg}


__all__ = ["WebFetchTool", "canonical_url", "url_domain"]
