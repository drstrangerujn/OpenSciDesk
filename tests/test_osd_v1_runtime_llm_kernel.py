"""Tests for OpenSciDesk v1.0 Wave 3C: LlmPort & KernelPort runtime implementations."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import pathlib
import signal
import sys
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any, Literal

import pytest

from openscidesk.runtime.kernel.manager import (
    KernelLostError,
    LocalKernelManager,
    default_r_command_stub,
)
from openscidesk.runtime.llm import (
    ANTHROPIC_CACHE_5M,
    LlmClientError,
    LlmStallTimeoutError,
    MultiProviderLlm,
    ProviderConfig,
    SseParser,
    build_anthropic_request,
    build_gemini_request,
    build_openai_chat_request,
    build_openai_responses_request,
    sanitize_anthropic_messages,
)
from openscidesk.runtime.ports import CellEvent, LlmEvent, LlmRequest, SandboxSpec

ROOT = pathlib.Path(__file__).resolve().parents[1]

WAVE3C_FILES = (
    "openscidesk/runtime/llm/__init__.py",
    "openscidesk/runtime/llm/sse.py",
    "openscidesk/runtime/llm/providers.py",
    "openscidesk/runtime/llm/client.py",
    "openscidesk/runtime/kernel/__init__.py",
    "openscidesk/runtime/kernel/worker.py",
    "openscidesk/runtime/kernel/manager.py",
)


# ---------------------------------------------------------------------------
# Helpers & mock transports
# ---------------------------------------------------------------------------


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


class _ChunkedTransport:
    def __init__(self, payload: bytes, *, chunk_size: int | None = None) -> None:
        self.payload, self.chunk_size = payload, chunk_size
        self.seen_requests: list[tuple[str, str, dict[str, str], bytes, float]] = []

    async def stream_bytes(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes, timeout_s: float
    ) -> AsyncIterator[bytes]:
        self.seen_requests.append((method, url, dict(headers), body, timeout_s))
        if self.chunk_size is None:
            yield self.payload
            return
        for i in range(0, len(self.payload), self.chunk_size):
            yield self.payload[i : i + self.chunk_size]


class _StallingTransport:
    def __init__(self, first_chunk: bytes = b"", block_close: bool = False) -> None:
        self.first_chunk, self.block_close = first_chunk, block_close
        self.started = asyncio.Event()

    async def stream_bytes(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes, timeout_s: float
    ) -> AsyncIterator[bytes]:
        try:
            if self.first_chunk:
                yield self.first_chunk
            self.started.set()
            await asyncio.sleep(30.0)
        finally:
            if self.block_close:
                await asyncio.sleep(5.0)


class _FailingTransport:
    def __init__(self, message: str) -> None:
        self.message = message

    async def stream_bytes(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes, timeout_s: float
    ) -> AsyncIterator[bytes]:
        if False:
            yield b""
        raise RuntimeError(self.message)


class _RecordingCellHost:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def call(self, run_id: str, method: str, args: dict[str, Any]) -> Any:
        self.calls.append((run_id, method, args))
        if method == "report":
            return {"value_id": len(self.calls), "name": args.get("name")}
        if method == "save":
            return f"artifact:{args.get('path')}"
        return {"ok": True, "method": method}


class _RecordingIsolation:
    def __init__(self) -> None:
        self.wrapped: list[list[str]] = []
        self.killed: list[int] = []

    def level(self) -> Literal["enforced", "partial", "none"]:
        return "partial"

    def wrap(self, argv: Sequence[str], spec: SandboxSpec) -> list[str]:
        cmd = list(argv)
        self.wrapped.append(cmd)
        return cmd

    def kill_tree(self, pid: int, grace_s: float = 2.0) -> None:
        self.killed.append(pid)


# ---------------------------------------------------------------------------
# Sample provider SSE streams (with multi-byte UTF-8, comments, CRLF/LF)
# ---------------------------------------------------------------------------

ANTHROPIC_SSE = (
    b": keepalive comment\r\n\r\n"
    b"event: message_start\r\n"
    b'data: {"type":"message_start","message":{"id":"msg_1","usage":{"input_tokens":120,"cache_read_input_tokens":40}}}\r\n\r\n'
    b"event: content_block_start\r\n"
    b'data: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}\r\n\r\n'
    b"event: content_block_delta\r\n"
    b'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"Check HR "}}\r\n\r\n'
    b"event: content_block_delta\r\n"
    b'data: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"sig_part1_"}}\r\n\r\n'
    b"event: content_block_delta\r\n"
    b'data: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"sig_part2"}}\r\n\r\n'
    b"event: content_block_stop\r\n"
    b'data: {"type":"content_block_stop","index":0}\r\n\r\n'
    b"event: content_block_start\r\n"
    b'data: {"type":"content_block_start","index":1,"content_block":{"type":"text","text":""}}\r\n\r\n'
    b"event: content_block_delta\r\n"
    + (
        'data: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"结果：p<0.01 🔬"}}\r\n\r\n'
    ).encode("utf-8")
    + b"event: content_block_stop\r\n"
    b'data: {"type":"content_block_stop","index":1}\r\n\r\n'
    b"event: content_block_start\r\n"
    b'data: {"type":"content_block_start","index":2,"content_block":{"type":"tool_use","id":"toolu_1","name":"run_cell","input":{}}}\r\n\r\n'
    b"event: content_block_delta\r\n"
    b'data: {"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":"{\\"code\\": \\"x="}}\r\n\r\n'
    b"event: content_block_delta\r\n"
    b'data: {"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":"42\\"}"}}\r\n\r\n'
    b"event: content_block_stop\r\n"
    b'data: {"type":"content_block_stop","index":2}\r\n\r\n'
    b"event: message_delta\r\n"
    b'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":55}}\r\n\r\n'
    b"event: message_stop\r\n"
    b'data: {"type":"message_stop"}\r\n\r\n'
)

OPENAI_RESPONSES_SSE = (
    b": ping\n\n"
    b"event: response.reasoning_summary_text.delta\n"
    b'data: {"type":"response.reasoning_summary_text.delta","delta":"Step 1"}\n\n'
    b"event: response.output_text.delta\n"
    + ('data: {"type":"response.output_text.delta","delta":"均值=3.14 🧪"}\n\n').encode("utf-8")
    + b"event: response.output_item.added\n"
    b'data: {"type":"response.output_item.added","output_index":1,"item":{"id":"fc_1","call_id":"call_oai_1","type":"function_call","name":"calc"}}\n\n'
    b"event: response.function_call_arguments.delta\n"
    b'data: {"type":"response.function_call_arguments.delta","item_id":"fc_1","delta":"{\\"n\\":"}\n\n'
    b"event: response.function_call_arguments.delta\n"
    b'data: {"type":"response.function_call_arguments.delta","item_id":"fc_1","delta":"10}"}\n\n'
    b"event: response.function_call_arguments.done\n"
    b'data: {"type":"response.function_call_arguments.done","item_id":"fc_1","name":"calc","arguments":"{\\"n\\":10}"}\n\n'
    b"event: response.completed\n"
    b'data: {"type":"response.completed","response":{"usage":{"input_tokens":80,"output_tokens":25,"input_tokens_details":{"cached_tokens":16}}}}\n\n'
)

OPENAI_CHAT_SSE = (
    b'data: {"choices":[{"index":0,"delta":{"content":"Hello "}}]}\n\n'
    + ('data: {"choices":[{"index":0,"delta":{"content":"世界","tool_calls":[{"index":0,"id":"call_c1","function":{"name":"lookup","arguments":"{\\"q\\":\\""}}]}}]}\n\n').encode("utf-8")
    + b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"tp53\\"}"}}]},"finish_reason":"tool_calls"}]}\n\n'
    b'data: {"choices":[],"usage":{"prompt_tokens":50,"completion_tokens":15,"prompt_tokens_details":{"cached_tokens":10}}}\n\n'
    b"data: [DONE]\n\n"
)

GEMINI_SSE = (
    b": comment\r\n\r\n"
    b'data: {"candidates":[{"content":{"parts":[{"thought":true,"text":"Evaluating cox model","thoughtSignature":"Cg10aG91Z2h0X3NpZzE="}]}}]}\r\n\r\n'
    + (
        'data: {"candidates":[{"content":{"parts":[{"text":"风险比 HR=0.72 📊"}]}}]}\r\n\r\n'
    ).encode("utf-8")
    + b'data: {"candidates":[{"content":{"parts":[{"functionCall":{"name":"stat_test","args":{"alpha":0.05}},"thoughtSignature":"Cg10aG91Z2h0X3NpZzI="}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":90,"candidatesTokenCount":30,"thoughtsTokenCount":12,"cachedContentTokenCount":20}}\r\n\r\n'
)


# ---------------------------------------------------------------------------
# 1. SSE chunk-split invariance & provider codec tests
# ---------------------------------------------------------------------------


def test_sse_parser_multiline_comments_crlf_and_split_utf8() -> None:
    raw = (
        b"\xef\xbb\xbf"
        b": ignore me\r\n"
        b"event: custom\r\n"
        b"id: 42\r\n"
        b"retry: 1500\r\n"
        + "data: line1-中文\r\n".encode("utf-8")
        + "data: line2-🧬\n\n".encode("utf-8")
    )
    whole_parser = SseParser()
    whole = whole_parser.feed(raw) + whole_parser.finish()

    byte_parser = SseParser()
    by_byte = []
    for idx in range(len(raw)):
        by_byte.extend(byte_parser.feed(raw[idx : idx + 1]))
    by_byte.extend(byte_parser.finish())

    assert by_byte == whole
    assert len(whole) == 1
    assert whole[0].event == "custom"
    assert whole[0].id == "42"
    assert whole[0].retry == 1500
    assert whole[0].data == "line1-中文\nline2-🧬"


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        ("anthropic", ANTHROPIC_SSE),
        ("openai_responses", OPENAI_RESPONSES_SSE),
        ("openai_chat", OPENAI_CHAT_SSE),
        ("gemini", GEMINI_SSE),
    ],
)
def test_provider_sse_byte_by_byte_equals_whole_frame(
    kind: Literal["anthropic", "openai_responses", "openai_chat", "gemini"],
    payload: bytes,
) -> None:
    async def _collect(chunk_size: int | None) -> list[LlmEvent]:
        cfg = ProviderConfig(
            name=kind,
            kind=kind,
            base_url="https://api.example.test",
            api_key="sk-test-synthetic-key-00000000000000",
        )
        llm = MultiProviderLlm(_ChunkedTransport(payload, chunk_size=chunk_size), {kind: cfg})
        req = LlmRequest(
            model=f"{kind}/test-model",
            system="You are a careful biostatistician.",
            messages=[{"role": "user", "content": "Analyze"}],
            max_output_tokens=2048,
        )
        return [ev async for ev in llm.stream(req)]

    whole_events = _run(_collect(None))
    byte_events = _run(_collect(1))
    assert byte_events == whole_events

    # Check provider-specific invariants.
    end_events = [e for e in whole_events if e.kind == "end"]
    assert len(end_events) == 1
    assert end_events[0].stop == "tool_use"

    if kind == "anthropic":
        raw_thinking = [json.loads(e.raw.decode("utf-8")) for e in whole_events if e.kind == "thinking" and e.raw is not None]
        assert any(blk.get("type") == "thinking" and blk.get("signature") == "sig_part1_sig_part2" and blk.get("thinking") == "Check HR " for blk in raw_thinking)
        assert any(e.kind == "text" and "结果：p<0.01 🔬" in e.text for e in whole_events)
        assert any(e.kind == "tool_call" and e.tool == {"id": "toolu_1", "name": "run_cell", "args": {"code": "x=42"}} for e in whole_events)
        assert end_events[0].usage == (120, 55, 40, 0)
    elif kind == "openai_responses":
        assert any(e.kind == "thinking" and e.text == "Step 1" for e in whole_events)
        assert any(e.kind == "text" and "均值=3.14 🧪" in e.text for e in whole_events)
        assert any(e.kind == "tool_call" and e.tool == {"id": "call_oai_1", "name": "calc", "args": {"n": 10}} for e in whole_events)
        assert end_events[0].usage == (64, 25, 16, 0)
    elif kind == "openai_chat":
        assert "".join(e.text for e in whole_events if e.kind == "text") == "Hello 世界"
        assert any(e.kind == "tool_call" and e.tool == {"id": "call_c1", "name": "lookup", "args": {"q": "tp53"}} for e in whole_events)
        assert end_events[0].usage == (40, 15, 10, 0)
    elif kind == "gemini":
        sig_blocks = [json.loads(e.raw.decode("utf-8")) for e in whole_events if e.raw is not None]
        assert any(b.get("thoughtSignature") == "Cg10aG91Z2h0X3NpZzE=" for b in sig_blocks)
        assert any(b.get("thoughtSignature") == "Cg10aG91Z2h0X3NpZzI=" and "functionCall" in b for b in sig_blocks)
        assert any(e.kind == "text" and "风险比 HR=0.72 📊" in e.text for e in whole_events)
        assert end_events[0].usage == (70, 42, 20, 0)


def test_request_builders_headers_cache_prefix_no_temperature_and_empty_guard() -> None:
    req = LlmRequest(
        model="claude-sonnet-4-5",
        system="Rigorous research rules.",
        messages=[
            {"role": "user", "content": "First"},
            {"role": "assistant", "content": ""},
            {"role": "assistant", "content": [{"type": "text", "text": "   "}]},
            {"role": "user", "content": "Second"},
        ],
        max_output_tokens=4096,
        tools=[{"name": "run_cell", "description": "Execute Python", "parameters": {"type": "object", "properties": {"code": {"type": "string"}}}}],
        effort="medium",
        thinking=True,
    )
    assert "temperature" not in LlmRequest.__struct_fields__

    # Anthropic: 5m cache_control default (no extended-cache-ttl beta), rolling message breakpoint, thinking enabled, non-empty content guard, no temperature.
    anth = build_anthropic_request(req, base_url="https://api.anthropic.com/v1", api_key="sk-test-anthropic-key-1234567890", model="claude-sonnet-4-5")
    assert anth.url == "https://api.anthropic.com/v1/messages"
    assert "anthropic-beta" not in {k.lower() for k in anth.headers}
    anth_body = json.loads(anth.body.decode("utf-8"))
    assert "temperature" not in anth_body
    assert anth_body["system"][0]["cache_control"] == ANTHROPIC_CACHE_5M
    assert anth_body["tools"][-1]["cache_control"] == ANTHROPIC_CACHE_5M
    assert anth_body["messages"][-1]["content"][-1]["cache_control"] == ANTHROPIC_CACHE_5M
    assert anth_body["thinking"]["type"] == "enabled"
    assert len(anth_body["messages"]) == 1 and anth_body["messages"][0]["role"] == "user"
    assert [b["text"] for b in anth_body["messages"][0]["content"]] == ["First", "Second"]
    assert sanitize_anthropic_messages([{"role": "assistant", "content": ""}]) == []

    # OpenAI Responses & Chat: `developer` system prefix, no temperature.
    oai_resp = build_openai_responses_request(req, base_url="https://api.openai.com/v1", api_key="sk-test-openai-key-1234567890", model="gpt-5")
    oai_resp_body = json.loads(oai_resp.body.decode("utf-8"))
    assert "temperature" not in oai_resp_body and oai_resp_body["input"][0] == {"role": "developer", "content": "Rigorous research rules."}

    oai_chat = build_openai_chat_request(req, base_url="https://api.openai.com/v1", api_key="sk-test-openai-key-1234567890", model="gpt-5")
    oai_chat_body = json.loads(oai_chat.body.decode("utf-8"))
    assert "temperature" not in oai_chat_body and oai_chat_body["messages"][0] == {"role": "developer", "content": "Rigorous research rules."}

    # Gemini: systemInstruction, API key in header (never URL), no temperature.
    gem = build_gemini_request(req, base_url="https://generativelanguage.googleapis.com/v1beta", api_key="AIza-test-gemini-key-12345678901234567890", model="gemini-2.5-pro")
    assert "AIza" not in gem.url and gem.headers["x-goog-api-key"] == "AIza-test-gemini-key-12345678901234567890"
    gem_body = json.loads(gem.body.decode("utf-8"))
    assert "temperature" not in gem_body.get("generationConfig", {})
    assert gem_body["systemInstruction"] == {"parts": [{"text": "Rigorous research rules."}]}


def test_llm_stall_timeout_fast_cancel_key_redaction_and_json_mode() -> None:
    secret_key = "sk-test-super-secret-value-999999999"
    cfg = ProviderConfig(name="openai", kind="openai_chat", base_url="https://api.openai.com/v1", api_key=secret_key, models=("gpt-5",))
    req = LlmRequest(model="gpt-5", system="sys", messages=[{"role": "user", "content": "hi"}], max_output_tokens=256, timeout_s=5.0)

    # 1. Stall timeout triggers cleanly.
    async def _check_stall() -> None:
        llm = MultiProviderLlm(_StallingTransport(), {"openai": cfg}, stall_timeout_s=0.05)
        t0 = time.monotonic()
        with pytest.raises(LlmStallTimeoutError):
            async for _ in llm.stream(req):
                pass
        assert (time.monotonic() - t0) < 0.5

    _run(_check_stall())

    # 2. asyncio.Task.cancel() cancels active stream in < 50 ms even if close blocks.
    async def _check_fast_cancel() -> None:
        transport = _StallingTransport(
            first_chunk=b'data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n',
            block_close=True,
        )
        llm = MultiProviderLlm(transport, {"openai": cfg}, stall_timeout_s=5.0)
        got_first = asyncio.Event()

        async def _consume() -> None:
            async for ev in llm.stream(req):
                if ev.kind == "text":
                    got_first.set()

        task = asyncio.create_task(_consume())
        await asyncio.wait_for(transport.started.wait(), timeout=1.0)
        await asyncio.wait_for(got_first.wait(), timeout=1.0)

        t0 = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert elapsed_ms < 50.0, f"cancel took {elapsed_ms:.1f} ms (>= 50 ms)"

    _run(_check_fast_cancel())

    # 3. API keys are redacted from errors.
    async def _check_redaction() -> None:
        bad = _FailingTransport(f"401 Unauthorized with header Bearer {secret_key}")
        llm = MultiProviderLlm(bad, {"openai": cfg})
        with pytest.raises(LlmClientError) as ei:
            async for _ in llm.stream(req):
                pass
        assert secret_key not in str(ei.value)
        assert "[REDACTED]" in str(ei.value)

    _run(_check_redaction())

    # 4. Structured json() mode + count() + price() + models().
    async def _check_json_and_meta() -> None:
        json_sse = (
            b'data: {"choices":[{"index":0,"delta":{"content":"{\\"hr\\": 0.72, \\"ok\\": true}"},"finish_reason":"stop"}]}\n\n'
            b'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":8}}\n\n'
            b"data: [DONE]\n\n"
        )
        llm = MultiProviderLlm(_ChunkedTransport(json_sse), {"openai": cfg})
        schema = {
            "type": "object",
            "required": ["hr", "ok"],
            "properties": {"hr": {"type": "number"}, "ok": {"type": "boolean"}},
        }
        raw, end_ev = await llm.json(req, schema)
        assert json.loads(raw.decode("utf-8")) == {"hr": 0.72, "ok": True}
        assert end_ev.stop == "end"
        assert llm.count(req) >= 1
        assert llm.price("gpt-5") is not None
        assert await llm.models("openai") == ["gpt-5"]

        # Invalid schema returns schema_failed.
        bad_raw, bad_end = await llm.json(req, {"type": "object", "required": ["missing_field"]})
        assert bad_raw == b""
        assert bad_end.stop == "schema_failed"

    _run(_check_json_and_meta())


# ---------------------------------------------------------------------------
# 2. Live persistent Python kernel tests
# ---------------------------------------------------------------------------


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def test_live_kernel_state_variables_osd_report_large_stdout_interrupt_kill_and_stop(
    tmp_path: pathlib.Path,
) -> None:
    async def _scenario() -> None:
        iso = _RecordingIsolation()
        mgr = LocalKernelManager(isolation=iso, python_executable=sys.executable, max_event_queue=32)
        sandbox = SandboxSpec(rw=(str(tmp_path),), network="none")
        host = _RecordingCellHost()
        kid = "k_test_live"

        try:
            await mgr.start(kid, "python", "default", sandbox)
            assert len(iso.wrapped) == 1
            worker_pid = mgr.pid_of(kid)
            assert worker_pid is not None and _pid_alive(worker_pid)

            # Cell 1: define x = 41
            ev1 = [ev async for ev in mgr.execute(kid, "r1", "x = 41\n", 10.0, host)]
            assert ev1[-1].kind == "done" and ev1[-1].status == "ok"

            # Cell 2: compute x + 1 -> 42
            ev2 = [ev async for ev in mgr.execute(kid, "r2", "x + 1\n", 10.0, host)]
            assert any(e.kind == "display" and e.text == "42" for e in ev2)
            assert ev2[-1].kind == "done" and ev2[-1].status == "ok"

            # variables() lists x
            vlist = await mgr.variables(kid)
            vmap = {v.name: v for v in vlist}
            assert "x" in vmap
            assert vmap["x"].type == "int"
            assert vmap["x"].summary == "41"

            # env_lock() returns valid canonical lock JSON
            lock_data = json.loads((await mgr.env_lock(kid)).decode("utf-8"))
            assert lock_data["lang"] == "python"
            assert isinstance(lock_data["packages"], list)

            # osd.report("hr", 0.72) + large stdout (>512 KB) without deadlock
            big_code = (
                "for _i in range(64):\n"
                "    print('A' * 8192)\n"
                "osd.report('hr', 0.72, unit='ratio', n=120, ci=(0.55, 0.94), p=0.012, method='cox')\n"
                "print('AFTER_REPORT')\n"
            )
            ev3 = [ev async for ev in mgr.execute(kid, "r3", big_code, 15.0, host)]
            assert ev3[-1].kind == "done" and ev3[-1].status == "ok"
            total_stdout = "".join(e.text for e in ev3 if e.kind == "stdout")
            assert len(total_stdout) > 512 * 1024
            assert "AFTER_REPORT" in total_stdout
            assert any(
                run_id == "r3"
                and method == "report"
                and args.get("name") == "hr"
                and args.get("value") == 0.72
                for run_id, method, args in host.calls
            )

            # Start time.sleep(30), interrupt(), assert <2s AND x is still 41!
            sleep_started = asyncio.Event()

            async def _run_sleep() -> list[CellEvent]:
                out: list[CellEvent] = []
                async for ev in mgr.execute(
                    kid,
                    "r_sleep",
                    "import time\nprint('SLEEPING', flush=True)\ntime.sleep(30)\n",
                    35.0,
                    host,
                ):
                    out.append(ev)
                    if ev.kind == "stdout" and "SLEEPING" in ev.text:
                        sleep_started.set()
                return out

            sleep_task = asyncio.create_task(_run_sleep())
            await asyncio.wait_for(sleep_started.wait(), timeout=5.0)
            t0 = time.monotonic()
            await mgr.interrupt(kid)
            sleep_events = await asyncio.wait_for(sleep_task, timeout=2.0)
            elapsed_s = time.monotonic() - t0
            assert elapsed_s < 2.0, f"interrupt took {elapsed_s:.2f}s"
            assert sleep_events[-1].kind == "done"
            assert sleep_events[-1].status == "interrupted"

            # Verify x is STILL 41 after interrupt!
            ev_after = [ev async for ev in mgr.execute(kid, "r_after", "x\n", 10.0, host)]
            assert any(e.kind == "display" and e.text == "41" for e in ev_after)
            assert ev_after[-1].kind == "done" and ev_after[-1].status == "ok"

            # Spawn a background child process inside the worker, then stop() and verify 0 orphans.
            grandchild_file = tmp_path / "grandchild.pid"
            spawn_code = (
                "import subprocess, sys, pathlib\n"
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                f"pathlib.Path({str(grandchild_file)!r}).write_text(str(p.pid))\n"
            )
            ev_spawn = [ev async for ev in mgr.execute(kid, "r_spawn", spawn_code, 10.0, host)]
            assert ev_spawn[-1].status == "ok"
            grandchild_pid = int(grandchild_file.read_text("utf-8").strip())
            assert _pid_alive(grandchild_pid)

            await mgr.stop(kid)
            await asyncio.sleep(0.1)
            assert not _pid_alive(worker_pid)
            assert not _pid_alive(grandchild_pid)
            assert worker_pid in iso.killed

            # Crash (SIGKILL) test: clean error/lost without silent re-execution.
            kid2 = "k_test_kill"
            await mgr.start(kid2, "python", "default", sandbox)
            pid2 = mgr.pid_of(kid2)
            assert pid2 is not None
            marker = tmp_path / "exec_count.txt"
            kill_ready = asyncio.Event()

            async def _run_to_kill() -> list[CellEvent]:
                out: list[CellEvent] = []
                code = (
                    "import pathlib, time\n"
                    f"p = pathlib.Path({str(marker)!r})\n"
                    "p.write_text((p.read_text() if p.exists() else '') + '1')\n"
                    "print('KILL_ME', flush=True)\n"
                    "time.sleep(30)\n"
                )
                async for ev in mgr.execute(kid2, "r_kill", code, 30.0, host):
                    out.append(ev)
                    if ev.kind == "stdout" and "KILL_ME" in ev.text:
                        kill_ready.set()
                return out

            kill_task = asyncio.create_task(_run_to_kill())
            await asyncio.wait_for(kill_ready.wait(), timeout=5.0)
            os.kill(pid2, signal.SIGKILL)
            kill_events = await asyncio.wait_for(kill_task, timeout=5.0)
            assert kill_events[-1].kind == "done"
            assert kill_events[-1].status == "error"
            assert kill_events[-1].error is not None and "lost" in kill_events[-1].error.lower()
            # Executed exactly once (no silent re-run).
            assert marker.read_text("utf-8") == "1"

            # Subsequent execution on lost kernel fails explicitly rather than silently restarting.
            with pytest.raises(KernelLostError):
                async for _ in mgr.execute(kid2, "r_after_kill", "1+1", 5.0, host):
                    pass

            await mgr.stop(kid2)
            assert not _pid_alive(pid2)
        finally:
            await mgr.stop_all()

    _run(_scenario())


def test_r_kernel_driver_hook_stub() -> None:
    sandbox = SandboxSpec(rw=("/tmp",), network="none")
    cmd = default_r_command_stub("", sandbox)
    assert cmd[0] == "Rscript"


# ---------------------------------------------------------------------------
# 3. Python 3.9 syntax, pure-stdlib, LOC cap & layer boundary guards
# ---------------------------------------------------------------------------


def test_worker_is_py39_pure_stdlib_and_all_files_within_loc_cap() -> None:
    worker_path = ROOT / "openscidesk/runtime/kernel/worker.py"
    src = worker_path.read_text("utf-8")

    # Valid Python 3.9 syntax!
    tree = ast.parse(src, filename=str(worker_path), feature_version=(3, 9))
    assert tree is not None

    # 100% pure stdlib static imports!
    stdlib = set(sys.stdlib_module_names) | {"__future__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in stdlib, f"non-stdlib import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "worker.py must not use relative package imports"
            assert node.module and node.module.split(".")[0] in stdlib, (
                f"non-stdlib import: {node.module}"
            )

    # Every Wave 3C file (including this test module) <= 650 LOC.
    for rel in (*WAVE3C_FILES, "tests/test_osd_v1_runtime_llm_kernel.py"):
        lines = len((ROOT / rel).read_text("utf-8").splitlines())
        assert lines <= 650, f"{rel} has {lines} LOC (> 650)"
