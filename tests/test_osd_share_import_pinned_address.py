"""The download connects to the address that was checked, not to a later answer
of the same name server (DNS rebinding)."""

from __future__ import annotations

import socket

import pytest

from openai4s.share import fetch

PUBLIC, INSIDE = "93.184.216.34", "10.0.0.5"


@pytest.fixture()
def network(monkeypatch):
    """A name server with scripted answers, and a log of connection attempts."""

    class Network:
        answers: list[str] = []
        dialled: list[str] = []

    def getaddrinfo(host, port, *args, **kwargs):
        answer = Network.answers.pop(0) if len(Network.answers) > 1 else None
        address = answer or Network.answers[0]
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (address, port or 0))]

    def create_connection(address, *args, **kwargs):
        try:  # a name is looked up again, as the real function does
            socket.inet_aton(address[0])
        except OSError:
            Network.dialled.append(getaddrinfo(*address)[0][4][0])
        else:
            Network.dialled.append(address[0])
        raise ConnectionRefusedError("no network in tests")

    Network.dialled = []
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    return Network


def test_a_name_that_changes_after_the_check_does_not_reach_inside(network):
    network.answers = [PUBLIC, INSIDE]
    with pytest.raises(fetch.BundleFetchError):
        fetch.fetch_bundle("https://share.example/bundle")
    assert INSIDE not in network.dialled


def test_a_public_name_is_dialled(network):
    network.answers = [PUBLIC]
    with pytest.raises(fetch.BundleFetchError, match="no network in tests"):
        fetch.fetch_bundle("https://share.example/bundle")
    assert network.dialled == [PUBLIC]


@pytest.mark.parametrize("address", [INSIDE, "::ffff:127.0.0.1", "169.254.169.254"])
def test_a_private_address_is_not_dialled(network, address):
    network.answers = [address]
    with pytest.raises(fetch.BundleFetchError, match="private address"):
        fetch.fetch_bundle("https://share.example/bundle")
    assert network.dialled == []


def test_a_proxy_is_dialled_as_configured(network, monkeypatch):
    network.answers = [PUBLIC]
    monkeypatch.setenv("https_proxy", "http://10.0.0.9:3128")
    monkeypatch.setenv("no_proxy", "")
    with pytest.raises(fetch.BundleFetchError, match="no network in tests"):
        fetch.fetch_bundle("https://share.example/bundle")
    assert network.dialled == ["10.0.0.9"]
