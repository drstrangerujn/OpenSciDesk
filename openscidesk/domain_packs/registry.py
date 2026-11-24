"""Owner-scoped domain packs and their prompt and review policy."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from typing import Any

_PACK_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_STATE_FILE = "domain_packs.json"
_DEFAULT_PACK_ID = "general_science"
LOCAL_OWNER = "single-owner"
_STATE_LOCK = RLock()


def owner_data_dir(data_dir: Path | str, owner: str) -> Path:
    digest = hashlib.sha256(owner.encode("utf-8")).hexdigest()
    path = Path(data_dir).expanduser() / "private-domain-packs" / digest
    if path.parent.is_symlink() or path.is_symlink():
        raise PermissionError("unsafe private domain pack storage")
    return path


def request_owner(handler: Any, cfg: Any) -> str | None:
    identity = getattr(handler, "_team_identity", None)
    if identity is not None:
        return str(identity.user_id or "") or None
    return None if getattr(cfg, "team_mode", False) else LOCAL_OWNER


def runtime_owner(store: Any, session_id: str | None, *, team_mode: bool) -> str | None:
    if not team_mode:
        return LOCAL_OWNER
    from openai4s.execution_principal import current

    principal = current()
    return owner_in_session(store, session_id, principal.user_id if principal else None)


def owner_in_session(
    store: Any, session_id: str | None, owner_id: str | None
) -> str | None:
    if not owner_id or not session_id:
        return None
    try:
        owner = store.team.session_owner(session_id)
    except Exception:  # noqa: BLE001 — absent or unprovable ownership is denied
        return None
    return owner_id if owner and owner.get("user_id") == owner_id else None


@dataclass(frozen=True)
class DomainPack:
    """One pluggable domain behaviour pack (data only, no endpoints)."""

    id: str
    name_zh: str
    name_en: str
    description: str = ""
    system_rules: tuple[str, ...] = ()
    default_connectors: tuple[str, ...] = ()
    review_checklist: tuple[str, ...] = ()
    banned_phrases: tuple[str, ...] = ()
    require_frozen_plan: bool = False
    recommended_skill_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name_zh": self.name_zh,
            "name_en": self.name_en,
            "description": self.description,
            "system_rules": list(self.system_rules),
            "default_connectors": list(self.default_connectors),
            "review_checklist": list(self.review_checklist),
            "banned_phrases": list(self.banned_phrases),
            "require_frozen_plan": self.require_frozen_plan,
            "recommended_skill_ids": list(self.recommended_skill_ids),
        }


def pack_from_dict(payload: object) -> DomainPack:
    """Validate an untrusted pack payload into a ``DomainPack``."""
    if not isinstance(payload, dict):
        raise ValueError("pack must be a JSON object")
    pack_id = str(payload.get("id") or "").strip()
    if not _PACK_ID_RE.fullmatch(pack_id):
        raise ValueError(
            f"pack id must match ^[a-z][a-z0-9_]{{1,63}}$ (lowercase slug): {pack_id!r}"
        )
    name_zh = str(payload.get("name_zh") or "").strip()
    name_en = str(payload.get("name_en") or "").strip()
    if not name_zh and not name_en:
        raise ValueError("pack needs a name_zh or name_en")

    def str_list(key: str) -> tuple[str, ...]:
        value = payload.get(key) or []
        if not isinstance(value, list) or not all(
            isinstance(item, str) and item.strip() for item in value
        ):
            raise ValueError(f"{key} must be a list of non-empty strings")
        return tuple(item.strip() for item in value)

    return DomainPack(
        id=pack_id,
        name_zh=name_zh or name_en,
        name_en=name_en or name_zh,
        description=str(payload.get("description") or "").strip(),
        system_rules=str_list("system_rules"),
        default_connectors=str_list("default_connectors"),
        review_checklist=str_list("review_checklist"),
        banned_phrases=str_list("banned_phrases"),
        require_frozen_plan=bool(payload.get("require_frozen_plan", False)),
        recommended_skill_ids=str_list("recommended_skill_ids"),
    )


def _scope_key(project_id: str | None, session_id: str | None) -> str:
    if session_id:
        return f"session:{session_id}"
    if project_id:
        return f"project:{project_id}"
    return "default"


class DomainPackRegistry:
    """Lists built-in + custom packs, binds defaults, renders prompt policy."""

    def __init__(
        self, data_dir: Path | str, *, owner: str | None = LOCAL_OWNER
    ) -> None:
        base = Path(data_dir).expanduser()
        self._state_path = owner_data_dir(base, owner) / _STATE_FILE if owner else None
        self._legacy_path = base / _STATE_FILE if owner == LOCAL_OWNER else None

    def get(self, pack_id: str) -> DomainPack | None:
        from openscidesk.domain_packs import builtin_packs

        builtin = builtin_packs.get_builtin_pack(pack_id)
        if builtin is not None:
            return builtin
        payload = self._load_state()["custom"].get(pack_id)
        if payload is None:
            return None
        try:
            pack = pack_from_dict(payload)
            return pack if pack.id == pack_id else None
        except ValueError:
            return None

    def list_packs(self) -> list[dict]:
        from openscidesk.domain_packs import builtin_packs

        packs = {pack.id: pack.to_dict() for pack in builtin_packs.iter_builtin_packs()}
        for pack_id, payload in sorted(self._load_state()["custom"].items()):
            try:
                pack = pack_from_dict(payload)
                if pack.id == pack_id and pack_id not in packs:
                    packs[pack_id] = pack.to_dict()
            except ValueError:
                continue
        return list(packs.values())

    def create_custom(self, payload: object) -> dict:
        return self._write_custom(pack_from_dict(payload), replace=False)

    def update_custom(self, pack_id: str, payload: object) -> dict:
        with _STATE_LOCK:
            current = self._load_state()["custom"].get(pack_id)
            if current is None or pack_id == _DEFAULT_PACK_ID:
                raise KeyError("domain pack not found")
            if not isinstance(payload, dict) or payload.get("id", pack_id) != pack_id:
                raise ValueError("pack id cannot change")
            return self._write_custom(
                pack_from_dict({**current, **payload}), replace=True
            )

    def _write_custom(self, pack: DomainPack, *, replace: bool) -> dict:
        if pack.id == _DEFAULT_PACK_ID:
            raise ValueError("pack id collides with the shared default pack")
        with _STATE_LOCK:
            state = self._load_state()
            if not replace and pack.id in state["custom"]:
                raise ValueError(f"custom pack already exists: {pack.id}")
            state["custom"][pack.id] = pack.to_dict()
            self._save_state(state)
        return pack.to_dict()

    def bind(
        self,
        pack_id: str,
        project_id: str | None = None,
        session_id: str | None = None,
    ) -> dict:
        with _STATE_LOCK:
            if self.get(pack_id) is None:
                raise KeyError("domain pack not found")
            state = self._load_state()
            scope = _scope_key(project_id, session_id)
            state["bindings"][scope] = pack_id
            self._save_state(state)
        return {"scope": scope, "pack_id": pack_id}

    def resolve(
        self, project_id: str | None = None, session_id: str | None = None
    ) -> dict:
        """The active pack for a scope: session → project → default → builtin."""
        bindings = self._load_state()["bindings"]
        scopes = []
        if session_id:
            scopes.append(f"session:{session_id}")
        if project_id:
            scopes.append(f"project:{project_id}")
        scopes.append("default")
        for scope in scopes:
            pack_id = bindings.get(scope)
            if isinstance(pack_id, str) and pack_id:
                pack = self.get(pack_id)
                if pack is not None:
                    return pack.to_dict()
        from openscidesk.domain_packs import builtin_packs

        fallback = builtin_packs.get_builtin_pack(_DEFAULT_PACK_ID)
        return fallback.to_dict() if fallback is not None else {}

    def render_prompt(
        self,
        pack_id: str | None = None,
        project_id: str | None = None,
        session_id: str | None = None,
    ) -> str:
        if pack_id:
            pack = self.get(pack_id)
            if pack is None:
                raise KeyError(f"unknown domain pack: {pack_id}")
            return render_pack_prompt(pack.to_dict())
        return render_pack_prompt(
            self.resolve(project_id=project_id, session_id=session_id)
        )

    def render_review_policy(self, pack_id: str | None = None) -> dict:
        if pack_id:
            pack = self.get(pack_id)
            if pack is None:
                raise KeyError(f"unknown domain pack: {pack_id}")
            payload = pack.to_dict()
        else:
            payload = self.resolve()
        return {
            "pack_id": payload.get("id"),
            "review_checklist": list(payload.get("review_checklist") or []),
            "banned_phrases": list(payload.get("banned_phrases") or []),
            "require_frozen_plan": bool(payload.get("require_frozen_plan")),
        }

    def _load_state(self) -> dict:
        if self._state_path is None:
            return {"custom": {}, "bindings": {}}
        if self._state_path.exists() or self._legacy_path is None:
            return read_pack_state(self._state_path)
        return read_pack_state(self._legacy_path)

    def _save_state(self, state: dict) -> None:
        if self._state_path is None:
            raise PermissionError("a pack owner is required")
        write_private_json(self._state_path, state)

    def import_legacy(self, packs: list[dict], state: dict) -> tuple[int, int]:
        """Merge explicitly attributed legacy data without replacing owner edits."""
        with _STATE_LOCK:
            current = self._load_state()
            for payload in packs:
                pack = pack_from_dict(payload)
                if pack.id != _DEFAULT_PACK_ID:
                    current["custom"].setdefault(pack.id, pack.to_dict())
            for scope, pack_id in state["bindings"].items():
                if isinstance(pack_id, str) and (
                    pack_id == _DEFAULT_PACK_ID or pack_id in current["custom"]
                ):
                    current["bindings"].setdefault(scope, pack_id)
            self._save_state(current)
            return len(current["custom"]), len(current["bindings"])


def read_pack_state(path: Path) -> dict:
    if path.is_symlink():
        raise PermissionError("unsafe domain pack state file")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"custom": {}, "bindings": {}}
    if not isinstance(payload, dict) or any(
        not isinstance(payload.get(key), dict) for key in ("custom", "bindings")
    ):
        raise ValueError("invalid domain pack state")
    return payload


def write_private_json(path: Path, state: dict) -> None:
    path.parent.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    stream = NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    )
    temp_path = Path(stream.name)
    try:
        with stream:
            json.dump(state, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def render_pack_prompt(pack: dict) -> str:
    """The combined system prompt for one pack: rules + policy + checklist."""
    title = pack.get("name_zh") or pack.get("name_en") or pack.get("id") or ""
    name_en = pack.get("name_en") or ""
    header = f"# 领域包：{title}（{name_en}）" if name_en else f"# 领域包：{title}"
    lines = [header]
    description = str(pack.get("description") or "")
    if description:
        lines += ["", description]
    rules = pack.get("system_rules") or []
    if rules:
        lines += ["", "## 系统规则"]
        lines += [f"{index}. {rule}" for index, rule in enumerate(rules, 1)]
    connectors = pack.get("default_connectors") or []
    if connectors:
        lines += ["", "## 默认连接器"]
        lines += [f"- {connector}" for connector in connectors]
    checklist = pack.get("review_checklist") or []
    if checklist:
        lines += ["", "## 审查清单"]
        lines += [f"- [ ] {item}" for item in checklist]
    skills = pack.get("recommended_skill_ids") or []
    if skills:
        lines += ["", "## Recommended skills"]
        lines += [f"- {skill_id}" for skill_id in skills]
    banned = pack.get("banned_phrases") or []
    if banned:
        lines += ["", "## 禁用表述"]
        lines += [f"- {phrase}" for phrase in banned]
    if pack.get("require_frozen_plan"):
        lines += ["", "## 冻结计划", "分析计划哈希未锁定前，禁止运行回归/统计类分析。"]
    return "\n".join(lines)
