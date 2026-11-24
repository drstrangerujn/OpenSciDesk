"""Durable user preferences for scientific connectors."""

from __future__ import annotations

import json
import threading
from typing import Any, Mapping

from . import ConnectorError
from .extended_catalog import CATEGORIES, CATEGORY_BY_ID

_SETTINGS_KEY = "osd.connector_prefs"
_LOCK = threading.RLock()


class ConnectorPreferences:
    def __init__(self, store: Any = None) -> None:
        self._store = store
        self._memory: dict[str, bool] = {}

    def to_dict(self) -> dict[str, dict[str, bool]]:
        if self._store is None:
            return {"enabled": dict(self._memory)}
        try:
            raw = json.loads(self._store.get_setting(_SETTINGS_KEY) or "{}")
        except (TypeError, ValueError):
            raw = {}
        enabled = raw.get("enabled") if isinstance(raw, dict) else None
        return {
            "enabled": {
                key: value
                for key, value in (enabled.items() if isinstance(enabled, dict) else ())
                if key in CATEGORY_BY_ID and isinstance(value, bool)
            }
        }

    def is_enabled(self, connector_id: str, *, default_enabled: bool = True) -> bool:
        return self.to_dict()["enabled"].get(connector_id, default_enabled)

    def _save(self, enabled: dict[str, bool]) -> None:
        if self._store is None:
            self._memory = enabled
        else:
            self._store.set_setting(
                _SETTINGS_KEY, json.dumps({"enabled": enabled}, sort_keys=True)
            )

    def set_enabled(self, connector_id: str, enabled: bool) -> None:
        self.set_many({connector_id: enabled})

    def set_category_enabled(self, category: str, enabled: bool) -> None:
        if category not in CATEGORIES:
            raise ConnectorError(f"unknown connector category {category!r}")
        self.set_many(
            {key: enabled for key, value in CATEGORY_BY_ID.items() if value == category}
        )

    def set_many(self, mapping: Mapping[str, bool]) -> None:
        for key, value in mapping.items():
            if key not in CATEGORY_BY_ID:
                raise ConnectorError(f"unknown connector {key!r}")
            if not isinstance(value, bool):
                raise ConnectorError("enabled must be a boolean")
        with _LOCK:
            self._save({**self.to_dict()["enabled"], **mapping})

    def reset(self) -> None:
        with _LOCK:
            self._save({})
