"""The ChatGPT plan status must answer while a token refresh is on the network."""

from __future__ import annotations

import os
import stat
import threading
import time
import uuid

import pytest

pytest.importorskip("fcntl")

from openscidesk import chatgpt_plan_auth as auth  # noqa: E402

ACCOUNT = "account-0123456789ab"


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    """A saved account whose access token has to be refreshed."""
    monkeypatch.setattr(auth, "_require_owner_installation", lambda: None)
    monkeypatch.setattr(auth, "_jwt", lambda: None)
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    with auth._locked(data, create=True) as root:
        host = auth._host(root, create=True)
        auth._write(root / "host.json", {**host, "active": ACCOUNT})
        auth._write(auth._record_path(root, ACCOUNT), _record(host["host_id"], 0))
    return data


def _record(host_id: str, expires_at: float) -> dict:
    return {
        "version": 1,
        "host_id": host_id,
        "issuer": auth.ISSUER,
        "client_id": "oaiapp_test",
        "subject": "user",
        "email": "",
        "id_token": "",
        "access_token": "made-up",
        "refresh_token": "made-up",
        "scopes": [auth._DIRECT_SCOPE],
        "expires_at": expires_at,
        "refresh_after": 0,
        "refresh_expires_at": time.time() + 3600,
    }


def test_status_does_not_wait_for_a_refresh(data_dir, monkeypatch) -> None:
    refreshing, network = threading.Event(), threading.Event()

    def slow_refresh(root, account, record):
        refreshing.set()
        network.wait(10)
        return {**record, "expires_at": time.time() + 3600}

    monkeypatch.setattr(auth, "_refresh", slow_refresh)
    tokens: list[str] = []
    refresh = threading.Thread(
        target=lambda: tokens.append(auth.plan_access_token(data_dir))
    )
    refresh.start()
    assert refreshing.wait(10)
    try:
        answers: list[dict] = []
        status = threading.Thread(
            target=lambda: answers.append(auth.plan_status(data_dir)), daemon=True
        )
        status.start()
        status.join(3)
        assert answers, "the status waits for the network"
        assert (answers[0]["status"], answers[0]["account_id"]) == ("connected", ACCOUNT)
    finally:
        network.set()
        refresh.join(10)
    assert tokens == ["made-up"]


def test_status_is_right_while_records_are_replaced(data_dir) -> None:
    stop = threading.Event()

    def rewrite() -> None:
        while not stop.is_set():
            with auth._locked(data_dir) as root:
                host = auth._host(root)
                auth._write(root / "host.json", host)
                auth._write(
                    auth._record_path(root, ACCOUNT), _record(host["host_id"], 0)
                )

    writer = threading.Thread(target=rewrite)
    writer.start()
    try:
        seen = {auth.plan_status(data_dir)["status"] for _ in range(400)}
    finally:
        stop.set()
        writer.join(10)
    assert seen == {"connected"}


def test_a_file_replaced_while_it_is_opened_is_opened_again(data_dir, monkeypatch):
    path = data_dir / auth._DIRECTORY / "host.json"
    real, calls = os.fstat, []

    def replaced_once(fd):
        info = real(fd)
        if not calls and stat.S_ISREG(info.st_mode):
            calls.append(fd)
            copy = path.with_name(uuid.uuid4().hex)
            copy.write_bytes(path.read_bytes())
            copy.chmod(0o600)
            os.replace(copy, path)
            return real(fd)
        return info

    monkeypatch.setattr(auth.os, "fstat", replaced_once)
    assert auth._read(path)["active"] == ACCOUNT
    assert calls


def test_the_ownership_checks_still_apply(data_dir) -> None:
    (data_dir / auth._DIRECTORY / f"{ACCOUNT}.key").chmod(0o644)
    assert auth.plan_status(data_dir)["status"] == "unavailable"
