"""Regression tests for OpenSciDesk v1.0 O18 Fix Branch F2 (export, review, runtime)."""

from __future__ import annotations

import ast
import asyncio
import io
import json
import os
import pathlib
import sys
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any, Literal

import pytest

from openscidesk.export.redact import preflight, redact_text, scan_text
from openscidesk.review import packet
from openscidesk.review.reviewer import REVIEW_OUT_SCHEMA
from openscidesk.runtime.kernel import cell_host
from openscidesk.runtime.kernel.manager import KernelLostError, LocalKernelManager
from openscidesk.runtime.llm import (
    DEFAULT_PRICES,
    MultiProviderLlm,
    ProviderConfig,
    build_anthropic_request,
    build_gemini_request,
    build_openai_chat_request,
    build_openai_responses_request,
)
from openscidesk.runtime.ports import CellEvent, LlmRequest, Price, SandboxSpec

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = pathlib.Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            text = stat_path.read_text("utf-8", errors="replace")
            rparen = text.rfind(")")
            if rparen != -1 and text[rparen + 2 :].split()[0] in ("Z", "X"):
                return False
        except (OSError, IndexError):
            return False
    return True


def _contains_key(obj: Any, target: str) -> bool:
    if isinstance(obj, Mapping):
        if target in obj:
            return True
        return any(_contains_key(v, target) for v in obj.values())
    if isinstance(obj, list):
        return any(_contains_key(v, target) for v in obj)
    return False


# ---------------------------------------------------------------------------
# 1. N-P1-2: export/redact.py (>512-char secrets, spaces in quoted passwords, cap, O(n))
# ---------------------------------------------------------------------------


def test_o18_np1_2_long_secrets_and_spaced_quoted_passwords_fully_blocked() -> None:
    tok_900 = ("IQoJb3JpZ2luX2VjE" + "a9K2mN8pQ4rS7tU1vW5xY0zB3cD6fG") * 20
    assert len(tok_900) > 900

    cases = {
        "quoted_double_900": f'aws_session_token = "{tok_900}"',
        "quoted_single_900": f"aws_session_token = '{tok_900}'",
        "unquoted_900": f"aws_session_token = {tok_900}\nnext_line = 1",
        "json_escaped_900": f'{{\\"aws_session_token\\": \\"{tok_900}\\"}}',
    }
    for name, payload in cases.items():
        hits = scan_text(payload, file=f"{name}.py")
        assert any(h.action == "block" for h in hits), f"expected block hit for {name}"
        res = redact_text(payload, file=f"{name}.py")
        assert tok_900[:40] not in res.text, f"head leaked in {name}"
        assert tok_900[-40:] not in res.text, f"tail leaked in {name}"
        assert tok_900[500:560] not in res.text, f"post-512 slice leaked in {name}"
        pf = preflight({f"{name}.py": payload})
        assert pf.counts.get("action:block", 0) >= 1

    spaced_pw = "correct horse battery staple 99!"
    escaped_pw = 'my \\"quoted\\" s3cr3t pass 42'
    json_esc_pw = "s3cr3t pass with spaces 77!"
    pw_cases = [
        (f'password = "{spaced_pw}"', spaced_pw),
        (f"db_password = '{spaced_pw}'", spaced_pw),
        (f'DB_PASSWORD="{spaced_pw}"', spaced_pw),
        (f'password = "{escaped_pw}"', "s3cr3t pass 42"),
        (f'{{\\"password\\": \\"{json_esc_pw}\\"}}', json_esc_pw),
    ]
    for payload, fragment in pw_cases:
        hits = scan_text(payload, file="cfg.py")
        assert any(h.action == "block" for h in hits), f"missed spaced password: {payload!r}"
        res = redact_text(payload, file="cfg.py")
        assert fragment not in res.text, f"password fragment leaked: {res.text!r}"
        assert "correct" not in res.text


def test_o18_np1_2_cap_reached_emits_block_and_linear_runtime() -> None:
    huge_tok = ("A1b2C3d4E5f6G7h8" * 1300)  # 20,800 chars > 16,384 cap
    for payload in (
        f'aws_session_token = "{huge_tok}"',
        f"aws_session_token = {huge_tok}",
        f'{{\\"aws_session_token\\": \\"{huge_tok}\\"}}',
        f'aws_session_token = """{huge_tok}"""',
    ):
        hits = scan_text(payload, file="huge.txt")
        block_hits = [h for h in hits if h.action == "block"]
        assert block_hits, "cap-reached sensitive assignment must emit a block hit, not drop it"
        assert block_hits[0].replace_length >= 16_380

    # Strictly linear O(n) runtime on adversarial 100 KB+ inputs.
    adversarial = [
        "api_key=" * 12_500,
        'password="' + ("a" * 100_000),
        "password: " + ("a" * 100_000),
        'aws_session_token = "' + ("Ab12" * 25_000) + '"',
        ("a" * 50 + ".secret=") * 1_500,
        'secret="x ' * 10_000,
    ]
    for payload in adversarial:
        t0 = time.perf_counter()
        scan_text(payload, file="adv.txt")
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.3, f"slow redaction ({elapsed:.3f}s) on payload starting {payload[:40]!r}"


# ---------------------------------------------------------------------------
# 2. N-P1-7: runtime/kernel/cell_host.py (.item() scalars & TypeError on unknowns)
# ---------------------------------------------------------------------------


def test_o18_np1_7_cell_host_py39_stdlib_and_scalar_normalization(tmp_path: pathlib.Path) -> None:
    path = ROOT / "openscidesk/runtime/kernel/cell_host.py"
    src = path.read_text("utf-8")
    tree = ast.parse(src, filename=str(path), feature_version=(3, 9))
    stdlib = set(sys.stdlib_module_names) | {"__future__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                assert a.name.split(".")[0] in stdlib
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module and node.module.split(".")[0] in stdlib

    class _FakeScalar:
        def __init__(self, val: Any) -> None:
            self._val = val

        def item(self) -> Any:
            return self._val

    class _BadArray:
        def item(self) -> Any:
            raise ValueError("can only convert an array of size 1 to a Python scalar")

    out_buf = io.BytesIO()
    in_buf = io.BytesIO(
        b'{"id": 1, "ok": true, "r": {"value_id": 1}}\n'
        b'{"id": 2, "ok": true, "r": {"value_id": 2}}\n'
        b'{"id": 3, "ok": true, "r": {"value_id": 3}}\n'
    )
    pipe = cell_host.PipeHost(out_buf, in_buf)
    pipe._call("report", {"name": "n", "value": _FakeScalar(42)})
    pipe._call("report", {"name": "hr", "value": _FakeScalar(1.5)})
    pipe._call("report", {"name": "flag", "value": _FakeScalar(True)})

    frames = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
    assert frames[0]["a"]["value"] == 42 and type(frames[0]["a"]["value"]) is int
    assert frames[1]["a"]["value"] == 1.5 and type(frames[1]["a"]["value"]) is float
    assert frames[2]["a"]["value"] is True and type(frames[2]["a"]["value"]) is bool

    for bad_val in (object(), [1, 2], {"a": 1}, _BadArray()):
        with pytest.raises(TypeError):
            pipe._call("report", {"name": "bad", "value": bad_val})

    # Live kernel worker test (also tests real numpy scalars when numpy is installed).
    class _Host:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict[str, Any]]] = []

        async def call(self, run_id: str, method: str, args: dict[str, Any]) -> Any:
            self.calls.append((run_id, method, args))
            return {"ok": True}

    async def _run_live() -> None:
        mgr = LocalKernelManager(python_executable=sys.executable)
        host = _Host()
        sandbox = SandboxSpec(rw=(str(tmp_path),), network="none")
        try:
            await mgr.start("k_np1_7", "python", "default", sandbox)
            code = (
                "class _Scalar:\n"
                "    def __init__(self, v): self._v = v\n"
                "    def item(self): return self._v\n"
                "osd.report('s_int', _Scalar(42))\n"
                "osd.report('s_flt', _Scalar(0.25))\n"
                "osd.report('s_bool', _Scalar(True))\n"
                "try:\n"
                "    import numpy as np\n"
                "    osd.report('np_i64', np.int64(42))\n"
                "    osd.report('np_f32', np.float32(1.5))\n"
                "    osd.report('np_b', np.bool_(True))\n"
                "except ImportError:\n"
                "    pass\n"
            )
            evs = [e async for e in mgr.execute("k_np1_7", "r1", code, 10.0, host)]
            assert evs[-1].status == "ok", evs
            by_name = {a["name"]: a["value"] for _, m, a in host.calls if m == "report"}
            assert by_name["s_int"] == 42 and type(by_name["s_int"]) is int
            assert by_name["s_flt"] == 0.25 and type(by_name["s_flt"]) is float
            assert by_name["s_bool"] is True and type(by_name["s_bool"]) is bool
            if "np_i64" in by_name:
                assert by_name["np_i64"] == 42 and type(by_name["np_i64"]) is int
                assert by_name["np_f32"] == 1.5 and type(by_name["np_f32"]) is float
                assert by_name["np_b"] is True and type(by_name["np_b"]) is bool

            # Unknown object raises TypeError in the cell instead of silently storing string repr.
            evs_bad = [e async for e in mgr.execute("k_np1_7", "r2", "osd.report('bad', object())\n", 10.0, host)]
            assert evs_bad[-1].status == "error"
            assert "TypeError" in (evs_bad[-1].error or "")
        finally:
            await mgr.stop_all()

    asyncio.run(_run_live())


# ---------------------------------------------------------------------------
# 3. N-P1-8: review/packet.py priority order preservation
# ---------------------------------------------------------------------------


def test_o18_np1_8_packet_preserves_caller_priority_order_under_cap_and_budget() -> None:
    # Caller supplies subject-turn runs first, then newest -> oldest (12 runs total).
    runs = [
        packet.RunBlock("r_subj_1", "ok", "python", "hr = 0.72", "hr=0.72"),
        packet.RunBlock("r_subj_2", "ok", "python", "p = 0.003", "p=0.003"),
        *[packet.RunBlock(f"r_hist_{i}", "ok", "python", f"x = {i}", f"out={i}") for i in range(10, 0, -1)],
    ]
    tables = [
        packet.TableBlock(f"av_t_{i}", f"t_{i}", f"out/table_{i}.csv", 10, 3, f"col\n{i}")
        for i in range(10)
    ]
    figures = [
        packet.FigureBlock(f"av_f_{i}", f"f_{i}", f"fig/plot_{i}.png", f"fig {i}")
        for i in range(10)
    ]
    sources = [
        packet.SourceBlock(f"rv:m_{i}", f"m_{i} = {i}")
        for i in range(12)
    ]

    built = packet.build_packet(
        subject=packet.ItemBlock(10, "answer", "Primary HR = 0.72, p = 0.003."),
        runs=runs,
        tables=tables,
        figures=figures,
        sources=sources,
    )
    run_ids = [a.id for a in built.packet.anchors.values() if a.kind == "run"]
    assert run_ids == ["r_subj_1", "r_subj_2", "r_hist_10", "r_hist_9", "r_hist_8", "r_hist_7", "r_hist_6", "r_hist_5"]
    art_ids = [a.id for a in built.packet.anchors.values() if a.kind == "artifact"]
    assert art_ids[:6] == [f"av_t_{i}" for i in range(6)]
    assert art_ids[6:] == [f"av_f_{i}" for i in range(6)]
    src_ids = [a.id for a in built.packet.anchors.values() if a.kind == "source"]
    assert src_ids == [f"rv:m_{i}" for i in range(8)]

    # Tight budget: highest-priority runs are kept; an older run with a shorter header
    # must NEVER jump ahead of a skipped higher-priority run.
    long_alias_run = packet.RunBlock(
        "r_high_prio", "ok", "python", "x = 1\n" * 40, "out = 1", alias="R_SUBJECT_PRIMARY_" + "X" * 70
    )
    short_older_run = packet.RunBlock("r_older", "ok", "python", "y = 2", "out = 2", alias="R2")
    tight = packet.build_packet(
        subject=packet.ItemBlock(1, "answer", "S" * 370),
        runs=[long_alias_run, short_older_run],
        max_chars=512,
    )
    kept_runs = [a.id for a in tight.packet.anchors.values() if a.kind == "run"]
    assert kept_runs != ["r_older"], "older run must never jump ahead of highest-priority run"


# ---------------------------------------------------------------------------
# 4. N-P1-10 & P2-23: runtime/llm/providers.py
# ---------------------------------------------------------------------------


def test_o18_np1_10_legacy_claude_reserves_answer_tokens() -> None:
    for model in ("claude-sonnet-4-5", "claude-opus-4-6"):
        # 4096 max_output_tokens -> reserves 2048, budget_tokens == 2048 (NEVER 4095!)
        req_4k = LlmRequest(
            model=model, system="sys", messages=[{"role": "user", "content": "hi"}],
            max_output_tokens=4096, effort="medium", thinking=True,
        )
        b_4k = json.loads(build_anthropic_request(req_4k, base_url="https://api.anthropic.com", api_key="k", model=model).body)
        assert b_4k["thinking"] == {"type": "enabled", "budget_tokens": 2048}

        # 8192 max_output_tokens -> reserves 4096, budget_tokens == 4096
        req_8k = LlmRequest(
            model=model, system="sys", messages=[{"role": "user", "content": "hi"}],
            max_output_tokens=8192, effort="high", thinking=True,
        )
        b_8k = json.loads(build_anthropic_request(req_8k, base_url="https://api.anthropic.com", api_key="k", model=model).body)
        assert b_8k["thinking"] == {"type": "enabled", "budget_tokens": 4096}

        # 16384 max_output_tokens -> reserves at least 4096, high budget 10240 fits cleanly
        req_16k = LlmRequest(
            model=model, system="sys", messages=[{"role": "user", "content": "hi"}],
            max_output_tokens=16384, effort="high", thinking=True,
        )
        b_16k = json.loads(build_anthropic_request(req_16k, base_url="https://api.anthropic.com", api_key="k", model=model).body)
        assert b_16k["thinking"] == {"type": "enabled", "budget_tokens": 10240}
        assert b_16k["max_tokens"] - b_16k["thinking"]["budget_tokens"] >= 4096

        # < 2048 max_output_tokens -> thinking disabled
        for small_limit in (1024, 2047):
            req_small = LlmRequest(
                model=model, system="sys", messages=[{"role": "user", "content": "hi"}],
                max_output_tokens=small_limit, effort="medium", thinking=True,
            )
            b_small = json.loads(build_anthropic_request(req_small, base_url="https://api.anthropic.com", api_key="k", model=model).body)
            assert b_small["thinking"] == {"type": "disabled"}


def test_o18_p2_23_openai_and_gemini_thinking_false_and_gemini_schema_strip() -> None:
    # OpenAI reasoning models with thinking=False explicitly minimize reasoning.
    for model in ("gpt-5", "gpt-5-mini", "o3-mini", "o4-mini"):
        req_off = LlmRequest(
            model=model, system="review", messages=[{"role": "user", "content": "check"}],
            max_output_tokens=1024, effort="low", thinking=False,
        )
        resp_body = json.loads(build_openai_responses_request(req_off, base_url="https://api.openai.com", api_key="k", model=model).body)
        assert resp_body["reasoning"] == {"effort": "minimal"}
        chat_body = json.loads(build_openai_chat_request(req_off, base_url="https://api.openai.com", api_key="k", model=model).body)
        assert chat_body["reasoning_effort"] == "minimal"

    # OpenAI non-reasoning models omit reasoning keys when thinking=False.
    for model in ("gpt-4o", "gpt-4.1"):
        req_off = LlmRequest(
            model=model, system="review", messages=[{"role": "user", "content": "check"}],
            max_output_tokens=1024, effort="low", thinking=False,
        )
        resp_body = json.loads(build_openai_responses_request(req_off, base_url="https://api.openai.com", api_key="k", model=model).body)
        assert "reasoning" not in resp_body
        chat_body = json.loads(build_openai_chat_request(req_off, base_url="https://api.openai.com", api_key="k", model=model).body)
        assert "reasoning_effort" not in chat_body

    # Gemini with thinking=False sets thinkingBudget=0 and recursively strips additionalProperties.
    req_gem = LlmRequest(
        model="gemini-2.5-flash", system="review", messages=[{"role": "user", "content": "check"}],
        max_output_tokens=1024, effort="low", thinking=False,
    )
    assert _contains_key(REVIEW_OUT_SCHEMA, "additionalProperties")
    gem_body = json.loads(
        build_gemini_request(
            req_gem,
            base_url="https://generativelanguage.googleapis.com",
            api_key="k",
            model="gemini-2.5-flash",
            json_schema=REVIEW_OUT_SCHEMA,
        ).body
    )
    gen_cfg = gem_body["generationConfig"]
    assert gen_cfg["thinkingConfig"] == {"thinkingBudget": 0}
    assert gen_cfg["responseMimeType"] == "application/json"
    assert not _contains_key(gen_cfg["responseSchema"], "additionalProperties")
    assert gen_cfg["responseSchema"]["properties"]["findings"]["type"] == "array"

    # Property literally named "default" inside "properties" is preserved while schema-level keys are stripped.
    custom_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "default": {"type": "string", "default": "fallback", "examples": ["a"]},
        },
        "required": ["default"],
    }
    gem_custom = json.loads(
        build_gemini_request(
            req_gem,
            base_url="https://generativelanguage.googleapis.com",
            api_key="k",
            model="gemini-2.5-flash",
            json_schema=custom_schema,
        ).body
    )["generationConfig"]["responseSchema"]
    assert "$schema" not in gem_custom
    assert "additionalProperties" not in gem_custom
    assert "default" in gem_custom["properties"]
    assert gem_custom["properties"]["default"] == {"type": "string"}

    # End-to-end MultiProviderLlm.json() on Gemini sends cleaned responseSchema.
    seen_bodies: list[dict[str, Any]] = []

    class _GemTransport:
        async def stream_bytes(
            self, method: str, url: str, headers: Mapping[str, str], body: bytes, timeout_s: float
        ) -> AsyncIterator[bytes]:
            seen_bodies.append(json.loads(body.decode("utf-8")))
            yield (
                b'data: {"candidates":[{"content":{"parts":[{"text":"{\\"findings\\":[]}"}]},"finishReason":"STOP"}],'
                b'"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":4}}\n\n'
            )

    async def _run_gem_json() -> None:
        cfg = ProviderConfig(name="gemini", kind="gemini", base_url="https://generativelanguage.googleapis.com", api_key="k")
        llm = MultiProviderLlm(_GemTransport(), {"gemini": cfg})
        raw, end_ev = await llm.json(req_gem, REVIEW_OUT_SCHEMA)
        assert json.loads(raw.decode("utf-8")) == {"findings": []}
        assert end_ev.stop == "end"
        assert seen_bodies[0]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}
        assert not _contains_key(seen_bodies[0]["generationConfig"]["responseSchema"], "additionalProperties")

    asyncio.run(_run_gem_json())


# ---------------------------------------------------------------------------
# 5. P2-9 & P2-16: runtime/kernel/manager.py
# ---------------------------------------------------------------------------


def test_o18_p2_9_sigint_ignoring_cell_killed_and_next_cell_recovers_fast(tmp_path: pathlib.Path) -> None:
    class _Iso:
        def __init__(self) -> None:
            self.killed: list[int] = []

        def level(self) -> Literal["enforced", "partial", "none"]:
            return "partial"

        def wrap(self, argv: Sequence[str], spec: SandboxSpec) -> list[str]:
            return list(argv)

        def kill_tree(self, pid: int, grace_s: float = 2.0) -> None:
            self.killed.append(pid)

    class _Host:
        async def call(self, run_id: str, method: str, args: dict[str, Any]) -> Any:
            return {"ok": True}

    async def _run() -> None:
        iso = _Iso()
        mgr = LocalKernelManager(isolation=iso, python_executable=sys.executable, interrupt_grace_s=0.4)
        sandbox = SandboxSpec(rw=(str(tmp_path),), network="none")
        host = _Host()
        ign_code = (
            "import signal, time\n"
            "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
            "print('IGNORING', flush=True)\n"
            "time.sleep(30)\n"
        )
        try:
            # Case A: cell timeout kills SIGINT-ignoring worker and marks it dead.
            await mgr.start("k_ign_to", "python", "default", sandbox)
            pid_to = mgr.pid_of("k_ign_to")
            assert pid_to is not None
            t0 = time.monotonic()
            evs = [e async for e in mgr.execute("k_ign_to", "r_to", ign_code, 0.3, host)]
            elapsed = time.monotonic() - t0
            assert elapsed < 2.5, f"timeout took {elapsed:.2f}s"
            assert evs[-1].kind == "done" and evs[-1].status == "error"
            assert pid_to in iso.killed
            assert not _pid_alive(pid_to)

            # Next execute immediately raises KernelLostError instead of hanging 12+s.
            t1 = time.monotonic()
            with pytest.raises(KernelLostError):
                async for _ in mgr.execute("k_ign_to", "r_after", "1 + 1\n", 5.0, host):
                    pass
            assert (time.monotonic() - t1) < 0.2

            # Clean restart executes next cell immediately.
            await mgr.start("k_ign_to", "python", "default", sandbox)
            evs_ok = [e async for e in mgr.execute("k_ign_to", "r_ok", "1 + 1\n", 5.0, host)]
            assert evs_ok[-1].status == "ok"
            assert any(e.kind == "display" and e.text == "2" for e in evs_ok)

            # Case B: explicit interrupt() on SIGINT-ignoring cell kills worker after grace timeout.
            await mgr.start("k_ign_int", "python", "default", sandbox)
            pid_int = mgr.pid_of("k_ign_int")
            assert pid_int is not None
            ready = asyncio.Event()

            async def _run_ign() -> list[CellEvent]:
                out: list[CellEvent] = []
                async for ev in mgr.execute("k_ign_int", "r_int", ign_code, 30.0, host):
                    out.append(ev)
                    if ev.kind == "stdout" and "IGNORING" in ev.text:
                        ready.set()
                return out

            task = asyncio.create_task(_run_ign())
            await asyncio.wait_for(ready.wait(), timeout=5.0)
            t2 = time.monotonic()
            await mgr.interrupt("k_ign_int")
            evs_int = await asyncio.wait_for(task, timeout=2.5)
            assert (time.monotonic() - t2) < 2.5
            assert evs_int[-1].kind == "done" and evs_int[-1].status == "error"
            assert pid_int in iso.killed
            assert not _pid_alive(pid_int)
        finally:
            await mgr.stop_all()

    asyncio.run(_run())


def test_o18_p2_16_kernel_start_refuses_synthetic_and_missing_roots(tmp_path: pathlib.Path) -> None:
    async def _run() -> None:
        mgr = LocalKernelManager(python_executable=sys.executable)
        try:
            for bad_root in (
                "v063://project/p1",
                "v063://project/default",
                "s3://bucket/study",
                str(tmp_path / "does_not_exist"),
            ):
                with pytest.raises(ValueError, match="existing local directory"):
                    await mgr.start("k_bad", "python", "default", SandboxSpec(rw=(bad_root,), network="none"))
                assert mgr.pid_of("k_bad") is None
        finally:
            await mgr.stop_all()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. P2-18: runtime/llm/client.py exact & dated/tag suffix pricing + claude-fable-5-2
# ---------------------------------------------------------------------------


def test_o18_p2_18_strict_pricing_lookup_and_claude_fable_5_2() -> None:
    class _NoopTransport:
        async def stream_bytes(
            self, method: str, url: str, headers: Mapping[str, str], body: bytes, timeout_s: float
        ) -> AsyncIterator[bytes]:
            if False:
                yield b""

    llm = MultiProviderLlm(_NoopTransport(), {})

    # Unlisted variants must NEVER be mispriced by loose prefix match.
    for unknown in (
        "gpt-5-pro",
        "gpt-5.5",
        "gpt-5-turbo",
        "gpt-5-mini-pro",
        "claude-sonnet-5-9",
        "claude-opus-4-9",
        "gemini-3-ultra",
    ):
        assert llm.price(unknown) is None, f"unexpected price match for {unknown!r}"

    # Exact and dated / -latest / -preview suffix matches work.
    assert llm.price("gpt-5") == DEFAULT_PRICES["gpt-5"]
    assert llm.price("openai/gpt-5") == DEFAULT_PRICES["gpt-5"]
    assert llm.price("gpt-5-2025-08-07") == DEFAULT_PRICES["gpt-5"]
    assert llm.price("gpt-5-mini-2025-08-07") == DEFAULT_PRICES["gpt-5-mini"]
    assert llm.price("claude-opus-4-5-20251101") == DEFAULT_PRICES["claude-opus-4-5"]
    assert llm.price("claude-sonnet-4-5-latest") == DEFAULT_PRICES["claude-sonnet-4-5"]
    assert llm.price("gemini-3-pro-preview") == DEFAULT_PRICES["gemini-3-pro"]
    assert llm.price("gemini-2.5-pro-preview-05-06") == DEFAULT_PRICES["gemini-2.5-pro"]

    # claude-fable-5-2 pricing entry present and exact.
    fable = llm.price("claude-fable-5-2")
    assert fable == Price(8_000_000, 40_000_000, 200_000, 16_000_000)
    assert llm.price("anthropic/claude-fable-5-2") == fable
    assert llm.price("claude-fable-5-2-20261201") == fable
