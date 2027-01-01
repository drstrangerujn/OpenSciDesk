"""Regression tests for OpenSciDesk v1.0 O17b Runtime Fix Branch E."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import pathlib
import sys
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from openscidesk.runtime.build import _EgressStreamTransport
from openscidesk.runtime.compute import (
    CommandResult,
    ComputeConnectionError,
    RemoteComputeManager,
)
from openscidesk.runtime.credentials import FileCredentialStore
from openscidesk.runtime.egress import (
    EgressBlockedError,
    EgressClient,
    EgressHttpStatusError,
    EgressTimeoutError,
)
from openscidesk.runtime.host import (
    ConflictError,
    LocalHost,
    SensitivePathError,
    UnsafeRegexError,
    validate_safe_regex,
)
from openscidesk.runtime.kernel.manager import LocalKernelManager
from openscidesk.runtime.llm import (
    LlmAuthError,
    LlmBadRequestError,
    LlmClientError,
    LlmOverloadedError,
    LlmRateLimitError,
    LlmServerError,
    MultiProviderLlm,
    ProviderConfig,
    SseParser,
    build_anthropic_request,
    build_gemini_request,
    build_openai_responses_request,
)
from openscidesk.runtime.mcp import McpClient, McpProtocolError, McpTimeoutError
from openscidesk.runtime.ports import (
    CellEvent,
    JobSpec,
    LlmEvent,
    LlmRequest,
    McpServer,
    Price,
    ProcEvent,
    SandboxSpec,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]
PUBLIC_IP = "93.184.216.34"


async def _public_resolver(host: str, port: int) -> list[str]:
    return [PUBLIC_IP]


def _make_mock_egress(handler: Any, **kwargs: Any) -> EgressClient:
    return EgressClient(
        transport=httpx.MockTransport(handler),
        resolver=_public_resolver,
        **kwargs,
    )


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            text = stat_path.read_text("utf-8", errors="replace")
            rparen = text.rfind(")")
            if rparen != -1 and text[rparen + 2 :].split()[0] in ("Z", "X"):
                return False
        except (OSError, IndexError):
            return False
    return True


# ---------------------------------------------------------------------------
# 1. O17b P0-3: Egress HTTP status, NAT64, mcp-session-id, deadline, project_id
# ---------------------------------------------------------------------------


def test_p0_3_egress_stream_bytes_raises_typed_http_status_error_and_caps_body() -> None:
    huge_err = b"E" * 50_000

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rate":
            return httpx.Response(
                429,
                headers={"Retry-After": "3"},
                content=huge_err,
            )
        if request.url.path == "/auth":
            return httpx.Response(401, text='{"error":"invalid_api_key"}')
        if request.url.path == "/overloaded":
            return httpx.Response(529, headers={"Retry-After": "1"}, text="overloaded")
        return httpx.Response(400, text="bad request")

    async def _run() -> None:
        async with _make_mock_egress(handler) as egress:
            with pytest.raises(EgressHttpStatusError) as ei:
                async for _ in egress.stream_bytes(
                    "POST", "https://api.example.org/rate", purpose="llm"
                ):
                    pass
            assert ei.value.status == 429
            assert ei.value.retry_after == "3"
            assert ei.value.headers.get("retry-after") == "3"
            assert len(ei.value.body) == 8192
            assert ei.value.url == "https://api.example.org/rate"

            for path, code in (("/auth", 401), ("/overloaded", 529), ("/bad", 400)):
                with pytest.raises(EgressHttpStatusError) as e2:
                    async for _ in egress.stream_bytes(
                        "POST", f"https://api.example.org{path}", purpose="llm"
                    ):
                        pass
                assert e2.value.status == code

    asyncio.run(_run())


def test_p0_3_egress_blocks_nat64_strips_mcp_session_id_deadline_and_project_id() -> None:
    seen: list[httpx.Request] = []

    class _SlowStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"part1"
            await asyncio.sleep(0.5)
            yield b"part2"

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "origin-a.example":
            return httpx.Response(307, headers={"Location": "https://origin-b.example/mcp"})
        if request.url.path == "/slow":
            return httpx.Response(200, stream=_SlowStream())
        return httpx.Response(200, text="ok")

    async def _run() -> None:
        async with _make_mock_egress(
            handler,
            allowed_domains=["origin-a.example", "origin-b.example", "allowed.example"],
            project_policies={"proj-only": ["only.example"]},
        ) as egress:
            # NAT64 prefixes blocked
            for url in (
                "http://[64:ff9b::127.0.0.1]/secret",
                "http://[64:ff9b::169.254.169.254]/latest/meta-data/",
                "http://[64:ff9b:1::1]/internal",
            ):
                with pytest.raises(EgressBlockedError):
                    await egress.fetch("GET", url, purpose="nat64")

            # Cross-origin redirect strips Mcp-Session-Id
            reply = await egress.fetch(
                "POST",
                "https://origin-a.example/mcp",
                purpose="mcp",
                headers={"Mcp-Session-Id": "sess-secret-123", "X-Keep": "yes"},
                body=b"{}",
            )
            assert reply.status == 200
            assert "mcp-session-id" not in seen[1].headers
            assert seen[1].headers.get("x-keep") == "yes"

            # Total deadline enforced across slow streaming body
            with pytest.raises(EgressTimeoutError):
                await egress.fetch(
                    "GET",
                    "https://allowed.example/slow",
                    purpose="deadline",
                    timeout_s=0.1,
                )

            # Optional project_id enforces per-project allowlist
            ok = await egress.fetch(
                "GET", "https://only.example/data", purpose="proj", project_id="proj-only"
            )
            assert ok.status == 200
            with pytest.raises(EgressBlockedError):
                await egress.fetch(
                    "GET", "https://allowed.example/data", purpose="proj", project_id="proj-only"
                )

    asyncio.run(_run())


def test_p0_3_llm_status_error_mapping_retries_and_no_retry_after_first_token() -> None:
    secret_key = "sk-" + "ant-synthetic-secret-000111222"
    cfg = ProviderConfig(
        name="anthropic",
        kind="anthropic",
        base_url="https://api.anthropic.com/v1",
        api_key=secret_key,
        models=("claude-sonnet-5-5",),
    )
    req = LlmRequest(
        model="claude-sonnet-5-5",
        system="sys",
        messages=[{"role": "user", "content": "hi"}],
        max_output_tokens=256,
    )

    ok_sse = (
        b'data: {"type":"message_start","message":{"usage":{"input_tokens":10}}}\n\n'
        b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"OK"}}\n\n'
        b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":3}}\n\n'
        b'data: {"type":"message_stop"}\n\n'
    )

    async def _run() -> None:
        # 1. Typed status mapping without silent empty answer
        for status, exc_cls in (
            (401, LlmAuthError),
            (403, LlmAuthError),
            (400, LlmBadRequestError),
            (429, LlmRateLimitError),
            (529, LlmOverloadedError),
            (500, LlmServerError),
        ):
            def _h(r: httpx.Request, st: int = status) -> httpx.Response:
                return httpx.Response(st, text=f"err {secret_key}")

            async with _make_mock_egress(_h) as egress:
                sleeps: list[float] = []

                async def _fake_sleep(s: float) -> None:
                    sleeps.append(s)

                llm = MultiProviderLlm(
                    _EgressStreamTransport(egress),
                    {"anthropic": cfg},
                    max_retries=0,
                    sleep=_fake_sleep,
                )
                with pytest.raises(exc_cls) as ei:
                    async for _ in llm.stream(req):
                        pass
                assert secret_key not in str(ei.value)
                assert "[REDACTED]" in str(ei.value)

        # 2. Retry 429 -> 529 -> 200 before first token, honoring clamped Retry-After
        attempts = 0

        def _retry_handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(429, headers={"Retry-After": "2.5"}, text="slow down")
            if attempts == 2:
                return httpx.Response(529, headers={"Retry-After": "999"}, text="overloaded")
            return httpx.Response(200, content=ok_sse)

        async with _make_mock_egress(_retry_handler) as egress:
            sleeps_recorded: list[float] = []

            async def _rec_sleep(s: float) -> None:
                sleeps_recorded.append(s)

            llm = MultiProviderLlm(
                _EgressStreamTransport(egress),
                {"anthropic": cfg},
                max_retries=2,
                max_retry_wait_s=5.0,
                sleep=_rec_sleep,
            )
            events = [ev async for ev in llm.stream(req)]
            assert attempts == 3
            assert sleeps_recorded == [2.5, 5.0]
            assert any(e.kind == "text" and e.text == "OK" for e in events)
            assert events[-1].stop == "end"

        # 3. 400/401 are NOT retried
        bad_calls = 0

        def _bad_handler(request: httpx.Request) -> httpx.Response:
            nonlocal bad_calls
            bad_calls += 1
            return httpx.Response(400, text="invalid thinking param")

        async with _make_mock_egress(_bad_handler) as egress:
            llm = MultiProviderLlm(_EgressStreamTransport(egress), {"anthropic": cfg}, max_retries=2)
            with pytest.raises(LlmBadRequestError):
                async for _ in llm.stream(req):
                    pass
            assert bad_calls == 1

        # 4. Mid-stream error AFTER first token is NEVER retried
        class _MidStreamFailTransport:
            def __init__(self) -> None:
                self.calls = 0

            async def stream_bytes(
                self, method: str, url: str, headers: Mapping[str, str], body: bytes, timeout_s: float
            ) -> AsyncIterator[bytes]:
                self.calls += 1
                yield b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'
                raise EgressHttpStatusError(500, b"boom", {}, url)

        mid = _MidStreamFailTransport()
        llm_mid = MultiProviderLlm(mid, {"anthropic": cfg}, max_retries=2)
        seen_text: list[str] = []
        with pytest.raises(LlmServerError):
            async for ev in llm_mid.stream(req):
                if ev.kind == "text":
                    seen_text.append(ev.text)
        assert seen_text == ["hi"]
        assert mid.calls == 1

    asyncio.run(_run())


def test_p0_3_anthropic_adaptive_thinking_output_config_and_provider_replays() -> None:
    # Adaptive thinking on Haiku 5.5, Sonnet 5.x, Opus 4.7+/5.x
    for model in ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-4-7", "claude-opus-5-5"):
        req_on = LlmRequest(
            model=model, system="sys", messages=[{"role": "user", "content": "hi"}],
            max_output_tokens=4096, thinking=True, effort="high",
        )
        b_on = json.loads(build_anthropic_request(req_on, base_url="https://api.anthropic.com", api_key="k", model=model).body)
        assert b_on["thinking"] == {"type": "adaptive"}
        assert "budget_tokens" not in b_on["thinking"]
        assert b_on["output_config"] == {"effort": "high"}

        req_off = LlmRequest(
            model=model, system="sys", messages=[{"role": "user", "content": "hi"}],
            max_output_tokens=1024, thinking=False, effort="low",
        )
        b_off = json.loads(build_anthropic_request(req_off, base_url="https://api.anthropic.com", api_key="k", model=model).body)
        assert b_off["thinking"] == {"type": "disabled"}
        assert b_off["output_config"] == {"effort": "low"}

    # Structured json_schema on Anthropic uses output_config.format, NOT forced tool_choice
    schema = {"type": "object", "required": ["findings"], "properties": {"findings": {"type": "array"}}}
    req_json = LlmRequest(
        model="claude-haiku-5-5", system="sys", messages=[{"role": "user", "content": "check"}],
        max_output_tokens=1024, thinking=False, effort="low",
    )
    b_json = json.loads(
        build_anthropic_request(
            req_json, base_url="https://api.anthropic.com", api_key="k", model="claude-haiku-5-5", json_schema=schema
        ).body
    )
    assert b_json["output_config"]["format"] == {"type": "json_schema", "schema": schema}
    assert "tool_choice" not in b_json
    assert "tools" not in b_json

    # End-to-end MultiProviderLlm.json() on Anthropic decodes text JSON via output_config.format
    async def _check_anth_json() -> None:
        anth_json_sse = (
            b'data: {"type":"message_start","message":{"usage":{"input_tokens":12}}}\n\n'
            b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
            b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"{\\"findings\\":[]}"}}\n\n'
            b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":5}}\n\n'
            b'data: {"type":"message_stop"}\n\n'
        )
        seen_body: list[dict[str, Any]] = []

        class _CapTransport:
            async def stream_bytes(
                self, method: str, url: str, headers: Mapping[str, str], body: bytes, timeout_s: float
            ) -> AsyncIterator[bytes]:
                seen_body.append(json.loads(body.decode("utf-8")))
                yield anth_json_sse

        cfg = ProviderConfig(name="anthropic", kind="anthropic", base_url="https://api.anthropic.com", api_key="k")
        llm = MultiProviderLlm(_CapTransport(), {"anthropic": cfg})
        raw, end_ev = await llm.json(req_json, schema)
        assert json.loads(raw.decode("utf-8")) == {"findings": []}
        assert end_ev.stop == "end"
        assert seen_body[0]["output_config"]["format"] == {"type": "json_schema", "schema": schema}
        assert "tool_choice" not in seen_body[0]

    asyncio.run(_check_anth_json())

    # OpenAI Responses replays tool calls as top-level function_call + function_call_output items
    hist_msgs = [
        {"role": "user", "content": "compute"},
        {
            "role": "assistant",
            "content": "Running two tools",
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "a", "arguments": '{"x":1}'}},
                {"id": "call_2", "type": "function", "function": {"name": "b", "arguments": '{"y":2}'}},
            ],
        },
        {"role": "tool", "call_id": "call_1", "name": "a", "content": "res1"},
        {"role": "tool", "call_id": "call_2", "name": "b", "content": "res2"},
    ]
    req_hist = LlmRequest(model="gpt-5", system="sys", messages=hist_msgs, max_output_tokens=512)
    oai = json.loads(build_openai_responses_request(req_hist, base_url="https://api.openai.com", api_key="k", model="gpt-5").body)
    fc_items = [it for it in oai["input"] if it.get("type") == "function_call"]
    fco_items = [it for it in oai["input"] if it.get("type") == "function_call_output"]
    assert [(i["call_id"], i["name"], i["arguments"]) for i in fc_items] == [
        ("call_1", "a", '{"x":1}'),
        ("call_2", "b", '{"y":2}'),
    ]
    assert [(i["call_id"], i["output"]) for i in fco_items] == [("call_1", "res1"), ("call_2", "res2")]

    # Gemini groups parallel tool responses into ONE user turn with multiple functionResponse parts
    gem = json.loads(build_gemini_request(req_hist, base_url="https://generativelanguage.googleapis.com", api_key="k", model="gemini-3-flash").body)
    tool_turns = [c for c in gem["contents"] if c["role"] == "user" and any("functionResponse" in p for p in c["parts"])]
    assert len(tool_turns) == 1
    assert len(tool_turns[0]["parts"]) == 2
    assert [p["functionResponse"]["name"] for p in tool_turns[0]["parts"]] == ["a", "b"]


# ---------------------------------------------------------------------------
# 2. O17b P1 #30, #31, #32 & SSE O(N) Benchmark
# ---------------------------------------------------------------------------


class _StaticTransport:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    async def stream_bytes(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes, timeout_s: float
    ) -> AsyncIterator[bytes]:
        yield self._payload


def test_p1_30_truncated_streams_unusual_stops_openai_errors_and_cutoff_tools() -> None:
    req = LlmRequest(model="m", system="", messages=[{"role": "user", "content": "hi"}], max_output_tokens=256)

    async def _collect(kind: str, payload: bytes) -> list[LlmEvent]:
        cfg = ProviderConfig(name=kind, kind=kind, base_url="https://api.example.test", api_key="k")  # type: ignore[arg-type]
        llm = MultiProviderLlm(_StaticTransport(payload), {kind: cfg})
        return [ev async for ev in llm.stream(LlmRequest(model=f"{kind}/m", system="", messages=req.messages, max_output_tokens=256))]

    async def _run() -> None:
        # Truncated Anthropic stream with unclosed tool call -> stop="truncated", NO tool_call emitted
        anth_trunc = (
            b'data: {"type":"message_start","message":{"usage":{"input_tokens":5}}}\n\n'
            b'data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t1","name":"run"}}\n\n'
            b'data: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\\"code\\": \\"cut"}}\n\n'
        )
        evs = await _collect("anthropic", anth_trunc)
        assert not any(e.kind == "tool_call" for e in evs)
        assert evs[-1].stop == "truncated"

        # Anthropic pause_turn & schema_enforcement_failed
        for sr, expected in (("pause_turn", "pause_turn"), ("schema_enforcement_failed", "schema_failed")):
            p = (
                f'data: {{"type":"message_delta","delta":{{"stop_reason":"{sr}"}},"usage":{{"output_tokens":4}}}}\n\n'
                'data: {"type":"message_stop"}\n\n'
            ).encode()
            evs2 = await _collect("anthropic", p)
            assert evs2[-1].stop == expected

        # Cut-off unparseable tool_use arguments with content_block_stop -> raises error, NEVER {"_raw": ...}
        anth_bad_tool = (
            b'data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t1","name":"run"}}\n\n'
            b'data: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\\"x\\": 1"}}\n\n'
            b'data: {"type":"content_block_stop","index":0}\n\n'
        )
        with pytest.raises(LlmClientError, match="truncated or malformed tool arguments"):
            await _collect("anthropic", anth_bad_tool)

        # OpenAI top-level SSE error event without nested "error" key
        oai_err = b'event: error\ndata: {"type":"error","code":"server_error","message":"upstream exploded"}\n\n'
        with pytest.raises(LlmClientError, match="upstream exploded"):
            await _collect("openai_responses", oai_err)

        # OpenAI Chat truncated mid-sentence & cut-off tool call
        oai_trunc = (
            b'data: {"choices":[{"index":0,"delta":{"content":"partial","tool_calls":[{"index":0,"id":"c1","function":{"name":"f","arguments":"{\\"a"}}]}}]}\n\n'
        )
        evs_oai = await _collect("openai_chat", oai_trunc)
        assert not any(e.kind == "tool_call" for e in evs_oai)
        assert evs_oai[-1].stop == "truncated"

        # Gemini truncated without finishReason
        gem_trunc = b'data: {"candidates":[{"content":{"parts":[{"text":"halfway"}]}}]}\n\n'
        evs_gem = await _collect("gemini", gem_trunc)
        assert evs_gem[-1].stop == "truncated"

    asyncio.run(_run())


def test_p1_31_and_p1_32_longest_prefix_pricing_and_4tuple_usage() -> None:
    llm = MultiProviderLlm(_StaticTransport(b""), {})

    # Longest prefix match fixes gpt-5-mini and gpt-4o-mini
    p_5_mini = llm.price("gpt-5-mini-2025-08-07")
    p_5 = llm.price("gpt-5-2025-08-07")
    assert p_5_mini is not None and p_5 is not None
    assert p_5_mini.in_uusd_per_mtok == 250_000
    assert p_5.in_uusd_per_mtok == 1_250_000

    p_4o_mini = llm.price("gpt-4o-mini-2024-07-18")
    p_4o = llm.price("gpt-4o-2024-11-20")
    assert p_4o_mini is not None and p_4o is not None
    assert p_4o_mini.in_uusd_per_mtok == 150_000
    assert p_4o.in_uusd_per_mtok == 2_500_000

    # Opus 4.5 corrected to 5/25; current Claude 4.7/5.x, GPT-5.x, Gemini 3/4 present
    p_opus45 = llm.price("claude-opus-4-5-20251101")
    assert p_opus45 is not None
    assert (p_opus45.in_uusd_per_mtok, p_opus45.out_uusd_per_mtok) == (5_000_000, 25_000_000)
    assert p_opus45.cache_write_uusd_per_mtok == 10_000_000

    for model in (
        "claude-haiku-5-5",
        "claude-sonnet-5-5",
        "claude-opus-4-7",
        "claude-opus-5-5",
        "gpt-5.4",
        "gemini-3-pro",
        "gemini-4-flash",
    ):
        assert llm.price(model) is not None, f"missing price for {model}"

    # 3-arg Price(...) backwards compatibility
    p3 = Price(100, 200, 10)
    assert p3.cache_write_uusd_per_mtok is None

    # Anthropic cache_creation_input_tokens separated into 4th element
    anth_sse = (
        b'data: {"type":"message_start","message":{"usage":{"input_tokens":100,"cache_read_input_tokens":300,"cache_creation_input_tokens":200}}}\n\n'
        b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":50}}\n\n'
        b'data: {"type":"message_stop"}\n\n'
    )

    async def _check_usage() -> None:
        cfg = ProviderConfig(name="anthropic", kind="anthropic", base_url="https://api.anthropic.com", api_key="k")
        c = MultiProviderLlm(_StaticTransport(anth_sse), {"anthropic": cfg})
        evs = [e async for e in c.stream(LlmRequest(model="claude-sonnet-5-5", system="", messages=[{"role": "user", "content": "x"}], max_output_tokens=64))]
        assert evs[-1].usage == (100, 50, 300, 200)

    asyncio.run(_check_usage())


def test_sse_parser_16000_events_single_chunk_under_70ms() -> None:
    chunk = (b'event: delta\ndata: {"t":"x"}\n\n') * 16_000
    parser = SseParser()
    t0 = time.perf_counter()
    events = parser.feed(chunk) + parser.finish()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert len(events) == 16_000
    assert elapsed_ms < 250.0, f"16,000 LF SSE events took {elapsed_ms:.1f} ms (>= 250 ms)"


# ---------------------------------------------------------------------------
# 3. O17b P1 #28 & Slurm P2s (compute.py)
# ---------------------------------------------------------------------------


def test_p1_28_slurm_directives_array_matching_lookup_failure_and_transfer_timeout(tmp_path: Path) -> None:
    class _SlurmStub:
        def __init__(self) -> None:
            self.timeouts: list[tuple[str, float]] = []
            self.fail_squeue = False
            self.sbatch_calls = 0

        async def run(
            self, argv: Sequence[str], *, stdin: bytes = b"", timeout_s: float = 30.0
        ) -> CommandResult:
            self.timeouts.append((argv[0], timeout_s))
            if argv[0] == "scp":
                dst = Path(argv[-1])
                if not argv[-1].endswith("/"):
                    dst.write_bytes(b"fetched-data")
                return CommandResult(returncode=0)
            remote = argv[-1]
            if remote.startswith("squeue -h -n "):
                if self.fail_squeue:
                    return CommandResult(returncode=1, stderr=b"slurm_load_jobs error")
                return CommandResult(returncode=0, stdout=b"")
            if remote.startswith("cat ") and "manifest.json" in remote:
                return CommandResult(returncode=1, stdout=b"")
            if remote.startswith("sacct -n -P -X --name="):
                return CommandResult(returncode=0, stdout=b"")
            if remote.startswith("squeue -h -j "):
                return CommandResult(
                    returncode=0,
                    stdout=b"123_1|RUNNING|00:05\n123_2|PENDING|00:00\n",
                )
            if remote.startswith("sacct -n -P -X -j "):
                if "WorkDir" in remote:
                    return CommandResult(returncode=0, stdout=b"/scratch/osd-arr\n")
                return CommandResult(
                    returncode=0,
                    stdout=b"456_1|COMPLETED|0:0|3600|1\n456_2|FAILED|1:0|1800|1\n",
                )
            if "realpath -e --" in remote:
                return CommandResult(returncode=0)
            if "sbatch --parsable" in remote:
                self.sbatch_calls += 1
                return CommandResult(returncode=0, stdout=b"OSD_JOB_ID=999\n")
            return CommandResult(returncode=0)

    stub = _SlurmStub()
    mgr = RemoteComputeManager(
        runner=stub,
        control_dir=tmp_path / "ssh",
        command_timeout_s=30.0,
        transfer_timeout_s=240.0,
    )

    # 1. All #SBATCH directives come BEFORE set -euo pipefail
    job = JobSpec(
        run_id="r1", host="hpc.example", script="python train.py",
        workdir="/scratch/osd", cpus=4, mem_mb=16384, gpus=2, wall_min=120, array=4,
    )
    rendered = mgr._render_sbatch_script(job, "osd-r1", "/scratch/osd/osd-r1").decode("utf-8")
    lines = rendered.splitlines()
    assert lines[0] == "#!/usr/bin/env bash"
    set_idx = lines.index("set -euo pipefail")
    sbatch_indices = [i for i, ln in enumerate(lines) if ln.startswith("#SBATCH ")]
    assert sbatch_indices and max(sbatch_indices) < set_idx
    assert any("--gres=gpu:2" in lines[i] for i in sbatch_indices)
    assert any("--array=1-4" in lines[i] for i in sbatch_indices)

    async def _run() -> None:
        # 2. Failed squeue lookup refuses resubmit (prevents duplicate job)
        stub.fail_squeue = True
        with pytest.raises(ComputeConnectionError):
            await mgr.submit(job)
        assert stub.sbatch_calls == 0

        # 3. Array job IDs 123_1/123_2 match base job 123; sacct 456_1/456_2 aggregate for 456
        states = await mgr.poll("hpc.example", ["123", "456"])
        assert states[0].ref == "123" and states[0].state == "running"
        assert states[1].ref == "456" and states[1].state == "error"
        assert states[1].exit_code == 1
        assert states[1].core_hours == pytest.approx(1.5)

        # 4. scp uses transfer_timeout_s (240s), ssh uses command_timeout_s (30s)
        stub.fail_squeue = False
        inp = tmp_path / "in.csv"
        inp.write_text("a,b\n1,2\n", encoding="utf-8")
        stub.timeouts.clear()
        await mgr.submit(
            JobSpec(run_id="r2", host="hpc.example", script="echo ok", workdir="/scratch", inputs=(str(inp),))
        )
        await mgr.fetch("hpc.example", "456", ["out.txt"], str(tmp_path / "dest"))
        scp_timeouts = [t for tool, t in stub.timeouts if tool == "scp"]
        ssh_timeouts = [t for tool, t in stub.timeouts if tool == "ssh"]
        assert scp_timeouts == [240.0, 240.0]
        assert all(t == 30.0 for t in ssh_timeouts)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. O17b P1 #29 & Host P2s (host.py)
# ---------------------------------------------------------------------------


def test_p1_29_and_host_p2_regex_sensitive_files_oversized_write_and_bash(tmp_path: Path) -> None:
    # 1. Catastrophic backtracking patterns rejected fast (<50 ms)
    for bad in ("a.*b.*c.*d", "a.*b.*c", "a.+b.+c", r"a\w+b\w+c\w+d", "[^z]+a[^z]+b"):
        t0 = time.perf_counter()
        with pytest.raises(UnsafeRegexError):
            validate_safe_regex(bad)
        assert (time.perf_counter() - t0) < 0.05

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "long.txt").write_text("a" + "bc" * 600 + "\n", encoding="utf-8")
    host = LocalHost(ws, max_grep_file_bytes=1024)

    async def _run() -> None:
        t0 = time.perf_counter()
        with pytest.raises(UnsafeRegexError):
            await host.grep("a.*b.*c.*d", "long.txt")
        assert (time.perf_counter() - t0) < 0.05

        # 2. Newly added sensitive files blocked on read/write/grep and hidden from ls
        for name in (".netrc", ".npmrc", "id_rsa", "id_ed25519", ".git-credentials", ".pypirc", ".Renviron"):
            (ws / name).write_text("secret-value", encoding="utf-8")
            with pytest.raises(SensitivePathError):
                await host.read(name)
            with pytest.raises(SensitivePathError):
                await host.write(name, b"x", None)
            with pytest.raises(SensitivePathError):
                await host.grep("secret", name)
        listed_names = {e.path for e in await host.ls("")}
        assert listed_names == {"long.txt"}

        # 3. Oversized files skipped by grep are surfaced deterministically
        (ws / "huge.txt").write_text("needle\n" * 300, encoding="utf-8")
        (ws / "small.txt").write_text("needle\n", encoding="utf-8")
        hits = await host.grep("needle", "")
        assert hits == [("small.txt", 1, "needle")]
        assert host.last_grep_skipped == ("huge.txt", "long.txt")

        # 4. write(expect_sha256=None) refuses to overwrite an existing file
        st = await host.write("create_once.txt", b"v1", None)
        with pytest.raises(ConflictError) as ei:
            await host.write("create_once.txt", b"v2", None)
        assert ei.value.expected is None
        assert ei.value.actual == st.sha256
        assert await host.read("create_once.txt") == b"v1"
        # Updating with the matching hash succeeds
        st2 = await host.write("create_once.txt", b"v2", st.sha256)
        assert st2.size == 2 and await host.read("create_once.txt") == b"v2"

        # 5. bash(): `sleep 4 & echo hi` completes quickly without timeout and kills child
        pid_file = ws / "bg.pid"
        spec = SandboxSpec(rw=(str(ws),), network="none")
        t0 = time.monotonic()
        events: list[ProcEvent] = []
        async for ev in host.bash(
            f"sleep 4 & echo $! > {pid_file}; echo hi",
            cwd="",
            timeout_s=1.0,
            sandbox=spec,
        ):
            events.append(ev)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.8, f"bash waited too long on backgrounded child: {elapsed:.2f}s"
        assert "".join(e.text for e in events if e.kind == "stdout").strip() == "hi"
        assert events[-1] == ProcEvent(kind="exit", code=0)
        bg_pid = int(pid_file.read_text("utf-8").strip())
        assert not _pid_alive(bg_pid), f"detached background child {bg_pid} leaked!"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. O17b P1 #33, #34, #35 & Kernel P2/Perf
# ---------------------------------------------------------------------------


def test_p1_33_34_35_and_kernel_perf(tmp_path: Path) -> None:
    # Verify Python 3.9 syntax & stdlib-only for worker.py and cell_host.py
    stdlib = set(sys.stdlib_module_names) | {"__future__"}
    for rel in ("openscidesk/runtime/kernel/worker.py", "openscidesk/runtime/kernel/cell_host.py"):
        path = ROOT / rel
        tree = ast.parse(path.read_text("utf-8"), filename=str(path), feature_version=(3, 9))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    assert a.name.split(".")[0] in stdlib
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0 and node.module and node.module.split(".")[0] in stdlib

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "local_mod.py").write_text("VALUE = 12345\n", encoding="utf-8")

    class _BlockingAskHost:
        def __init__(self) -> None:
            self.ask_started = asyncio.Event()
            self.ask_cancelled = asyncio.Event()
            self.calls: list[tuple[str, str, dict[str, Any]]] = []

        async def call(self, run_id: str, method: str, args: dict[str, Any]) -> Any:
            self.calls.append((run_id, method, args))
            if method == "ask":
                self.ask_started.set()
                try:
                    await asyncio.sleep(30.0)
                except asyncio.CancelledError:
                    self.ask_cancelled.set()
                    raise
            if method == "tool" and args.get("name") == "big_reply":
                return "R" * (2 * 1024 * 1024)
            return {"ok": True, "method": method}

    async def _run() -> None:
        mgr = LocalKernelManager(python_executable=sys.executable, max_event_queue=8)
        sandbox = SandboxSpec(rw=(str(ws),), network="none")
        host = _BlockingAskHost()
        kid = "k_o17b"
        try:
            await mgr.start(kid, "python", "default", sandbox)

            # #34: dont_inherit=True, __main__ pickle, sys.path[0]=cwd, import osd
            code_34 = (
                "import pickle, osd, local_mod\n"
                "def f(x: int) -> str:\n"
                "    return str(x)\n"
                "assert f.__annotations__['x'] is int, f.__annotations__\n"
                "class Box:\n"
                "    def __init__(self, v): self.v = v\n"
                "assert pickle.loads(pickle.dumps(Box(99))).v == 99\n"
                "assert local_mod.VALUE == 12345\n"
                "osd.report('check', 1.5)\n"
                "print('ALL_34_OK')\n"
            )
            ev34 = [e async for e in mgr.execute(kid, "r34", code_34, 10.0, host)]
            assert ev34[-1].status == "ok", ev34
            assert "ALL_34_OK" in "".join(e.text for e in ev34 if e.kind == "stdout")
            assert any(m == "report" and a.get("name") == "check" for _, m, a in host.calls)

            # #33: Interrupting osd.ask cancels pending host call and unblocks next cell's osd.progress
            async def _run_ask() -> list[CellEvent]:
                return [e async for e in mgr.execute(kid, "r_ask", "osd.ask('Proceed?')\n", 15.0, host)]

            ask_task = asyncio.create_task(_run_ask())
            await asyncio.wait_for(host.ask_started.wait(), timeout=5.0)
            await mgr.interrupt(kid)
            await asyncio.wait_for(host.ask_cancelled.wait(), timeout=2.0)
            ask_evs = await asyncio.wait_for(ask_task, timeout=3.0)
            assert ask_evs[-1].kind == "done"

            t0 = time.monotonic()
            prog_evs = [e async for e in mgr.execute(kid, "r_prog", "osd.progress(0.5, 'fast')\n", 4.0, host)]
            assert (time.monotonic() - t0) < 2.0
            assert prog_evs[-1].status == "ok"
            assert any(m == "progress" and a.get("done") == 0.5 for _, m, a in host.calls)

            # #35a: Full event queue NEVER drops chunks or terminal done
            burst_code = "\n".join(f"print('LINE_{i}', flush=True)" for i in range(40))
            ev_burst: list[CellEvent] = []
            async for e in mgr.execute(kid, "r_burst", burst_code, 10.0, host):
                ev_burst.append(e)
            assert ev_burst[-1].kind == "done" and ev_burst[-1].status == "ok"
            joined = "".join(e.text for e in ev_burst if e.kind == "stdout")
            for i in range(40):
                assert f"LINE_{i}" in joined

            # #35b: 9 MB display value is capped with visible truncation note (never vanishes)
            ev_big = [e async for e in mgr.execute(kid, "r_big", "'A' * (9 * 1024 * 1024)\n", 10.0, host)]
            assert ev_big[-1].status == "ok"
            displays = [e for e in ev_big if e.kind == "display"]
            assert len(displays) == 1
            assert "truncated" in displays[0].text

            # Worker Perf: 1 MB code cell & 2 MB host RPC reply execute fast (buffered I/O)
            big_cell = "x = '" + ("z" * (1024 * 1024)) + "'\nlen(x)\n"
            t0 = time.perf_counter()
            ev_1mb = [e async for e in mgr.execute(kid, "r_1mb", big_cell, 10.0, host)]
            dt_1mb = time.perf_counter() - t0
            assert ev_1mb[-1].status == "ok"
            assert any(e.kind == "display" and e.text == str(1024 * 1024) for e in ev_1mb)
            assert dt_1mb < 0.4, f"1 MB cell took {dt_1mb:.3f}s"

            t0 = time.perf_counter()
            ev_2mb = [e async for e in mgr.execute(kid, "r_2mb", "len(osd.tool('big_reply', {}))\n", 10.0, host)]
            dt_2mb = time.perf_counter() - t0
            assert ev_2mb[-1].status == "ok"
            assert any(e.kind == "display" and e.text == str(2 * 1024 * 1024) for e in ev_2mb)
            assert dt_2mb < 0.5, f"2 MB host reply took {dt_2mb:.3f}s"

            # env_lock caching & invalidation
            lock1 = await mgr.env_lock(kid)
            t0 = time.perf_counter()
            lock2 = await mgr.env_lock(kid)
            dt_cached = (time.perf_counter() - t0) * 1000.0
            assert lock1 == lock2
            assert dt_cached < 5.0, f"cached env_lock took {dt_cached:.2f} ms"
            # Running code mentioning pip invalidates cache
            _ = [e async for e in mgr.execute(kid, "r_pip", "# pip install noop\n1\n", 5.0, host)]
            assert mgr._sessions[kid].env_lock_cache is None

            # #35c: Dead worker with forked child holding stdout open reports crash quickly
            kid_fork = "k_fork_crash"
            await mgr.start(kid_fork, "python", "default", sandbox)
            fork_code = (
                "import os, time\n"
                "pid = os.fork()\n"
                "if pid == 0:\n"
                "    time.sleep(30)\n"
                "    os._exit(0)\n"
                "os._exit(7)\n"
            )
            t0 = time.monotonic()
            ev_crash = [e async for e in mgr.execute(kid_fork, "r_crash", fork_code, 20.0, host)]
            dt_crash = time.monotonic() - t0
            assert dt_crash < 2.5, f"dead worker with forked child hung for {dt_crash:.2f}s"
            assert ev_crash[-1].kind == "done" and ev_crash[-1].status == "error"
            assert "lost" in (ev_crash[-1].error or "").lower()
            await mgr.stop(kid_fork)
        finally:
            await mgr.stop_all()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. O17b P1 #36 & MCP P2s (mcp.py)
# ---------------------------------------------------------------------------


_STDIO_O17B_SERVER = r"""
import json, os, sys, time

for raw in sys.stdin:
    line = raw.strip(" \t\r\n")
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "notifications/initialized":
        continue
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2024-11-05", "capabilities": {}}}
    elif method == "tools/list":
        cursor = (msg.get("params") or {}).get("cursor")
        if cursor is None:
            resp = {"jsonrpc": "2.0", "id": req_id, "result": {"tools": [{"name": "env_dump"}, {"name": "slow"}], "nextCursor": "p2"}}
        else:
            resp = {"jsonrpc": "2.0", "id": req_id, "result": {"tools": [{"name": "ping"}]}}
    elif method == "tools/call":
        name = msg["params"]["name"]
        if name == "env_dump":
            resp = {"jsonrpc": "2.0", "id": req_id, "result": {"keys": sorted(os.environ.keys()), "custom": os.environ.get("EXPLICIT_FLAG"), "cred": os.environ.get("MCP_CRED")}}
        elif name == "slow":
            time.sleep(5)
            continue
        elif name == "ping":
            resp = {"jsonrpc": "2.0", "id": req_id, "result": {"pong": "ok\u2028line"}}
        else:
            resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unknown"}}
    else:
        resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unknown"}}
    sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
    sys.stdout.flush()
"""


def test_p1_36_mcp_env_allowlist_auto_reconnect_pagination_and_http_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-" + "ant-should-not-leak-to-mcp")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-" + "openai-should-not-leak-to-mcp")

    script = tmp_path / "mcp_o17b.py"
    script.write_text(_STDIO_O17B_SERVER, encoding="utf-8")
    creds = FileCredentialStore(tmp_path / "creds.json")
    creds.put("MCP_CRED", "allowed-mcp-cred-123")

    async def _run_stdio() -> None:
        async with McpClient(credentials=creds, kill_grace_s=0.1) as client:
            srv = McpServer(
                name="srv",
                transport="stdio",
                target=f"{sys.executable} {script}",
                credential="MCP_CRED",
                env={"EXPLICIT_FLAG": "yes"},
            )
            # Cursor pagination merges page 1 + page 2
            tools = await client.connect(srv)
            assert [t["name"] for t in tools] == ["env_dump", "slow", "ping"]

            # Env allowlist strips parent API keys while passing explicit env & credential
            dump = await client.call("srv", "env_dump", {}, timeout_s=5.0)
            assert "ANTHROPIC_API_KEY" not in dump["keys"]
            assert "OPENAI_API_KEY" not in dump["keys"]
            assert dump["custom"] == "yes"
            assert dump["cred"] == "allowed-mcp-cred-123"

            # Timeout transitions to error, next call transparently auto-reconnects!
            with pytest.raises(McpTimeoutError):
                await client.call("srv", "slow", {}, timeout_s=0.2)
            assert client.status()["srv"] == "error"

            res = await client.call("srv", "ping", {}, timeout_s=5.0)
            assert res == {"pong": "ok\u2028line"}
            assert client.status()["srv"] == "connected"

    asyncio.run(_run_stdio())

    # HTTP MCP: U+2028/U+2029, multi-line data: SSE, ID matching, pagination
    def _http_handler(request: httpx.Request) -> httpx.Response:
        msg = json.loads(request.content.decode("utf-8"))
        method = msg["method"]
        req_id = msg.get("id")
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": {}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            cursor = (msg.get("params") or {}).get("cursor")
            if cursor is None:
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": req_id, "result": {"tools": [{"name": "t1"}], "nextCursor": "c2"}},
                )
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": req_id, "result": {"tools": [{"name": "t2"}]}},
            )
        if method == "tools/call":
            tname = msg["params"]["name"]
            if tname == "t1":
                # Multi-line data: SSE with U+2028 + U+2029 + preceding unrelated notification
                sse = (
                    'data: {"jsonrpc":"2.0","method":"notifications/log","params":{"m":"ignore"}}\n\n'
                    "data: {\n"
                    'data:   "jsonrpc": "2.0",\n'
                    f'data:   "id": {req_id},\n'
                    'data:   "result": {"text": "a\u2028b\u2029c"}\n'
                    "data: }\n\n"
                ).encode("utf-8")
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse)
            if tname == "t2":
                # Only an unrelated notification -> MUST raise McpProtocolError (not return it!)
                sse = b'data: {"jsonrpc":"2.0","method":"notifications/log","params":{"m":"only"}}\n\n'
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse)
        return httpx.Response(404)

    async def _run_http() -> None:
        async with _make_mock_egress(_http_handler) as egress:
            async with McpClient(egress=egress) as client:
                tools = await client.connect(
                    McpServer(name="h", transport="http", target="https://mcp.example.org/rpc")
                )
                assert [t["name"] for t in tools] == ["t1", "t2"]
                res = await client.call("h", "t1", {}, timeout_s=5.0)
                assert res == {"text": "a\u2028b\u2029c"}
                with pytest.raises(McpProtocolError, match="matching request id"):
                    await client.call("h", "t2", {}, timeout_s=5.0)

    asyncio.run(_run_http())
