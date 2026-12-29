"""Make model text encodable before anything stores or sends it.

JSON may carry half of a surrogate pair (``"\\ud83d"``): some servers cut an
emoji between two stream events, or at the token limit. Python keeps the half
as is, and the first SQLite write, digest or WebSocket frame that encodes the
text as UTF-8 then raises and ends the turn.
"""

from __future__ import annotations

from typing import Any, Callable


def encodable(text: str) -> str:
    """Join split pairs; a half without its partner becomes U+FFFD."""

    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def encodable_reply(value: Any) -> Any:
    """``encodable`` applied to every string of a plain JSON value."""

    if type(value) is str:
        return encodable(value)
    if type(value) is dict:
        changed = False
        out: dict[Any, Any] = {}
        for k, v in value.items():
            nk = encodable_reply(k)
            nv = encodable_reply(v)
            if nk is not k or nv is not v:
                changed = True
            out[nk] = nv
        return out if changed else value
    if type(value) is list:
        changed = False
        items: list[Any] = []
        for item in value:
            ni = encodable_reply(item)
            if ni is not item:
                changed = True
            items.append(ni)
        return items if changed else value
    return value


def encodable_stream(sink: Callable[[str], Any]) -> Callable[[str], Any]:
    """Pass stream pieces on, holding half a pair back until the rest is here."""

    held = ""

    def forward(piece: Any) -> Any:
        nonlocal held
        if not isinstance(piece, str):
            return sink(piece)
        text, held = held + piece, ""
        if "\ud800" <= text[-1:] <= "\udbff":
            text, held = text[:-1], text[-1]
        return sink(encodable(text)) if text else None

    return forward


__all__ = ["encodable", "encodable_reply", "encodable_stream"]
