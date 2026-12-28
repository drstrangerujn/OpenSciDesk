"""Paging through a table must not type, filter and sort all of it again."""

from __future__ import annotations

import hashlib
import json
import random
import threading

import pytest

from openai4s.config import Config, LLMConfig
from openai4s.server import artifact_workbench as wb
from openai4s.server import table_profile
from openai4s.server.preview_engine import TableMaterializationCache
from openai4s.store import get_store
from openscidesk.preview import tabular

CELLS = [
    "", "  ", "1", "-2", "+3", " 4 ", "5.", "-.5", "1e5", "1e999", "nan", "x",
    "X y", "\u00e9", "\u1e9e", "\u0663", "1_000", "9" * 5000, "a\nb", "\ud800",
]  # fmt: skip


def _table(rng: random.Random, width: int, height: int) -> list[list[str]]:
    kinds = [rng.randrange(4) for _ in range(width)]

    def cell(kind: int) -> str:
        if kind == 0:
            return rng.choice(CELLS)
        if kind == 1:
            return str(rng.randrange(-5, 20))
        if kind == 2:
            return rng.choice(["", f"{rng.gauss(0, 3):.2f}"])
        return f"g{rng.randrange(9)}"

    header = [rng.choice(["a", "b", "A", "", f"c{i}"]) for i in range(width)]
    rows = [[cell(kind) for kind in kinds] for _ in range(height)]
    for row in rows:
        if rng.random() < 0.1:
            del row[rng.randrange(width + 1) :]
        elif rng.random() < 0.05:
            row.append("extra")
    return [header, *rows]


@pytest.mark.parametrize("width", [0, 1, 4, 9, 200])
def test_prepared_table_answers_exactly_like_query_table(width):
    rng = random.Random(width)
    for height in (0, 1, 2, 63, 64, 65, 200 if width < 200 else 5):
        rows = _table(rng, width, height)
        prepared = wb.PreparedTable(rows)
        names = [*rows[0], "missing", "col_0", ""]
        for _ in range(25):
            filters = rng.choice(
                [None, {}, {rng.choice(names): rng.choice([*CELLS, "7", "G1", " 7 "])}]
            )
            query = {
                "sort": rng.choice(names),
                "descending": rng.choice([True, False]),
                "filters": filters,
                "offset": rng.choice([0, 1, 50, -3, 10**6]),
                "limit": rng.choice([50, 1, 0, -1, 500, 9999]),
            }
            # repr: key order is part of the JSON, and NaN never equals itself.
            assert repr(prepared.query(**query)) == repr(wb.query_table(rows, **query))
            assert repr(prepared.filtered(filters)) == repr(
                wb.materialize_table(rows, filters=filters)
            )


def test_number_filters_ignore_spaces_and_text_filters_ignore_case():
    rows = [["n", "t"], [" 4 ", "Ab"], ["4", "xAB"], ["5", "c"]]
    prepared = wb.PreparedTable(rows)
    assert prepared.query(filters={"n": "4 "})["rows"] == [[" 4 ", "Ab"], ["4", "xAB"]]
    assert prepared.query(filters={"t": "aB"})["total_rows"] == 2


def test_no_rows_at_all():
    assert wb.PreparedTable([]).query(offset=5, limit=7) == wb.query_table(
        [], offset=5, limit=7
    )
    assert wb.PreparedTable([]).filtered({"a": "1"}) == wb.materialize_table([])


@pytest.mark.parametrize(
    "cells, expected",
    [
        (["1", " +2 ", "", "\u0663"], "integer"),
        (["1", "2.5", "-.5", "3.", "1e-3"], "number"),
        (["1", "nan"], "text"),
        (["1", "2\n3"], "text"),
        (["1\n"], "integer"),
        (["", "  "], "text"),
        ([], "text"),
    ],
)
def test_column_types_are_unchanged(cells, expected):
    assert wb.infer_column_type(cells) == expected


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        wb, "WORKBENCH_TABLE_CACHE", TableMaterializationCache(max_bytes=64 << 20)
    )
    table_profile.profile_cache_clear()
    config = Config(
        data_dir=tmp_path, llm=LLMConfig(provider="deepseek", api_key="k"), max_turns=2
    )
    store = get_store(config.db_path)

    class Artifacts:
        data_dir = tmp_path

    built = wb.ArtifactWorkbenchService(store=store, artifacts=Artifacts)
    (tmp_path / "artifact-versions").mkdir()

    def add(name: str, text: str) -> tuple[str, str]:
        path = tmp_path / "artifact-versions" / name
        path.write_text(text, "utf-8")
        frame = store.new_frame(project_id="default")
        artifact = store.save_artifact(
            path=str(path),
            snapshot_path=str(path),
            filename=name,
            content_type="text/csv",
            size_bytes=len(text.encode()),
            checksum=hashlib.sha256(text.encode()).hexdigest(),
            project_id="default",
            frame_id=frame,
            root_frame_id=frame,
        )["artifact_id"]
        return artifact, store.list_versions(artifact)[0]["version_id"]

    built.add = add
    yield built
    table_profile.profile_cache_clear()


def _csv(count: int) -> str:
    return "gene,n,lfc\n" + "".join(
        f"G{i},{i * 7919 % 101},{(i * 31 % 17) - 8}.5\n" for i in range(count)
    )


@pytest.fixture
def typed(monkeypatch):
    """Count whole columns that are type-inferred."""

    seen: list[int] = []
    original = wb.infer_column_type

    def counting(values):
        seen.append(len(values))
        return original(values)

    monkeypatch.setattr(wb, "infer_column_type", counting)
    return seen


def test_pages_sorts_and_profiles_share_one_preparation(service, typed, monkeypatch):
    artifact, version = service.add("t.csv", _csv(500))
    pages = [service.table(artifact, offset=at, limit=100) for at in range(0, 500, 100)]
    assert [row[0] for page in pages for row in page["rows"]] == [
        f"G{i}" for i in range(500)
    ]
    assert len(typed) == 3

    unpacked: list[int] = []
    original = wb.marshal.loads
    monkeypatch.setattr(
        wb.marshal, "loads", lambda data: unpacked.append(1) or original(data)
    )
    query = {"sort": "n", "descending": True, "filters": {"gene": "3"}}
    first = service.table(artifact, limit=20, **query)
    unpacked.clear()
    assert service.table(artifact, limit=20, **query) == first
    assert len(unpacked) <= 8
    assert [int(row[1]) for row in first["rows"]] == sorted(
        (int(row[1]) for row in first["rows"]), reverse=True
    )

    profile = service.table_profile(artifact, version_id=version)
    unpacked.clear()
    assert service.table_profile(artifact, version_id=version) == profile
    assert not unpacked
    assert profile["filtered_rows"] == 500
    assert len(typed) == 3
    # A payload belongs to its caller.
    first["rows"][0][0] = first["columns"][0] = "changed"
    assert service.table(artifact, limit=20, **query)["columns"][0] == "gene"
    assert service.table(artifact, limit=20, **query)["rows"][0][0] != "changed"


def test_a_version_of_another_artifact_is_refused_when_cached(service):
    mine, _mine_version = service.add("mine.csv", _csv(3))
    other, other_version = service.add("other.csv", _csv(4))
    for _ in range(2):
        for call in (service.table, service.table_profile):
            with pytest.raises(wb.WorkbenchError) as refused:
                call(mine, version_id=other_version)
            assert refused.value.status == 404
        assert service.table(other, version_id=other_version)["total_rows"] == 4
        service.table_profile(other, version_id=other_version)


def test_tightened_limits_apply_to_a_cached_table(service, monkeypatch):
    artifact, _version = service.add("t.csv", _csv(50))
    service.table(artifact)
    monkeypatch.setattr(wb, "MAX_WORKBENCH_TABLE_ROWS", 10)
    with pytest.raises(wb.WorkbenchError):
        service.table(artifact)


def test_a_table_too_large_to_keep_is_still_answered(service, monkeypatch, typed):
    artifact, version = service.add("t.csv", _csv(300))
    expected = service.table(artifact, sort="lfc", offset=10)
    wb.WORKBENCH_TABLE_CACHE.clear()
    monkeypatch.setattr(wb, "MAX_CACHED_TABLE_BYTES", 100)
    typed.clear()
    assert service.table(artifact, sort="lfc", offset=10) == expected
    assert service.table(artifact, sort="lfc", offset=10) == expected
    assert len(typed) == 6
    assert service.table_profile(artifact, version_id=version)["filtered_rows"] == 300


def test_row_orders_are_bounded_and_threads_agree(service):
    rows = [["k", "v"], *([str(i % 7), str(i)] for i in range(2000))]
    prepared = wb.PreparedTable(rows)
    wanted = {
        str(k): wb.query_table(rows, sort="v", filters={"k": str(k)}) for k in range(7)
    }
    failures: list[str] = []

    def reader(seed: int) -> None:
        rng = random.Random(seed)
        for _ in range(40):
            key = str(rng.randrange(7))
            if prepared.query(sort="v", filters={"k": key}) != wanted[key]:
                failures.append(key)

    threads = [threading.Thread(target=reader, args=(seed,)) for seed in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not failures
    assert len(prepared._orders) <= wb._MAX_ROW_ORDERS
    assert prepared.nbytes < 60_000 + 2000 * 16


def test_file_preview_uses_the_same_preparation(tmp_path, monkeypatch, typed):
    path = tmp_path / "t.csv"
    path.write_text(_csv(400), "utf-8")
    rows = [line.split(",") for line in _csv(400).splitlines()]
    pages = [
        tabular.inspect_table(path, sort="lfc", dir="desc", offset=at)
        for at in (0, 50, 100)
    ]
    assert len(typed) == 3
    for page, at in zip(pages, (0, 50, 100)):
        expected = wb.query_table(rows, sort="lfc", descending=True, offset=at)
        assert {key: page[key] for key in expected} == json.loads(json.dumps(expected))
