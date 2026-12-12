"""Tests for GUI SSH key generation, managed ~/.ssh/config updates, and host probing."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s.compute import registry
from openai4s.store import Store
from openscidesk.compute import routes as compute_routes
from openscidesk.compute import ssh_setup


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path / "data" / "openai4s.db")
    yield db
    db.close()


class _FakeHandler:
    def __init__(self, body: dict | None = None, *, admin: bool = True) -> None:
        self._payload = body or {}
        self.user = SimpleNamespace(is_admin=admin)
        self.team_role = "admin" if admin else "member"
        self.responses: list[tuple[int, dict]] = []

    def _body(self) -> dict:
        return dict(self._payload)

    def _json(self, payload: dict, status: int = 200) -> None:
        self.responses.append((status, payload))


def test_read_or_create_ssh_key_generates_and_protects_permissions(tmp_path):
    ssh_dir = tmp_path / ".ssh"
    initial = ssh_setup.read_or_create_ssh_key(ssh_dir, create=False)
    assert initial["has_key"] is False
    assert initial["public_key"] is None

    created = ssh_setup.read_or_create_ssh_key(ssh_dir, create=True)
    assert created["has_key"] is True
    assert created["public_key"].startswith("ssh-ed25519 ")
    assert created["fingerprint"].startswith("SHA256:")
    assert "authorized_keys" in created["install_command"]
    assert "BEGIN " not in json.dumps(created)

    priv_path = ssh_dir / "id_ed25519"
    pub_path = ssh_dir / "id_ed25519.pub"
    assert priv_path.is_file() and pub_path.is_file()
    if os.name == "posix":
        assert (ssh_dir.stat().st_mode & 0o777) == 0o700
        assert (priv_path.stat().st_mode & 0o777) == 0o600
        assert (pub_path.stat().st_mode & 0o777) == 0o644

    # Calling create=True again reuses the existing key cleanly without overwriting it.
    second = ssh_setup.read_or_create_ssh_key(ssh_dir, create=True)
    assert second["public_key"] == created["public_key"]


def test_upsert_and_remove_managed_ssh_host_preserves_manual_entries(tmp_path):
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir(mode=0o700)
    manual = ssh_dir / "config"
    manual.write_text(
        "Host manual-hpc\n  HostName manual.example\n  User manual_u\n  Port 2200\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="manual ~/.ssh/config"):
        ssh_setup.upsert_ssh_host(
            alias="Manual-HPC",
            hostname="203.0.113.10",
            user="alice",
            ssh_dir=ssh_dir,
        )

    added = ssh_setup.upsert_ssh_host(
        alias="lab-gpu",
        hostname="203.0.113.10",
        user="researcher",
        port=2222,
        proxy_jump="bastion.example",
        ssh_dir=ssh_dir,
    )
    assert added["alias"] == "lab-gpu"
    assert added["managed"] is True
    assert ssh_setup.managed_aliases(ssh_dir) == {"lab-gpu"}

    text = manual.read_text("utf-8")
    assert "Host manual-hpc" in text
    assert "# >>> OpenSciDesk managed: lab-gpu" in text
    assert "ProxyJump bastion.example" in text
    backup = ssh_dir / "config.openscidesk.bak"
    assert backup.read_text("utf-8").startswith("Host manual-hpc")
    assert "lab-gpu" not in backup.read_text("utf-8")
    if os.name == "posix":
        assert (manual.stat().st_mode & 0o777) == 0o600
        assert (backup.stat().st_mode & 0o777) == 0o600

    # Updating an existing managed host replaces its block cleanly without duplicating it.
    ssh_setup.upsert_ssh_host(
        alias="lab-gpu",
        hostname="203.0.113.11",
        user="researcher",
        port=22,
        ssh_dir=ssh_dir,
    )
    updated_text = manual.read_text("utf-8")
    assert updated_text.count("# >>> OpenSciDesk managed: lab-gpu") == 1
    assert "203.0.113.11" in updated_text
    assert "ProxyJump" not in updated_text

    # Manual entries cannot be removed through remove_managed_ssh_host.
    assert ssh_setup.remove_managed_ssh_host("manual-hpc", ssh_dir=ssh_dir) is False
    assert ssh_setup.remove_managed_ssh_host("lab-gpu", ssh_dir=ssh_dir) is True
    assert backup.read_text("utf-8") == updated_text
    final_text = manual.read_text("utf-8")
    assert "Host manual-hpc" in final_text
    assert "lab-gpu" not in final_text


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"alias": "-oProxyCommand=id", "hostname": "203.0.113.10", "user": "u"}, "alias"),
        ({"alias": "bad alias", "hostname": "203.0.113.10", "user": "u"}, "alias"),
        ({"alias": "ok", "hostname": "203.0.113.10\nBad", "user": "u"}, "hostname"),
        ({"alias": "ok", "hostname": "203.0.113.10", "user": "alice bob"}, "user"),
        ({"alias": "ok", "hostname": "203.0.113.10", "user": "u", "port": 70000}, "port"),
        ({"alias": "ok", "hostname": "203.0.113.10", "user": "u", "port": True}, "port"),
        ({"alias": "ok", "hostname": "203.0.113.10", "user": "u", "proxy_jump": "-flag"}, "proxy_jump"),
        ({"alias": "ok", "hostname": "203.0.113.10", "user": "u", "identity_file": "key\nEvil"}, "identity_file"),
    ],
)
def test_upsert_rejects_unsafe_ssh_fields(tmp_path, kwargs, field):
    with pytest.raises(ValueError):
        ssh_setup.upsert_ssh_host(**kwargs, ssh_dir=tmp_path / ".ssh")


def test_test_ssh_host_records_cpu_and_gpu_specs_and_classifies_errors(monkeypatch, tmp_path, store):
    ssh_dir = tmp_path / ".ssh"
    data_dir = tmp_path / "data"
    ssh_setup.upsert_ssh_host(
        alias="cpu-node",
        hostname="cpu.example",
        user="alice",
        ssh_dir=ssh_dir,
    )
    ssh_setup.upsert_ssh_host(
        alias="gpu-node",
        hostname="gpu.example",
        user="alice",
        ssh_dir=ssh_dir,
    )

    monkeypatch.setattr(ssh_setup.shutil, "which", lambda name: "/usr/bin/ssh" if name == "ssh" else None)

    def fake_run_cpu(cmd, **_kwargs):
        assert "-F" in cmd and "BatchMode=yes" in cmd
        return SimpleNamespace(
            returncode=0,
            stdout="OSD_OK\nOS=Linux 6.8 x86_64\nCPUS=32\nMEM_MB=65536\nENV=base\nENV=scrna\n",
            stderr="",
        )

    monkeypatch.setattr(ssh_setup.subprocess, "run", fake_run_cpu)
    res_cpu = ssh_setup.test_ssh_host("cpu-node", ssh_dir=ssh_dir, data_dir=data_dir, store=store)
    assert res_cpu["ok"] is True
    assert res_cpu["cpus"] == 32
    assert res_cpu["mem_mb"] == 65536
    assert res_cpu["gpu_count"] == 0
    assert res_cpu["gpus"] is None
    assert res_cpu["environments"] == ["base", "scrna"]

    reg_cpu = registry.get_host("cpu-node", data_dir)
    assert reg_cpu is not None and reg_cpu.get("gpu_count", 0) == 0
    book_cpu = compute_routes.compute_details(store, "ssh:cpu-node")
    assert "cpus: 32" in book_cpu["memory_md"]
    assert "mem_mb: 65536" in book_cpu["memory_md"]
    assert book_cpu["environments"] == ["base", "scrna"]

    def fake_run_gpu(cmd, **_kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout="OSD_OK\nOS=Linux 6.8 x86_64\nCPUS=64\nMEM_MB=262144\nGPU=NVIDIA A100\nGPU=NVIDIA A100\n",
            stderr="",
        )

    monkeypatch.setattr(ssh_setup.subprocess, "run", fake_run_gpu)
    res_gpu = ssh_setup.test_ssh_host("gpu-node", ssh_dir=ssh_dir, data_dir=data_dir, store=store)
    assert res_gpu["ok"] is True
    assert res_gpu["gpu_count"] == 2
    assert res_gpu["gpus"] == "2× NVIDIA A100"

    monkeypatch.setattr(
        ssh_setup.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(
            returncode=255,
            stdout="",
            stderr="alice@cpu.example: Permission denied (publickey).",
        ),
    )
    res_auth = ssh_setup.test_ssh_host("cpu-node", ssh_dir=ssh_dir, data_dir=data_dir, store=store)
    assert res_auth["ok"] is False
    assert res_auth["error_code"] == "auth_failed"
    assert "Test Connection" in res_auth["hint_en"]

    def raise_timeout(*_a, **_kw):
        raise subprocess.TimeoutExpired(cmd="ssh", timeout=15)

    monkeypatch.setattr(ssh_setup.subprocess, "run", raise_timeout)
    res_to = ssh_setup.test_ssh_host("cpu-node", ssh_dir=ssh_dir, data_dir=data_dir, store=store)
    assert res_to["ok"] is False
    assert res_to["error_code"] == "timeout"


def test_probe_remote_gpu_treats_cpu_server_as_reachable(monkeypatch):
    from openai4s.server import gateway

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    res = gateway._probe_remote_gpu("cpu-node")
    assert res == {"reachable": True, "gpu_count": 0, "gpus": None}


def test_compute_routes_ssh_key_upsert_test_and_delete(monkeypatch, tmp_path, store):
    ssh_dir = tmp_path / ".ssh"
    data_dir = tmp_path / "data"
    monkeypatch.setattr(ssh_setup, "ssh_dir_path", lambda override=None: Path(override) if override else ssh_dir)
    monkeypatch.setattr(
        compute_routes,
        "discover_ssh_hosts",
        lambda cfg=None: compute_routes.discover_ssh_hosts.__wrapped__(ssh_dir / "config")
        if hasattr(compute_routes.discover_ssh_hosts, "__wrapped__")
        else ssh_setup.discover_ssh_hosts(ssh_dir / "config"),
    )
    monkeypatch.setattr(
        ssh_setup,
        "test_ssh_host",
        lambda alias, **_kw: {
            "ok": True,
            "alias": alias,
            "cpus": 16,
            "mem_mb": 32768,
            "gpus": None,
            "gpu_count": 0,
            "environments": [],
        },
    )
    # Re-bind imported test_ssh_host inside compute_routes
    monkeypatch.setattr(compute_routes, "test_ssh_host", ssh_setup.test_ssh_host)
    monkeypatch.setattr(
        compute_routes.team_policy,
        "may_change_instance_config",
        lambda _handler: True,
    )

    cfg = SimpleNamespace(data_dir=str(data_dir))
    runner = SimpleNamespace()

    h1 = _FakeHandler()
    assert compute_routes.handle(h1, "POST", "/ssh-key", {}, cfg, store, runner) is True
    assert h1.responses[0][0] == 200
    assert h1.responses[0][1]["has_key"] is True

    h2 = _FakeHandler(
        {
            "alias": "school-srv",
            "hostname": "203.0.113.50",
            "user": "student",
            "port": 2202,
            "test": True,
        }
    )
    assert compute_routes.handle(h2, "POST", "/ssh-hosts", {}, cfg, store, runner) is True
    assert h2.responses[0][0] == 200
    payload2 = h2.responses[0][1]
    assert payload2["host"]["alias"] == "school-srv"
    assert payload2["test"]["ok"] is True
    assert any(row["alias"] == "school-srv" and row["managed"] is True for row in payload2["hosts"])

    h3 = _FakeHandler({"alias": "school-srv"})
    assert compute_routes.handle(h3, "POST", "/ssh-hosts/test", {}, cfg, store, runner) is True
    assert h3.responses[0][0] == 200 and h3.responses[0][1]["ok"] is True

    h4 = _FakeHandler()
    assert compute_routes.handle(h4, "DELETE", "/ssh-hosts", {"alias": ["school-srv"]}, cfg, store, runner) is True
    assert h4.responses[0][0] == 200
    assert h4.responses[0][1]["removed_config"] is True
    assert not any(row["alias"] == "school-srv" for row in h4.responses[0][1]["hosts"])
