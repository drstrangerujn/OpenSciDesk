"""openscidesk/runtime/build.py - RuntimeConfig, build_runtime, and close_runtime.

Wires all eight concrete ``openscidesk.runtime`` implementations into one
:class:`openscidesk.runtime.ports.Runtime` struct without importing ``openai4s``,
``sqlite3``, ``httpx``, or any upward workbench layer.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from openscidesk.runtime.compute import RemoteComputeManager, SshRunner
from openscidesk.runtime.credentials import FileCredentialStore
from openscidesk.runtime.egress import (
    EgressClient,
    format_origin,
    parse_loopback_origin,
)
from openscidesk.runtime.host import LocalHost
from openscidesk.runtime.isolation import ProcessIsolation
from openscidesk.runtime.kernel.manager import LocalKernelManager, RDriverHook
from openscidesk.runtime.llm.client import MultiProviderLlm, ProviderConfig
from openscidesk.runtime.mcp import McpClient
from openscidesk.runtime.ports import Price, Runtime

__all__ = [
    "RuntimeConfig",
    "build_runtime",
    "close_runtime",
    "loopback_origins_for_providers",
]


def loopback_origins_for_providers(
    providers: Mapping[str, ProviderConfig],
) -> frozenset[str]:
    """Return exact ``scheme://host:port`` loopback origins for configured LLM providers."""
    origins: set[str] = set()
    for cfg in providers.values():
        parsed = parse_loopback_origin(cfg.base_url)
        if parsed is not None:
            origins.add(format_origin(parsed))
    return frozenset(origins)


class _EgressStreamTransport:
    """Adapts ``EgressClient.stream_bytes`` to ``llm.client.StreamTransport``."""

    def __init__(self, egress: EgressClient, *, max_bytes: int = 20_000_000) -> None:
        self._egress = egress
        self._max_bytes = max_bytes

    def stream_bytes(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes,
        timeout_s: float,
    ) -> AsyncIterator[bytes]:
        return self._egress.stream_bytes(
            method,
            url,
            purpose="llm_stream",
            headers=headers,
            body=body,
            max_bytes=self._max_bytes,
            timeout_s=timeout_s,
        )


@dataclass(frozen=True)
class RuntimeConfig:
    """Configuration for assembling all eight OpenSciDesk v1.0 runtime ports."""

    workspace: Path | str
    data_dir: Path | str
    credentials_path: Path | str | None = None
    providers: Mapping[str, ProviderConfig] = field(default_factory=dict)
    default_provider: str | None = None
    prices: Mapping[str, Price] | None = None
    llm_stall_timeout_s: float = 30.0
    llm_max_response_bytes: int = 20_000_000
    allowed_domains: Collection[str] | None = None
    project_policies: Mapping[str, Collection[str]] | None = None
    allow_private_egress: bool = False
    proxy_base_url: str = ""
    probe_isolation: bool = True
    python_executable: str | None = None
    r_driver: RDriverHook | None = None
    max_event_queue: int = 256
    ssh_runner: SshRunner | None = None
    ssh_control_dir: Path | str | None = None
    mcp_connect_timeout_s: float = 15.0


def build_runtime(config: RuntimeConfig) -> Runtime:
    """Construct and wire all eight concrete runtime implementations."""
    data_dir = Path(config.data_dir)
    workspace = Path(config.workspace)
    creds_path = (
        Path(config.credentials_path)
        if config.credentials_path is not None
        else data_dir / "credentials.json"
    )
    ssh_ctrl = (
        Path(config.ssh_control_dir)
        if config.ssh_control_dir is not None
        else data_dir / "ssh"
    )

    credentials = FileCredentialStore(creds_path)
    isolation = ProcessIsolation(probe=config.probe_isolation)
    egress = EgressClient(
        allowed_domains=config.allowed_domains,
        project_policies=config.project_policies,
        allow_private=config.allow_private_egress,
        proxy_base_url=config.proxy_base_url,
    )
    llm_egress = EgressClient(
        allowed_domains=config.allowed_domains,
        project_policies=config.project_policies,
        allow_private=config.allow_private_egress,
        allowed_loopback_origins=loopback_origins_for_providers(config.providers),
        proxy_base_url=config.proxy_base_url,
    )
    transport = _EgressStreamTransport(llm_egress, max_bytes=config.llm_max_response_bytes)
    llm = MultiProviderLlm(
        transport,
        config.providers,
        default_provider=config.default_provider,
        credentials=credentials,
        prices=config.prices,
        stall_timeout_s=config.llm_stall_timeout_s,
    )
    host = LocalHost(workspace, isolation=isolation)
    kernels = LocalKernelManager(
        isolation=isolation,
        python_executable=config.python_executable,
        r_driver=config.r_driver,
        max_event_queue=config.max_event_queue,
    )
    compute = RemoteComputeManager(runner=config.ssh_runner, control_dir=ssh_ctrl)
    mcp = McpClient(
        egress=egress,
        credentials=credentials,
        connect_timeout_s=config.mcp_connect_timeout_s,
    )
    return Runtime(
        kernels=kernels,
        host=host,
        llm=llm,
        isolation=isolation,
        credentials=credentials,
        compute=compute,
        mcp=mcp,
        egress=egress,
    )


async def _maybe_await(result: object) -> None:
    if inspect.isawaitable(result):
        await result


async def close_runtime(rt: Runtime) -> None:
    """Tear down kernels, MCP clients, and egress HTTP pools without raising early."""
    errors: list[BaseException] = []
    targets: list[tuple[object, str]] = [
        (rt.kernels, "stop_all"),
        (rt.mcp, "close_all"),
        (rt.egress, "aclose"),
    ]
    llm_egress = getattr(getattr(rt.llm, "_transport", None), "_egress", None)
    if llm_egress is not None and llm_egress is not rt.egress:
        targets.append((llm_egress, "aclose"))
    for obj, method in targets:
        fn = getattr(obj, method, None)
        if fn is None:
            continue
        try:
            await _maybe_await(fn())
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001 - ensure all resources tear down
            errors.append(exc)
    if errors:
        raise errors[0]
