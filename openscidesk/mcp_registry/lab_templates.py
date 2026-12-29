"""Curated biomedical MCP server templates for non-CS lab members.

The catalog is declarative and dependency-free so it can be imported under
``python -I -S``.  Templates describe open-source MCP servers that lab members
can select in the UI and export as a standard ``.mcp.json`` file without
needing to understand command-line transport details.

Every package is pinned. uvx and npx run whatever is published under a name at
that moment, so an unpinned template hands a new release, good or bad, to every
lab member without anyone having looked at it. To update a pin, start the new
version once and check that it lists its tools.
"""

from __future__ import annotations

import copy
from typing import Any, Mapping

__all__ = [
    "LAB_MCP_CATEGORIES",
    "LAB_MCP_TEMPLATES",
    "build_mcp_json_config",
    "get_lab_mcp_template",
    "list_lab_mcp_templates",
    "validate_template_catalog",
]

LAB_MCP_CATEGORIES: tuple[str, ...] = ("literature", "biomedical", "utilities")

LAB_MCP_TEMPLATES: dict[str, dict[str, Any]] = {
    "biomcp": {
        "id": "biomcp",
        "title_zh": "BioMCP 生物医学检索",
        "title_en": "BioMCP Biomedical Search",
        "description_zh": "面向 PubTator3、ClinicalTrials 与 MyVariant 的生物医学检索工具集。",
        "description_en": (
            "Biomedical MCP server covering PubTator3, ClinicalTrials, and "
            "MyVariant lookups."
        ),
        "category": "biomedical",
        "transport": "stdio",
        "command": "uvx",
        # The package's only executable is ``biomcp``. 0.7.3 is the last release
        # of the Python server described here; 1.x installs a separate native
        # program with two generic tools.
        "args": ["--from", "biomcp-python==0.7.3", "biomcp", "run"],
        "requires_api_key": False,
        "optional_env_keys": ["NCI_API_KEY"],
        "recommended_for": [
            "all-lab-members",
            "clinical-researchers",
            "bioinformaticians",
        ],
    },
    "arxiv_scholar": {
        "id": "arxiv_scholar",
        "title_zh": "arXiv 预印本检索",
        "title_en": "arXiv Preprint Search",
        "description_zh": "检索并阅读 arXiv 预印本，适合跟踪快速更新的方法与计算生物学进展。",
        "description_en": (
            "Search and read arXiv preprints for fast-moving methods and "
            "computational biology developments."
        ),
        "category": "literature",
        "transport": "stdio",
        "command": "uvx",
        "args": ["arxiv-mcp-server==0.8.2"],
        "requires_api_key": False,
        "optional_env_keys": [],
        "recommended_for": [
            "all-lab-members",
            "phd-students",
            "method-development",
        ],
    },
    "fetch_reader": {
        "id": "fetch_reader",
        "title_zh": "学术网页轻量阅读",
        "title_en": "Lightweight Academic Web Reader",
        "description_zh": "抓取并提取学术网页正文，用于快速阅读期刊页面、预印本页面与项目文档。",
        "description_en": (
            "Fetch and extract the main text of academic webpages for reading "
            "journal pages, preprint pages, and project documentation."
        ),
        "category": "utilities",
        "transport": "stdio",
        "command": "uvx",
        "args": ["mcp-server-fetch==2026.12.11"],
        "requires_api_key": False,
        "optional_env_keys": [],
        "recommended_for": [
            "all-lab-members",
            "phd-students",
            "literature-review",
        ],
    },
    "filesystem_ro": {
        "id": "filesystem_ro",
        "title_zh": "本地参考文献库（只读）",
        "title_en": "Local Reference Library (Read-Only)",
        "description_zh": (
            "为本地 PDF 与参考文献目录提供只读文件访问；导出前请将 "
            "<LIBRARY_DIR> 替换为实验室共享目录路径。"
        ),
        "description_en": (
            "Read-only access to a local PDF and reference library; replace "
            "<LIBRARY_DIR> with the shared lab directory path before export."
        ),
        "category": "utilities",
        "transport": "stdio",
        "command": "npx",
        "args": [
            "-y",
            # --read-only withholds every write tool. It exists since 2.2.0; an
            # older release would read the flag as a directory.
            "@modelcontextprotocol/server-filesystem@2.5.0",
            "--read-only",
            "<LIBRARY_DIR>",
        ],
        "requires_api_key": False,
        "optional_env_keys": [],
        "recommended_for": [
            "all-lab-members",
            "phd-students",
            "literature-review",
            "manuscript-writing",
        ],
    },
}

_REQUIRED_FIELDS: tuple[str, ...] = (
    "id",
    "title_zh",
    "title_en",
    "description_zh",
    "description_en",
    "category",
    "transport",
    "command",
    "args",
    "requires_api_key",
    "optional_env_keys",
    "recommended_for",
)


def _has_control_chars(value: str) -> bool:
    return any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)


def _is_non_empty_text(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and not _has_control_chars(value)
    )


def _is_valid_env_key(key: Any) -> bool:
    if not isinstance(key, str) or not key or _has_control_chars(key):
        return False
    if not (key[0].isalpha() or key[0] == "_"):
        return False
    return all(char.isalnum() or char == "_" for char in key)


def list_lab_mcp_templates(category: str | None = None) -> list[dict[str, Any]]:
    """Return deep copies of lab MCP templates, optionally filtered by category.

    Raises:
        ValueError: If ``category`` is not a known catalog category.
    """
    if category is not None:
        if not isinstance(category, str) or category not in LAB_MCP_CATEGORIES:
            raise ValueError(
                f"unknown lab MCP template category: {category!r}; "
                f"expected one of {', '.join(LAB_MCP_CATEGORIES)}"
            )
    results: list[dict[str, Any]] = []
    for template in LAB_MCP_TEMPLATES.values():
        if category is None or template["category"] == category:
            results.append(copy.deepcopy(template))
    return results


def get_lab_mcp_template(template_id: str) -> dict[str, Any]:
    """Return a deep copy of a single template by ID.

    Raises:
        KeyError: If ``template_id`` is unknown.
    """
    if not isinstance(template_id, str) or template_id not in LAB_MCP_TEMPLATES:
        raise KeyError(f"unknown lab MCP template: {template_id!r}")
    return copy.deepcopy(LAB_MCP_TEMPLATES[template_id])


def build_mcp_json_config(
    template_ids: list[str] | tuple[str, ...],
    *,
    env_values: Mapping[str, Mapping[str, str]] | None = None,
    redact_secrets: bool = False,
) -> dict[str, Any]:
    """Build a standard ``.mcp.json`` document from selected template IDs.

    Duplicate IDs are accepted and deduplicated while preserving first-seen
    order.  Environment values are restricted to each template's declared
    ``optional_env_keys``.  With ``redact_secrets=True`` every supplied secret
    value is replaced with an empty string so the exported config can be shared
    across the lab.

    Raises:
        ValueError: For empty/unknown template IDs, malformed environment
            mappings, undeclared environment keys, non-string values, or values
            containing control characters.
    """
    if isinstance(template_ids, (str, bytes)) or not isinstance(
        template_ids, (list, tuple)
    ):
        raise ValueError("template_ids must be a list or tuple of template IDs")
    if not template_ids:
        raise ValueError("at least one template ID is required")

    selected: list[str] = []
    seen: set[str] = set()
    for template_id in template_ids:
        if not isinstance(template_id, str) or not template_id:
            raise ValueError("template IDs must be non-empty strings")
        if template_id not in LAB_MCP_TEMPLATES:
            raise ValueError(f"unknown lab MCP template: {template_id!r}")
        if template_id not in seen:
            seen.add(template_id)
            selected.append(template_id)

    if env_values is not None and not isinstance(env_values, Mapping):
        raise ValueError("env_values must be a mapping keyed by template ID")

    prepared_env: dict[str, dict[str, str]] = {}
    for source_id, raw_env in (env_values or {}).items():
        if not isinstance(source_id, str) or source_id not in LAB_MCP_TEMPLATES:
            raise ValueError(f"unknown template ID in env_values: {source_id!r}")
        if source_id not in seen:
            raise ValueError(
                f"env_values supplied for unselected template: {source_id!r}"
            )
        if not isinstance(raw_env, Mapping):
            raise ValueError(
                f"env_values[{source_id!r}] must be a mapping of key to string"
            )
        template = LAB_MCP_TEMPLATES[source_id]
        allowed_keys = set(template["optional_env_keys"])
        cleaned: dict[str, str] = {}
        for key, value in raw_env.items():
            if not isinstance(key, str) or key not in allowed_keys:
                raise ValueError(
                    f"environment key {key!r} is not declared in "
                    f"optional_env_keys for template {source_id!r}"
                )
            if not isinstance(value, str):
                raise ValueError(
                    f"environment value for {source_id!r}/{key!r} must be a string"
                )
            if _has_control_chars(value):
                raise ValueError(
                    f"environment value for {source_id!r}/{key!r} contains "
                    "control characters"
                )
            cleaned[key] = "" if redact_secrets else value
        if cleaned:
            prepared_env[source_id] = cleaned

    mcp_servers: dict[str, dict[str, Any]] = {}
    for template_id in selected:
        template = LAB_MCP_TEMPLATES[template_id]
        entry: dict[str, Any] = {
            "command": template["command"],
            "args": copy.deepcopy(template["args"]),
        }
        env = prepared_env.get(template_id)
        if env:
            entry["env"] = dict(env)
        mcp_servers[template_id] = entry
    return {"mcpServers": mcp_servers}


def validate_template_catalog() -> list[str]:
    """Return validation error strings for the module catalog.

    The returned list is empty when every template is well formed.
    """
    errors: list[str] = []
    if not isinstance(LAB_MCP_TEMPLATES, dict) or not LAB_MCP_TEMPLATES:
        return ["LAB_MCP_TEMPLATES must be a non-empty dict"]

    for template_id, template in LAB_MCP_TEMPLATES.items():
        if not _is_non_empty_text(template_id):
            errors.append(f"invalid template key: {template_id!r}")
            continue
        if not isinstance(template, dict):
            errors.append(f"{template_id}: template must be a dict")
            continue
        for field in _REQUIRED_FIELDS:
            if field not in template:
                errors.append(f"{template_id}: missing required field {field!r}")
        if template.get("id") != template_id:
            errors.append(
                f"{template_id}: id field {template.get('id')!r} does not match key"
            )
        for field in (
            "title_zh",
            "title_en",
            "description_zh",
            "description_en",
            "command",
        ):
            if field in template and not _is_non_empty_text(template[field]):
                errors.append(
                    f"{template_id}: {field} must be a non-empty single-line string"
                )
        category = template.get("category")
        if category not in LAB_MCP_CATEGORIES:
            errors.append(
                f"{template_id}: unknown category {category!r}; "
                f"expected one of {', '.join(LAB_MCP_CATEGORIES)}"
            )
        if template.get("transport") != "stdio":
            errors.append(
                f"{template_id}: transport must be 'stdio', got "
                f"{template.get('transport')!r}"
            )
        args = template.get("args")
        if not isinstance(args, list) or not all(_is_non_empty_text(a) for a in args):
            errors.append(f"{template_id}: args must be a list of non-empty strings")
        if not isinstance(template.get("requires_api_key"), bool):
            errors.append(f"{template_id}: requires_api_key must be a bool")
        optional_env_keys = template.get("optional_env_keys")
        if not isinstance(optional_env_keys, list):
            errors.append(f"{template_id}: optional_env_keys must be a list")
        else:
            seen_keys: set[str] = set()
            for key in optional_env_keys:
                if not _is_valid_env_key(key):
                    errors.append(
                        f"{template_id}: invalid environment key {key!r}"
                    )
                    continue
                if key in seen_keys:
                    errors.append(
                        f"{template_id}: duplicate environment key {key!r}"
                    )
                seen_keys.add(key)
        recommended_for = template.get("recommended_for")
        if not isinstance(recommended_for, list) or not recommended_for:
            errors.append(
                f"{template_id}: recommended_for must be a non-empty list"
            )
        elif not all(_is_non_empty_text(tag) for tag in recommended_for):
            errors.append(
                f"{template_id}: recommended_for entries must be non-empty strings"
            )
    return errors
