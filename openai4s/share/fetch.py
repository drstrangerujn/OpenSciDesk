"""SSRF-hardened bundle download for ``openai4s share import <url>``.

The daemon — not the CLI — performs the fetch so the policy is enforced in one
place: HTTPS-only off loopback, no URL credentials, every redirect hop
re-validated, resolved IPs rejected if private/loopback/link-local, and a hard
streamed size cap independent of any advertised Content-Length.
"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import urllib.request
from urllib.error import HTTPError
from urllib.parse import urljoin, urlparse, urlunparse
from urllib.request import Request

from openai4s.webtools import _no_redirect_opener, _NoRedirect

MAX_BUNDLE_BYTES = 128 << 20
_MAX_REDIRECTS = 3
_REDIRECTS = frozenset({301, 302, 303, 307, 308})


class BundleFetchError(ValueError):
    """The share URL is unsafe or the download failed."""


def _is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1")


def _validate_url(url: str, *, allow_insecure: bool) -> tuple[str, str, int, str]:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = parsed.hostname or ""
    if not host:
        raise BundleFetchError("share URL has no host")
    if parsed.username or parsed.password:
        raise BundleFetchError("credentials in the URL are not allowed")
    loopback = _is_loopback(host)
    if scheme == "http":
        if not (loopback and allow_insecure):
            raise BundleFetchError("plaintext http:// is only allowed on loopback")
    elif scheme != "https":
        raise BundleFetchError("share URL must be https://")
    if not (loopback and allow_insecure):
        _reject_private(host)
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, host, port, parsed.geturl()


def _reject_private(host: str) -> list[str]:
    """The addresses of ``host``, all of them public."""

    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as error:
        raise BundleFetchError(f"could not resolve {host!r}") from error
    addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    for addr in addresses:
        try:
            ip = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError:
            raise BundleFetchError(f"unreadable address for {host!r}") from None
        # ::ffff:127.0.0.1; Python before 3.13 does not see through it.
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise BundleFetchError(f"refusing to fetch a private address ({addr})")
    return addresses


def _connect_public(address, timeout, source_address=None, **options):
    """Connect to an address that was checked, never to a second lookup.

    A name server may give a public address to the check and a private one to
    the connection a moment later.
    """

    host, port = address
    failure: OSError | None = None
    for addr in _reject_private(host):
        try:
            return socket.create_connection(
                (addr, port), timeout, source_address, **options
            )
        except OSError as error:
            failure = error
    raise failure or OSError(f"no address for {host!r}")


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    def connect(self) -> None:
        # Through a proxy the connection goes to the proxy, which looks the
        # name up itself; its own address is the user's setting.
        if self._tunnel_host is None:
            self._create_connection = _connect_public
        super().connect()


class _PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PublicHTTPSConnection, req)


def normalize_share_url(url: str) -> str:
    """A bare share link (no path) gets the ``/bundle`` download path."""

    parsed = urlparse(url if "://" in url else "https://" + url)
    path = parsed.path or ""
    if path in ("", "/"):
        parsed = parsed._replace(path="/bundle")
    return urlunparse(parsed)


def _opener(url: str, *, allow_insecure: bool) -> urllib.request.OpenerDirector:
    if allow_insecure and _is_loopback(urlparse(url).hostname or ""):
        return _no_redirect_opener()  # a relay on this machine
    return urllib.request.build_opener(_NoRedirect, _PublicHTTPSHandler)


def fetch_bundle(
    url: str,
    *,
    allow_insecure: bool = False,
    max_bytes: int = MAX_BUNDLE_BYTES,
    timeout: float = 120.0,
) -> bytes:
    current = normalize_share_url(url)
    for _hop in range(_MAX_REDIRECTS + 1):
        _validate_url(current, allow_insecure=allow_insecure)
        # A real User-Agent: the default ``Python-urllib`` string is blocked as a
        # bot by common CDNs/WAFs (e.g. Cloudflare), which would 403 the download
        # before it reaches the relay.
        req = Request(
            current,
            method="GET",
            headers={"Accept": "*/*", "User-Agent": "openai4s-share/0.1"},
        )
        try:
            # Redirects are handled manually so every hop is re-validated. The
            # plain `urlopen` would follow them itself, before any check here.
            resp = _opener(current, allow_insecure=allow_insecure).open(  # noqa: S310 - scheme validated above
                req, timeout=timeout
            )
        except HTTPError as error:
            if error.code not in _REDIRECTS:
                raise BundleFetchError(f"download failed: {error}") from error
            resp = error
        except OSError as error:
            raise BundleFetchError(f"download failed: {error}") from error
        status = getattr(resp, "status", 200)
        if status in _REDIRECTS:
            location = resp.headers.get("Location")
            resp.close()
            if not location:
                raise BundleFetchError("redirect without a Location")
            current = normalize_share_url(urljoin(current, location))
            continue
        with resp:
            declared = resp.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise BundleFetchError("bundle exceeds the size limit")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise BundleFetchError("bundle exceeds the size limit")
                chunks.append(chunk)
            return b"".join(chunks)
    raise BundleFetchError("too many redirects")


__all__ = [
    "BundleFetchError",
    "MAX_BUNDLE_BYTES",
    "fetch_bundle",
    "normalize_share_url",
]
