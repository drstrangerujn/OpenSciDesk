"""Visual MCP registry for OpenSciDesk."""

from __future__ import annotations

from typing import Any

__all__ = ["MCPRegistryError", "MCPRegistryManager"]


def __getattr__(name: str) -> Any:
    if name in __all__:
        from . import manager

        return getattr(manager, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
