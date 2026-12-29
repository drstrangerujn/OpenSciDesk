"""End-to-end HTTP integration coverage for the v0.6.0 OpenSciDesk routes."""

from __future__ import annotations

import binascii
import http.client
import json
import struct
import subprocess
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s.config import Config, LLMConfig
from openai4s.server import gateway, local_auth
from openscidesk import lab_profile
from openscidesk.compute import routes as compute_routes
from openscidesk.compute import ssh_bootstrap
from openscidesk.preview import data_health
from openscidesk.review.writing_profile import WRITING_PROFILE_SETTING
from openscidesk.usage_stats import UsageTracker

IP_LITERAL = "203.0.113.10"
FAKE_CREDENTIAL = "synthetic-credential-value-not-real"
FAKE_BEARER = "Bearer fake-test-token-0000"
ONE_TIME_PASSWORD = "SyntheticOneTime-Pass-42"

_PRC_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_PRC_CHECK = "10X98765432"


def _prc_id(body17: str) -> str:
    assert len(body17) == 17
    total = sum(int(body17[i]) * _PRC_WEIGHTS[i] for i in range(17))
    return body17 + _PRC_CHECK[total % 11]


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = binascii.crc32(chunk_type + data) & 0xFFFFFFFF
    return (
        struct.pack(">I", len(data))
        + chunk_type
        + data
        + struct.pack(">I", crc)
    )


def _make_png(path: Path, *, width: int = 640, height: int = 480, dpi: int = 300):
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ppm = int(round(dpi / 0.0254))
    parts = [
        b"\x89PNG\r\n\x1a\n",
        _png_chunk(b"IHDR", ihdr),
        _png_chunk(b"pHYs", struct.pack(">IIB", ppm, ppm, 1)),
        _png_chunk(b"IEND", b""),
    ]
    path.write_bytes(b"".join(parts))
    return path


@pytest.fixture
def app(tmp_path):
    cfg = Config(
        data_dir=tmp_path / "data",
        llm=LLMConfig(provider="deepseek", api_key="test"),
        max_turns=3,
        host="127.0.0.1",
        port=0,
    )
    cfg.ensure_dirs()
    with gateway.build_app_server(cfg) as httpd:
        httpd.app_token = local_auth.load_or_mint(cfg.data_dir)
        thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        thread.start()
        try:
            yield httpd
        finally:
            httpd.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


def _request(app, method, path, body=None):
    headers = {"X-OpenAI4S-Token": app.app_token}
    payload = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    connection = http.client.HTTPConnection(
        "127.0.0.1", app.server_port, timeout=15
    )
    try:
        connection.request(
            method, "/api/v1/osd" + path, body=payload, headers=headers
        )
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def _json_request(app, method, path, body=None):
    status, raw = _request(app, method, path, body)
    return status, json.loads(raw.decode("utf-8")), raw.decode("utf-8")


# ---------------------------------------------------------------------------
# 1. Usage & cost
# ---------------------------------------------------------------------------


def test_usage_summary_session_and_pricing_routes(app):
    data_dir = app.runner.cfg.data_dir
    session_id = "synthetic-usage-session"

    with UsageTracker(data_dir) as tracker:
        first = tracker.record(
            session_id=session_id,
            project_id="default",
            provider="deepseek",
            model="deepseek-chat",
            role="author",
            billing_mode="api_key",
            input_tokens=1000,
            cached_tokens=100,
            output_tokens=500,
        )
        second = tracker.record(
            session_id=session_id,
            project_id="default",
            provider="openai",
            model="gpt-4o-mini",
            role="reviewer",
            billing_mode="subscription",
            input_tokens=1000,
            cached_tokens=0,
            output_tokens=100,
        )
    assert first["recorded"] is True and second["recorded"] is True

    status, summary, _ = _json_request(
        app, "GET", "/usage/summary?window=month"
    )
    assert status == 200
    assert summary["window"] == "month"
    assert summary["event_count"] == 2
    assert summary["input_tokens"] == 2000
    assert summary["cached_tokens"] == 100
    assert summary["output_tokens"] == 600
    assert summary["total_tokens"] == 2600
    assert summary["estimated_cost_usd"] == pytest.approx(0.0008)
    assert summary["unpriced_tokens"] == 1100
    assert summary["by_model"]["deepseek-chat"]["total_tokens"] == 1500
    assert summary["by_model"]["deepseek-chat"][
        "estimated_cost_usd"
    ] == pytest.approx(0.0008)
    assert summary["by_model"]["gpt-4o-mini"]["estimated_cost_usd"] is None
    assert summary["by_model"]["gpt-4o-mini"]["unpriced_tokens"] == 1100
    assert summary["by_role"]["author"]["event_count"] == 1
    assert summary["by_role"]["reviewer"]["event_count"] == 1
    assert summary["by_billing_mode"]["api_key"][
        "estimated_cost_usd"
    ] == pytest.approx(0.0008)
    assert summary["by_billing_mode"]["subscription"][
        "estimated_cost_usd"
    ] is None
    assert len(summary["daily_series"]) == 1
    assert summary["daily_series"][0]["total_tokens"] == 2600

    status, session_summary, _ = _json_request(
        app, "GET", f"/usage/session?session_id={session_id}"
    )
    assert status == 200
    assert session_summary["session_id"] == session_id
    assert session_summary["event_count"] == 2
    assert session_summary["total_tokens"] == 2600
    assert session_summary["estimated_cost_usd"] == pytest.approx(0.0008)
    assert session_summary["unpriced_tokens"] == 1100

    status, invalid_window, _ = _json_request(
        app, "GET", "/usage/summary?window=decade"
    )
    assert status == 400
    assert invalid_window["code"] == "invalid_window"

    status, missing_session, _ = _json_request(app, "GET", "/usage/session")
    assert status == 400
    assert missing_session["code"] == "invalid_session_id"

    status, pricing, _ = _json_request(app, "GET", "/usage/pricing")
    assert status == 200
    assert "deepseek" in pricing["default_pricing"]
    assert "claude-sonnet" in pricing["default_pricing"]
    assert pricing["custom_pricing"] == {}

    valid_update = {
        "custom_pricing": {
            "Custom-Model": {
                "input": 1.25,
                "cached_input": 0.25,
                "output": 2.5,
            }
        }
    }
    status, updated, _ = _json_request(
        app, "PUT", "/usage/pricing", valid_update
    )
    assert status == 200
    assert updated["custom_pricing"] == {
        "custom-model": {
            "input": 1.25,
            "cached_input": 0.25,
            "output": 2.5,
        }
    }

    status, persisted, _ = _json_request(app, "GET", "/usage/pricing")
    assert status == 200
    assert persisted["custom_pricing"] == updated["custom_pricing"]

    with UsageTracker(data_dir) as tracker:
        assert tracker.get_custom_pricing() == updated["custom_pricing"]
        tracker.record(
            session_id="custom-pricing-session",
            model="custom-model-v1",
            billing_mode="api_key",
            input_tokens=1_000_000,
            cached_tokens=0,
            output_tokens=1_000_000,
        )
    status, custom_summary, _ = _json_request(
        app, "GET", "/usage/session?session_id=custom-pricing-session"
    )
    assert status == 200
    assert custom_summary["estimated_cost_usd"] == pytest.approx(3.75)

    invalid_update = {
        "custom_pricing": {
            "bad-model": {
                "input": -1,
                "cached_input": 0,
                "output": 0,
            }
        }
    }
    status, error, _ = _json_request(
        app, "PUT", "/usage/pricing", invalid_update
    )
    assert status == 400
    assert error["code"] == "invalid_request"
    assert "non-negative" in error["error"]

    status, after_error, _ = _json_request(app, "GET", "/usage/pricing")
    assert status == 200
    assert "custom-model" in after_error["custom_pricing"]
    assert "bad-model" not in after_error["custom_pricing"]


# ---------------------------------------------------------------------------
# 2. Lab profile
# ---------------------------------------------------------------------------


def test_lab_profile_routes_scrub_credentials_ips_and_persist_clean_profile(app):
    store = app.runner.store

    status, initial, _ = _json_request(app, "GET", "/lab-profile/export")
    assert status == 200
    assert initial["ok"] is True
    assert initial["format"] == lab_profile.PROFILE_FORMAT
    assert initial["schema_version"] == 1
    assert "writing_profile" in initial
    assert initial["enabled_skills"] == []
    assert initial["mcp_presets"] == []

    status, preset, _ = _json_request(
        app, "GET", "/lab-profile/writing-preset"
    )
    assert status == 200
    assert preset["ok"] is True
    assert (
        preset["default_profile"]
        == lab_profile.DEFAULT_ACADEMIC_WRITING_PROFILE
    )
    assert preset["current_profile"]["default_tone"] == "lab_notebook"
    assert preset["current_profile"]["default_surface"] == "analysis_report"
    assert preset["bundled_skill"]["complete"] is True

    status, applied, _ = _json_request(
        app, "POST", "/lab-profile/writing-preset/apply", {"force": False}
    )
    assert status == 200
    assert applied["ok"] is True
    assert applied["seeded"] is True
    assert (
        applied["profile"]["default_tone"]
        == lab_profile.DEFAULT_ACADEMIC_WRITING_PROFILE["default_tone"]
    )
    assert "赋能" in applied["profile"]["dont_use_words"]

    status, applied_again, _ = _json_request(
        app, "POST", "/lab-profile/writing-preset/apply", {"force": False}
    )
    assert status == 200
    assert applied_again["seeded"] is False

    status, forced, _ = _json_request(
        app, "POST", "/lab-profile/writing-preset/apply", {"force": True}
    )
    assert status == 200
    assert forced["seeded"] is True

    status, bad_force, _ = _json_request(
        app, "POST", "/lab-profile/writing-preset/apply", {"force": "yes"}
    )
    assert status == 400
    assert bad_force["ok"] is False
    assert "boolean" in bad_force["error"]

    import_payload = {
        "format": "openscidesk-lab-profile",
        "schema_version": 1,
        "name": "Synthetic Lab",
        "description": "Synthetic profile for HTTP route coverage.",
        "domain_pack_id": "default",
        "custom_system_prompt": "Use transparent reporting.",
        "writing_profile": {
            "default_tone": "grant",
            "default_surface": "grant_proposal",
            "voice_rules": "State effect sizes before interpretation.",
            "dont_use_words": ["synthetic banned phrase"],
            "preferred_terms": ["associated with"],
        },
        "enabled_skills": ["pubmed-search"],
        "model_guidance": "Prefer concise methods sections.",
        "mcp_presets": [
            {
                "name": "pubmed",
                "url": "https://example.invalid/pubmed",
                "endpoint": f"http://{IP_LITERAL}:8080/search",
                "note": FAKE_BEARER,
                "api_key": FAKE_CREDENTIAL,
                "hostname": IP_LITERAL,
                "headers": {
                    "Authorization": FAKE_BEARER,
                    "X-Trace": "ok",
                },
            }
        ],
        "api_key": FAKE_CREDENTIAL,
        "ssh_hosts": [IP_LITERAL],
        "hostname": IP_LITERAL,
        "ip_address": IP_LITERAL,
        "runbooks": [f"ssh {IP_LITERAL}"],
        "notes": [f"connect to {IP_LITERAL}", "ordinary note"],
    }
    status, imported, imported_raw = _json_request(
        app, "POST", "/lab-profile/import", import_payload
    )
    assert status == 200
    assert imported["ok"] is True
    assert imported["stripped_fields"]
    stripped = set(imported["stripped_fields"])
    assert {
        "api_key",
        "ssh_hosts",
        "hostname",
        "ip_address",
        "runbooks",
        "mcp_presets[0].api_key",
        "mcp_presets[0].hostname",
        "mcp_presets[0].endpoint",
        "mcp_presets[0].note",
        "mcp_presets[0].headers.Authorization",
    } <= stripped

    profile = imported["profile"]
    assert profile["name"] == "Synthetic Lab"
    assert profile["domain_pack_id"] == "default"
    assert profile["custom_system_prompt"] == "Use transparent reporting."
    assert profile["enabled_skills"] == ["pubmed-search"]
    assert profile["model_guidance"] == "Prefer concise methods sections."
    assert profile["writing_profile"]["default_tone"] == "grant"
    assert profile["writing_profile"]["default_surface"] == "grant_proposal"
    assert profile["writing_profile"]["dont_use_words"] == [
        "synthetic banned phrase"
    ]
    assert "api_key" not in profile
    assert "ssh_hosts" not in profile
    preset_out = profile["mcp_presets"][0]
    assert preset_out["name"] == "pubmed"
    assert preset_out["url"] == "https://example.invalid/pubmed"
    assert preset_out["endpoint"] == ""
    assert preset_out["note"] == ""
    assert preset_out["headers"] == {"X-Trace": "ok"}
    assert "api_key" not in preset_out
    assert "hostname" not in preset_out
    assert imported["applied"]["writing_profile"] is True
    assert lab_profile.SETTING_ACTIVE in imported["applied"]["settings"]

    for forbidden in (IP_LITERAL, FAKE_CREDENTIAL, FAKE_BEARER):
        assert forbidden not in imported_raw

    stored_mcp = json.loads(store.get_setting(lab_profile.SETTING_MCP_PRESETS))
    stored_guidance = json.loads(
        store.get_setting(lab_profile.SETTING_MODEL_GUIDANCE)
    )
    assert stored_mcp == profile["mcp_presets"]
    assert stored_guidance == "Prefer concise methods sections."
    assert store.get_setting(lab_profile.SETTING_ACTIVE) == "true"
    assert (
        store.get_setting(lab_profile.SETTING_SYSTEM_PROMPT)
        == "Use transparent reporting."
    )
    assert json.loads(store.get_setting(WRITING_PROFILE_SETTING))[
        "default_tone"
    ] == "grant"

    with store._lock:
        rows = store._conn.execute(
            "SELECT key, value FROM settings"
        ).fetchall()
    stored_blob = "\n".join(
        f"{row['key']}={row['value']}" for row in rows
    )
    for forbidden in (IP_LITERAL, FAKE_CREDENTIAL, FAKE_BEARER):
        assert forbidden not in stored_blob

    status, exported, exported_raw = _json_request(
        app, "GET", "/lab-profile/export"
    )
    assert status == 200
    assert exported["ok"] is True
    assert exported["enabled_skills"] == ["pubmed-search"]
    assert exported["model_guidance"] == "Prefer concise methods sections."
    assert exported["writing_profile"]["default_tone"] == "grant"
    assert exported["mcp_presets"] == profile["mcp_presets"]
    for forbidden in (IP_LITERAL, FAKE_CREDENTIAL, FAKE_BEARER):
        assert forbidden not in exported_raw


# ---------------------------------------------------------------------------
# 3. Environment doctor & friendly error translator
# ---------------------------------------------------------------------------


def test_doctor_and_translate_error_routes(app):
    status, doctor, _ = _json_request(app, "GET", "/doctor")
    assert status == 200
    assert doctor["ok"] is True
    lights = doctor["lights"]
    assert [light["id"] for light in lights] == [
        "model",
        "runtime",
        "scholarly",
        "storage",
    ]
    ranks = {"green": 0, "yellow": 1, "red": 2}
    for light in lights:
        assert light["status"] in ranks
        for field in (
            "title_zh",
            "title_en",
            "detail_zh",
            "detail_en",
            "fix_action",
        ):
            assert field in light
    assert doctor["overall"] == max(
        (light["status"] for light in lights), key=ranks.__getitem__
    )
    assert lights[0]["status"] == "green"
    assert "Python" in lights[1]["detail_en"]

    cases = [
        ("Error code: 401 - invalid_api_key", "auth_401"),
        ("ModuleNotFoundError: No module named 'scipy'", "missing_python_module"),
        ("MemoryError: Unable to allocate 8.00 GiB", "out_of_memory"),
        ("Permission denied (publickey).", "ssh_auth"),
        ("Host key verification failed.", "ssh_auth"),
    ]
    for raw_error, expected_code in cases:
        for lang in ("zh", "en"):
            status, translated, _ = _json_request(
                app,
                "POST",
                "/doctor/translate-error",
                {"error": raw_error, "lang": lang},
            )
            assert status == 200
            assert translated["ok"] is True
            assert translated["code"] == expected_code
            assert translated["title_zh"]
            assert translated["title_en"]
            assert translated["raw_excerpt"] == raw_error
            expected_message = (
                translated["explanation_zh"]
                if lang == "zh"
                else translated["explanation_en"]
            )
            assert translated["message"] == expected_message
            assert translated["actions"]
            for action in translated["actions"]:
                assert {
                    "id",
                    "label_zh",
                    "label_en",
                    "payload",
                } <= set(action)
            if expected_code == "missing_python_module":
                assert translated["actions"][0]["payload"] == "scipy"

    status, error, _ = _json_request(
        app, "POST", "/doctor/translate-error", {"error": "   ", "lang": "zh"}
    )
    assert status == 400
    assert error["ok"] is False
    assert "non-empty" in error["error"]


# ---------------------------------------------------------------------------
# 4. Compute env presets & SSH bootstrap/probe
# ---------------------------------------------------------------------------


def test_compute_env_presets_and_install_plan_routes(app):
    for mirror, host in (
        ("tsinghua", "tsinghua.edu.cn"),
        ("ustc", "mirrors.ustc.edu.cn"),
    ):
        status, body, _ = _json_request(
            app, "GET", f"/compute/env-presets?mirror={mirror}"
        )
        assert status == 200
        assert body["mirror"] == mirror
        presets = body["presets"]
        assert {preset["id"] for preset in presets} == {
            "clinical_stats",
            "single_cell_omics",
            "writing_lit_review",
        }
        for preset in presets:
            assert preset["mirror"] == mirror
            assert preset["mirror_id"] == mirror
            assert host in preset["pypi_index_url"]
            assert host in preset["pypi_url"]
            assert host in preset["pypi"]
            assert host in preset["cran_url"]
            assert all(host in channel for channel in preset["conda_channels"])
            assert preset["python_packages"]
            assert preset["r_packages"]
        clinical = next(
            preset for preset in presets if preset["id"] == "clinical_stats"
        )
        assert "scipy" in clinical["python_packages"]
        assert "ggplot2" in clinical["r_packages"]
        # The wizard shows this list; every entry has to be plannable.
        mirrors = {item["id"]: item for item in body["mirrors"]}
        assert set(mirrors) == {"tsinghua", "ustc", "official"}
        for key in ("pypi_index_url", "cran_url"):
            assert mirrors[mirror][key] == clinical[key]
        for item in body["mirrors"]:
            assert item["title_zh"] and item["title_en"]
            status, _plan, _ = _json_request(
                app,
                "POST",
                "/compute/env-presets/plan",
                {"preset_id": "clinical_stats", "mirror": item["id"]},
            )
            assert status == 200

    status, error, _ = _json_request(
        app, "GET", "/compute/env-presets?mirror=not-a-mirror"
    )
    assert status == 400
    assert "Unknown mirror profile" in error["error"]

    status, plan, _ = _json_request(
        app,
        "POST",
        "/compute/env-presets/plan",
        {
            "preset_id": "clinical_stats",
            "mirror": "ustc",
            "include_r": True,
        },
    )
    assert status == 200
    assert plan["id"] == "clinical_stats"
    assert plan["preset_id"] == "clinical_stats"
    assert plan["mirror"] == "ustc"
    assert plan["mirror_id"] == "ustc"
    assert plan["include_r"] is True
    assert plan["backend"] in {"conda", "uv", "venv"}
    assert plan["pypi_index_url"] == "https://mirrors.ustc.edu.cn/pypi/simple"
    assert plan["cran_url"] == "https://mirrors.ustc.edu.cn/CRAN/"
    step_ids = [step["id"] for step in plan["steps"]]
    assert step_ids[0] == "create_env"
    assert "install_python" in step_ids
    assert "install_r" in step_ids
    assert step_ids[-1] == "self_test"
    for step in plan["steps"]:
        assert isinstance(step["argv"], list)
        assert step["argv"]
        assert all(isinstance(argument, str) for argument in step["argv"])
        assert isinstance(step["env"], dict)
    install_python = next(
        step for step in plan["steps"] if step["id"] == "install_python"
    )
    assert plan["pypi_index_url"] in install_python["argv"]
    install_r = next(
        step for step in plan["steps"] if step["id"] == "install_r"
    )
    assert install_r["argv"][0] == "Rscript"
    assert plan["cran_url"] in install_r["argv"][2]
    self_test = next(
        step for step in plan["steps"] if step["id"] == "self_test"
    )
    assert self_test["env"]["MPLBACKEND"] == "Agg"
    assert self_test["argv"][0] == plan["python_exe"]

    status, bad_preset, _ = _json_request(
        app,
        "POST",
        "/compute/env-presets/plan",
        {"preset_id": "missing-preset"},
    )
    assert status == 400
    assert "Unknown environment preset" in bad_preset["error"]

    status, bad_flag, _ = _json_request(
        app,
        "POST",
        "/compute/env-presets/plan",
        {
            "preset_id": "clinical_stats",
            "include_r": "yes",
        },
    )
    assert status == 400
    assert "boolean" in bad_flag["error"]


def test_compute_ssh_bootstrap_route_never_echoes_one_time_password(
    app, monkeypatch, tmp_path
):
    monkeypatch.setattr(ssh_bootstrap, "read_or_create_ssh_key", lambda *a, **kw: {
        "has_key": True,
        "public_key": (
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeTestPublicKeyOnly"
        ),
        "key_path": str(tmp_path / "id_ed25519"),
        "fingerprint": "SHA256:fake",
    })
    upsert_calls = []

    def fake_upsert(**kwargs):
        upsert_calls.append(kwargs)
        return {
            "alias": kwargs["alias"],
            "hostname": kwargs["hostname"],
            "user": kwargs["user"],
            "port": kwargs["port"],
        }

    monkeypatch.setattr(ssh_bootstrap, "upsert_ssh_host", fake_upsert)
    monkeypatch.setattr(
        ssh_bootstrap, "test_ssh_host", lambda alias, **kw: {
            "ok": True,
            "alias": alias,
        }
    )
    monkeypatch.setattr(compute_routes, "discover_ssh_hosts", lambda: [])
    monkeypatch.setattr(compute_routes, "managed_aliases", lambda: set())
    monkeypatch.setattr(
        ssh_bootstrap.shutil,
        "which",
        lambda name: "/usr/bin/ssh" if name == "ssh" else None,
    )

    state = {"mode": "success"}
    subprocess_calls = []

    def fake_run(cmd, **kwargs):
        subprocess_calls.append(
            {
                "cmd": list(cmd),
                "env_secret": dict(kwargs.get("env") or {}).get(
                    "OSD_SSH_ONETIME_PASS"
                ),
                "askpass": (kwargs.get("env") or {}).get("SSH_ASKPASS"),
                "input": kwargs.get("input"),
            }
        )
        if state["mode"] == "success":
            return SimpleNamespace(
                returncode=0,
                stdout="OSD_SSH_KEY_DEPLOYED\n",
                stderr="",
            )
        if state["mode"] == "nonzero":
            return SimpleNamespace(
                returncode=255,
                stdout=f"stdout leak {ONE_TIME_PASSWORD}",
                stderr=(
                    "Permission denied (publickey) for "
                    f"{ONE_TIME_PASSWORD}"
                ),
            )
        raise RuntimeError(f"transport exploded with {ONE_TIME_PASSWORD}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    status, deployed, deployed_raw = _json_request(
        app,
        "POST",
        "/compute/ssh-bootstrap",
        {
            "alias": "lab-gpu",
            "hostname": IP_LITERAL,
            "user": "researcher",
            "password": ONE_TIME_PASSWORD,
            "port": 2222,
        },
    )
    assert status == 200
    assert deployed["ok"] is True
    assert deployed["alias"] == "lab-gpu"
    assert deployed["hostname"] == IP_LITERAL
    assert deployed["user"] == "researcher"
    assert deployed["port"] == 2222
    assert deployed["key_deployed"] is True
    assert deployed["passwordless_verified"] is True
    assert ONE_TIME_PASSWORD not in deployed_raw
    assert ONE_TIME_PASSWORD not in json.dumps(upsert_calls)
    assert len(subprocess_calls) == 1
    call = subprocess_calls[0]
    assert call["env_secret"] == ONE_TIME_PASSWORD
    assert ONE_TIME_PASSWORD not in " ".join(call["cmd"])
    assert ONE_TIME_PASSWORD not in str(call["input"])
    assert call["input"].startswith("ssh-ed25519 ")
    assert call["askpass"] and not Path(call["askpass"]).exists()
    assert not Path(call["askpass"]).parent.exists()
    assert len(upsert_calls) == 1
    assert "password" not in upsert_calls[0]
    assert "203.0.113.10" in deployed_raw

    state["mode"] = "nonzero"
    status, failed, failed_raw = _json_request(
        app,
        "POST",
        "/compute/ssh-bootstrap",
        {
            "alias": "lab-cpu",
            "hostname": IP_LITERAL,
            "user": "researcher",
            "password": ONE_TIME_PASSWORD,
        },
    )
    assert status == 200
    assert failed["ok"] is False
    assert failed["key_deployed"] is False
    assert failed["passwordless_verified"] is False
    assert "[redacted]" in failed["detail"]
    assert "Permission denied" in failed["detail"]
    assert ONE_TIME_PASSWORD not in failed_raw
    assert ONE_TIME_PASSWORD not in failed["detail"]
    assert len(upsert_calls) == 1

    state["mode"] = "raise"
    status, exploded, exploded_raw = _json_request(
        app,
        "POST",
        "/compute/ssh-bootstrap",
        {
            "alias": "lab-raise",
            "hostname": IP_LITERAL,
            "user": "researcher",
            "password": ONE_TIME_PASSWORD,
        },
    )
    assert status == 500
    assert exploded["code"] == "internal_error"
    assert "[redacted]" in exploded["error"]
    assert ONE_TIME_PASSWORD not in exploded_raw
    assert ONE_TIME_PASSWORD not in exploded["error"]


def test_compute_ssh_probe_route_parses_environment_and_classifies_failure(
    app, monkeypatch
):
    monkeypatch.setattr(
        ssh_bootstrap.shutil,
        "which",
        lambda name: "/usr/bin/ssh" if name == "ssh" else None,
    )
    probe_output = "\n".join(
        [
            "@@OSD_SECTION@@OS",
            "Linux 6.8.0-45-generic x86_64",
            "@@OSD_SECTION@@CPUS",
            "32",
            "@@OSD_SECTION@@MEM",
            "67108864",
            "@@OSD_SECTION@@GPU",
            "NVIDIA A100-SXM4-80GB, 81920 MiB",
            "@@OSD_SECTION@@PYTHON",
            "Python 3.11.8",
            "@@OSD_SECTION@@R",
            "R version 4.3.2 (2023-10-31)",
            "@@OSD_SECTION@@ENVS",
            "CONDA_EXE=/opt/miniforge3/bin/conda",
            "CONDA_ENV=base",
            "CONDA_ENV=scRNA",
            "@@OSD_SECTION@@END",
            "",
        ]
    )
    state = {"mode": "success"}
    commands = []

    def fake_run(cmd, **kwargs):
        commands.append(list(cmd))
        if state["mode"] == "success":
            return SimpleNamespace(
                returncode=0,
                stdout=probe_output,
                stderr="",
            )
        return SimpleNamespace(
            returncode=255,
            stdout="",
            stderr="Permission denied (publickey).",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    status, probed, _ = _json_request(
        app, "POST", "/compute/ssh-probe", {"alias": "lab-gpu"}
    )
    assert status == 200
    assert probed["ok"] is True
    assert probed["alias"] == "lab-gpu"
    assert probed["os"] == "Linux 6.8.0-45-generic x86_64"
    assert probed["cpus"] == 32
    assert probed["mem_mb"] == 65536
    assert probed["ram_gb"] == 64.0
    assert probed["gpu_count"] == 1
    assert probed["gpu_names"] == ["NVIDIA A100-SXM4-80GB"]
    assert probed["gpus"][0]["memory_mb"] == 81920
    assert probed["gpus"][0]["memory_gb"] == 80.0
    assert probed["python_version"] == "Python 3.11.8"
    assert probed["r_version"] == "R version 4.3.2 (2023-10-31)"
    assert probed["environments"] == ["base", "scRNA"]
    assert probed["conda_exe"] == "/opt/miniforge3/bin/conda"
    assert probed["has_gpu"] is True
    assert probed["has_r"] is True
    assert probed["has_conda"] is True
    assert commands and "BatchMode=yes" in commands[0]
    assert "StrictHostKeyChecking=accept-new" in commands[0]
    assert "lab-gpu" in commands[0]
    assert any("@@OSD_SECTION@@" in argument for argument in commands[0])

    state["mode"] = "auth-failure"
    status, failed, failed_raw = _json_request(
        app,
        "POST",
        "/compute/ssh-probe",
        {"alias": "lab-gpu", "password": ONE_TIME_PASSWORD},
    )
    assert status == 200
    assert failed["ok"] is False
    assert failed["alias"] == "lab-gpu"
    assert failed["error_code"] == "auth_failed"
    assert "Permission denied" in failed["error"]
    assert failed["cpus"] == 0
    assert failed["gpus"] == []
    assert failed["has_gpu"] is False
    assert ONE_TIME_PASSWORD not in failed_raw


# ---------------------------------------------------------------------------
# 5. Preview data health & anonymize
# ---------------------------------------------------------------------------


def test_preview_data_health_and_anonymize_routes(app):
    store = app.runner.store
    data_dir = app.runner.cfg.data_dir
    session_id = store.new_frame(kind="session", name="Preview PII Session")
    workspace = app.runner.active_workspace_for(session_id)
    workspace.mkdir(parents=True, exist_ok=True)

    prc_one = _prc_id("11010519800102001")
    prc_two = _prc_id("31010119750505002")
    raw_values = [
        "张测试",
        "李测试",
        prc_one,
        prc_two,
        "13900000000",
        "13800000000",
        "patient.test@example.com",
        "second.patient@example.com",
    ]
    csv_text = (
        "patient_name,prc_id,phone,email,diagnosis\n"
        f"张测试,{prc_one},13900000000,"
        "patient.test@example.com,hypertension\n"
        f"李测试,{prc_two},13800000000,"
        "second.patient@example.com,diabetes\n"
    )
    (workspace / "patients.csv").write_text(csv_text, encoding="utf-8")
    (workspace / "clean.tsv").write_text(
        "sample_id\tgene\tgroup\nS-001\tEGFR\tA\nS-002\tTP53\tB\n",
        encoding="utf-8",
    )
    (workspace / "matrix.h5ad").write_bytes(
        b"\x89HDF\r\n\x1a\n" + b"\x00" * 16
    )
    outside_secret = workspace.parent / "secret.csv"
    outside_secret.write_text("secret_id\nS-RAW-999\n", encoding="utf-8")

    status, pii_health, pii_raw = _json_request(
        app,
        "GET",
        f"/preview/data-health?session_id={session_id}&path=patients.csv",
    )
    assert status == 200
    assert pii_health["ok"] is True
    assert pii_health["kind"] == "table"
    assert pii_health["row_count"] == 2
    assert pii_health["col_count"] == 5
    pii = pii_health["pii"]
    assert pii["has_pii"] is True
    assert pii["risk_level"] == "high"
    findings = {finding["column"]: finding for finding in pii["findings"]}
    assert "patient_name" in findings["patient_name"]["categories"]
    assert "prc_national_id" in findings["prc_id"]["categories"]
    assert "phone" in findings["phone"]["categories"]
    assert "email" in findings["email"]["categories"]
    assert "diagnosis" not in findings
    for raw_value in raw_values:
        assert raw_value not in pii_raw

    status, clean_health, _ = _json_request(
        app,
        "GET",
        f"/preview/data-health?session_id={session_id}&path=clean.tsv",
    )
    assert status == 200
    assert clean_health["kind"] == "table"
    assert clean_health["encoding"] == "utf-8"
    assert clean_health["delimiter"] == "\t"
    assert clean_health["row_count"] == 2
    assert clean_health["col_count"] == 3
    assert clean_health["pii"]["has_pii"] is False
    assert clean_health["pii"]["risk_level"] == "none"
    assert clean_health["pii"]["findings"] == []

    status, matrix_health, _ = _json_request(
        app,
        "GET",
        f"/preview/data-health?session_id={session_id}&path=matrix.h5ad",
    )
    assert status == 200
    assert matrix_health["kind"] == "matrix"
    assert matrix_health["format"] == "h5ad"
    assert matrix_health["header_valid"] is True
    assert matrix_health["magic_ok"] is True
    assert matrix_health["warnings"] == []
    assert ".h5ad" in matrix_health["hint_en"]

    status, anonymized, anonymized_raw = _json_request(
        app,
        "POST",
        "/preview/anonymize",
        {"session_id": session_id, "path": "patients.csv"},
    )
    assert status == 200
    assert anonymized["ok"] is True
    assert anonymized["out_path"] == "patients_anonymized.csv"
    assert anonymized["anonymized_columns"] == [
        "patient_name",
        "prc_id",
        "phone",
        "email",
    ]
    assert anonymized["row_count"] == 2
    assert anonymized["unique_values_mapped"] == 8
    assert len(anonymized["mapping_sha256"]) == 64
    for raw_value in raw_values:
        assert raw_value not in anonymized_raw

    out_file = workspace / anonymized["out_path"]
    assert out_file.is_file()
    out_text = out_file.read_text(encoding="utf-8")
    for raw_value in raw_values:
        assert raw_value not in out_text
    assert "PAT_0001" in out_text
    assert "ID_0001" in out_text
    assert "TEL_0001" in out_text
    assert "EML_0001" in out_text
    assert "hypertension" in out_text
    assert "diabetes" in out_text

    mapping_path = (
        data_dir
        / "pii-mappings"
        / session_id
        / "patients_anonymized.csv.mapping.json"
    )
    assert mapping_path.is_file()
    assert not mapping_path.is_relative_to(workspace)
    assert not (workspace / mapping_path.name).exists()

    status, traversal_error, traversal_raw = _json_request(
        app,
        "POST",
        "/preview/anonymize",
        {"session_id": session_id, "path": "../secret.csv"},
    )
    assert status in (400, 403, 404)
    assert "S-RAW-999" not in traversal_raw
    assert "out_path" not in traversal_error

    status, out_traversal, out_traversal_raw = _json_request(
        app,
        "POST",
        "/preview/anonymize",
        {
            "session_id": session_id,
            "path": "patients.csv",
            "out_filename": "../escape.csv",
        },
    )
    assert status == 400
    assert "out_filename" in out_traversal["error"]
    assert not (workspace.parent / "escape.csv").exists()
    assert "S-RAW-999" not in out_traversal_raw

    status, preview_traversal, preview_traversal_raw = _json_request(
        app,
        "GET",
        f"/preview/data-health?session_id={session_id}&path=../secret.csv",
    )
    assert status == 400
    assert "S-RAW-999" not in preview_traversal_raw


# ---------------------------------------------------------------------------
# 6. Deliverable bundle export
# ---------------------------------------------------------------------------


def test_docs_export_deliverable_route_builds_bundle_manifest_and_zip(app):
    store = app.runner.store
    session_id = store.new_frame(kind="session", name="Deliverable Session")
    workspace = app.runner.active_workspace_for(session_id)
    workspace.mkdir(parents=True, exist_ok=True)

    _make_png(workspace / "figure.png", width=640, height=480, dpi=300)
    (workspace / "table.csv").write_text(
        "group,value\nA,1.5\nB,2.5\n", encoding="utf-8"
    )
    script = (
        "from scipy import stats\n"
        "result = stats.ttest_ind([1.0, 2.0], [3.0, 4.0])\n"
        "print(result)\n"
    )
    (workspace / "analysis.py").write_text(script, encoding="utf-8")
    store.log_cell(
        frame_id=session_id,
        root_frame_id=session_id,
        code=script,
        cell_index=1,
        result={"status": "completed", "stdout": ""},
    )

    status, exported, _ = _json_request(
        app,
        "POST",
        "/docs/export-deliverable",
        {
            "session_id": session_id,
            "title": "Synthetic v0.6 Deliverables",
            "table_csv_paths": ["table.csv"],
        },
    )
    assert status == 200
    assert exported["ok"] is True
    out_dir = Path(exported["out_dir"])
    zip_path = Path(exported["zip_path"])
    manifest_path = Path(exported["manifest_path"])
    assert out_dir.is_dir()
    assert (out_dir / "01_figures" / "figure.png").is_file()
    assert (out_dir / "02_tables" / "table.csv").is_file()
    table_docx = out_dir / "02_tables" / "table_three_line.docx"
    assert table_docx.is_file()
    methods_path = out_dir / "03_methods" / "STATISTICAL_METHODS_DRAFT.md"
    assert methods_path.is_file()
    methods_text = methods_path.read_text(encoding="utf-8")
    assert "scipy.stats" in methods_text
    assert "ttest_ind" in methods_text
    assert manifest_path.is_file()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["title"] == "Synthetic v0.6 Deliverables"
    assert manifest["methods_detected"]["packages"] == ["scipy.stats"]
    assert manifest["methods_detected"]["tests"] == ["ttest_ind"]
    rel_paths = {entry["rel_path"] for entry in manifest["files"]}
    assert {
        "01_figures/figure.png",
        "02_tables/table.csv",
        "02_tables/table_three_line.docx",
        "03_methods/STATISTICAL_METHODS_DRAFT.md",
    } == rel_paths
    assert any(
        "PNG has no vector sibling" in warning
        for warning in manifest["warnings"]
    )
    assert exported["file_count"] == len(manifest["files"])
    assert exported["artifact_id"]
    assert exported["version_id"]
    assert exported["download_url"].endswith("/" + exported["version_id"])

    with zipfile.ZipFile(table_docx) as docx_archive:
        assert "word/document.xml" in docx_archive.namelist()
        document_xml = docx_archive.read("word/document.xml").decode("utf-8")
        assert "group" in document_xml
        assert "1.5" in document_xml

    assert zip_path.is_file()
    with zipfile.ZipFile(zip_path) as archive:
        assert archive.testzip() is None
        names = set(archive.namelist())
        assert "MANIFEST.json" in names
        assert {
            "01_figures/figure.png",
            "02_tables/table_three_line.docx",
            "03_methods/STATISTICAL_METHODS_DRAFT.md",
        } <= names
        assert (
            archive.read("MANIFEST.json").decode("utf-8")
            == manifest_path.read_text(encoding="utf-8")
        )
