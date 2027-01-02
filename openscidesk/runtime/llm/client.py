"""openscidesk/runtime/llm/client.py - MultiProviderLlm implementing LlmPort.

Pure async orchestration over an injected streaming byte transport (zero direct
HTTP client imports). Enforces stall timeout, <50 ms asyncio task cancellation,
and API-key redaction on every error surface.
"""

from __future__ import annotations

import asyncio
import datetime
import email.utils
import inspect
import json
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from openscidesk.runtime.llm import chatgpt_plan as _chatgpt_plan
from openscidesk.runtime.llm.providers import (
    ProviderKind,
    build_provider_request,
    make_stream_decoder,
)
from openscidesk.runtime.llm.sse import SseParser
from openscidesk.runtime.ports import CredentialPort, LlmEvent, LlmRequest, Price


class StreamTransport(Protocol):
    """Injected async byte-streaming HTTP transport (supplied by runtime.egress)."""

    def stream_bytes(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes,
        timeout_s: float,
    ) -> AsyncIterator[bytes]: ...


class LlmClientError(RuntimeError):
    """Redacted error raised by MultiProviderLlm."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        self.status = status
        self.retry_after = retry_after
        super().__init__(message)


class LlmStallTimeoutError(LlmClientError, TimeoutError):
    """Raised when no bytes arrive within the configured stall timeout."""


class LlmAuthError(LlmClientError):
    """Raised on upstream HTTP 401/403 authentication or authorization failures."""


class LlmRateLimitError(LlmClientError):
    """Raised on upstream HTTP 429 rate limits."""


class LlmOverloadedError(LlmClientError):
    """Raised on upstream HTTP 529 overloaded responses."""


class LlmBadRequestError(LlmClientError):
    """Raised on upstream HTTP 400 bad request errors."""


class LlmServerError(LlmClientError):
    """Raised on upstream HTTP 5xx server errors."""


@dataclass(frozen=True)
class ProviderConfig:
    """Configuration for one upstream LLM provider."""

    name: str
    kind: ProviderKind
    base_url: str
    api_key: str = ""
    credential_name: str | None = None
    models: tuple[str, ...] = ()
    extra_headers: Mapping[str, str] = field(default_factory=dict)
    data_dir: Path | None = None


DEFAULT_PRICES: dict[str, Price] = {
    "claude-sonnet-4-5": Price(3_000_000, 15_000_000, 300_000, 3_750_000),
    "claude-sonnet-4-6": Price(3_000_000, 15_000_000, 300_000, 3_750_000),
    "claude-sonnet-5": Price(2_000_000, 10_000_000, 200_000, 2_500_000),
    "claude-sonnet-5-5": Price(2_000_000, 10_000_000, 100_000, 2_500_000),
    "claude-sonnet-5-6": Price(2_000_000, 10_000_000, 100_000, 2_500_000),
    "claude-opus-4-5": Price(5_000_000, 25_000_000, 500_000, 6_250_000),
    "claude-opus-4-6": Price(5_000_000, 25_000_000, 500_000, 6_250_000),
    "claude-opus-4-7": Price(5_000_000, 25_000_000, 500_000, 6_250_000),
    "claude-opus-5": Price(5_000_000, 25_000_000, 500_000, 6_250_000),
    "claude-opus-5-5": Price(4_000_000, 20_000_000, 200_000, 5_000_000),
    "claude-opus-5-6": Price(4_000_000, 20_000_000, 200_000, 5_000_000),
    "claude-haiku-4-5": Price(1_000_000, 5_000_000, 100_000, 1_250_000),
    "claude-haiku-5": Price(1_000_000, 5_000_000, 100_000, 1_250_000),
    "claude-haiku-5-5": Price(100_000, 500_000, 10_000, 125_000),
    "claude-fable-5": Price(10_000_000, 50_000_000, 1_000_000, 12_500_000),
    "claude-fable-5-1": Price(10_000_000, 50_000_000, 250_000, 12_500_000),
    "claude-fable-5-2": Price(8_000_000, 40_000_000, 200_000, 10_000_000),
    "gpt-5": Price(1_250_000, 10_000_000, 125_000),
    "gpt-5-mini": Price(250_000, 2_000_000, 25_000),
    "gpt-5-nano": Price(50_000, 400_000, 5_000),
    "gpt-5.1": Price(1_250_000, 10_000_000, 125_000),
    "gpt-5.2": Price(1_750_000, 14_000_000, 175_000),
    "gpt-5.3": Price(1_750_000, 14_000_000, 175_000),
    "gpt-5.4": Price(2_500_000, 15_000_000, 250_000),
    "gpt-4.1": Price(2_000_000, 8_000_000, 500_000),
    "gpt-4.1-mini": Price(400_000, 1_600_000, 100_000),
    "gpt-4o": Price(2_500_000, 10_000_000, 1_250_000),
    "gpt-4o-mini": Price(150_000, 600_000, 75_000),
    "gemini-2.5-pro": Price(1_250_000, 10_000_000, 312_500),
    "gemini-2.5-flash": Price(150_000, 600_000, 37_500),
    "gemini-2.5-flash-lite": Price(100_000, 400_000, 25_000),
    "gemini-3-pro": Price(2_000_000, 12_000_000, 200_000),
    "gemini-3-flash": Price(500_000, 3_000_000, 50_000),
    "gemini-3.1-pro": Price(2_000_000, 12_000_000, 200_000),
    "gemini-4": Price(2_000_000, 12_000_000, 200_000),
    "gemini-4-flash": Price(500_000, 3_000_000, 50_000),
}

_RETRYABLE_STATUSES: frozenset[int] = frozenset({429, 500, 502, 503, 504, 529})
_PRICE_SUFFIX_RE = re.compile(
    r"^-(?:\d{8}|\d{4}-\d{2}-\d{2}|latest|preview(?:-(?:\d{8}|\d{4}-\d{2}-\d{2}|\d{2}-\d{2}))?)$"
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-+/=]{12,}"),
    re.compile(r"(?i)((?:x-api-key|x-goog-api-key|api[_-]?key)[=:\s]+)[A-Za-z0-9._\-+/=]{8,}"),
)


def redact_secrets(text: str, known_secrets: Sequence[str] = ()) -> str:
    """Scrub known secrets and credential-shaped tokens from error strings."""
    out = text
    for secret in known_secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "[REDACTED]")
    for pat in _SECRET_PATTERNS:
        if pat.groups:
            out = pat.sub(r"\1[REDACTED]", out)
        else:
            out = pat.sub("[REDACTED]", out)
    return out


def _validate_basic_schema(value: Any, schema: Mapping[str, Any]) -> bool:
    expected = schema.get("type")
    if expected == "object":
        if not isinstance(value, dict):
            return False
        req_keys = schema.get("required") or ()
        if any(k not in value for k in req_keys):
            return False
        props = schema.get("properties")
        if isinstance(props, Mapping):
            for k, sub in props.items():
                if k in value and isinstance(sub, Mapping):
                    if not _validate_basic_schema(value[k], sub):
                        return False
    elif expected == "array":
        if not isinstance(value, list):
            return False
        items_schema = schema.get("items")
        if isinstance(items_schema, Mapping):
            if any(not _validate_basic_schema(el, items_schema) for el in value):
                return False
    elif expected == "string":
        return isinstance(value, str)
    elif expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    elif expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    elif expected == "boolean":
        return isinstance(value, bool)
    return True


def _extract_json_text(text: str) -> str:
    s = text.strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if len(lines) >= 2 and lines[-1].strip().startswith("```"):
            s = "\n".join(lines[1:-1]).strip()
    return s


def _parse_retry_after(raw: str | None) -> float | None:
    if not raw:
        return None
    val = raw.strip()
    if not val:
        return None
    try:
        secs = float(val)
        return max(0.0, secs)
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        delta = (dt - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
        return max(0.0, delta)
    except Exception:
        return None


def _classify_http_error(
    exc: Exception, *, provider: str, model: str, secrets: Sequence[str]
) -> LlmClientError | None:
    status = getattr(exc, "status", None)
    if not isinstance(status, int):
        return None
    headers = getattr(exc, "headers", None) or {}
    retry_raw = getattr(exc, "retry_after", None)
    if retry_raw is None and isinstance(headers, Mapping):
        for k, v in headers.items():
            if str(k).lower() == "retry-after":
                retry_raw = str(v)
                break
    retry_after = _parse_retry_after(retry_raw)
    body = getattr(exc, "body", b"")
    snippet = (
        body[:256].decode("utf-8", errors="replace").strip()
        if isinstance(body, (bytes, bytearray))
        else str(body)[:256].strip()
    )
    msg = f"LLM HTTP {status} on {provider}/{model}"
    if snippet:
        msg = f"{msg}: {snippet}"
    msg = redact_secrets(msg, secrets)
    if status in (401, 403):
        return LlmAuthError(msg, status=status)
    if status == 429:
        return LlmRateLimitError(msg, status=status, retry_after=retry_after)
    if status == 529:
        return LlmOverloadedError(msg, status=status, retry_after=retry_after)
    if status == 400:
        return LlmBadRequestError(msg, status=status)
    if 500 <= status <= 599:
        return LlmServerError(msg, status=status, retry_after=retry_after)
    return LlmClientError(msg, status=status, retry_after=retry_after)


class MultiProviderLlm:
    """`LlmPort` implementation routing across Anthropic, OpenAI, and Gemini."""

    def __init__(
        self,
        transport: StreamTransport,
        providers: Mapping[str, ProviderConfig],
        *,
        default_provider: str | None = None,
        credentials: CredentialPort | None = None,
        prices: Mapping[str, Price] | None = None,
        stall_timeout_s: float = 30.0,
        max_retries: int = 2,
        max_retry_wait_s: float = 10.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._transport = transport
        self._providers: dict[str, ProviderConfig] = dict(providers)
        self._default_provider = default_provider or (next(iter(self._providers), None))
        self._credentials = credentials
        self._prices: dict[str, Price] = dict(DEFAULT_PRICES)
        if prices:
            self._prices.update(prices)
        self._stall_timeout_s = max(0.005, float(stall_timeout_s))
        self._max_retries = max(0, int(max_retries))
        self._max_retry_wait_s = max(0.0, float(max_retry_wait_s))
        self._sleep = sleep

    def _resolve_api_key(
        self, cfg: ProviderConfig, *, model: str | None = None
    ) -> str:
        if cfg.kind == "chatgpt_plan":
            if cfg.api_key:
                return cfg.api_key
            token = _chatgpt_plan.plan_token(cfg.data_dir)
            if model is not None and model not in dict(_chatgpt_plan.plan_catalog(token)):
                raise _chatgpt_plan.PlanAccessError("model_unavailable")
            return token
        if cfg.credential_name and self._credentials is not None:
            secret = self._credentials.get(cfg.credential_name)
            if secret:
                return secret
        return cfg.api_key

    async def _resolve_api_key_async(
        self, cfg: ProviderConfig, *, model: str | None = None
    ) -> str:
        if cfg.kind == "chatgpt_plan":
            if cfg.api_key:
                return cfg.api_key
            token = await asyncio.to_thread(_chatgpt_plan.plan_token, cfg.data_dir)
            if model is not None:
                if _chatgpt_plan.plan_catalog is _chatgpt_plan._DEFAULT_PLAN_CATALOG:
                    egress = getattr(self._transport, "_egress", None)
                    pairs, _ = await _chatgpt_plan.plan_catalog_full_async(
                        token, egress=egress
                    )
                else:
                    pairs = await asyncio.to_thread(_chatgpt_plan.plan_catalog, token)
                if model not in dict(pairs):
                    raise _chatgpt_plan.PlanAccessError("model_unavailable")
            return token
        return self._resolve_api_key(cfg, model=model)

    def _all_known_secrets(self, extra: str = "") -> list[str]:
        secrets: list[str] = []
        if extra:
            secrets.append(extra)
        for cfg in self._providers.values():
            if cfg.kind == "chatgpt_plan":
                if cfg.api_key:
                    secrets.append(cfg.api_key)
                continue
            try:
                key = self._resolve_api_key(cfg)
            except Exception:
                key = cfg.api_key
            if key:
                secrets.append(key)
        return secrets

    def _route(self, model_spec: str) -> tuple[ProviderConfig, str]:
        if "/" in model_spec:
            prefix, model_name = model_spec.split("/", 1)
            if prefix in self._providers:
                return self._providers[prefix], model_name
            if (
                prefix == _chatgpt_plan.LEGACY_PLAN_PROVIDER
                and _chatgpt_plan.PLAN_PROVIDER in self._providers
            ):
                return self._providers[_chatgpt_plan.PLAN_PROVIDER], model_name

        for cfg in self._providers.values():
            if model_spec in cfg.models:
                return cfg, model_spec

        lower = model_spec.lower()
        target_kinds: tuple[ProviderKind, ...] = ()
        if lower.startswith("claude"):
            target_kinds = ("anthropic",)
        elif lower.startswith("gemini"):
            target_kinds = ("gemini",)
        elif lower.startswith(("gpt-", "o1", "o3", "o4", "chatgpt")):
            target_kinds = ("openai_responses", "openai_chat", "chatgpt_plan")

        for cfg in self._providers.values():
            if cfg.kind in target_kinds:
                return cfg, model_spec

        if self._default_provider and self._default_provider in self._providers:
            return self._providers[self._default_provider], model_spec

        raise LlmClientError(f"no provider configured for model {model_spec!r}")

    def _schedule_close_background(self, aiter: Any) -> None:
        aclose = getattr(aiter, "aclose", None)
        if aclose is None:
            return
        try:
            closer = asyncio.create_task(aclose())
            closer.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        except BaseException:
            pass

    async def _close_stream_fast(self, aiter: Any) -> None:
        aclose = getattr(aiter, "aclose", None)
        if aclose is None:
            return
        try:
            closer = asyncio.create_task(aclose())
            done, _ = await asyncio.wait({closer}, timeout=0.005)
            if done:
                with_exc = closer.exception() if not closer.cancelled() else None
                _ = with_exc
            else:
                closer.cancel()
                closer.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        except BaseException:
            pass

    async def _stream_internal(
        self,
        req: LlmRequest,
        *,
        json_schema: Mapping[str, Any] | None = None,
    ) -> AsyncIterator[LlmEvent]:
        cfg, model_name = self._route(req.model)
        api_key = await self._resolve_api_key_async(cfg, model=model_name)
        built = build_provider_request(
            cfg.kind,
            req,
            base_url=cfg.base_url,
            api_key=api_key,
            model=model_name,
            extra_headers=cfg.extra_headers,
            json_schema=json_schema,
        )
        deadline = time.monotonic() + max(0.01, float(req.timeout_s))

        for attempt in range(self._max_retries + 1):
            if req.before_attempt is not None:
                req.before_attempt()
            parser = SseParser()
            decoder = make_stream_decoder(cfg.kind)
            emitted_any = False
            retry_err: LlmClientError | None = None

            remaining_open = deadline - time.monotonic()
            if remaining_open <= 0:
                raise LlmStallTimeoutError(
                    redact_secrets(
                        f"LLM request exceeded total timeout ({req.timeout_s}s) for {cfg.name}/{model_name}",
                        self._all_known_secrets(api_key),
                    )
                )

            try:
                raw_stream = self._transport.stream_bytes(
                    built.method,
                    built.url,
                    built.headers,
                    built.body,
                    remaining_open,
                )
                if inspect.isawaitable(raw_stream):
                    raw_stream = await raw_stream
                aiter = raw_stream.__aiter__()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                mapped = _classify_http_error(
                    exc,
                    provider=cfg.name,
                    model=model_name,
                    secrets=self._all_known_secrets(api_key),
                )
                if mapped is not None:
                    if mapped.status in _RETRYABLE_STATUSES and attempt < self._max_retries:
                        retry_err = mapped
                    else:
                        raise mapped from None
                else:
                    raise LlmClientError(
                        redact_secrets(
                            f"LLM transport error on {cfg.name}/{model_name}: {exc}",
                            self._all_known_secrets(api_key),
                        )
                    ) from None

            if retry_err is not None:
                wait_s = retry_err.retry_after if retry_err.retry_after is not None else (0.5 * (2**attempt))
                wait_s = min(max(0.0, wait_s), self._max_retry_wait_s, max(0.0, deadline - time.monotonic()))
                if wait_s > 0:
                    await self._sleep(wait_s)
                continue

            cancelled = False
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise LlmStallTimeoutError(
                            redact_secrets(
                                f"LLM request exceeded total timeout ({req.timeout_s}s) for {cfg.name}/{model_name}",
                                self._all_known_secrets(api_key),
                            )
                        )
                    wait_s = min(self._stall_timeout_s, remaining)
                    next_task = asyncio.create_task(aiter.__anext__())
                    try:
                        done, _ = await asyncio.wait({next_task}, timeout=wait_s)
                    except asyncio.CancelledError:
                        cancelled = True
                        next_task.cancel()
                        next_task.add_done_callback(
                            lambda t: t.exception() if not t.cancelled() else None
                        )
                        raise
                    if not done:
                        next_task.cancel()
                        next_task.add_done_callback(
                            lambda t: t.exception() if not t.cancelled() else None
                        )
                        raise LlmStallTimeoutError(
                            redact_secrets(
                                f"LLM stream stalled for >{wait_s:.3f}s on {cfg.name}/{model_name}",
                                self._all_known_secrets(api_key),
                            )
                        )
                    try:
                        chunk = next_task.result()
                    except StopAsyncIteration:
                        break
                    except asyncio.CancelledError:
                        cancelled = True
                        raise
                    except Exception as exc:
                        mapped = _classify_http_error(
                            exc,
                            provider=cfg.name,
                            model=model_name,
                            secrets=self._all_known_secrets(api_key),
                        )
                        if mapped is not None:
                            if (
                                not emitted_any
                                and mapped.status in _RETRYABLE_STATUSES
                                and attempt < self._max_retries
                            ):
                                retry_err = mapped
                                break
                            raise mapped from None
                        raise LlmClientError(
                            redact_secrets(
                                f"LLM transport error on {cfg.name}/{model_name}: {exc}",
                                self._all_known_secrets(api_key),
                            )
                        ) from None

                    try:
                        for sse_ev in parser.feed(chunk):
                            for llm_ev in decoder.decode(sse_ev):
                                emitted_any = True
                                yield llm_ev
                    except Exception as exc:
                        raise LlmClientError(
                            redact_secrets(str(exc), self._all_known_secrets(api_key))
                        ) from None

                if retry_err is None:
                    try:
                        for sse_ev in parser.finish():
                            for llm_ev in decoder.decode(sse_ev):
                                emitted_any = True
                                yield llm_ev
                        for llm_ev in decoder.finish():
                            emitted_any = True
                            yield llm_ev
                    except Exception as exc:
                        raise LlmClientError(
                            redact_secrets(str(exc), self._all_known_secrets(api_key))
                        ) from None
                    return
            finally:
                if cancelled:
                    self._schedule_close_background(aiter)
                else:
                    await self._close_stream_fast(aiter)

            if retry_err is not None:
                wait_s = retry_err.retry_after if retry_err.retry_after is not None else (0.5 * (2**attempt))
                wait_s = min(max(0.0, wait_s), self._max_retry_wait_s, max(0.0, deadline - time.monotonic()))
                if wait_s > 0:
                    await self._sleep(wait_s)

    def stream(self, req: LlmRequest) -> AsyncIterator[LlmEvent]:
        return self._stream_internal(req)

    async def json(
        self, req: LlmRequest, schema: Mapping[str, Any]
    ) -> tuple[bytes, LlmEvent]:
        text_parts: list[str] = []
        schema_tool_args: dict[str, Any] | None = None
        end_ev = LlmEvent(kind="end", usage=(0, 0, 0), stop="end")

        async for ev in self._stream_internal(req, json_schema=schema):
            if ev.kind == "text":
                text_parts.append(ev.text)
            elif ev.kind == "tool_call" and ev.tool is not None:
                if ev.tool.get("name") == "_osd_json_output":
                    args = ev.tool.get("args")
                    if isinstance(args, dict):
                        schema_tool_args = args
            elif ev.kind == "end":
                end_ev = ev

        if schema_tool_args is not None:
            parsed: Any = schema_tool_args
        else:
            raw_text = _extract_json_text("".join(text_parts))
            try:
                parsed = json.loads(raw_text)
            except ValueError:
                return b"", LlmEvent(kind="end", usage=end_ev.usage, stop="schema_failed")

        if not _validate_basic_schema(parsed, schema):
            return b"", LlmEvent(kind="end", usage=end_ev.usage, stop="schema_failed")

        encoded = json.dumps(parsed, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        final_stop = "end" if end_ev.stop == "tool_use" and schema_tool_args is not None else end_ev.stop
        return encoded, LlmEvent(kind="end", usage=end_ev.usage, stop=final_stop)

    def count(self, req: LlmRequest) -> int:
        chars = len(req.system)
        for msg in req.messages:
            chars += len(json.dumps(msg, ensure_ascii=False, default=str))
        for tool in req.tools:
            chars += len(json.dumps(tool, ensure_ascii=False, default=str))
        return max(1, (chars + 3) // 4)

    count._is_default_char_count = True  # type: ignore[attr-defined]

    def price(self, model: str) -> Price | None:
        key = model.split("/", 1)[1] if "/" in model else model
        if key in self._prices:
            return self._prices[key]
        best_len = -1
        best_price: Price | None = None
        for known, p in self._prices.items():
            if key.startswith(known + "-") and _PRICE_SUFFIX_RE.match(key[len(known) :]):
                if len(known) > best_len:
                    best_len = len(known)
                    best_price = p
        return best_price

    async def models(self, provider: str) -> list[str]:
        cfg = self._providers.get(provider)
        if cfg is None:
            return []
        return list(cfg.models)
