"""The substring ``LIKE`` pattern the project and artifact searches share.

The pattern is meant for ``LIKE ? ESCAPE '\\'``.
"""

from __future__ import annotations

#: A private-use code point standing in for NUL inside a pattern. SQLite reads
#: the pattern as a C string, so the NUL itself would end it; a code point no
#: stored text is expected to carry keeps the rest of the needle in force and
#: makes the pattern match only text that really contains that code point.
_NUL_STAND_IN = "\ue001"


def like_contains(value: str) -> str:
    """A substring pattern that treats ``\\``, ``%`` and ``_`` as literals."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
        .replace("\x00", _NUL_STAND_IN)
    )
    return f"%{escaped}%"


__all__ = ["like_contains"]
