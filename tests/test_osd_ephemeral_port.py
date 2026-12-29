"""Asking the system for any free port is not binding a privileged one."""

from __future__ import annotations

import pytest

from openai4s.security.classifier import _static_scan


@pytest.mark.parametrize(
    "code",
    [
        "s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]",
        "s.bind(('', 1024))",
        "s.bind(('', 8080))",
        "score = CARP(x)",
        "table = usrp(df)",
    ],
)
def test_ordinary_code_is_not_refused(code) -> None:
    assert _static_scan(code) is None


@pytest.mark.parametrize(
    "code",
    [
        "s.bind(('', 1))",
        "s.bind(('0.0.0.0', 80))",
        "s.bind(('', 443))",
        "s.bind(('', 1023))",
        "send(ARP(op=2))",
        "x = srp(packet)",
        "s = socket.socket(socket.AF_INET, socket.SOCK_RAW)",
    ],
)
def test_privileged_ports_and_raw_packets_are_refused(code) -> None:
    assert _static_scan(code) is not None
