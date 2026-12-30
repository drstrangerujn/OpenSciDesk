"""Regression tests for OpenSciDesk v0.6.3 Branch 7E (O13e-1 tools, dynamic & fs/web)."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s.config import Config
from openai4s.host.files import WorkspaceFileService
from openai4s.host_dispatch import _domain, _gate_target, build_dispatcher
from openai4s.project_folders import ReadOnlyProjectFiles
from openai4s.tools.catalog import SessionToolCatalog
from openai4s.tools.content_search import ContentSearchTool, check_safe_search_pattern
from openai4s.tools.dynamic import (
    DynamicToolRegistry,
    DynamicToolWorker,
    validate_dynamic_source,
)
from openai4s.tools.edit import EditFileTool
from openai4s.tools.glob_files import GlobFilesTool
from openai4s.tools.list_directory import ListDirectoryTool
from openai4s.tools.project_files import ProjectGrepTool
from openai4s.tools.read_text_file import ReadTextFileTool
from openai4s.tools.registry import (
    MAX_TOOL_OBS_CHARS,
    _render_result_body,
    finalize_tool_batch,
    format_tool_result,
)
from openai4s.tools.schema import SchemaDefinitionError, validate_json_schema
from openai4s.tools.web_download import WebDownloadTool
from openai4s.tools.web_fetch import WebFetchTool, canonical_url, url_domain


def _workspace(tmp_path: Path) -> tuple[Path, WorkspaceFileService]:
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    svc = WorkspaceFileService(
        data_dir=tmp_path / "data",
        frame_id=lambda: "o13e1-test",
        workspace=lambda: root,
    )
    return root, svc


class _PassthroughSandbox:
    def __init__(self) -> None:
        self.status = SimpleNamespace(enforced=True)

    def wrap_command(self, command):
        return list(command)

    def apply_environment(self, environment):
        return dict(environment)

    def close(self) -> None:
        pass


class _StubWorker:
    def __init__(self, fn=None) -> None:
        self.fn = fn or (lambda _m, _a: {"ok": True})

    def invoke(self, manifest, arguments):
        return self.fn(manifest, arguments)


def _dyn_spec(name: str = "safe_helper", **overrides) -> dict:
    spec = {
        "name": name,
        "description": "Simple test dynamic tool.",
        "input_schema": {
            "type": "object",
            "properties": {"x": {"type": "string"}},
            "required": [],
            "additionalProperties": False,
        },
        "output_schema": {
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
            "additionalProperties": False,
        },
        "implementation": "def execute(args):\n    return {'ok': True}\n",
        "smoke_args": {},
        "ttl_s": 60,
    }
    spec.update(overrides)
    return spec


# ---------------------------------------------------------------------------
# P1-1: ReDoS / catastrophic backtracking regex rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pattern",
    [
        r"(a+)+$",
        r"([a-zA-Z]+)*$",
        r"(a|aa)+$",
        r"(a+)\1+",
        r"(?=(a+)+)b",
        "a" * 513,
    ],
)
def test_p1_1_content_search_rejects_redos_patterns_quickly(tmp_path: Path, pattern: str):
    root, ws = _workspace(tmp_path)
    (root / "target.txt").write_text("a" * 30 + "!\n", encoding="utf-8")

    started = time.monotonic()
    result = ContentSearchTool().execute(ws, {"pattern": pattern})
    elapsed = time.monotonic() - started

    assert "error" in result
    assert "bad regex" in result["error"]
    assert elapsed < 0.1


def test_p1_1_project_grep_inherits_redos_rejection(tmp_path: Path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "sample.txt").write_text("a" * 30 + "!\n", encoding="utf-8")
    ctx = SimpleNamespace(project_files=lambda: ReadOnlyProjectFiles(proj.resolve()))

    started = time.monotonic()
    result = ProjectGrepTool().execute(ctx, {"pattern": r"(a+)+$"})
    elapsed = time.monotonic() - started

    assert "error" in result
    assert elapsed < 0.1
    # Valid non-nested regexes still pass.
    check_safe_search_pattern(r"foo_\d{1,4}\s+(bar|baz)")
    ok = ProjectGrepTool().execute(ctx, {"pattern": r"a+!"})
    assert ok["count"] == 1


# ---------------------------------------------------------------------------
# P1-2: URL canonicalization prevents deny bypass & refuses empty targets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_url", "expected_domain"),
    [
        ("blocked-site.example/x", "blocked-site.example"),
        ("blocked-site.example:8443/x", "blocked-site.example"),
        ("https://%62locked-site.example/x", "blocked-site.example"),
        ("https://www.Blocked-Site.EXAMPLE/x", "blocked-site.example"),
        ("https://b\u00fccher.example/x", "xn--bcher-kva.example"),
        ("https://%2562locked-site.example/x", ""),
        ("javascript:alert(1)", ""),
        ("ftp://blocked-site.example/file", ""),
        ("//blocked-site.example/path", ""),
        ("", ""),
        ("   ", ""),
    ],
)
def test_p1_2_canonical_url_and_domain_normalization(raw_url: str, expected_domain: str):
    assert url_domain(raw_url) == expected_domain
    assert _domain(raw_url) == expected_domain
    if expected_domain:
        assert canonical_url(raw_url).startswith(("http://", "https://"))
    else:
        assert canonical_url(raw_url) == ""


def test_p1_2_host_dispatcher_denies_schemeless_and_encoded_urls(tmp_path: Path):
    config = Config(data_dir=tmp_path / "data")
    dispatcher = build_dispatcher(config, workspace=tmp_path)
    dispatcher.frame_id = dispatcher.store.new_frame(project_id="proj-web")
    dispatcher.store.set_permission_rule(
        scope="global",
        scope_id="",
        tool="web_fetch",
        pattern="blocked-site.example",
        decision="deny",
    )

    for spelling in (
        "https://blocked-site.example/x",
        "blocked-site.example/x",
        "https://%62locked-site.example/x",
    ):
        assert _gate_target("web_fetch", [{"url": spelling}]) == "blocked-site.example"
        denied = dispatcher("web_fetch", [{"url": spelling}])
        assert "error" in denied
        assert "Permission denied" in denied["error"]

    assert WebFetchTool().execute(SimpleNamespace(), {"url": ""}) == {
        "error": "web_fetch: invalid or empty URL"
    }
    assert WebDownloadTool().execute(SimpleNamespace(), {"url": "   ", "path": "a.bin"}) == {
        "error": "web_download: invalid or empty URL"
    }


# ---------------------------------------------------------------------------
# P1-3: Built-in tool names always win over colliding promoted dynamic tools
# ---------------------------------------------------------------------------


def test_p1_3_colliding_dynamic_tool_does_not_break_catalog(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    reg = DynamicToolRegistry(
        "root-collide",
        ws,
        tmp_path / "sess",
        project_id="proj-c",
        scope_storage_dir=tmp_path / "scopes",
        worker=_StubWorker(),
    )
    # Create a dynamic tool and simulate a promoted tool whose name now matches
    # built-in `list_dir` by promoting directly through the registry.
    reg.define(_dyn_spec("list_dir"))
    reg.promote("list_dir", "global", approved=True)

    consumer = DynamicToolRegistry(
        "root-other",
        ws,
        tmp_path / "sess-other",
        project_id="proj-other",
        scope_storage_dir=tmp_path / "scopes",
        worker=_StubWorker(),
    )
    catalog = SessionToolCatalog(consumer)
    names = [tool.name for tool in catalog.tools()]
    spec_names = [spec.name for spec in catalog.specs()]

    assert names.count("list_dir") == 1
    assert spec_names.count("list_dir") == 1
    assert catalog.get("list_dir").host_method == "list_dir"
    assert catalog.load_errors
    assert "list_dir" in catalog.load_errors[0]
    assert all(item["name"] != "list_dir" for item in catalog.list_dynamic())

    # Reverse case: collision introduced after construction.
    fresh = DynamicToolRegistry(
        "root-fresh",
        ws,
        tmp_path / "sess-fresh",
        project_id="proj-fresh",
        scope_storage_dir=tmp_path / "scopes-empty",
        worker=_StubWorker(),
    )
    fresh_catalog = SessionToolCatalog(fresh)
    fresh.define(_dyn_spec("read_text_file"))
    fresh_names = [spec.name for spec in fresh_catalog.specs()]
    assert fresh_names.count("read_text_file") == 1
    assert fresh_catalog.get("read_text_file").host_method == "read_file"


# ---------------------------------------------------------------------------
# P2-2 & P3-1: Schema validation safety (huge ints, list type, enum: null)
# ---------------------------------------------------------------------------


def test_p2_2_and_p3_1_schema_validation_handles_huge_int_and_bad_definitions():
    huge = int("9" * 400)
    schema = {
        "type": "object",
        "properties": {"n": {"type": "integer"}},
        "required": ["n"],
        "additionalProperties": False,
    }
    assert validate_json_schema({"n": huge}, schema) == ()

    with pytest.raises(SchemaDefinitionError):
        validate_json_schema({}, {"type": ["string", "null"]})
    with pytest.raises(SchemaDefinitionError):
        validate_json_schema({}, {"enum": None})


# ---------------------------------------------------------------------------
# P2-3, P2-4, P3-5: Bounded scandir walk, read-phase deadline, file/missing path,
# skipped decode count
# ---------------------------------------------------------------------------


def test_p2_3_glob_enforces_entry_cap_even_with_zero_matches(tmp_path: Path, monkeypatch):
    from openai4s.host import files as files_mod

    root, ws = _workspace(tmp_path)
    sub = root / "many"
    sub.mkdir()
    for i in range(60):
        (sub / f"f{i}.txt").write_text("x", encoding="utf-8")

    monkeypatch.setattr(files_mod, "MAX_SCAN_ENTRIES", 10)
    result = GlobFilesTool().execute(ws, {"pattern": "**/*.zzz"})

    assert result["count"] == 0
    assert result["truncated"] is True
    assert result["scan_truncated"] is True


def test_p2_3_grep_checks_deadline_in_read_phase(tmp_path: Path, monkeypatch):
    root, ws = _workspace(tmp_path)
    for i in range(5):
        (root / f"f{i}.txt").write_text("needle\n", encoding="utf-8")

    ticks = {"calls": 0}

    def monotonic():
        ticks["calls"] += 1
        # Keep the walk phase instant, then expire in the read phase.
        return 0.0 if ticks["calls"] <= 8 else 999.0

    monkeypatch.setattr(
        "openai4s.tools.content_search.time",
        SimpleNamespace(monotonic=monotonic),
    )
    result = ContentSearchTool().execute(ws, {"pattern": "needle"})
    assert result.get("scan_truncated") is True


def test_p2_4_and_p3_5_grep_and_glob_path_errors_and_single_file(tmp_path: Path):
    root, ws = _workspace(tmp_path)
    (root / "one.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    (root / "bad.txt").write_bytes(b"\xff\xfeinvalid")

    single = ContentSearchTool().execute(ws, {"pattern": "beta", "path": "one.txt"})
    assert single["count"] == 1
    assert single["matches"][0]["file"] == "one.txt"

    missing_grep = ContentSearchTool().execute(ws, {"pattern": "beta", "path": "nope.txt"})
    assert "error" in missing_grep

    missing_glob = GlobFilesTool().execute(ws, {"pattern": "*.txt", "path": "nope"})
    assert "error" in missing_glob

    file_glob = GlobFilesTool().execute(ws, {"pattern": "*.txt", "path": "one.txt"})
    assert "error" in file_glob

    skipped = ContentSearchTool().execute(ws, {"pattern": "alpha"})
    assert skipped["count"] == 1
    assert skipped.get("files_skipped") == 1


# ---------------------------------------------------------------------------
# P3-6: list_dir on a file returns clean "not a directory" error
# ---------------------------------------------------------------------------


def test_p3_6_list_dir_on_file_returns_not_a_directory(tmp_path: Path):
    root, ws = _workspace(tmp_path)
    (root / "plain.txt").write_text("hello", encoding="utf-8")

    result = ListDirectoryTool().execute(ws, {"path": "plain.txt"})
    assert result == {"error": "list_dir: not a directory: plain.txt"}


# ---------------------------------------------------------------------------
# P2-5 & P2-6: CRLF read/edit fidelity and stale-file overwrite detection
# ---------------------------------------------------------------------------


def test_p2_5_crlf_read_and_edit_round_trip(tmp_path: Path):
    root, ws = _workspace(tmp_path)
    target = root / "win.txt"
    target.write_bytes(b"first\r\nsecond\r\nthird\r\n")

    read_res = ReadTextFileTool().execute(ws, {"path": "win.txt"})
    assert read_res["newline"] == "crlf"

    edit_res = EditFileTool().execute(
        ws,
        {"path": "win.txt", "old_string": "first\nsecond", "new_string": "ONE\nTWO"},
    )
    assert edit_res == {"path": "win.txt", "replaced": 1}
    assert target.read_bytes() == b"ONE\r\nTWO\r\nthird\r\n"

    # Single-line CRLF match with multi-line LF replacement keeps CRLF endings.
    edit2 = EditFileTool().execute(
        ws, {"path": "win.txt", "old_string": "third", "new_string": "THREE\nFOUR"}
    )
    assert edit2 == {"path": "win.txt", "replaced": 1}
    assert target.read_bytes() == b"ONE\r\nTWO\r\nTHREE\r\nFOUR\r\n"


def test_p2_6_edit_file_refuses_publish_if_target_changed(tmp_path: Path, monkeypatch):
    root, ws = _workspace(tmp_path)
    target = root / "race.txt"
    target.write_text("hello\n", encoding="utf-8")

    orig_secure_parent = ws.secure_parent

    def wrapping_secure_parent(*args, **kwargs):
        parent = orig_secure_parent(*args, **kwargs)
        orig_create_staged = parent.create_staged

        def create_and_modify(*a, **kw):
            fd, staged = orig_create_staged(*a, **kw)
            # Atomically replace the target inode after open_verified_read so
            # the open descriptor still reads "hello\n" while the path now
            # points to an external update.
            other = root / "external.tmp"
            other.write_text("external update\n", encoding="utf-8")
            os.replace(other, target)
            return fd, staged

        parent.create_staged = create_and_modify
        return parent

    monkeypatch.setattr(ws, "secure_parent", wrapping_secure_parent)
    result = EditFileTool().execute(
        ws, {"path": "race.txt", "old_string": "hello", "new_string": "world"}
    )
    assert "error" in result
    assert "changed during edit" in result["error"]
    assert target.read_text(encoding="utf-8") == "external update\n"


# ---------------------------------------------------------------------------
# P2-7, P2-9, P2-10, P2-11, P2-12, P2-13, P3-8, P3-10, P3-11
# ---------------------------------------------------------------------------


def test_p2_7_redefining_expired_tool_rewrites_manifest(tmp_path: Path):
    now = {"t": 100.0}
    storage = tmp_path / "sess"
    ws = tmp_path / "ws"
    ws.mkdir()
    reg = DynamicToolRegistry(
        "s1", ws, storage, worker=_StubWorker(), clock=lambda: now["t"]
    )
    first = reg.define(_dyn_spec("ephemeral", ttl_s=5))
    now["t"] = 200.0
    second = reg.define(_dyn_spec("ephemeral", ttl_s=5))
    assert second.manifest_id == first.manifest_id

    reopened = DynamicToolRegistry(
        "s1", ws, storage, worker=_StubWorker(), clock=lambda: 202.0
    )
    assert reopened.get("ephemeral") is not None


def test_p2_9_consecutive_rollbacks_walk_back_through_history(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()

    def make(name_id: str) -> DynamicToolRegistry:
        return DynamicToolRegistry(
            name_id,
            ws,
            tmp_path / name_id,
            project_id="proj-rb",
            scope_storage_dir=tmp_path / "scopes",
            worker=_StubWorker(),
        )

    a = make("r1").define(_dyn_spec("tool_v", description="version A"))
    mid_a = make("r1").promote("tool_v", "project", approved=True).manifest_id
    make("r2").define(_dyn_spec("tool_v", description="version B"))
    mid_b = make("r2").promote("tool_v", "project", approved=True).manifest_id
    make("r3").define(_dyn_spec("tool_v", description="version C"))
    mid_c = make("r3").promote("tool_v", "project", approved=True).manifest_id
    assert len({mid_a, mid_b, mid_c}) == 3

    rb = make("r4")
    assert rb.rollback("tool_v", "project", approved=True).manifest_id == mid_b
    assert rb.rollback("tool_v", "project", approved=True).manifest_id == mid_a
    with pytest.raises(ValueError, match="no previous"):
        rb.rollback("tool_v", "project", approved=True)


def test_p2_10_scoped_manifest_lookup_is_cached_by_signature(tmp_path: Path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    reg = DynamicToolRegistry(
        "s-cache",
        ws,
        tmp_path / "sess",
        project_id="proj-cache",
        scope_storage_dir=tmp_path / "scopes",
        worker=_StubWorker(),
    )
    reg.define(_dyn_spec("cached_tool"))
    reg.promote("cached_tool", "project", approved=True)

    calls = {"count": 0}
    orig = reg.scope_store.manifest_records

    def counting():
        calls["count"] += 1
        return orig()

    monkeypatch.setattr(reg.scope_store, "manifest_records", counting)
    for _ in range(10):
        assert reg.get("cached_tool") is not None
    assert calls["count"] == 0


def test_p2_11_catalog_define_smoke_test_does_not_hold_lock(tmp_path: Path):
    entered = threading.Event()
    release = threading.Event()

    def slow_smoke(_m, _a):
        entered.set()
        release.wait(timeout=2.0)
        return {"ok": True}

    ws = tmp_path / "ws"
    ws.mkdir()
    reg = DynamicToolRegistry(
        "s-lock", ws, tmp_path / "sess", worker=_StubWorker(slow_smoke)
    )
    catalog = SessionToolCatalog(reg)
    errors: list[Exception] = []

    def do_define():
        try:
            catalog.define(_dyn_spec("slow_tool"), approved=True)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=do_define)
    thread.start()
    assert entered.wait(timeout=1.0)
    started = time.monotonic()
    assert catalog.get("list_dir") is not None
    assert time.monotonic() - started < 0.2
    release.set()
    thread.join(timeout=2.0)
    assert not errors
    assert catalog.get("slow_tool") is not None


def test_p2_12_and_p2_13_worker_facade_blocks_module_leaks_and_caps_output(tmp_path: Path):
    with pytest.raises(ValueError, match="forbidden"):
        validate_dynamic_source("import re\ndef execute(args): return re.enum.bltns.open\n")
    with pytest.raises(ValueError, match="class definitions"):
        validate_dynamic_source("class Foo: pass\ndef execute(args): return {}\n")

    ws = tmp_path / "ws"
    ws.mkdir()
    worker = DynamicToolWorker(
        ws,
        sandbox_factory=lambda _w: _PassthroughSandbox(),
        timeout_s=5.0,
    )
    reg = DynamicToolRegistry("s-sec", ws, tmp_path / "sess", worker=worker)

    # Submodule escape through `fractions.sys` fails inside the facade even
    # when AST attribute name itself is ordinary (`sys`).
    with pytest.raises(RuntimeError, match="AttributeError|failed"):
        reg.define(
            _dyn_spec(
                "escape_try",
                implementation="import fractions\ndef execute(args):\n    return {'ok': bool(fractions.sys)}\n",
            )
        )

    # Legitimate safe import usage still works through the facade.
    ok_manifest = reg.define(
        _dyn_spec(
            "math_ok",
            implementation="import math\ndef execute(args):\n    return {'ok': math.sqrt(9) == 3.0}\n",
        )
    )
    assert reg.invoke_manifest(ok_manifest, {}) == {"ok": True}

    # Streaming stderr cap terminates a noisy worker without OOM.
    with pytest.raises(RuntimeError, match="failed"):
        reg.define(
            _dyn_spec(
                "noisy_err",
                implementation="def execute(args):\n    raise RuntimeError('x' * 5000000)\n",
            )
        )


def test_p3_10_and_p3_11_deepcopy_and_smoke_constraints(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    reg = DynamicToolRegistry("s-copy", ws, tmp_path / "sess", worker=_StubWorker())
    reg.define(
        _dyn_spec(
            "minlen_tool",
            input_schema={
                "type": "object",
                "properties": {"code": {"type": "string", "minLength": 10}},
                "required": ["code"],
                "additionalProperties": False,
            },
            smoke_args=None,
        )
    )
    proxy = reg.tools()[0]
    spec = proxy.input_schema()
    spec["properties"]["code"]["minLength"] = 999
    assert proxy.input_schema()["properties"]["code"]["minLength"] == 10


# ---------------------------------------------------------------------------
# P2-14, P2-15, P2-16: Observation headers, truncated flag, fair batch budget
# ---------------------------------------------------------------------------


def test_p2_14_p2_15_p2_16_observation_rendering_preserves_metadata():
    # P2-14: read_text_file puts paging metadata before the body.
    long_content = "\n".join(f"line-{i:04d} " + "x" * 40 for i in range(1000))
    obs = format_tool_result(
        ReadTextFileTool(),
        {"path": "big.txt", "total_lines": 1000, "offset": 0, "content": long_content, "truncated": True},
    )
    first_line = obs.splitlines()[1]
    assert "total_lines=1000" in first_line
    assert "next_offset=" in first_line
    assert "truncated=true" in first_line
    assert len(obs) <= ReadTextFileTool().output_limit

    # P2-15: literal word "truncated" in match text does not hide truncated=true.
    body = _render_result_body(
        {
            "matches": [{"file": "a.txt", "line": 1, "text": "this line says truncated"}],
            "truncated": True,
        }
    )
    assert "[meta: truncated=true]" in body

    # P2-16: fair budget keeps every call header visible.
    parts = [f"[Tool: t{i}]\n" + ("z" * 15_000) for i in range(8)]
    batch = finalize_tool_batch(parts, len(parts), [])
    assert len(batch) <= MAX_TOOL_OBS_CHARS
    for i in range(8):
        assert f"[Tool: t{i}]" in batch


# ---------------------------------------------------------------------------
# P3-3, P3-4, P3-7, P3-12: bounds, bot-block false positive, word boundaries,
# web_download resource keys
# ---------------------------------------------------------------------------


def test_p3_3_p3_4_p3_7_p3_12_misc_hardening():
    dl = WebDownloadTool()
    assert dl.validation_error({"url": "https://example.test/a", "path": "a.bin", "max_bytes": 0})
    assert dl.validation_error({"url": "https://example.test/a", "path": "a.bin", "timeout": -1})
    assert dl.resource_keys({"url": "https://www.Example.TEST/a", "path": "dir/file.bin"}) == (
        "network:example.test",
        "workspace:dir/file.bin",
    )

    # Long article mentioning "just a moment" and "Cloudflare" is NOT replaced.
    article = ("Research discussion about Cloudflare CDN performance. " * 120) + "Take just a moment to read."
    rendered = WebFetchTool().render_observation({"url": "https://example.test/post", "content": article})
    assert rendered is None or "Bot-protection interstitial" not in rendered

    # Word boundary matching: "state" must not activate science ("stat") and
    # "minimum" must not activate remote ("nim").
    catalog = SessionToolCatalog()
    specs = {spec.name for spec in catalog.specs_for([{"role": "user", "content": "Check the minimum state."}])}
    assert "science_search" not in specs
    assert "remote_gpu_status" not in specs
