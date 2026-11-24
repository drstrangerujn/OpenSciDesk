"""Storage and execution scope for private Skills."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openai4s.config import Config
from openscidesk.domain_packs.registry import LOCAL_OWNER, owner_data_dir, runtime_owner


def personal_data_dir(cfg: Config, owner: str | None) -> Path | None:
    if not getattr(cfg, "team_mode", False):
        return Path(cfg.data_dir).expanduser()
    if not owner or owner == LOCAL_OWNER:
        return None
    return owner_data_dir(cfg.data_dir, owner)


def runtime_skill_owner(cfg: Config, store: Any, session_id: str | None) -> str | None:
    return runtime_owner(store, session_id, team_mode=cfg.team_mode)
