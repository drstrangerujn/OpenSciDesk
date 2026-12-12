"""Search and page the session project's scientific archive."""

from __future__ import annotations

from openai4s import execution_principal
from openai4s.tools.base import Tool
from openai4s.tools.contexts import ControlToolContext
from openscidesk.migration.archive_search import (
    SEARCH_KINDS,
    read_archive_entry,
    search_archive,
)


class ArchiveSearchTool(Tool):
    name = "archive_search"
    host_method = "osd_archive_search"
    description = (
        "Find archived sources in this project. Reopen a result with archive_read."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "minLength": 1},
            "kind": {"type": "string", "enum": list(SEARCH_KINDS)},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        },
        "additionalProperties": False,
        "required": ["query"],
    }
    read_only = True
    writes_files = False
    needs_network = False
    screen_untrusted_output = True
    requires_approval = False
    side_effect_class = "read_only"
    resource_key_prefix = "archive"
    output_limit = 32_000

    def execute(self, runtime: ControlToolContext, arguments: dict) -> dict:
        return runtime.invoke(self.host_method, dict(arguments))


class ArchiveReadTool(Tool):
    name = "archive_read"
    host_method = "osd_archive_read"
    description = (
        "Read an exact character range and the SHA-256 of its complete archived source."
    )
    parameters = {
        "type": "object",
        "properties": {
            "ref_id": {"type": "string", "minLength": 1},
            "kind": {"type": "string", "enum": list(SEARCH_KINDS)},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 8000},
        },
        "additionalProperties": False,
        "required": ["ref_id"],
    }
    read_only = True
    writes_files = False
    needs_network = False
    screen_untrusted_output = True
    requires_approval = False
    side_effect_class = "read_only"
    resource_key_prefix = "archive"
    resource_target_key = "ref_id"
    output_limit = 64_000

    def execute(self, runtime: ControlToolContext, arguments: dict) -> dict:
        return runtime.invoke(self.host_method, dict(arguments))


def execute_archive_host(host_method, arguments, *, data_dir, project_id=None):
    """The dispatcher supplies the project scope independently of tool input."""
    scope = {"project_id": project_id or "default", "workbench_scope": True}
    principal = execution_principal.current()
    allow_profile = (
        (principal is None and not execution_principal.team_mode_active())
        or (principal is not None and principal.unrestricted)
    )
    try:
        if host_method == "osd_archive_search":
            hits = search_archive(
                data_dir,
                arguments["query"],
                kind=arguments.get("kind"),
                limit=arguments.get("limit", 20),
                include_profile=allow_profile,
                **scope,
            )
            return {"results": hits}
        if host_method == "osd_archive_read":
            return read_archive_entry(
                data_dir,
                arguments["ref_id"],
                kind=arguments.get("kind"),
                offset=arguments.get("offset", 0),
                limit=min(arguments.get("limit", 8000), 8000),
                include_profile=allow_profile,
                **scope,
            )
        raise ValueError("unknown archive tool")
    except (KeyError, TypeError, ValueError) as exc:
        return {"error": str(exc.args[0])}


__all__ = ["ArchiveSearchTool", "ArchiveReadTool", "execute_archive_host"]
