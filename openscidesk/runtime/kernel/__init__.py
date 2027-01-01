"""Standalone OpenSciDesk v1.0 kernel bridge & local process-group manager."""

from openscidesk.runtime.kernel import cell_host
from openscidesk.runtime.kernel.manager import (
    WORKER_PATH,
    KernelError,
    KernelLostError,
    KernelStartError,
    LocalKernelManager,
    RDriverHook,
    default_r_command_stub,
)

__all__ = [
    "KernelError",
    "KernelLostError",
    "KernelStartError",
    "LocalKernelManager",
    "RDriverHook",
    "WORKER_PATH",
    "cell_host",
    "default_r_command_stub",
]
