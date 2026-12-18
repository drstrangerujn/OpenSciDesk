"""OpenSciDesk local auto-signin, password/token form login, and CLI tests."""

from __future__ import annotations

import http.client
import threading
from http.cookies import SimpleCookie
from urllib.parse import urlencode

from openai4s.config import Config, LLMConfig
from openai4s.server import gateway, local_auth


def _start_server(cfg: Config):
    server = gateway.build_app_server(cfg)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return server, thread


def _stop_server(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _req(port: int, method: str, path: str, *, headers: dict[str, str], body: bytes | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, dict(resp.getheaders()), data
    finally:
        conn.close()


def test_direct_local_browser_auto_signs_in_only_without_proxy_or_password(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("OPENSCIDESK_LOCAL_NO_AUTH", "1")
    monkeypatch.setenv("OPENSCIDESK_CLI_NAME", "openscidesk")
    monkeypatch.setenv("OPENSCIDESK_PRODUCT_NAME", "OpenSciDesk")
    monkeypatch.delenv("OPENSCIDESK_PASSWORD", raising=False)
    cfg = Config(
        data_dir=tmp_path,
        host="127.0.0.1",
        port=0,
        llm=LLMConfig(provider="deepseek", api_key="k"),
    )
    server, thread = _start_server(cfg)
    try:
        port = server.server_port
        # Direct browser navigation on localhost auto-sets cookie
        status, hdrs, _ = _req(
            port,
            "GET",
            "/",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Accept": "text/html,application/xhtml+xml,*/*",
            },
        )
        assert status == 303
        assert hdrs["Location"] == "/"
        cookie = SimpleCookie(hdrs["Set-Cookie"])["os_token"]
        assert cookie.value == local_auth.read_token(tmp_path)

        # Proxy-forwarded header must NOT auto-sign in
        status, _, raw = _req(
            port,
            "GET",
            "/",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Accept": "text/html",
                "CF-Connecting-IP": "203.0.113.10",
            },
        )
        body = raw.decode("utf-8")
        assert status == 401
        assert "OpenSciDesk" in body
        assert "openscidesk url" in body
        assert "openai4s url" not in body
        assert "action=/auth/local-login" in body

        # Subresource / iframe fetch must NOT auto-sign in on loopback
        status, _, _ = _req(
            port,
            "GET",
            "/",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Accept": "text/html,application/xhtml+xml,*/*",
                "Sec-Fetch-Dest": "iframe",
            },
        )
        assert status == 401

        # API script without cookie must still be 401 JSON
        status, _, raw_api = _req(
            port,
            "GET",
            "/api/v1/osd/health",
            headers={"Host": f"127.0.0.1:{port}", "Accept": "application/json"},
        )
        assert status == 401
        assert "openscidesk url" in raw_api.decode("utf-8")
    finally:
        _stop_server(server, thread)


def test_public_proxy_disables_auto_signin_and_accepts_password_or_token_form(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("OPENSCIDESK_LOCAL_NO_AUTH", "1")
    monkeypatch.setenv("OPENSCIDESK_CLI_NAME", "openscidesk")
    monkeypatch.setenv("OPENSCIDESK_PRODUCT_NAME", "OpenSciDesk")
    monkeypatch.delenv("OPENSCIDESK_PASSWORD", raising=False)
    local_auth.set_local_password(tmp_path, "lab-secret-2026")
    cfg = Config(
        data_dir=tmp_path,
        host="127.0.0.1",
        port=0,
        trusted_proxy_origins=("https://science.example.com",),
        llm=LLMConfig(provider="deepseek", api_key="k"),
    )
    server, thread = _start_server(cfg)
    token = local_auth.read_token(tmp_path)
    assert token
    try:
        port = server.server_port
        # Trusted proxy configured -> never auto-signs in
        status, _, raw = _req(
            port,
            "GET",
            "/",
            headers={"Host": f"127.0.0.1:{port}", "Accept": "text/html"},
        )
        html = raw.decode("utf-8")
        assert status == 401
        assert token not in html
        for forbidden in ("<script src", '<link rel="stylesheet"', "fetch("):
            assert forbidden not in html

        # Wrong password -> 401 with error message
        bad = urlencode({"credential": "wrong-pass"}).encode("utf-8")
        status, _, raw_bad = _req(
            port,
            "POST",
            "/auth/local-login",
            body=bad,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert status == 401
        assert "不正确" in raw_bad.decode("utf-8")

        # Cross-origin POST -> 403
        status, _, _ = _req(
            port,
            "POST",
            "/auth/local-login",
            body=bad,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": "https://evil.example.invalid",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert status == 403

        # Valid password -> 303 + Secure os_token cookie
        good_pw = urlencode({"credential": "lab-secret-2026"}).encode("utf-8")
        status, hdrs, _ = _req(
            port,
            "POST",
            "/auth/local-login",
            body=good_pw,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": "https://science.example.com",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert status == 303
        assert hdrs["Location"] == "/"
        assert f"os_token={token}" in hdrs["Set-Cookie"]
        assert "Secure" in hdrs["Set-Cookie"]

        # Valid pasted sign-in URL -> 303 + os_token cookie
        pasted_url = urlencode(
            {"credential": f"https://science.example.com/?token={token}"}
        ).encode("utf-8")
        status, hdrs, _ = _req(
            port,
            "POST",
            "/auth/local-login",
            body=pasted_url,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": "https://science.example.com",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert status == 303
        assert f"os_token={token}" in hdrs["Set-Cookie"]
    finally:
        _stop_server(server, thread)


def test_cli_set_password_and_clear(tmp_path):
    from openscidesk.cli import main

    assert main(["set-password", "--data-dir", str(tmp_path), "--password", "my-pass-9"]) == 0
    assert local_auth.has_local_password(tmp_path) is True
    assert local_auth.verify_local_password(tmp_path, "my-pass-9") is True
    assert local_auth.verify_local_password(tmp_path, "wrong") is False

    assert main(["set-password", "--data-dir", str(tmp_path), "--clear"]) == 0
    assert local_auth.has_local_password(tmp_path) is False
