"""Four-light environment doctor and plain-language error translator.

Pure standard library at import time: no scientific packages are imported, and
module availability is checked with :func:`importlib.util.find_spec`.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

try:  # stdlib-only helper; keep import failures from breaking diagnostics
    from openscidesk.osd.conda import discover_conda_exe
except Exception:  # pragma: no cover - defensive fallback

    def discover_conda_exe(data_dir: Any = None) -> tuple[None, str]:
        return None, ""

_STATUS_RANK = {"green": 0, "yellow": 1, "red": 2}
REPO_ROOT = Path(__file__).resolve().parent.parent
_GB = 1_000_000_000
_MODEL_ENV_VARS = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPENSCIDESK_API_KEY",
)
_PLACEHOLDER_VALUES = {
    "",
    "none",
    "null",
    "false",
    "0",
    "changeme",
    "change-me",
    "your_api_key",
    "your_api_key_here",
    "your-api-key",
    "sk-xxx",
    "sk-xxxx",
    "xxx",
}
_CHATGPT_FLAG_KEYS = (
    "chatgpt_plan_connected",
    "chatgpt_plan_auth",
    "chatgpt_plan",
    "chatgpt_web_auth",
    "chatgpt_plan_web_auth",
    "chatgpt_web_connected",
    "chatgpt_web_logged_in",
    "osd.chatgpt_plan_auth",
    "osd.chatgpt_web_auth",
    "osd.chatgpt_plan_connected",
)


# ---------------------------------------------------------------------------
# Small, defensive store/config accessors
# ---------------------------------------------------------------------------


def _safe_call(obj: Any, attr: str, *args: Any) -> Any:
    if obj is None:
        return None
    fn = getattr(obj, attr, None)
    if not callable(fn):
        return None
    try:
        return fn(*args)
    except TypeError:
        try:
            if len(args) == 1:
                return fn(args[0], None)
            return None
        except Exception:  # noqa: BLE001 - diagnostics must never crash
            return None
    except Exception:  # noqa: BLE001 - diagnostics must never crash
        return None


def _store_get_setting(store: Any, key: str) -> Any:
    return _safe_call(store, "get_setting", key)


def _store_get_settings_batch(store: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    """Fetch multiple settings in one SQLite query when supported, else fall back per key."""
    if not keys:
        return {}
    raw_store = getattr(store, "raw_store", None)
    fetchall = getattr(raw_store, "fetchall", None)
    if callable(fetchall):
        try:
            placeholders = ",".join("?" for _ in keys)
            rows = fetchall(
                f"SELECT key, value FROM setting WHERE key IN ({placeholders})",
                keys,
            )
            found: dict[str, Any] = {k: None for k in keys}
            for row in rows:
                k = str(row["key"])
                raw_val = row["value"]
                try:
                    found[k] = json.loads(raw_val) if isinstance(raw_val, str) else raw_val
                except (ValueError, TypeError):
                    found[k] = raw_val
            return found
        except Exception:  # noqa: BLE001
            pass
    return {k: _store_get_setting(store, k) for k in keys}


def _store_get_secret(store: Any, key: str) -> Any:
    return _safe_call(store, "get_secret_setting", key)


def _is_usable_key(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    lowered = text.lower()
    if lowered in _PLACEHOLDER_VALUES:
        return False
    if lowered.startswith(("your_", "your-", "<", "replace_", "...")):
        return False
    if set(text) <= {"*", "x", "X", "-", "_"}:
        return False
    return True


def _truthy_flag(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return False
        lowered = text.lower()
        if lowered in {
            "0",
            "false",
            "no",
            "off",
            "none",
            "null",
            "disconnected",
            "unauthorized",
            "authorization_required",
            "unavailable",
            "planned",
        }:
            return False
        if text[:1] in "{[":
            try:
                parsed = json.loads(text)
            except (TypeError, ValueError):
                return True
            return _truthy_flag(parsed)
        return True
    if isinstance(value, dict):
        for key in (
            "available",
            "connected",
            "authorized",
            "logged_in",
            "authenticated",
            "active",
            "ok",
            "enabled",
        ):
            if key in value and _truthy_flag(value[key]):
                return True
        status = value.get("status")
        if isinstance(status, str) and status.strip().lower() in {
            "connected",
            "authorized",
            "ready",
            "active",
            "ok",
            "completed",
        }:
            return True
        accounts = value.get("accounts")
        if isinstance(accounts, list):
            return any(_truthy_flag(item) for item in accounts)
        return False
    if isinstance(value, (list, tuple, set)):
        return bool(value)
    return bool(value)


def _json_has_entries(raw: Any) -> bool:
    if raw is None:
        return False
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return False
        try:
            raw = json.loads(text)
        except (TypeError, ValueError):
            return False
    if isinstance(raw, dict):
        if "profiles" in raw:
            return _json_has_entries(raw.get("profiles"))
        return bool(raw)
    if isinstance(raw, (list, tuple, set)):
        return len(raw) > 0
    return False


def _list_profiles(store: Any) -> bool:
    for attr in ("list_profiles", "list_model_profiles"):
        fn = getattr(store, attr, None)
        if not callable(fn):
            continue
        try:
            result = fn()
        except Exception:  # noqa: BLE001
            continue
        if _json_has_entries(result):
            return True
    return False


def _slots_configured(raw: Any) -> bool:
    if raw is None:
        return False
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return False
    if not isinstance(raw, dict):
        return False
    for key in ("author_profile_id", "reviewer_profile_id", "author_profile", "reviewer_profile"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            return True
    return False


def _cfg_api_key_present(cfg: Any) -> bool:
    llm = getattr(cfg, "llm", None)
    if llm is not None and _is_usable_key(getattr(llm, "api_key", None)):
        return True
    return _is_usable_key(getattr(cfg, "api_key", None))


def _data_dir_for(cfg: Any) -> Path:
    raw = getattr(cfg, "data_dir", None) if cfg is not None else None
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = (
            os.environ.get("OPENSCIDESK_DATA_DIR")
            or os.environ.get("OPENAI4S_DATA_DIR")
            or (Path.home() / ".openscidesk")
        )
    try:
        return Path(raw).expanduser()
    except (TypeError, ValueError):
        return Path.home() / ".openscidesk"


def _light(
    light_id: str,
    status: str,
    title_zh: str,
    title_en: str,
    detail_zh: str,
    detail_en: str,
    fix_action: str | None,
) -> dict:
    return {
        "id": light_id,
        "status": status,
        "title_zh": title_zh,
        "title_en": title_en,
        "detail_zh": detail_zh,
        "detail_en": detail_en,
        "fix_action": fix_action,
    }


# ---------------------------------------------------------------------------
# The four lights
# ---------------------------------------------------------------------------


def _check_model(cfg: Any, store: Any) -> dict:
    sources: list[str] = []
    for env_name in _MODEL_ENV_VARS:
        if _is_usable_key(os.environ.get(env_name)):
            sources.append(env_name)
    for secret_name in (
        "llm_api_key",
        "openai_api_key",
        "anthropic_api_key",
        "gemini_api_key",
        "deepseek_api_key",
    ):
        if _is_usable_key(_store_get_secret(store, secret_name)):
            sources.append(secret_name)
    model_keys = (
        "llm_api_key",
        "active_model_profile",
        "model_profiles",
        "osd.model_profiles",
        "osd.model_slots",
        *tuple(_CHATGPT_FLAG_KEYS),
    )
    batch = _store_get_settings_batch(store, model_keys)
    if _is_usable_key(batch.get("llm_api_key")):
        sources.append("llm_api_key")
    if _cfg_api_key_present(cfg):
        sources.append("config")
    if _list_profiles(store):
        sources.append("profiles")
    active_profile = batch.get("active_model_profile")
    if isinstance(active_profile, str) and active_profile.strip():
        sources.append("active_model_profile")
    for setting_name in ("model_profiles", "osd.model_profiles"):
        if _json_has_entries(batch.get(setting_name)):
            sources.append(setting_name)
    if _slots_configured(batch.get("osd.model_slots")):
        sources.append("model_slots")
    for flag_name in _CHATGPT_FLAG_KEYS:
        if _truthy_flag(batch.get(flag_name)):
            sources.append(flag_name)
            break

    if sources:
        return _light(
            "model",
            "green",
            "模型与认证",
            "Model & Auth",
            "已检测到可用的模型凭据、模型配置或 ChatGPT 授权。",
            "A model credential, saved model profile, or ChatGPT authorization was detected.",
            None,
        )
    return _light(
        "model",
        "red",
        "模型与认证",
        "Model & Auth",
        "未检测到模型 API Key、已保存的模型配置或 ChatGPT 登录授权。",
        "No model API key, saved model profile, or ChatGPT authorization was found.",
        "open_model_settings",
    )


def _module_available(name: str) -> bool:
    if not isinstance(name, str) or not name.strip():
        return False
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, AttributeError, ValueError, ModuleNotFoundError):
        return False
    except Exception:  # noqa: BLE001 - broken metadata must not crash doctor
        return False


def _conda_available(data_dir: Path) -> bool:
    try:
        result = discover_conda_exe(data_dir)
    except Exception:  # noqa: BLE001 - missing/broken helper is simply unavailable
        return False
    if isinstance(result, (tuple, list)):
        exe = result[0] if result else None
    else:
        exe = result
    return bool(exe)


def _which(name: str) -> bool:
    try:
        return bool(shutil.which(name))
    except Exception:  # noqa: BLE001
        return False


def _check_runtime(cfg: Any, check_python_modules: tuple[str, ...]) -> dict:
    requested = tuple(str(item) for item in (check_python_modules or ()) if str(item).strip())
    present = [name for name in requested if _module_available(name)]
    missing = [name for name in requested if name not in present]

    try:
        version = sys.version_info
        version_ok = (int(version[0]), int(version[1])) >= (3, 10)
        version_text = f"{int(version[0])}.{int(version[1])}.{int(version[2])}"
    except Exception:  # noqa: BLE001
        version_ok = False
        version_text = "unknown"

    data_dir = _data_dir_for(cfg)
    conda = _conda_available(data_dir)
    uv = _which("uv")
    rscript = _which("Rscript")

    if not version_ok:
        return _light(
            "runtime",
            "red",
            "运行环境",
            "Runtime",
            f"当前 Python 版本（{version_text}）不受支持或解释器异常，需要 Python 3.10 或更高版本。",
            f"The Python interpreter ({version_text}) is unsupported or broken; Python 3.10+ is required.",
            "open_env_wizard",
        )

    if requested and not present and not conda and not uv:
        return _light(
            "runtime",
            "red",
            "运行环境",
            "Runtime",
            f"核心 Python 模块全部缺失（{', '.join(missing)}），且未检测到 Conda、micromamba 或 uv。",
            f"All requested Python modules are missing ({', '.join(missing)}), and no Conda, micromamba, or uv was found.",
            "open_env_wizard",
        )

    present_text = ", ".join(present) if present else "none"
    missing_text = ", ".join(missing) if missing else "none"
    tools_text = (
        f"Conda/micromamba={'yes' if conda else 'no'}, "
        f"uv={'yes' if uv else 'no'}, Rscript={'yes' if rscript else 'no'}"
    )
    if missing or not rscript:
        reasons_zh = []
        reasons_en = []
        if missing:
            reasons_zh.append(f"缺少 Python 模块：{missing_text}")
            reasons_en.append(f"missing Python modules: {missing_text}")
        if not rscript:
            reasons_zh.append("未找到 Rscript，R 分析不可用")
            reasons_en.append("Rscript is not available")
        return _light(
            "runtime",
            "yellow",
            "运行环境",
            "Runtime",
            f"Python {version_text}；{'; '.join(reasons_zh)}。已安装模块：{present_text}。{tools_text}",
            f"Python {version_text}; {'; '.join(reasons_en)}. Present modules: {present_text}. {tools_text}",
            "open_env_wizard",
        )

    return _light(
        "runtime",
        "green",
        "运行环境",
        "Runtime",
        f"Python {version_text}；所需 Python 模块齐全（{present_text}），Rscript 可用。{tools_text}",
        f"Python {version_text}; all requested Python modules are available ({present_text}), and Rscript is available. {tools_text}",
        None,
    )


def _mcp_json_has_pubmed(raw: Any) -> bool:
    if raw is None:
        return False
    data: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return False
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return "pubmed" in text.lower()
    if isinstance(data, dict):
        servers = data.get("servers")
        if isinstance(servers, list):
            for row in servers:
                if not isinstance(row, dict):
                    continue
                if row.get("enabled") is False:
                    continue
                args = row.get("args") if isinstance(row.get("args"), list) else []
                blob = " ".join(
                    str(value)
                    for value in (
                        row.get("id"),
                        row.get("name"),
                        row.get("description"),
                        row.get("command"),
                        row.get("url"),
                        *args,
                    )
                    if value is not None
                ).lower()
                if "pubmed" in blob:
                    return True
        for key, value in data.items():
            if "pubmed" in str(key).lower() and _truthy_flag(value):
                return True
        return False
    if isinstance(data, list):
        for row in data:
            if isinstance(row, dict) and row.get("enabled") is not False:
                blob = " ".join(str(value) for value in row.values() if value is not None).lower()
                if "pubmed" in blob:
                    return True
            elif "pubmed" in str(row).lower():
                return True
        return False
    return "pubmed" in str(data).lower()


def _pubmed_ready(store: Any) -> bool:
    try:
        from openscidesk.connectors.state import ConnectorPreferences

        enabled_map = ConnectorPreferences(store).to_dict().get("enabled", {})
        if "pubmed" in enabled_map:
            return bool(enabled_map["pubmed"])
    except Exception:  # noqa: BLE001
        pass
    pubmed_flag_keys = (
        "pubmed",
        "pubmed_enabled",
        "osd.pubmed",
        "osd.pubmed_enabled",
        "pubmed_preset",
    )
    pubmed_mcp_keys = (
        "osd.mcp_servers",
        "mcp_servers",
        "mcp_presets",
        "osd.mcp_presets",
    )
    batch = _store_get_settings_batch(store, (*pubmed_flag_keys, *pubmed_mcp_keys))
    for setting_name in pubmed_flag_keys:
        if _truthy_flag(batch.get(setting_name)):
            return True
    for env_name in ("OPENSCIDESK_PUBMED_ENABLED", "OPENAI4S_PUBMED_ENABLED"):
        if _truthy_flag(os.environ.get(env_name)):
            return True
    for setting_name in pubmed_mcp_keys:
        if _mcp_json_has_pubmed(batch.get(setting_name)):
            return True
    try:
        from openscidesk.mcp_registry import presets as preset_module

        builtins = getattr(preset_module, "BUILTIN_PRESETS", {}) or {}
        if isinstance(builtins, dict):
            for preset_id, meta in builtins.items():
                if "pubmed" in str(preset_id).lower():
                    return True
                if isinstance(meta, dict):
                    blob = " ".join(
                        str(meta.get(key) or "")
                        for key in ("id", "name", "description", "description_en")
                    ).lower()
                    if "pubmed" in blob:
                        return True
        if isinstance(builtins, (list, tuple)):
            for meta in builtins:
                if "pubmed" in str(meta).lower():
                    return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _check_scholarly(cfg: Any, store: Any) -> dict:
    skill_ready = (REPO_ROOT / "skills" / "cn-academic-writing" / "SKILL.md").is_file()
    zotero_ready = (
        REPO_ROOT / "openscidesk" / "documents" / "zotero_docx_core.py"
    ).is_file()
    pubmed_ready = _pubmed_ready(store)
    ready_count = int(skill_ready) + int(zotero_ready) + int(pubmed_ready)

    def mark(flag: bool) -> str:
        return "ready" if flag else "missing"

    detail_zh = (
        f"中文学术写作技能：{ '就绪' if skill_ready else '缺失' }；"
        f"Zotero/DOCX 核心：{ '就绪' if zotero_ready else '缺失' }；"
        f"PubMed/MCP 文献能力：{ '就绪' if pubmed_ready else '未配置' }。"
    )
    detail_en = (
        f"Chinese academic-writing skill: {mark(skill_ready)}; "
        f"Zotero/DOCX core: {mark(zotero_ready)}; "
        f"PubMed/MCP literature readiness: {mark(pubmed_ready)}."
    )
    if ready_count == 3:
        return _light(
            "scholarly",
            "green",
            "学术写作与文献",
            "Scholarly Tools",
            detail_zh,
            detail_en,
            None,
        )
    if ready_count == 0:
        return _light(
            "scholarly",
            "red",
            "学术写作与文献",
            "Scholarly Tools",
            detail_zh,
            detail_en,
            "open_mcp_settings",
        )
    return _light(
        "scholarly",
        "yellow",
        "学术写作与文献",
        "Scholarly Tools",
        detail_zh,
        detail_en,
        "open_mcp_settings",
    )


def _check_storage(cfg: Any) -> dict:
    data_dir = _data_dir_for(cfg)
    exists = False
    is_dir = False
    writable = False
    probe = data_dir
    try:
        exists = data_dir.exists()
        is_dir = data_dir.is_dir() if exists else False
    except OSError:
        exists = False
        is_dir = False
    if exists and is_dir:
        writable = os.access(data_dir, os.W_OK | os.X_OK)
    elif exists and not is_dir:
        writable = False
    else:
        try:
            while not probe.exists() and probe != probe.parent:
                probe = probe.parent
            writable = probe.is_dir() and os.access(probe, os.W_OK | os.X_OK)
        except OSError:
            writable = False

    free_bytes: int | None = None
    disk_probe = data_dir if exists and is_dir else probe
    try:
        usage = shutil.disk_usage(disk_probe)
        free_bytes = int(usage.free)
    except Exception:  # noqa: BLE001
        free_bytes = None

    free_gb = None if free_bytes is None else round(free_bytes / _GB, 1)
    free_text = "unknown" if free_gb is None else f"{free_gb:.1f} GB"

    if free_bytes is not None and free_bytes < _GB:
        status = "red"
        detail_zh = f"数据目录可用空间仅 {free_text}（低于 1 GB），无法稳定保存分析结果。"
        detail_en = f"Only {free_text} free at the data directory (below 1 GB); analyses may fail partway."
    elif not writable or (exists and not is_dir):
        status = "red"
        detail_zh = f"数据目录不可写或路径无效：{data_dir}（可用空间 {free_text}）。"
        detail_en = f"The data directory is not writable or is invalid: {data_dir} ({free_text} free)."
    elif free_bytes is None:
        status = "yellow"
        detail_zh = f"无法读取数据目录所在磁盘的可用空间：{data_dir}。"
        detail_en = f"Could not read free disk space for the data directory: {data_dir}."
    elif not exists:
        status = "yellow"
        detail_zh = f"数据目录尚未创建（{data_dir}），父目录可写，可用空间 {free_text}。"
        detail_en = f"The data directory does not exist yet ({data_dir}); its parent is writable with {free_text} free."
    elif free_bytes < 5 * _GB:
        status = "yellow"
        detail_zh = f"数据目录可用空间 {free_text}（不足 5 GB），建议清理磁盘。"
        detail_en = f"{free_text} free at the data directory (below 5 GB); consider freeing disk space."
    else:
        status = "green"
        detail_zh = f"数据目录可写，可用空间 {free_text}。"
        detail_en = f"The data directory is writable with {free_text} free."

    return _light(
        "storage",
        status,
        "存储空间",
        "Storage",
        detail_zh,
        detail_en,
        None if status == "green" else "free_disk_space",
    )


def run_env_doctor(
    cfg: Any,
    store: Any,
    *,
    check_python_modules: tuple[str, ...] = (
        "numpy",
        "pandas",
        "matplotlib",
        "scipy",
    ),
) -> dict:
    """Run exactly four environment lights: model, runtime, scholarly, storage."""
    lights = [
        _check_model(cfg, store),
        _check_runtime(cfg, tuple(check_python_modules or ())),
        _check_scholarly(cfg, store),
        _check_storage(cfg),
    ]
    overall = max(
        (light["status"] for light in lights),
        key=lambda status: _STATUS_RANK.get(status, 0),
    )
    return {"overall": overall, "lights": lights}


# ---------------------------------------------------------------------------
# Plain-language error translator
# ---------------------------------------------------------------------------

_PY_MODULE_RE = re.compile(
    r"No module named\s+['\"]?([A-Za-z_][A-Za-z0-9_.]*)", re.IGNORECASE
)
_R_PACKAGE_RE = re.compile(
    r"there is no package called\s+[\u2018\u2019'\"`]?([A-Za-z][A-Za-z0-9._]*)",
    re.IGNORECASE,
)
_SAFE_PY_MODULE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*\Z")
_SAFE_R_PACKAGE = re.compile(r"[A-Za-z][A-Za-z0-9._]{0,63}\Z")


def _extract_python_module(text: str) -> str | None:
    match = _PY_MODULE_RE.search(text)
    if not match:
        return None
    name = match.group(1).rstrip(".")
    if len(name) > 160 or not _SAFE_PY_MODULE.fullmatch(name):
        return None
    return name


def _extract_r_package(text: str) -> str | None:
    match = _R_PACKAGE_RE.search(text)
    if not match:
        return None
    name = match.group(1).rstrip(".")
    if not _SAFE_R_PACKAGE.fullmatch(name):
        return None
    return name


def _action(
    action_id: str, label_zh: str, label_en: str, payload: Any = None
) -> dict:
    return {
        "id": action_id,
        "label_zh": label_zh,
        "label_en": label_en,
        "payload": payload,
    }


def _error_specs() -> list[tuple[str, re.Pattern[str], dict]]:
    return [
        (
            "ssh_auth",
            re.compile(
                r"permission denied\s*\(publickey|host key verification failed|"
                r"remote host identification has changed|publickey,password",
                re.IGNORECASE,
            ),
            {
                "title_zh": "SSH 认证失败",
                "title_en": "SSH authentication failed",
                "explanation_zh": "远程主机拒绝了 SSH 公钥认证，或主机指纹校验未通过。请检查 SSH 密钥、用户名和 known_hosts。",
                "explanation_en": "The remote host rejected SSH public-key authentication, or the host key could not be verified. Check your SSH key, username, and known_hosts.",
                "actions": [
                    _action("check_ssh_key", "检查 SSH 密钥", "Check SSH key"),
                    _action("open_compute_settings", "打开远程计算设置", "Open remote compute settings"),
                ],
            },
        ),
        (
            "missing_python_module",
            re.compile(r"ModuleNotFoundError|No module named", re.IGNORECASE),
            {
                "title_zh": "缺少 Python 依赖包",
                "title_en": "Missing Python package",
                "explanation_zh": "当前 Python 环境未安装代码所需的依赖包。请在隔离环境或环境向导中安装后重试。",
                "explanation_en": "A Python package required by the code is not installed in the current environment. Install it in an isolated environment or via the Environment Wizard.",
                "actions": [
                    _action("install_python_module", "安装到隔离环境", "Install in isolated environment"),
                    _action("open_env_wizard", "打开环境向导", "Open Environment Wizard"),
                ],
            },
        ),
        (
            "missing_r_package",
            re.compile(r"there is no package called", re.IGNORECASE),
            {
                "title_zh": "缺少 R 依赖包",
                "title_en": "Missing R package",
                "explanation_zh": "当前 R 环境未安装该依赖包。请在隔离 R 环境中安装后重试。",
                "explanation_en": "The R package is not installed in the current R environment. Install it in an isolated R environment and try again.",
                "actions": [
                    _action("install_r_package", "安装到隔离 R 环境", "Install in isolated R environment"),
                    _action("open_env_wizard", "打开环境向导", "Open Environment Wizard"),
                ],
            },
        ),
        (
            "encoding_error",
            re.compile(
                r"UnicodeDecodeError|UnicodeEncodeError|codec can't (?:decode|encode)|"
                r"invalid start byte|invalid continuation byte",
                re.IGNORECASE,
            ),
            {
                "title_zh": "文件编码无法解析",
                "title_en": "File encoding error",
                "explanation_zh": "读取或写入文件时遇到无法识别的字符编码。请确认文件来源，或显式指定 UTF-8 等编码。",
                "explanation_en": "A file could not be read or written with the assumed character encoding. Verify the source file or specify an explicit encoding such as UTF-8.",
                "actions": [
                    _action("reencode_file_utf8", "按 UTF-8 检查文件编码", "Inspect or convert file encoding"),
                ],
            },
        ),
        (
            "out_of_memory",
            re.compile(
                r"MemoryError|std::bad_alloc|\bKilled\b|out of memory|cannot allocate memory",
                re.IGNORECASE,
            ),
            {
                "title_zh": "内存不足",
                "title_en": "Out of memory",
                "explanation_zh": "计算任务耗尽了可用内存。请减小数据批次、释放其他进程，或切换到内存更大的运行环境。",
                "explanation_en": "The computation ran out of available memory. Reduce batch size, close other processes, or use a runtime with more memory.",
                "actions": [
                    _action("reduce_workload", "减小批次或降采样", "Reduce batch size or downsample"),
                    _action("open_env_wizard", "打开环境向导", "Open Environment Wizard"),
                ],
            },
        ),
        (
            "disk_full",
            re.compile(
                r"No space left on device|\bENOSPC\b|disk full", re.IGNORECASE
            ),
            {
                "title_zh": "磁盘空间不足",
                "title_en": "Disk full",
                "explanation_zh": "设备或数据目录所在磁盘已满，文件无法继续写入。请清理空间后重试。",
                "explanation_en": "The device or data directory is out of disk space, so files cannot be written. Free disk space and retry.",
                "actions": [
                    _action("free_disk_space", "清理磁盘空间", "Free disk space"),
                ],
            },
        ),
        (
            "auth_401",
            re.compile(
                r"(?:http|status|error|code|returned|api)[^\n]{0,16}\b401\b|\b401\s+(?:unauthorized|authentication|invalid)|invalid_api_key|invalid api key|authentication",
                re.IGNORECASE,
            ),
            {
                "title_zh": "API 密钥或认证失败",
                "title_en": "API key or authentication failed",
                "explanation_zh": "模型服务返回了 401 认证错误。请检查 API Key 是否正确、是否过期，或重新登录模型账号。",
                "explanation_en": "The model service returned an authentication error (401). Check whether the API key is valid and unexpired, or sign in again.",
                "actions": [
                    _action("open_model_settings", "打开模型设置", "Open model settings"),
                    _action("check_api_key", "检查 API Key", "Check API key"),
                ],
            },
        ),
        (
            "rate_limit_429",
            re.compile(
                r"(?:http|status|error|code|returned)[^\n]{0,16}\b429\b|\b429\s+too many|rate[ _-]?limit|insufficient_quota|\bquota\b|too many requests",
                re.IGNORECASE,
            ),
            {
                "title_zh": "请求过于频繁或额度不足",
                "title_en": "Rate limit or quota exceeded",
                "explanation_zh": "模型服务返回了 429 限流或额度错误。请稍后重试、降低并发，或检查账户额度。",
                "explanation_en": "The model service returned a rate-limit or quota error (429). Wait and retry, reduce concurrency, or check account quota.",
                "actions": [
                    _action("retry_later", "稍后重试", "Retry later"),
                    _action("open_model_settings", "打开模型设置", "Open model settings"),
                ],
            },
        ),
        (
            "forbidden_403",
            re.compile(
                r"(?:http|status|error|code|returned)[^\n]{0,16}\b403\b|\b403\s+forbidden|\bforbidden\b|access denied",
                re.IGNORECASE,
            ),
            {
                "title_zh": "访问被拒绝",
                "title_en": "Access denied (403)",
                "explanation_zh": "服务端拒绝了本次请求，可能是权限、团队策略或区域限制导致。请检查账号权限与模型设置。",
                "explanation_en": "The server rejected the request, possibly due to permissions, team policy, or region restrictions. Check account permissions and model settings.",
                "actions": [
                    _action("check_permissions", "检查权限", "Check permissions"),
                    _action("open_model_settings", "打开模型设置", "Open model settings"),
                ],
            },
        ),
        (
            "network_timeout",
            re.compile(
                r"timeout|timed out|connectionrefused|connection refused|proxyerror|"
                r"proxy error|name resolution|nameresolutionerror|name or service not known|"
                r"getaddrinfo|econnrefused|etimedout|network is unreachable|"
                r"connection reset|sslerror|\bssl\s*:",
                re.IGNORECASE,
            ),
            {
                "title_zh": "网络连接超时或不可达",
                "title_en": "Network timeout or unreachable",
                "explanation_zh": "无法连接到目标服务，可能是网络、代理、DNS 或防火墙问题。请检查网络与代理设置后重试。",
                "explanation_en": "Could not reach the target service; this may be network, proxy, DNS, or firewall related. Check connectivity and proxy settings, then retry.",
                "actions": [
                    _action("check_network", "检查网络与代理", "Check network and proxy"),
                    _action("retry_request", "重试请求", "Retry request"),
                ],
            },
        ),
        (
            "file_not_found",
            re.compile(
                r"FileNotFoundError|No such file or directory|\bENOENT\b", re.IGNORECASE
            ),
            {
                "title_zh": "文件不存在",
                "title_en": "File not found",
                "explanation_zh": "指定的文件或目录不存在。请检查路径、工作区选择，或确认文件未被移动或删除。",
                "explanation_en": "The specified file or directory does not exist. Check the path, selected workspace, and whether the file was moved or deleted.",
                "actions": [
                    _action("check_workspace_path", "检查工作区文件路径", "Check workspace file path"),
                ],
            },
        ),
    ]


_SPECS = _error_specs()


def translate_error(raw_error: str, *, lang: str = "zh") -> dict:
    """Translate a technical error into a friendly, actionable explanation."""
    if raw_error is None:
        text = ""
    elif isinstance(raw_error, str):
        text = raw_error
    else:
        text = str(raw_error)
    cleaned = text.strip()
    if len(cleaned) > 500:
        excerpt = cleaned[:497] + "..."
    else:
        excerpt = cleaned

    use_en = isinstance(lang, str) and lang.strip().lower().startswith("en")
    matched_code = "unknown"
    spec: dict | None = None
    for code, pattern, candidate in _SPECS:
        if pattern.search(text):
            matched_code = code
            spec = candidate
            break

    if spec is None:
        spec = {
            "title_zh": "未知错误",
            "title_en": "Unknown error",
            "explanation_zh": "未能自动识别该错误。请查看原始错误信息，或复制详情以便进一步排查。",
            "explanation_en": "This error could not be classified automatically. Review the raw error details or copy them for further diagnosis.",
            "actions": [
                _action("copy_details", "复制错误详情", "Copy error details"),
                _action("open_diagnostics", "打开诊断", "Open diagnostics"),
            ],
        }

    actions = [dict(action) for action in spec["actions"]]
    if matched_code == "missing_python_module":
        module_name = _extract_python_module(text)
        if module_name is not None:
            actions[0]["payload"] = module_name
    elif matched_code == "missing_r_package":
        package_name = _extract_r_package(text)
        if package_name is not None:
            actions[0]["payload"] = package_name

    explanation_zh = spec["explanation_zh"]
    explanation_en = spec["explanation_en"]
    return {
        "code": matched_code,
        "title_zh": spec["title_zh"],
        "title_en": spec["title_en"],
        "explanation_zh": explanation_zh,
        "explanation_en": explanation_en,
        "message": explanation_en if use_en else explanation_zh,
        "actions": actions,
        "raw_excerpt": excerpt,
    }


# ---------------------------------------------------------------------------
# HTTP route handler
# ---------------------------------------------------------------------------


def _request_body(handler: Any) -> dict:
    reader = getattr(handler, "_body", None)
    if callable(reader):
        try:
            value = reader()
        except Exception:  # noqa: BLE001
            return {}
        return value if isinstance(value, dict) else {}
    return {}


def handle(
    handler: Any,
    method: str,
    rest: str,
    query: dict,
    cfg: Any,
    store: Any,
    runner: Any,
) -> bool:
    """Handle ``GET /doctor`` and ``POST /translate-error``."""
    if method == "GET" and rest == "/doctor":
        result = run_env_doctor(cfg, store)
        handler._json({"ok": True, **result}, 200)
        return True
    if method == "POST" and rest == "/translate-error":
        body = _request_body(handler)
        raw = body.get("error")
        if raw is None:
            raw = body.get("raw_error", body.get("message"))
        if not isinstance(raw, str) or not raw.strip():
            handler._json(
                {"ok": False, "error": "error must be a non-empty string"}, 400
            )
            return True
        lang = body.get("lang") or "zh"
        if not isinstance(lang, str):
            lang = "zh"
        result = translate_error(raw, lang=lang)
        handler._json({"ok": True, **result}, 200)
        return True
    return False
