"""A revoked, expired or deleted share must not become readable again."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from openai4s.server.share_service import ShareConflict, ShareService
from openai4s.store import Store


class _Builder:
    def build(self, root_frame_id, branch, *, cancel_event):
        return SimpleNamespace(
            projection_id="p1",
            counts={},
            excluded={},
            frame_meta={},
            artifact_bytes={"a/1": b"private result"},
        )

    def serialize_package(self, projection):
        return {
            "data": b"zip",
            "filename": "s.zip",
            "sha256": "0" * 64,
            "size_bytes": 3,
            "schema_version": 1,
        }

    def serialize_view(self, projection, *, bundle):
        return b"{}"


@pytest.fixture
def setup(tmp_path):
    store = Store(tmp_path / "store.db")
    clock = SimpleNamespace(now=1_000.0)
    service = ShareService(
        store,
        builder=_Builder(),
        shares_dir=tmp_path / "shares",
        public_url=lambda share_id: f"https://{share_id}.example.org",
        active_branch=lambda root: root,
        clock=lambda: clock.now,
    )
    root = store.new_frame(project_id="default", status="ready")
    return SimpleNamespace(
        store=store, service=service, clock=clock, root=root, dir=tmp_path / "shares"
    )


def _while_update_waits(setup, share_id, action):
    """Run ``action`` after an update passed its first check, before it publishes."""
    checked = threading.Event()
    real = setup.store.get_share

    def get_share(wanted):
        row = real(wanted)
        checked.set()
        return row

    setup.store.get_share = get_share
    raised: list[BaseException] = []

    def update():
        try:
            setup.service.update(share_id)
        except BaseException as error:  # noqa: BLE001
            raised.append(error)

    worker = threading.Thread(target=update, daemon=True)
    with setup.service._lock_for(share_id):
        worker.start()
        assert checked.wait(5)
        action()
    worker.join(10)
    assert not worker.is_alive()
    setup.store.get_share = real
    return raised


def test_a_waiting_update_does_not_undo_a_revocation(setup):
    share_id = setup.service.create(setup.root)["share_id"]
    raised = _while_update_waits(
        setup, share_id, lambda: setup.store.mark_share_revoked(share_id)
    )
    assert setup.store.get_share(share_id)["status"] == "revoked"
    assert setup.service.acquire(share_id) is None
    assert [type(error) for error in raised] == [KeyError]


def test_a_waiting_update_keeps_an_expiry_set_meanwhile(setup):
    share_id = setup.service.create(setup.root)["share_id"]

    def shorten():
        setup.store.begin_share_publish(
            share_id=share_id,
            root_frame_id=setup.root,
            title=None,
            pending_snapshot_id="x",
            expires_at=2_000_000,
        )

    assert _while_update_waits(setup, share_id, shorten) == []
    assert setup.store.get_share(share_id)["expires_at"] == 2_000_000


def test_a_share_ends_at_its_expiry_without_waiting_for_the_sweeper(setup):
    share_id = setup.service.create(setup.root, expires_at=1_060_000)["share_id"]
    acquired = setup.service.acquire(share_id)
    assert acquired is not None
    setup.service.release(share_id, acquired[0])
    setup.clock.now = 1_060.0
    assert setup.service.acquire(share_id) is None


def test_deleting_a_session_removes_the_files_a_reader_still_holds(setup):
    share_id = setup.service.create(setup.root)["share_id"]
    snapshot_id, _path = setup.service.acquire(share_id)
    setup.service.revoke_for_session(setup.root)
    setup.service.release(share_id, snapshot_id)
    assert setup.store.get_share(share_id) is None
    assert not (setup.dir / share_id).exists()


def test_two_simultaneous_creates_report_the_conflict(setup):
    first = setup.service.create(setup.root)["share_id"]
    real = setup.store.active_share_for_frame
    answers = [None]  # the first check ran before the other request committed
    setup.store.active_share_for_frame = lambda root: (
        answers.pop() if answers else real(root)
    )
    with pytest.raises(ShareConflict) as caught:
        setup.service.create(setup.root)
    assert caught.value.existing_share_id == first


def test_an_ordinary_update_and_revocation_still_work(setup):
    share_id = setup.service.create(setup.root)["share_id"]
    assert setup.service.update(share_id)["status"] == "ready"
    assert len(list((setup.dir / share_id / "snapshots").iterdir())) == 1
    assert setup.service.revoke(share_id) == {"ok": True, "already": False}
    assert not (setup.dir / share_id).exists()
    with pytest.raises(KeyError):
        setup.service.update(share_id)
