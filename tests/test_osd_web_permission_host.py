"""Adversarial unit tests for web URL hostname extraction in host_dispatch."""

from __future__ import annotations

import pytest

from openai4s.host_dispatch import _domain, _gate_target, _step_begin
from openai4s.tools.web_download import WebDownloadTool
from openai4s.tools.web_fetch import WebFetchTool, url_domain


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # Standard http(s) URLs and normalization.
        ("https://example.com/path", "example.com"),
        ("http://example.com", "example.com"),
        ("https://www.example.com/path", "example.com"),
        ("https://www.www.example.com/path", "www.example.com"),
        ("https://WWW.Example.COM/Path", "example.com"),
        ("HTTPS://API.Example.ORG:8443/v1?a=1#frag", "api.example.org"),
        ("https://example.com.", "example.com"),
        ("https://www.example.com./a", "example.com"),
        ("  https://example.com/path  ", "example.com"),
        # Userinfo spoofing and credential leaks must never leak into hostname.
        ("https://allowed.com@evil.com/path", "evil.com"),
        ("https://allowed.com:443@evil.com/path", "evil.com"),
        ("https://user:pass@evil.com/secret", "evil.com"),
        ("https://user:p%40ss@www.Example.com:8080/x?y=z#h", "example.com"),
        ("https://a@b@evil.com/", "evil.com"),
        # Ports, queries, and fragments without trailing slash.
        ("https://example.com:443", "example.com"),
        ("https://example.com:8443?next=https://evil.com", "example.com"),
        ("https://example.com?@evil.com", "example.com"),
        ("https://example.com#https://evil.com", "example.com"),
        ("https://example.com#frag", "example.com"),
        # IPv4 and IPv6 literals.
        ("http://127.0.0.1:8000/api", "127.0.0.1"),
        ("http://[::1]:8080/api", "::1"),
        ("http://user:pass@[2001:DB8::1]:9000/path?x=1#top", "2001:db8::1"),
        # Backslash authority confusion rejected.
        (r"https://allowed.com\@evil.com/path", ""),
        (r"https://allowed.com\evil.com/path", ""),
        # Non-http(s) schemes rejected.
        ("ftp://example.com/file", ""),
        ("file:///etc/passwd", ""),
        ("javascript:alert(1)", ""),
        ("data:text/html,<h1>hi</h1>", ""),
        ("gopher://example.com/1", ""),
        # `web_fetch` defaults omitted schemes to https://, so schemeless hosts
        # must resolve to their domain for permission denies (O13e-1 P1-2).
        ("example.com/no-scheme", "example.com"),
        ("https://%65vil.com/path", "evil.com"),
        ("//example.com/protocol-relative", ""),
        # Empty, missing host, whitespace, and malformed inputs rejected.
        ("", ""),
        ("   ", ""),
        ("https://", ""),
        ("https://www.", ""),
        ("https://www./path", ""),
        ("https://:8080/path", ""),
        ("https://[invalid", ""),
        ("https://exa mple.com/path", ""),
        ("https://example.com\r\nHost:evil.com/", ""),
        ("https://example.com\x00.evil.com/", ""),
    ],
)
def test_domain_extracts_safe_hostname(url: str, expected: str) -> None:
    assert _domain(url) == expected


def test_domain_handles_non_string_inputs() -> None:
    assert _domain(None) == ""  # type: ignore[arg-type]
    assert _domain(123) == ""  # type: ignore[arg-type]


@pytest.mark.parametrize("method", ["web_fetch", "web_download"])
def test_gate_target_prevents_userinfo_spoofing(method: str) -> None:
    assert (
        _gate_target(method, [{"url": "https://allowed.com@evil.com/p"}])
        == "evil.com"
    )
    assert (
        _gate_target(
            method, [{"url": "https://user:secret@WWW.Evil.COM:9443/p?q=1#f"}]
        )
        == "evil.com"
    )


def test_step_begin_does_not_leak_credentials_for_web_tools() -> None:
    kind, title, payload = _step_begin(
        "web_fetch", [{"url": "https://user:secret@www.Example.COM:8443/p?a=1"}]
    )
    assert kind == "fetch"
    assert title == "Reading example.com"
    assert "secret" not in title
    assert "user" not in title
    assert payload["url"] == "https://user:secret@www.Example.COM:8443/p?a=1"


def test_web_tools_permission_target_and_resource_key() -> None:
    fetch = WebFetchTool()
    download = WebDownloadTool()
    spoofed = {"url": "https://allowed.com@WWW.Evil.COM:8443/secret?x=1#frag"}
    assert url_domain(spoofed["url"]) == "evil.com"
    assert fetch.permission_target(spoofed) == "evil.com"
    assert download.permission_target(spoofed) == "evil.com"
    assert fetch.resource_keys(spoofed) == ("network:evil.com",)
    assert fetch.permission_target({"url": "ftp://example.com/a"}) == ""
    assert download.permission_target({"url": "https://[invalid"}) == ""
    assert fetch.permission_target("not-a-dict") == ""
    assert download.permission_target("not-a-dict") == ""
