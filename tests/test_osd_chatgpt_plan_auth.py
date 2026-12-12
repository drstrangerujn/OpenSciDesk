"""Offline contracts for the local Sign in with ChatGPT credential owner."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from openscidesk import chatgpt_plan_auth as auth

pytestmark = pytest.mark.skipif(auth.os.name != "posix", reason="Unix secure storage")


def test_status_is_read_only_without_an_authorized_account(tmp_path: Path):
    from openscidesk.chatgpt_plan_auth import plan_access_token, plan_status

    data_dir = tmp_path / "new-instance"
    status = plan_status(data_dir)
    assert status["available"] is False
    assert status["requires_authorization"] is True
    assert plan_access_token(data_dir) == ""
    assert not data_dir.exists()


def test_chatgpt_plan_cli_status_is_explicit_and_read_only(tmp_path, capsys):
    from openscidesk.cli import main

    assert main(["chatgpt-plan", "status", "--data-dir", str(tmp_path)]) == 0
    assert '"requires_authorization": true' in capsys.readouterr().out
    assert not list(tmp_path.iterdir())


class SyntheticOpenAI:
    client_id = "oaiapp_synthetic"
    subject = "test-subject"
    kid = "test-signing-key"
    code = "test-code"

    def __init__(self, jwt, rsa):
        self.jwt = jwt
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.jwk = self.jwt.algorithms.RSAAlgorithm.to_jwk(
            self.key.public_key(), as_dict=True
        )
        self.jwk.update(kid=self.kid, alg="RS256", use="sig")
        self.authorization = {}
        self.exchanges = []
        self.rotations = []
        self.revocations = []
        self.response_scope = " ".join(auth._SCOPES)
        self.identity_claims = {}
        self.access_claims = {}
        self.signature_key = self.key
        self.refresh_error = None
        self.revocation_error = None
        self.fail_code_once = False
        self.new_key_after_refresh = False
        self.jwks_unavailable = False

    def sign(self, claims, key):
        return self.jwt.encode(
            claims, key, algorithm="RS256", headers={"kid": self.kid}
        )

    def token_response(self, *, refresh=False):
        now = int(time.time())
        common = {
            "iss": auth.ISSUER,
            "sub": self.subject,
            "iat": now,
            "exp": now + 3600,
        }
        access = self.sign(
            {
                **common,
                "aud": auth.RESOURCE,
                "client_id": self.client_id,
                "scope": " ".join(auth._SCOPES),
                "nbf": now,
                "jti": str(len(self.rotations)),
                **self.access_claims,
            },
            self.signature_key,
        )
        response = {
            "access_token": access,
            "refresh_token": f"synthetic-rotation-{len(self.rotations)}",
            "expires_in": 3600,
            "token_type": "Bearer",
        }
        if not refresh:
            response["scope"] = self.response_scope
            response["id_token"] = self.sign(
                {
                    **common,
                    "aud": self.client_id,
                    "nonce": self.authorization["nonce"][0],
                    "email": "synthetic@example.test",
                    **self.identity_claims,
                },
                self.signature_key,
            )
        return response

    def request(self, url, fields=None):
        if url == auth._JWKS:
            if self.jwks_unavailable:
                raise auth.PlanAuthError("synthetic outage", temporary=True)
            return {"keys": [self.jwk]}
        if url == auth._DISCOVERY:
            return {"issuer": auth.ISSUER, "revocation_endpoint": auth._REVOKE}
        if url == auth._REVOKE:
            self.revocations.append(fields)
            if self.revocation_error:
                raise self.revocation_error
            return {}
        assert url == auth._TOKEN
        assert fields["client_id"] == self.client_id
        assert fields["resource"] == auth.RESOURCE
        if fields["grant_type"] == "refresh_token":
            assert "scope" not in fields
            assert (
                fields["refresh_token"] == f"synthetic-rotation-{len(self.rotations)}"
            )
            self.rotations.append(fields)
            if self.refresh_error:
                raise self.refresh_error
            if self.new_key_after_refresh:
                self.kid = "rotated-test-key"
                self.jwk = {**self.jwk, "kid": self.kid}
                self.jwks_unavailable = True
            return self.token_response(refresh=True)
        assert fields["grant_type"] == "authorization_code"
        assert fields["code"] == self.code
        assert fields["redirect_uri"] == self.authorization["redirect_uri"][0]
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(fields["code_verifier"].encode()).digest()
        ).rstrip(b"=")
        assert challenge.decode() == self.authorization["code_challenge"][0]
        assert self.authorization["code_challenge_method"] == ["S256"]
        self.exchanges.append(fields)
        if self.fail_code_once and len(self.exchanges) == 1:
            raise auth.PlanAuthError("synthetic expired code", code="invalid_grant")
        return self.token_response()

    def browser(self, local_url, *, reply=None, test_state=False):
        local = urlsplit(local_url)
        assert local.hostname == "127.0.0.1"
        assert not local.query
        http = HTTPConnection(local.hostname, local.port, timeout=3)
        try:
            http.request("GET", local.path)
            response = http.getresponse()
            authorization_url = urlsplit(response.getheader("Location"))
            assert response.status == 302
            assert response.getheader("Cache-Control") == "no-store"
            assert authorization_url.netloc == "auth.openai.com"
            assert authorization_url.path == "/api/accounts/authorize"
            response.read()
            self.authorization = parse_qs(authorization_url.query)
            callback = urlsplit(self.authorization["redirect_uri"][0])
            assert (callback.hostname, callback.port, callback.path) == (
                "127.0.0.1",
                local.port,
                "/auth/callback",
            )
            result = {"code": self.code, "client_id": self.client_id}
            if reply is not None:
                result = reply
            state = self.authorization["state"][0]
            callback_query = urlencode({**result, "state": state})
            if test_state:
                for query in (
                    urlencode({**result, "state": "wrong-state"}),
                    callback_query + "&state=" + state,
                ):
                    http.request("GET", callback.path + "?" + query)
                    response = http.getresponse()
                    assert response.status == 400
                    response.read()
                http.request(
                    "GET",
                    callback.path + "?" + callback_query,
                    headers={"Host": "untrusted.example.test"},
                )
                response = http.getresponse()
                assert response.status == 404
                response.read()
            http.request("GET", callback.path + "?" + callback_query)
            response = http.getresponse()
            assert response.status == 200
            assert self.code.encode() not in response.read()
        finally:
            http.close()

    def login(self, tmp_path, *, reply=None, test_state=False, **options):
        calls = []
        with ThreadPoolExecutor() as browsers:

            def open_url(url):
                calls.append(
                    browsers.submit(
                        self.browser, url, reply=reply, test_state=test_state
                    )
                )

            try:
                return auth.login_plan(tmp_path, open_url, timeout=4, **options)
            finally:
                for call in calls:
                    call.result()

    @staticmethod
    def record_file(tmp_path, status):
        return tmp_path / "chatgpt-plan" / (status["account_id"] + ".key")


@pytest.fixture
def provider(monkeypatch):
    jwt = pytest.importorskip("jwt", minversion="2.15.1")
    rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
    synthetic = SyntheticOpenAI(jwt, rsa)
    monkeypatch.setattr(auth, "_request", synthetic.request)
    return synthetic


def test_verified_login_default_reauthorization_and_disconnect(
    tmp_path, provider, capsys
):
    status = provider.login(tmp_path, test_state=True)
    assert provider.authorization["client_id"] == ["dynamic_agent_client"]
    assert provider.authorization["agent_name_hint"] == ["OpenSciDesk"]
    assert set(provider.authorization["scope"][0].split()) == set(auth._SCOPES)
    assert provider.authorization["resource"] == [auth.RESOURCE]
    assert status["available"] and not status["requires_authorization"]
    record_path = provider.record_file(tmp_path, status)
    record = json.loads(record_path.read_text())
    assert record_path.stat().st_mode & 0o777 == 0o600
    assert record_path.parent.stat().st_mode & 0o777 == 0o700
    assert auth.plan_access_token(tmp_path) == record["access_token"]
    assert "synthetic" not in json.dumps(status)
    assert provider.authorization["ext_agent_host_id"] == [record["host_id"]]

    status2 = provider.login(tmp_path, reply={"code": provider.code})
    assert status2["account_id"] == status["account_id"]
    assert provider.authorization["client_id"] == [provider.client_id]
    assert provider.authorization["id_token_hint"] == [record["id_token"]]
    assert "agent_name_hint" not in provider.authorization
    assert provider.authorization["ext_agent_host_id"] == [record["host_id"]]
    assert capsys.readouterr() == ("", "")

    result = auth.disconnect_plan(tmp_path)
    assert result["revocation_confirmed"] is True
    assert result["requires_authorization"]
    assert provider.revocations == [
        {
            "client_id": provider.client_id,
            "token_type_hint": "refresh_token",
            "token": record["refresh_token"],
        }
    ]
    assert auth.plan_access_token(tmp_path) == ""
    cleared = json.loads(record_path.read_text())
    assert cleared["client_id"] == provider.client_id
    assert not any(key.endswith("token") for key in cleared)


def test_decline_does_not_exchange_code(tmp_path, provider):
    with pytest.raises(auth.PlanAuthError, match="did not complete"):
        provider.login(
            tmp_path, reply={"error": "access_denied", "code": provider.code}
        )
    assert not provider.exchanges
    assert auth.plan_status(tmp_path)["requires_authorization"]


def test_fresh_pkce_and_state_after_code_rejection(tmp_path, provider):
    provider.fail_code_once = True
    status = provider.login(tmp_path)
    assert status["available"]
    assert len(provider.exchanges) == 2
    assert provider.authorization["client_id"] == [provider.client_id]
    assert "agent_name_hint" not in provider.authorization
    assert (
        provider.exchanges[0]["code_verifier"] != provider.exchanges[1]["code_verifier"]
    )


@pytest.mark.parametrize(
    "claim, field, value",
    [
        ("identity", "iss", "https://issuer.example.test"),
        ("identity", "aud", "oaiapp_another"),
        ("identity", "nonce", "wrong-nonce"),
        ("identity", "azp", "oaiapp_another"),
        ("identity", "exp", 1),
        ("access", "aud", "https://another-resource.example.test"),
        ("access", "client_id", "oaiapp_another"),
        ("access", "scope", "openid profile"),
        ("access", "exp", 1),
    ],
)
def test_rejects_wrong_signed_claim(tmp_path, provider, claim, field, value):
    getattr(provider, claim + "_claims")[field] = value
    with pytest.raises(auth.PlanAuthError):
        provider.login(tmp_path)
    assert auth.plan_access_token(tmp_path) == ""
    assert not list((tmp_path / "chatgpt-plan").glob("account-*.key"))


def test_rejects_bad_signature_even_with_the_correct_key_id(tmp_path, provider):
    provider.signature_key = provider.other_key
    with pytest.raises(auth.PlanAuthError, match="could not be verified"):
        provider.login(tmp_path)
    assert auth.plan_access_token(tmp_path) == ""


def test_scope_denial_retains_identity_without_plan_access(tmp_path, provider):
    provider.response_scope = "openid profile email offline_access"
    status = provider.login(
        tmp_path,
        reply={
            "code": provider.code,
            "client_id": provider.client_id,
            "scope": "chatgpt.tokens.use.direct",
        },
    )
    assert status["status"] == "plan_permission_required"
    assert status["requires_authorization"]
    assert auth.plan_access_token(tmp_path) == ""


def test_explicit_accounts_do_not_replace_other_registrations(tmp_path, provider):
    first = provider.login(tmp_path)
    provider.client_id = "oaiapp_synthetic_second"
    second = provider.login(tmp_path, add=True)
    assert len(second["accounts"]) == 2
    assert second["account_id"] != first["account_id"]
    assert provider.authorization["client_id"] == ["dynamic_agent_client"]

    with pytest.raises(auth.PlanAuthError, match="different registration"):
        provider.login(tmp_path, account=first["account_id"])
    provider.client_id = "oaiapp_synthetic"
    provider.subject = "other-subject"
    with pytest.raises(auth.PlanAuthError, match="saved ChatGPT account"):
        provider.login(tmp_path, account=first["account_id"])
    assert auth.plan_status(tmp_path) == second


def force_refresh(tmp_path, provider, status):
    record_path = provider.record_file(tmp_path, status)
    record = json.loads(record_path.read_text())
    record["expires_at"] = time.time() - 1
    auth._write(record_path, record)
    return record_path


def test_concurrent_refresh_rotates_once_and_persists_both_tokens(tmp_path, provider):
    status = provider.login(tmp_path)
    record_path = force_refresh(tmp_path, provider, status)
    contenders = threading.Barrier(6)

    def use_token():
        contenders.wait(timeout=3)
        return auth.plan_access_token(tmp_path)

    with ThreadPoolExecutor(max_workers=6) as pool:
        pending = [pool.submit(use_token) for _ in range(6)]
        tokens = [future.result(timeout=5) for future in pending]
    assert tokens[0] and len(set(tokens)) == 1
    assert len(provider.rotations) == 1
    current = json.loads(record_path.read_text())
    assert current["refresh_token"] == "synthetic-rotation-1"
    assert current["access_token"] == tokens[0]


def test_refresh_checkpoints_rotation_before_new_jwks_can_be_verified(
    tmp_path, provider
):
    status = provider.login(tmp_path)
    record_path = force_refresh(tmp_path, provider, status)
    provider.new_key_after_refresh = True
    assert auth.plan_access_token(tmp_path) == ""
    assert json.loads(record_path.read_text())["pending"]
    provider.jwks_unavailable = False
    assert auth.plan_access_token(tmp_path)
    assert len(provider.rotations) == 1
    assert "pending" not in json.loads(record_path.read_text())


def test_terminal_refresh_failure_preserves_registration_and_stops_usage(
    tmp_path, provider
):
    status = provider.login(tmp_path)
    record_path = force_refresh(tmp_path, provider, status)
    provider.refresh_error = auth.PlanAuthError(
        "synthetic invalid grant", code="invalid_grant"
    )
    assert auth.plan_access_token(tmp_path) == ""
    assert auth.plan_access_token(tmp_path) == ""
    assert len(provider.rotations) == 1
    record = json.loads(record_path.read_text())
    assert record["client_id"] == provider.client_id and "refresh_token" not in record
    assert auth.plan_status(tmp_path)["requires_authorization"]


def test_unconfirmed_revocation_still_clears_local_credentials(
    tmp_path, provider, monkeypatch
):
    provider.login(tmp_path)
    provider.revocation_error = auth.PlanAuthError("synthetic outage", temporary=True)
    monkeypatch.setattr(auth.time, "sleep", lambda _: None)
    assert auth.disconnect_plan(tmp_path)["revocation_confirmed"] is False
    assert len(provider.revocations) == 3
    assert auth.plan_access_token(tmp_path) == ""


def test_unsafe_credential_permissions_fail_closed(tmp_path, provider):
    status = provider.login(tmp_path)
    record_path = provider.record_file(tmp_path, status)
    record_path.chmod(0o644)
    assert auth.plan_access_token(tmp_path) == ""
    assert auth.plan_status(tmp_path)["status"] == "unavailable"


def test_team_installation_is_refused_without_touching_credentials(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from openai4s import config

    monkeypatch.setattr(
        config,
        "get_config",
        lambda **_: SimpleNamespace(team_mode=True, host="127.0.0.1"),
    )
    assert auth.plan_status(tmp_path)["status"] == "unsupported_installation"
    assert auth.plan_access_token(tmp_path) == ""
    with pytest.raises(auth.PlanAuthError, match="single-owner"):
        auth.login_plan(tmp_path, lambda url: pytest.fail(url))
    assert not list(tmp_path.iterdir())


def test_parse_manual_callback_and_manual_login(tmp_path, provider):
    origin = "http://127.0.0.1:1455"
    valid_url = (
        f"{origin}/auth/callback?code={provider.code}"
        f"&client_id={provider.client_id}&state=expected-state"
    )
    assert auth.parse_manual_callback(
        valid_url, expected_origin=origin, expected_state="expected-state"
    ) == (provider.code, provider.client_id)

    for bad_url in (
        "",
        "https://127.0.0.1:1455/auth/callback?code=x&state=expected-state",
        "http://127.0.0.1:9999/auth/callback?code=x&state=expected-state",
        f"{origin}/other?code=x&state=expected-state",
        f"{origin}/auth/callback?code=x&state=wrong-state",
        f"{origin}/auth/callback?error=access_denied&state=expected-state",
    ):
        with pytest.raises(auth.PlanAuthError):
            auth.parse_manual_callback(
                bad_url, expected_origin=origin, expected_state="expected-state"
            )

    seen_urls: list[str] = []

    def manual_prompt(auth_url: str) -> str:
        seen_urls.append(auth_url)
        parts = urlsplit(auth_url)
        assert parts.netloc == "auth.openai.com"
        provider.authorization = parse_qs(parts.query)
        state = provider.authorization["state"][0]
        redirect = provider.authorization["redirect_uri"][0]
        assert redirect == "http://127.0.0.1:1455/auth/callback"
        return (
            redirect
            + "?"
            + urlencode({"code": provider.code, "client_id": provider.client_id, "state": state})
        )

    status = auth.login_plan(
        tmp_path,
        lambda url: pytest.fail(f"open_url should not run in manual mode: {url}"),
        manual_callback=manual_prompt,
    )
    assert len(seen_urls) == 1
    assert status["available"] is True
    assert auth.plan_access_token(tmp_path) != ""


def test_web_login_loopback_and_manual_complete_roundtrip(tmp_path, provider):
    started = auth.start_web_login(tmp_path, mode="loopback", timeout=15)
    assert started["mode"] == "loopback"
    assert started["state"] == "pending"
    assert started["start_url"].startswith("http://127.0.0.1:")
    assert "access_token" not in json.dumps(started)

    provider.browser(started["start_url"])
    deadline = time.monotonic() + 5.0
    status = auth.web_login_status(tmp_path)
    while status["state"] in ("pending", "completing") and time.monotonic() < deadline:
        time.sleep(0.05)
        status = auth.web_login_status(tmp_path)
    assert status["state"] == "completed"
    assert status["active"] is False
    assert auth.plan_access_token(tmp_path) != ""

    # Manual-mode web login + explicit cancel checks.
    manual_dir = tmp_path / "manual-instance"
    manual_started = auth.start_web_login(manual_dir, mode="manual", timeout=15)
    assert manual_started["mode"] == "manual"
    assert manual_started["start_url"] == ""
    parts = urlsplit(manual_started["authorization_url"])
    provider.authorization = parse_qs(parts.query)
    state = provider.authorization["state"][0]
    redirect = provider.authorization["redirect_uri"][0]
    callback = (
        redirect
        + "?"
        + urlencode({"code": provider.code, "client_id": provider.client_id, "state": state})
    )
    with pytest.raises(auth.PlanAuthError):
        auth.complete_web_login(
            manual_dir, attempt_id="wrong-id", callback_url=callback
        )
    assert auth.web_login_status(manual_dir)["state"] == "pending"

    completed = auth.complete_web_login(
        manual_dir, attempt_id=manual_started["attempt_id"], callback_url=callback
    )
    assert completed["available"] is True
    assert auth.plan_access_token(manual_dir) != ""

    third = auth.start_web_login(manual_dir, mode="loopback", timeout=15)
    assert third["state"] == "pending"
    cancelled = auth.cancel_web_login()
    assert cancelled["state"] == "cancelled"
    assert cancelled["active"] is False

