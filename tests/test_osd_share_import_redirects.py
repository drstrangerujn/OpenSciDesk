"""A shared link cannot send the download to an address inside the network."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from openai4s.share import fetch

BUNDLE = b"the bundle"


@pytest.fixture()
def site():
    """A server that redirects as told and remembers what it was asked for."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.server.seen.append(self.path)
            target = self.server.redirects.get(self.path)
            self.send_response(302 if target else 200)
            if target:
                self.send_header("Location", target)
            self.send_header("Content-Length", "0" if target else str(len(BUNDLE)))
            self.end_headers()
            if not target:
                self.wfile.write(BUNDLE)

        def log_message(self, *_args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.seen, server.redirects = [], {}
    server.url = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def test_a_redirect_to_a_private_address_is_refused(site) -> None:
    # Loopback is allowed by the test setting; 127.0.0.2 stands for any other
    # machine that only this one can reach.
    site.redirects["/bundle"] = f"http://127.0.0.2:{site.server_port}/admin"
    with pytest.raises(fetch.BundleFetchError, match="only allowed on loopback"):
        fetch.fetch_bundle(site.url, allow_insecure=True)
    assert site.seen == ["/bundle"]


def test_a_redirect_that_is_allowed_is_followed(site) -> None:
    site.redirects["/bundle"] = "/files/one"  # relative, as servers often send it
    assert fetch.fetch_bundle(site.url, allow_insecure=True) == BUNDLE
    assert site.seen == ["/bundle", "/files/one"]


def test_endless_redirects_stop(site) -> None:
    site.redirects["/bundle"] = "/bundle"
    with pytest.raises(fetch.BundleFetchError, match="too many redirects"):
        fetch.fetch_bundle(site.url, allow_insecure=True)
    assert len(site.seen) == 4
