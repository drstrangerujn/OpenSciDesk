"""A refused second allocation leaves no transaction open."""

from __future__ import annotations

import sqlite3

import pytest

from openai4s.orchestration.models import (
    ResourceProfile,
    WorkloadKind,
    WorkloadSpec,
)
from openai4s.storage.workloads import ActiveAllocationExists
from openai4s.store import Store


def test_a_refused_allocation_does_not_lock_the_database(tmp_path) -> None:
    path = tmp_path / "s.db"
    store = Store(path)
    other = sqlite3.connect(path, timeout=0.2)
    try:
        spec = WorkloadSpec(WorkloadKind.SESSION, ResourceProfile(name="small"))
        workload = store.workloads.create_workload(spec=spec, owner_user_id="u").id
        store.workloads.create_allocation(workload, 0)
        with pytest.raises(ActiveAllocationExists):
            store.workloads.create_allocation(workload, 1)
        assert not store._conn.in_transaction
        # Another process, such as `openai4s status` or a backup, can write.
        other.execute("CREATE TABLE probe(x)")
    finally:
        other.close()
        store.close()
