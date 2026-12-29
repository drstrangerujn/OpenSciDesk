"""Settings > Remote GPU asks its hosts at the same time and sees every alias.

Each unreachable host takes up to 12 seconds. They were asked one after
another, so five switched-off hosts kept the page waiting for a minute. Host
lines written with a tab or an equals sign were not offered at all.
"""

from __future__ import annotations

import threading

import pytest

from openai4s.compute import registry
from openai4s.server import gateway


@pytest.fixture()
def hosts(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "_REMOTE_COMPUTE_CACHE", {})
    monkeypatch.setattr(registry.Path, "home", classmethod(lambda cls: tmp_path))
    for number in range(5):
        registry.add_host(f"gpu{number}", label=f"GPU {number}", data_dir=tmp_path)
    return tmp_path


def test_hosts_are_asked_side_by_side(hosts, monkeypatch):
    # Opens only when all five probes are running at once.
    together = threading.Barrier(5)
    asked = []

    def probe(alias):
        asked.append(alias)
        together.wait(timeout=5)
        return {"reachable": alias == "gpu3", "gpu_count": 2, "gpus": "2x A100"}

    monkeypatch.setattr(gateway, "_probe_remote_gpu", probe)
    info = gateway._remote_compute_info(hosts)

    assert [h["alias"] for h in info["hosts"]] == [f"gpu{n}" for n in range(5)]
    assert [h["alias"] for h in info["hosts"] if h["reachable"]] == ["gpu3"]
    assert info["hosts"][3]["gpus"] == "2x A100"
    gateway._remote_compute_info(hosts)
    assert len(asked) == 5, "answers are kept for a minute"


def test_no_hosts(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "_REMOTE_COMPUTE_CACHE", {})
    assert gateway._remote_compute_info(tmp_path)["hosts"] == []


def test_every_way_of_writing_a_host_line(hosts):
    (hosts / ".ssh").mkdir()
    (hosts / ".ssh" / "config").write_text(
        "Host plain second\n"
        "Host\ttabbed\n"
        "Host=equals\n"
        "  host = spaced\n"
        'Host "quoted"\n'
        "Host * !never gpu-? *.lab\n"
        "HostName 10.0.0.1\n"
        "# Host commented\n"
    )
    expected = ["plain", "second", "tabbed", "equals", "spaced", "quoted"]
    assert registry.ssh_config_aliases() == expected
    assert gateway._ssh_config_aliases() == expected
    assert registry.is_known_alias("tabbed", hosts)
