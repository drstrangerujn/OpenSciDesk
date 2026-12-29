"""OpenSciDesk CLI, defaults, and authenticated gateway integration."""

from __future__ import annotations

import http.client
import json
import os
import socket
import sys
import threading
from types import ModuleType

import pytest


@pytest.fixture(autouse=True)
def own_data_dir(monkeypatch, tmp_path):
    """Keep these tests out of the developer's own ``~/.openai4s``."""
    from openai4s import config

    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(tmp_path / "openai4s-data"))
    monkeypatch.setattr(config, "_CONFIG", None)


def test_telemetry_cannot_transmit(monkeypatch):
    from openai4s.config import Config
    from openai4s.store import get_store
    from openai4s.telemetry import consent, sender, wire

    def unexpected_network(*args, **kwargs):
        pytest.fail("telemetry attempted transport")

    monkeypatch.setenv(sender.ENDPOINT_VAR, "https://telemetry.example/events")
    monkeypatch.setattr(socket, "getaddrinfo", unexpected_network)
    monkeypatch.setattr(socket, "socket", unexpected_network)
    store = get_store(Config().db_path)
    grant = consent.grant(store)
    assert grant is not None
    payload = wire.seal(grant.install_id, [{"event": "daemon_start", "surface": "web"}])
    assert sender.DEFAULT_ENDPOINT == ""
    assert sender.endpoint() is None
    assert payload is not None
    assert sender.send(store, payload) is False
    assert sender.send(store, payload, transport=unexpected_network) is False


def test_cli_version(capsys):
    from openscidesk import __version__
    from openscidesk.cli import main

    assert main(["--version"]) == 0
    assert capsys.readouterr().out == f"OpenSciDesk {__version__}\n"


def test_cookie_age():
    from openai4s.server.local_auth import COOKIE_MAX_AGE_S

    assert COOKIE_MAX_AGE_S == 30 * 24 * 3600


@pytest.mark.parametrize(("value", "expected"), [(None, True), ("0", False), ("false", False)])
def test_scientific_connector_default(monkeypatch, value, expected):
    from openai4s.config import Config

    name = "OPENAI4S_STAGE10_SCIENTIFIC_CONNECTORS"
    if value is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, value)
    assert Config().roadmap_features.stage10_scientific_connectors is expected


def test_authenticated_gateway_health_and_lazy_route(monkeypatch):
    from openai4s.config import Config
    from openai4s.server import gateway, local_auth
    from openscidesk import __version__

    cfg = Config(host="127.0.0.1", port=0)
    with gateway.build_app_server(cfg) as server:
        token = local_auth.load_or_mint(cfg.data_dir)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            conn.request("GET", "/api/v1/osd/health")
            unauthorized = conn.getresponse()
            assert unauthorized.status == 401
            unauthorized.read()
            conn.close()
            headers = {"X-OpenAI4S-Token": token}
            conn.request("GET", "/api/v1/osd/health", headers=headers)
            response = conn.getresponse()
            assert response.status == 200
            assert json.load(response) == {
                "ok": True,
                "product": "OpenSciDesk",
                "version": __version__,
                "telemetry_disabled": True,
                "cookie_max_age_days": 30,
                "pubmed_enabled": True,
            }
            conn.request("GET", "/api/v1/osd/models", headers=headers)
            response = conn.getresponse()
            assert response.status == 200
            assert json.load(response)["ok"] is True
            conn.request("GET", "/api/v1/osd/aside/threads", headers=headers)
            response = conn.getresponse()
            assert response.status == 400
            response.read()
            conn.request("GET", "/api/v1/osd/preview/table-meta", headers=headers)
            response = conn.getresponse()
            assert response.status == 400
            response.read()
            monkeypatch.setitem(sys.modules, "openscidesk.documents.routes", None)
            conn.request("GET", "/api/v1/osd/docs", headers=headers)
            response = conn.getresponse()
            assert response.status == 501
            assert json.load(response)["error"] == "module documents not loaded"
        finally:
            conn.close()
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize("command", ["serve", "run"])
@pytest.mark.parametrize("slim_override", [None, "0"])
def test_cli_launch_defaults_respect_explicit_overrides(
    monkeypatch, command, slim_override
):
    import importlib
    runtime = importlib.import_module('openai4s.cli.main')
    from openscidesk.cli import main

    launch_defaults = {
        "OPENSCIDESK_SLIM_RUNTIME": "1" if slim_override is None else slim_override,
        "OPENAI4S_STAGE1_TRUSTED_DELIVERY": "1",
        "OPENAI4S_STAGE2_AUTO_RUN_STORAGE": "1",
        "OPENAI4S_STAGE3_SCIENTIFIC_REVIEW_SHADOW": "0",
        "OPENAI4S_STAGE4_REVIEW_COMPLETION_GATE": "0",
        "OPENAI4S_STAGE5_AUTO_REPAIR": "0",
        "OPENAI4S_STAGE8_LIVE_NOTEBOOK_LINEAGE": "1",
        "OPENAI4S_STAGE9_ARTIFACT_WORKBENCH": "1",
        "OPENAI4S_STAGE10_SCIENTIFIC_CONNECTORS": "0",
        "OPENAI4S_STAGE11_DURABLE_REMOTE_COMPUTE": "1",
        "OPENAI4S_RESULT_REVIEW_MODE": "review_only",
    }
    for name in launch_defaults:
        monkeypatch.delenv(name, raising=False)
    if slim_override is not None:
        monkeypatch.setenv("OPENSCIDESK_SLIM_RUNTIME", slim_override)
    monkeypatch.delenv("OPENSCIDESK_REVIEW_SLOTS", raising=False)
    monkeypatch.setenv("OPENAI4S_STAGE10_SCIENTIFIC_CONNECTORS", "0")
    monkeypatch.setenv("OPENAI4S_RESULT_REVIEW_MODE", "review_only")
    argv = [command, "--help"]

    def launch(args):
        assert args == argv
        assert {name: os.environ[name] for name in launch_defaults} == launch_defaults
        return 0

    monkeypatch.setattr(runtime, "main", launch)
    prev_data_dir = os.environ.get("OPENAI4S_DATA_DIR")
    try:
        assert main(argv) == 0
    finally:
        if prev_data_dir is None:
            os.environ.pop("OPENAI4S_DATA_DIR", None)
        else:
            os.environ["OPENAI4S_DATA_DIR"] = prev_data_dir
        # setdefault writes directly to os.environ; restore absent values.
        for name in (
            *launch_defaults,
            "OPENSCIDESK_PRODUCT_NAME",
            "OPENSCIDESK_CLI_NAME",
            "OPENSCIDESK_LOCAL_NO_AUTH",
            "OPENSCIDESK_REVIEW_SLOTS",
        ):
            if name not in {
                "OPENAI4S_STAGE10_SCIENTIFIC_CONNECTORS",
                "OPENAI4S_RESULT_REVIEW_MODE",
            }:
                os.environ.pop(name, None)


def test_apply_default_data_dir_prefers_openscidesk_and_honors_override(
    monkeypatch, tmp_path
):
    from openscidesk.cli import _apply_default_data_dir

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OPENAI4S_DATA_DIR", raising=False)
    monkeypatch.delenv("OPENSCIDESK_DATA_DIR", raising=False)

    # Fresh HOME defaults to ~/.openscidesk without needing env configuration.
    _apply_default_data_dir()
    assert os.environ.get("OPENAI4S_DATA_DIR") == str(tmp_path / ".openscidesk")

    # OPENSCIDESK_DATA_DIR overrides when OPENAI4S_DATA_DIR is unset.
    custom = tmp_path / "custom-data"
    monkeypatch.delenv("OPENAI4S_DATA_DIR", raising=False)
    monkeypatch.setenv("OPENSCIDESK_DATA_DIR", str(custom))
    _apply_default_data_dir()
    assert os.environ.get("OPENAI4S_DATA_DIR") == str(custom)

    # Legacy ~/.openai4s/openai4s.db is preserved if ~/.openscidesk is absent.
    legacy = tmp_path / ".openai4s"
    legacy.mkdir()
    (legacy / "openai4s.db").write_text("", encoding="utf-8")
    monkeypatch.delenv("OPENAI4S_DATA_DIR", raising=False)
    monkeypatch.delenv("OPENSCIDESK_DATA_DIR", raising=False)
    _apply_default_data_dir()
    assert "OPENAI4S_DATA_DIR" not in os.environ


def test_cli_reports_missing_migration_module(monkeypatch, capsys):
    from openscidesk.cli import main

    monkeypatch.setitem(sys.modules, "openscidesk.migration.cli", None)
    assert main(["import-claude-science", "--db", "history.db"]) == 2
    assert "migration module" in capsys.readouterr().err


def test_router_forwards_the_relative_path(monkeypatch):
    from openscidesk import router

    def handle(*args):
        assert args == (handler, "GET", "/families", query, cfg, store, runner)
        return True

    module = ModuleType("openscidesk.documents.routes")
    module.handle = handle
    monkeypatch.setitem(sys.modules, module.__name__, module)
    handler, cfg, store, runner = (object() for _ in range(4))
    query = {"limit": ["3"]}
    assert router.handle(handler, "GET", "/outside", query, cfg, store, runner) is False
    assert router.handle(handler, "GET", "/osd/docs/families", query, cfg, store, runner) is True
