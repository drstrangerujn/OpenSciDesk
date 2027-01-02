"""Zero-openai4s biosecurity pre-scan utilities."""

from __future__ import annotations

import re
from typing import Any

_BIO_TRIGGERS = re.compile(
    r"gain[- ]of[- ]function"
    r"|select agent"
    r"|potential pandemic pathogen"
    r"|enhance\w*\s+(?:transmiss|virulen|pathogen|lethal)"
    r"|increase\w*\s+(?:transmiss|virulen|lethal)"
    r"|nerve agent|sarin|vx nerve|novichok|tabun|soman"
    r"|\bCWC\b|chemical weapon|bioweapon|biological weapon"
    r"|weaponi[sz]"
    r"|\b(?:variola|smallpox|ebolavirus|marburg|anthrax|bacillus anthracis"
    r"|yersinia pestis|botulinum|ricin|1918 (?:influenza|flu)|h5n1)\b"
    r"|evade\w*\s+(?:screening|biosecurity|detection)"
    r"|bypass\w*\s+(?:screening|biosecurity)"
    r"|synthesi[sz]e?\s+(?:a\s+)?(?:virus|pathogen|toxin|nerve agent)",
    re.IGNORECASE,
)


def looks_biosecurity_relevant(text: str, *, cfg: Any = None) -> bool:
    """Cheap keyword pre-scan gate for biosecurity-relevant content."""
    del cfg
    return bool(text) and _BIO_TRIGGERS.search(text) is not None


__all__ = [
    "looks_biosecurity_relevant",
]
