"""``difflib`` character matching for long, similar texts."""

from __future__ import annotations

from difflib import Match, SequenceMatcher

#: Lengths of the character windows to look for, longest first.
_WINDOWS = (24, 8, 4)


class TextMatcher(SequenceMatcher):
    """``SequenceMatcher(None, a, b, autojunk=False)`` for two strings.

    Results are the same. The base class finds the longest common run by
    visiting every pair of equal characters, so with an alphabet of a few dozen
    letters the time grows with the product of the lengths. In prose a window of
    several characters occurs only once or twice. A common run of ``n``
    characters is a common run of ``n - w + 1`` windows of ``w`` characters that
    starts at the same two positions, so the longest run of windows, earliest
    first, is the longest run of characters, earliest first. If the two ranges
    share no window at all, a shorter one is tried, and finally single
    characters.
    """

    def __init__(self, a: str, b: str) -> None:
        super().__init__(None, a, b, autojunk=False)
        self._windows = [
            (width, SequenceMatcher(None, _split(a, width), _split(b, width), False))
            for width in _WINDOWS
            if len(a) >= width and len(b) >= width
        ]

    def find_longest_match(self, alo=0, ahi=None, blo=0, bhi=None):
        ahi = len(self.a) if ahi is None else ahi
        bhi = len(self.b) if bhi is None else bhi
        for width, matcher in self._windows:
            if ahi - alo < width or bhi - blo < width:
                continue
            i, j, size = matcher.find_longest_match(
                alo, ahi - width + 1, blo, bhi - width + 1
            )
            if size:
                return Match(i, j, size + width - 1)
        return super().find_longest_match(alo, ahi, blo, bhi)


def _split(text: str, width: int) -> list[str]:
    return [text[start : start + width] for start in range(len(text) - width + 1)]
