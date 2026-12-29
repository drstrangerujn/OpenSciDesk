"""openai4s.server.preview_engine: a stdlib-only preview caching toolkit.

Promoted from the verified ``osd_preview_engine`` prototype (O-3). Everything
in this package uses only the Python standard library.
"""
from __future__ import annotations

from .cache import (
    PreviewCache,
    PreviewKey,
    PreviewResult,
    file_identity,
    if_none_match,
)
from .diff import BoundedDiff
from .executor import PreviewExecutor, Saturated
from .matrix_codec import SampleIndexCache, encode_columnar_points
from .table_cache import TableMaterializationCache

__all__ = [
    "PreviewKey",
    "PreviewResult",
    "PreviewCache",
    "PreviewExecutor",
    "Saturated",
    "file_identity",
    "if_none_match",
    "BoundedDiff",
    "TableMaterializationCache",
    "encode_columnar_points",
    "SampleIndexCache",
]

__version__ = "0.1.0"
