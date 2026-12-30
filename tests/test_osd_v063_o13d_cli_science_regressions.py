"""Regression tests for OpenSciDesk v0.6.3 Branch 7D (O13d CLI & Science)."""

from __future__ import annotations

import http.client
import importlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s.host import remote_capabilities, science, stage10_science

cli_main = importlib.import_module("openai4s.cli.main")


def _cfg(tmp_path: Path, **extra):
    data = {
        "data_dir": tmp_path,
        "logs_dir": tmp_path / "logs",
        "pidfile": tmp_path / "openai4s.pid",
        "statefile": tmp_path / "daemon.json",
        "host": "127.0.0.1",
        "port": 8760,
        "ensure_dirs": lambda: (tmp_path / "logs").mkdir(parents=True, exist_ok=True),
    }
    data.update(extra)
    return SimpleNamespace(**data)


# --------------------------------------------------------------------------- #
#  O13d P1-1: flock singleton lock, atomic pidfile, guarded stop cleanup
# --------------------------------------------------------------------------- #


@pytest.mark.skipif(os.name != "posix", reason="flock is POSIX")
def test_o13d_p1_1_flock_admits_exactly_one_concurrent_owner(tmp_path):
    """Multiple processes racing on a stale pidfile yield exactly one winner."""
    pidfile = tmp_path / "openai4s.pid"
    statefile = tmp_path / "daemon.json"
    pidfile.write_text("99999999", "utf-8")
    statefile.write_text(
        json.dumps({"pid": 99999999, "pid_start": "dead"}), "utf-8"
    )
    repo_root = str(Path(__file__).resolve().parents[1])
    code = (
        "import importlib, sys, time\n"
        "from pathlib import Path\n"
        "from types import SimpleNamespace\n"
        "m = importlib.import_module('openai4s.cli.main')\n"
        f"root = Path({str(tmp_path)!r})\n"
        "cfg = SimpleNamespace(pidfile=root/'openai4s.pid', statefile=root/'daemon.json', host='127.0.0.1', port=8760)\n"
        "won = m._acquire_singleton(cfg)\n"
        "print('WON' if won else 'LOST', flush=True)\n"
        "if won:\n"
        "    time.sleep(0.4)\n"
        "    m._clear_state(cfg, only_if_owned_by=__import__('os').getpid())\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = repo_root
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        for _ in range(6)
    ]
    outputs = []
    for proc in procs:
        out, err = proc.communicate(timeout=10)
        assert proc.returncode == 0, err
        outputs.append(out.strip())

    assert outputs.count("WON") == 1, outputs
    assert outputs.count("LOST") == 5, outputs
    # Lock file is never unlinked.
    assert (tmp_path / "openai4s.lock").exists()


def test_o13d_p1_1_clear_state_spares_replaced_generation(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.pidfile.write_text("1234", "utf-8")
    cfg.statefile.write_text(
        json.dumps({"pid": 1234, "pid_start": "gen-2"}), "utf-8"
    )
    cli_main._clear_state(cfg, only_if_owned_by=1234, expected_start="gen-1")
    assert cfg.pidfile.exists() and cfg.statefile.exists()

    # Empty pidfile during concurrent boot must not wipe statefile either.
    cfg.pidfile.write_text("", "utf-8")
    cli_main._clear_state(cfg, only_if_owned_by=1234, expected_start="gen-2")
    assert cfg.pidfile.exists() and cfg.statefile.exists()

    # Matching pid + start token clears cleanly.
    cfg.pidfile.write_text("1234", "utf-8")
    cli_main._clear_state(cfg, only_if_owned_by=1234, expected_start="gen-2")
    assert not cfg.pidfile.exists() and not cfg.statefile.exists()


def test_o13d_p3_14_own_pid_without_sidecar_is_stale(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.pidfile.write_text(str(os.getpid()), "utf-8")
    # No sidecar written -> orphan pidfile from earlier container boot.
    try:
        assert cli_main._acquire_singleton(cfg) is True
        assert cli_main._recorded_identity(cfg)[0] == os.getpid()
    finally:
        cli_main._clear_state(cfg, only_if_owned_by=os.getpid())


# --------------------------------------------------------------------------- #
#  O13d P1-2 & P3-11: EPERM treated as alive; invalid PIDs rejected
# --------------------------------------------------------------------------- #


def test_o13d_p1_2_permission_error_is_alive_and_stop_keeps_state(
    tmp_path, monkeypatch, capsys
):
    cfg = _cfg(tmp_path)
    cfg.pidfile.write_text("4242", "utf-8")
    cfg.statefile.write_text(json.dumps({"pid": 4242}), "utf-8")

    def fake_kill(pid, sig):
        raise PermissionError("operation not permitted")

    monkeypatch.setattr(cli_main.os, "kill", fake_kill)
    monkeypatch.setattr(cli_main, "_is_zombie", lambda _pid: False)
    monkeypatch.setattr(cli_main, "get_config", lambda: cfg)

    assert cli_main._pid_alive(4242) is True
    rc = cli_main.cmd_stop(SimpleNamespace(timeout=1.0, force=False))
    assert rc == 2
    assert cfg.pidfile.exists()
    assert "permission denied" in capsys.readouterr().err


@pytest.mark.parametrize("raw_pid", ["0", "-1", "-42", str(2**31), str(10**20)])
def test_o13d_p3_11_invalid_pids_rejected_without_signalling(tmp_path, raw_pid):
    cfg = _cfg(tmp_path)
    cfg.pidfile.write_text(raw_pid, "utf-8")
    assert cli_main._read_pid(cfg) is None
    assert cli_main._pid_alive(int(raw_pid)) is False


# --------------------------------------------------------------------------- #
#  O13d P2-1: Subsequent SIGTERMs ignored during cmd_serve teardown
# --------------------------------------------------------------------------- #


def test_o13d_p2_1_second_sigterm_ignored_during_serve_teardown(monkeypatch):
    ignored = []
    real_signal = signal.signal

    def fake_signal(sig, handler):
        if sig == signal.SIGTERM and handler == signal.SIG_IGN:
            ignored.append(True)
        return real_signal(sig, signal.SIG_DFL)

    monkeypatch.setattr(cli_main.signal, "signal", fake_signal)
    cli_main._SERVE_SIG_GUARD["active"] = True
    cli_main._SERVE_SIG_GUARD["triggered"] = False
    try:
        with pytest.raises(KeyboardInterrupt):
            cli_main._sigterm_to_keyboard_interrupt(signal.SIGTERM, None)
        assert ignored == [True]
        # Second delivery during active teardown returns instead of raising.
        assert cli_main._sigterm_to_keyboard_interrupt(signal.SIGTERM, None) is None
    finally:
        cli_main._SERVE_SIG_GUARD["active"] = False
        cli_main._SERVE_SIG_GUARD["triggered"] = False


# --------------------------------------------------------------------------- #
#  O13d P2-2 & P3-14: HTTPException handling and status --json when stopped
# --------------------------------------------------------------------------- #


def test_o13d_p2_2_status_handles_http_exception_and_stopped_json(
    tmp_path, monkeypatch, capsys
):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(cli_main, "get_config", lambda: cfg)

    # Not running with --json emits JSON instead of plain text.
    assert cli_main.cmd_status(SimpleNamespace(json=True)) == 1
    out = capsys.readouterr().out
    assert json.loads(out)["running"] is False

    cfg.pidfile.write_text("5555", "utf-8")
    monkeypatch.setattr(cli_main, "_daemon_alive", lambda _c, _p: True)

    def broken_open(*_a, **_kw):
        raise http.client.RemoteDisconnected("closed")

    monkeypatch.setattr(cli_main, "_open_daemon", broken_open)
    assert cli_main.cmd_status(SimpleNamespace(json=False)) == 2
    assert "unreachable" in capsys.readouterr().out


def test_o13d_p2_2_share_catches_http_exception_and_latest_401(
    tmp_path, monkeypatch, capsys
):
    cfg = _cfg(tmp_path)
    cfg.pidfile.write_text("5555", "utf-8")
    monkeypatch.setattr(cli_main, "get_config", lambda: cfg)
    monkeypatch.setattr(cli_main, "_daemon_alive", lambda _c, _p: True)

    monkeypatch.setattr(
        cli_main,
        "_daemon_request",
        lambda *_a, **_kw: (_ for _ in ()).throw(http.client.BadStatusLine("bad")),
    )
    rc = cli_main.cmd_share(SimpleNamespace(share_action="list", json=False))
    assert rc == 1
    assert "could not reach daemon" in capsys.readouterr().err

    monkeypatch.setattr(
        cli_main,
        "_daemon_request",
        lambda *_a, **_kw: (401, {"error": "unauthorized"}),
    )
    rc = cli_main.cmd_share(
        SimpleNamespace(
            share_action="create",
            session="latest",
            title=None,
            expires=None,
            json=False,
        )
    )
    assert rc == 2
    err = capsys.readouterr().err
    assert "unauthorized" in err
    assert "no sessions found" not in err


# --------------------------------------------------------------------------- #
#  O13d P2-3, P2-4, P2-5: detached serve nonce, absolute paths, cleanup
# --------------------------------------------------------------------------- #


@pytest.mark.skipif(os.name != "posix", reason="detached serve is POSIX")
def test_o13d_p2_3_p2_4_p2_5_detached_nonce_paths_and_cleanup(tmp_path, monkeypatch):
    rel_data = tmp_path / "reldata"
    rel_data.mkdir()
    cfg = _cfg(rel_data)
    captured: dict = {}

    class Process:
        pid = 4321

        @staticmethod
        def poll():
            return None

        @staticmethod
        def terminate():
            captured["terminated"] = True

        @staticmethod
        def wait(timeout):
            return 0

    def fake_popen(cmd, **kwargs):
        captured["env"] = kwargs["env"]
        cfg.pidfile.write_text("4321", "utf-8")
        return Process()

    monkeypatch.setattr(cli_main.subprocess, "Popen", fake_popen)
    # Return a healthy payload with the WRONG nonce -> must not accept.
    monkeypatch.setattr(
        cli_main,
        "_health_response",
        lambda _cfg: {"status": "ok", "nonce": "other-daemon"},
    )
    ticks = iter((0.0, 0.0, 61.0))
    monkeypatch.setattr(cli_main.time, "monotonic", lambda: next(ticks))

    rc = cli_main._cmd_serve_detached(SimpleNamespace(no_open=True), cfg)
    assert rc == 1
    assert captured.get("terminated") is True
    env = captured["env"]
    assert env["OPENSCIDESK_LAUNCH_NONCE"]
    assert Path(env["OPENAI4S_DATA_DIR"]).is_absolute()
    assert str(Path(cli_main.__file__).resolve().parents[2]) in env["PYTHONPATH"].split(
        os.pathsep
    )

    # Unexpected exception in wait loop still cleans up the child.
    captured.clear()
    monkeypatch.setattr(
        cli_main,
        "_health_response",
        lambda _cfg: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    ticks2 = iter((0.0, 0.0))
    monkeypatch.setattr(cli_main.time, "monotonic", lambda: next(ticks2))
    with pytest.raises(RuntimeError, match="boom"):
        cli_main._cmd_serve_detached(SimpleNamespace(no_open=True), cfg)
    assert captured.get("terminated") is True


def test_o13d_p2_5_health_ready_handles_bad_status_line(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(
        cli_main,
        "_open_daemon",
        lambda *_a, **_kw: (_ for _ in ()).throw(http.client.BadStatusLine("junk")),
    )
    assert cli_main._health_ready(cfg) is False


# --------------------------------------------------------------------------- #
#  O13d P2-6 & P2-7 & P3-14: duration, cluster errors, env plan/apply
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("raw", ["0", "0s", "0m", "0.5s", "-5m", "infd", "nand"])
def test_o13d_p2_6_parse_duration_rejects_zero_subsecond_and_nonfinite(raw):
    with pytest.raises(SystemExit) as exc:
        cli_main._parse_duration(raw)
    assert exc.value.code == 2


def test_o13d_p2_7_cluster_surfaces_http_error(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    cfg.pidfile.write_text("5555", "utf-8")
    monkeypatch.setattr(cli_main, "get_config", lambda: cfg)
    monkeypatch.setattr(cli_main, "_daemon_alive", lambda _c, _p: True)
    monkeypatch.setattr(
        cli_main,
        "_daemon_request",
        lambda *_a, **_kw: (401, {"error": "auth required"}),
    )

    rc = cli_main.cmd_cluster(SimpleNamespace(cluster_action="list", json=False))
    assert rc == 2
    out, err = capsys.readouterr()
    assert "no jobs" not in out
    assert "auth required" in err


def test_o13d_p3_14_env_plan_and_apply_handle_unknown_name(
    tmp_path, monkeypatch, capsys
):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(cli_main, "get_config", lambda: cfg)
    monkeypatch.setattr(cli_main, "_find_conda_tool", lambda: "conda")

    class FakeStore:
        def plan(self, name, *_a, **_kw):
            if name == "bad":
                raise ValueError("unknown environment 'bad'")
            return SimpleNamespace(
                name=name,
                action="noop",
                reason="ok",
                changes=False,
                public=lambda: {"name": name, "action": "noop"},
            )

        def apply(self, plan, *_a, **_kw):
            return SimpleNamespace(
                ok=True, detail="ok", generation=None, stderr_tail="", previous=None
            )

    monkeypatch.setattr(cli_main, "_env_store", lambda _cfg: FakeStore())

    rc_plan = cli_main.cmd_env_plan(
        SimpleNamespace(names=["bad", "python"], repair=False, json=False)
    )
    assert rc_plan == 1
    out, err = capsys.readouterr()
    assert "unknown environment 'bad'" in err
    assert "[python] noop" in out

    rc_apply = cli_main.cmd_env_apply(
        SimpleNamespace(names=["bad", "python"], repair=False, dry_run=True)
    )
    assert rc_apply == 1
    out, err = capsys.readouterr()
    assert "unknown environment 'bad'" in err
    assert "[python] up to date" in out


# --------------------------------------------------------------------------- #
#  O13d P2-8, P2-11, P3-1..P3-4, P3-6, P3-10: Science & Remote connectors
# --------------------------------------------------------------------------- #


def test_o13d_p2_8_ncbi_error_redacts_api_key(monkeypatch):
    sentinel = "placeholder_value_987654"
    monkeypatch.setenv("NCBI_API_KEY", sentinel)

    def failing_fetch(url, fmt, timeout, max_chars):
        raise RuntimeError(f"GET {url} failed with HTTP 500")

    svc = science.ScienceConnectorService(fetch=failing_fetch, stage10=True)
    with pytest.raises(science.ScienceConnectorError) as exc_info:
        svc.search("pubmed", "TP53", limit=1)

    assert sentinel not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert "[REDACTED]" in str(exc_info.value)


def test_o13d_p2_11_string_shares_limit_across_proteins_with_truncated_flag():
    rows = [
        {
            "stringId_A": "9606.A",
            "stringId_B": f"9606.PA{i}",
            "preferredName_A": "TP53",
            "preferredName_B": f"A{i}",
            "score": 0.9,
        }
        for i in range(4)
    ] + [
        {
            "stringId_A": "9606.B",
            "stringId_B": f"9606.PB{i}",
            "preferredName_A": "MDM2",
            "preferredName_B": f"B{i}",
            "score": 0.8,
        }
        for i in range(4)
    ]
    svc = science.ScienceConnectorService(fetch=lambda *_a: json.dumps(rows))
    res = svc.search("string", "TP53\nMDM2", limit=4)
    sources = [item["attributes"]["source_protein"] for item in res["results"]]
    assert sources == ["TP53", "MDM2", "TP53", "MDM2"]
    assert res["truncated"] is True


def test_o13d_p3_1_and_p3_2_clinvar_genes_and_skip_error_rows():
    def fake_fetch(url, *_a):
        if "esearch" in url:
            return json.dumps({"esearchresult": {"count": "2", "idlist": ["1", "2"]}})
        return json.dumps(
            {
                "result": {
                    "uids": ["1", "2"],
                    "1": {"error": "cannot get document summary"},
                    "2": {
                        "uid": "2",
                        "accession": "VCV000002",
                        "title": "BRCA1 variant",
                        "genes": [{"symbol": "BRCA1"}, {"symbol": "TP53"}],
                    },
                }
            }
        )

    svc = science.ScienceConnectorService(fetch=fake_fetch, stage10=True)
    res = svc.search("clinvar", "BRCA1", limit=2)
    assert res["count"] == 1
    assert res["results"][0]["id"] == "VCV000002"
    assert res["results"][0]["attributes"]["gene"] == "BRCA1, TP53"


def test_o13d_p3_3_arxiv_error_entry_raises():
    error_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>http://arxiv.org/api/errors#incorrect_id_format</id>
        <title>Error</title>
        <summary>incorrect id format for bad_id</summary>
      </entry>
    </feed>"""
    svc = science.ScienceConnectorService(fetch=lambda *_a: error_xml)
    with pytest.raises(science.ScienceConnectorError, match="incorrect id format"):
        svc.search("arxiv", "bad_id")


def test_o13d_p3_4_rate_limit_check_trusts_http_status_over_url_text():
    class FakeHttpErr(Exception):
        def __init__(self, code: int, msg: str):
            super().__init__(msg)
            self.code = code

    assert (
        stage10_science._is_rate_limit_error(
            FakeHttpErr(404, "404 Not Found: /items/429")
        )
        is False
    )
    assert (
        stage10_science._is_rate_limit_error(
            FakeHttpErr(429, "Too Many Requests")
        )
        is True
    )
    assert (
        stage10_science._is_rate_limit_error(RuntimeError("HTTP 503 unavailable"))
        is True
    )


def test_o13d_p3_6_pubchem_404_returns_empty_results():
    class NotFound(Exception):
        code = 404

    def fake_fetch(*_a):
        raise NotFound("404 Not Found")

    svc = science.ScienceConnectorService(fetch=fake_fetch)
    res = svc.search("pubchem", "definitely-not-a-compound-xyz")
    assert res["count"] == 0
    assert res["results"] == []


def test_o13d_p3_10_remote_capability_handles_non_utf8_stderr():
    class FakeRegistry:
        hosts = {"gpu-a": {"capabilities": {}}}

        def get_host(self, alias):
            return self.hosts.get(alias)

        def set_capability(self, *_a):
            raise AssertionError("must not register on failure")

    def raising_runner(*_a, **_kw):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    svc = remote_capabilities.RemoteCapabilityService(
        registry_factory=lambda: FakeRegistry(),
        run_command=raising_runner,
    )
    res = svc.register({"alias": "gpu-a", "capability": "fold", "script": "/srv/f.sh"})
    assert "not valid UTF-8" in res["error"]
