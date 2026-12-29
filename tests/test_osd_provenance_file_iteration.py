"""An opened file must iterate like a normal file, with provenance on or off."""

from __future__ import annotations

import csv
import itertools

import pytest

from openai4s.kernel import provenance

TEXT = "id,x\n1,2\n3,4\n"


@pytest.fixture(params=["tracked", "untracked"])
def source(request, tmp_path, monkeypatch):
    """A file the store knows (its lines carry a tag) or one it does not."""

    version = "v1" if request.param == "tracked" else None
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.csv").write_text(TEXT)
    monkeypatch.setattr(provenance, "_installed", False)
    provenance.install(
        lambda method, args: version if method == "prov_resolve_path" else None
    )
    yield version
    provenance.uninstall()


def test_next_skips_the_header(source):
    with open("a.csv") as handle:
        header = next(handle)
        rest = list(handle)
    assert header == "id,x\n"
    assert rest == ["1,2\n", "3,4\n"]
    expected = frozenset({source}) if source else frozenset()
    assert provenance.get_tags(header) == expected
    assert provenance.get_tags(rest[0]) == expected


def test_next_ends_like_a_file(source):
    with open("a.csv") as handle:
        assert iter(handle) is iter(handle)
        assert len(list(handle)) == 3
        assert next(handle, "done") == "done"
        with pytest.raises(StopIteration):
            next(handle)


def test_a_loop_can_be_left_and_resumed(source):
    with open("a.csv") as handle:
        for line in handle:
            break
        assert list(handle) == ["1,2\n", "3,4\n"]
    assert line == "id,x\n"


def test_usual_readers_still_work(source):
    with open("a.csv") as handle:
        assert list(csv.reader(handle))[0] == ["id", "x"]
    with open("a.csv", "rb") as handle:
        assert next(handle) == b"id,x\n"
    with open("a.csv") as handle:
        assert list(itertools.islice(handle, 1, None)) == ["1,2\n", "3,4\n"]


@pytest.mark.parametrize("mode", ["w+", "a+"])
def test_a_file_opened_to_write_and_read(source, mode):
    with open("b.txt", mode) as handle:
        handle.write("one\ntwo\n")
        handle.seek(0)
        assert next(handle) == "one\n"
        assert [line for line in handle] == ["two\n"]
