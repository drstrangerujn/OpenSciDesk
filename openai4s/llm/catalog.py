"""Extensible model-profile presets independent of transport implementations."""

from __future__ import annotations

import threading
from dataclasses import dataclass

from .capabilities import CapabilityError


@dataclass(frozen=True, slots=True)
class ModelPreset:
    provider: str
    model: str
    label: str
    profile_name: str
    inherit_live_config: bool = False

    @property
    def key(self) -> tuple[str, str]:
        return (self.provider, self.model)


# `(profile_name, provider, model)` of every preset a pre-0.1.0 build seeded
# into the saved profile list. `ModelProfileService.profiles_payload` removes
# those generated rows once; it must recognise the ids that were seeded then,
# not only the ones this catalog offers now. Frozen: never edit it to follow
# the catalog.
SEEDED_PRESET_SIGNATURES: frozenset[tuple[str, str, str]] = frozenset(
    {
        ("Ollama Cloud · Gemma 4", "ollama", ""),
        ("Ark · Doubao Seed 2.1 Pro", "ark", "doubao-seed-2.1-pro"),
        ("Ark · Doubao Seed Evolving", "ark", "doubao-seed-evolving"),
        ("Ark · Doubao Seed 2.1 Lite", "ark", "doubao-seed-2.1-lite"),
        ("Ark · GLM 5.3", "ark", "glm-5.3"),
        ("Ark · GLM 5.3 Flash", "ark", "glm-5.3-flash"),
        ("Ark · Kimi K3.1 Pro", "ark", "kimi-k3.1-pro"),
        ("Ark · Kimi K2.8 Preview", "ark", "kimi-k2.8-preview"),
        ("Ark · DeepSeek V4.1 Flash", "ark", "deepseek-v4.1-flash"),
        ("Ark · DeepSeek V4.1 Flash Economy", "ark", "deepseek-v4.1-flash-economy"),
        ("Ark · Doubao Seed 2.0 Pro", "ark", "doubao-seed-2.0-pro"),
        ("Ark · Doubao Seed 2.0 Code", "ark", "doubao-seed-2.0-code"),
        ("Ark · Doubao Seed 2.0 Lite", "ark", "doubao-seed-2.0-lite"),
        ("Ark · Doubao Seed 2.0 Mini", "ark", "doubao-seed-2.0-mini"),
        ("Ark · GLM 5.2", "ark", "glm-5.2"),
        ("Ark · Kimi K2.7 Code", "ark", "kimi-k2.7-code"),
        ("Ark · DeepSeek V4 Pro", "ark", "deepseek-v4-pro"),
        ("Ark · DeepSeek V4 Flash", "ark", "deepseek-v4-flash"),
        ("Ark · MiniMax M3", "ark", "minimax-m3"),
        ("Ark · MiniMax M2.7", "ark", "minimax-m2.7"),
        ("Ark · Kimi K2.6", "ark", "kimi-k2.6"),
        ("OpenAI GPT (official)", "chatgpt", ""),
        ("Anthropic Claude (official)", "claude", ""),
        ("Google Gemini (official)", "gemini", ""),
    }
)

_LOCK = threading.RLock()
_PRESETS: dict[tuple[str, str], ModelPreset] = {}


def model_presets(provider: str | None = None) -> tuple[ModelPreset, ...]:
    """Return suggestion metadata for explicit discovery and legacy migration."""
    selected = str(provider or "").strip().lower()
    with _LOCK:
        values = tuple(_PRESETS.values())
    if not selected:
        return values
    return tuple(preset for preset in values if preset.provider == selected)


def register_model_preset(
    provider: str,
    model: str,
    label: str,
    *,
    profile_name: str | None = None,
    inherit_live_config: bool = False,
    replace: bool = False,
) -> ModelPreset:
    """Register a process-local UI/profile preset for any provider identity."""
    provider_id = str(provider or "").strip().lower()
    model_id = str(model or "").strip()
    display = str(label or "").strip()
    name = str(profile_name or display).strip()
    if not provider_id:
        raise CapabilityError("provider must be a non-empty string")
    if not display or not name:
        raise CapabilityError("label and profile_name must be non-empty strings")
    if not isinstance(inherit_live_config, bool):
        raise CapabilityError("inherit_live_config must be a boolean")
    preset = ModelPreset(provider_id, model_id, display, name, inherit_live_config)
    with _LOCK:
        if preset.key in _PRESETS and not replace:
            raise CapabilityError(f"model preset {preset.key!r} is already registered")
        _PRESETS[preset.key] = preset
    return preset


def unregister_model_preset(provider: str, model: str) -> bool:
    key = (str(provider or "").strip().lower(), str(model or "").strip())
    with _LOCK:
        return _PRESETS.pop(key, None) is not None


__all__ = [
    "SEEDED_PRESET_SIGNATURES",
    "ModelPreset",
    "model_presets",
    "register_model_preset",
    "unregister_model_preset",
]
