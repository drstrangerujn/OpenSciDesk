"""Team mode: the v0.6.0 routes must not cross member or operator boundaries."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from openscidesk import router, usage_stats

OWNERS = {"alice-session": "alice", "bob-session": "bob"}


class _Team:
    def session_visible_to(self, session_id: str, user: dict) -> bool:
        return OWNERS.get(session_id) == user.get("id")


class _Store:
    team = _Team()

    def __init__(self, data_dir: Path) -> None:
        self.db_path = str(data_dir / "openai4s.db")

    def get_frame(self, frame_id: str) -> dict | None:
        return {"root_frame_id": frame_id} if frame_id in OWNERS else None


class _Handler:
    def __init__(self, body: object = None, user: str | None = "alice") -> None:
        self._team_identity = (
            SimpleNamespace(
                user_id=user, username=user, is_admin=False, role="member"
            )
            if user
            else None
        )
        self._value = body
        self.status = 0
        self.payload: dict = {}

    def _body(self) -> object:
        return self._value

    def _json(self, payload: dict, status: int = 200) -> None:
        self.status, self.payload = status, payload


def _png() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 900, 600, 8, 2, 0, 0, 0))
        + chunk(b"pHYs", struct.pack(">IIB", 11811, 11811, 1))
        + chunk(b"IEND", b"")
    )


@pytest.fixture()
def install(tmp_path: Path) -> SimpleNamespace:
    data_dir = tmp_path / "data"
    workspaces = data_dir / "agent-workspaces"
    for session in OWNERS:
        (workspaces / session).mkdir(parents=True)
        (workspaces / session / "figure.png").write_bytes(_png())
    return SimpleNamespace(
        cfg=SimpleNamespace(data_dir=data_dir),
        store=_Store(data_dir),
        runner=SimpleNamespace(active_workspace_for=lambda sid: workspaces / sid),
    )


def _audit(install: SimpleNamespace, body: dict, user: str | None = "alice"):
    handler = _Handler(body, user)
    router.handle(
        handler,
        "POST",
        "/osd/toolkit/journals/audit",
        {},
        install.cfg,
        install.store,
        install.runner,
    )
    return handler


def test_member_audits_a_figure_in_their_own_session(install) -> None:
    own = _audit(install, {"path": "figure.png", "session_id": "alice-session"})
    assert own.status == 200
    assert own.payload["audit"]["journal_id"] == "general_sci"


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"path": "figure.png", "session_id": "bob-session"}, 404),
        ({"path": "figure.png", "session_id": "no-such-session"}, 404),
        ({"path": "figure.png", "session_id": "../bob-session"}, 400),
        ({"path": "bob-session/figure.png"}, 400),
    ],
)
def test_member_cannot_audit_another_members_figure(install, body, status) -> None:
    refused = _audit(install, body)
    assert refused.status == status
    assert "audit" not in refused.payload


def test_single_user_mode_keeps_both_ways_to_name_a_file(install) -> None:
    for body in (
        {"path": "bob-session/figure.png"},
        {"path": "figure.png", "session_id": "bob-session"},
    ):
        assert _audit(install, body, user=None).status == 200


def test_member_reads_usage_of_visible_sessions_only(install) -> None:
    with usage_stats.UsageTracker(install.cfg.data_dir) as tracker:
        for session in OWNERS:
            tracker.record(session_id=session, model="gpt-4o", input_tokens=10)

    def read(session: str, user: str | None) -> _Handler:
        handler = _Handler(user=user)
        router.handle(
            handler,
            "GET",
            "/osd/usage/session",
            {"session_id": [session]},
            install.cfg,
            install.store,
            None,
        )
        return handler

    assert read("alice-session", "alice").payload["input_tokens"] == 10
    assert read("bob-session", None).payload["input_tokens"] == 10
    refused = read("bob-session", "alice")
    assert refused.status == 404
    assert "input_tokens" not in refused.payload


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/osd/lab-profile/import"),
        ("POST", "/osd/lab-profile/system-prompt/remove"),
        ("POST", "/osd/lab-profile/writing-preset/apply"),
        ("PUT", "/osd/usage/pricing"),
        ("GET", "/osd/usage/summary"),
        ("GET", "/osd/doctor"),
        ("GET", "/osd/doctor/doctor"),
    ],
)
def test_instance_wide_routes_refuse_a_member_before_reading_anything(
    method: str, path: str
) -> None:
    # Store and config are absent: the refusal must come before either is used.
    member = _Handler({})
    assert router.handle(member, method, path, {}, None, None, None) is True
    assert (member.status, member.payload["code"]) == (403, "admin_only")


@pytest.mark.parametrize("user", [None, "root"])
def test_operator_and_single_user_can_still_change_prices(install, user) -> None:
    handler = _Handler(
        {"acme": {"input": 1.0, "cached_input": 0.5, "output": 2.0}}, user
    )
    if user:
        handler._team_identity.is_admin = True
    router.handle(
        handler,
        "PUT",
        "/osd/usage/pricing",
        {},
        install.cfg,
        install.store,
        None,
    )
    assert handler.status == 200
    assert "acme" in handler.payload["custom_pricing"]


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/osd/usage/pricing", None),
        ("POST", "/osd/doctor/translate-error", {"error": "disk full"}),
        ("GET", "/osd/toolkit/checklists", None),
    ],
)
def test_members_keep_the_reads_and_tools_they_need(
    install, method: str, path: str, body: object
) -> None:
    member = _Handler(body)
    router.handle(member, method, path, {}, install.cfg, install.store, None)
    assert member.status == 200
