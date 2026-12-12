"""Scoped evidence memory tools and their HostDispatcher adapter."""

from __future__ import annotations

from openai4s import execution_principal
from openai4s.tools.base import Tool
from openai4s.tools.contexts import ControlToolContext
from openscidesk.migration.evidence_memory import (
    EVIDENCE_TIERS,
    MEMORY_SCOPES,
    EvidenceMemory,
    normalized_scope,
    validate_grounding,
)

_ID = {"type": "string", "minLength": 1}
_REFS = {"type": "array", "items": _ID, "maxItems": 100}
_TIER = {"type": "string", "enum": list(EVIDENCE_TIERS)}
_PROFILE_WRITE_ERROR = (
    "profile memories require explicit user confirmation via the profile settings or admin API"
)
_WRITE_FIELDS = {
    "scope": {"type": "string", "enum": [s for s in MEMORY_SCOPES if s != "profile"]},
    "evidence_tier": _TIER,
    "evidence": {"type": "string"},
    "evidence_refs": _REFS,
    "artifact_id": _ID,
}


class MemorySearchTool(Tool):
    name = "memory_search"
    host_method = "osd_memory_search"
    description = "Rank active evidence memories for the current project, frame and mentioned artifacts."
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "artifact_ids": _REFS,
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        },
        "required": ["query"],
        "additionalProperties": False,
    }
    read_only = True
    writes_files = False
    needs_network = False
    screen_untrusted_output = True
    requires_approval = False
    side_effect_class = "read_only"
    resource_key_prefix = "osd_memory"
    output_limit = 20000

    def execute(self, runtime: ControlToolContext, arguments: dict) -> dict:
        return runtime.invoke(self.host_method, dict(arguments))


class MemoryWriteTool(Tool):
    name = "memory_write"
    host_method = "osd_memory_write"
    description = "Record a scoped memory. For inferences, cite evidence references or give a reasoning summary."
    parameters = {
        "type": "object",
        "properties": {"body": _ID, **_WRITE_FIELDS},
        "required": ["body", "scope", "evidence_tier"],
        "additionalProperties": False,
    }
    read_only = False
    writes_files = False
    needs_network = False
    screen_untrusted_output = True
    requires_approval = False
    side_effect_class = "runtime_mutation"
    resource_key_prefix = "osd_memory"
    output_limit = 20000

    def execute(self, runtime: ControlToolContext, arguments: dict) -> dict:
        _validate_write(arguments)
        return runtime.invoke(self.host_method, dict(arguments))


class MemorySupersedeTool(Tool):
    name = "memory_supersede"
    host_method = "osd_memory_supersede"
    description = "Record a grounded correction to a memory in its original scope."
    parameters = {
        "type": "object",
        "properties": {"old_id": {"type": "integer"}, "new_body": _ID, **_WRITE_FIELDS},
        "required": ["old_id", "new_body", "evidence_tier"],
        "additionalProperties": False,
    }
    read_only = False
    writes_files = False
    needs_network = False
    screen_untrusted_output = True
    requires_approval = False
    side_effect_class = "runtime_mutation"
    resource_key_prefix = "osd_memory"
    output_limit = 20000

    def execute(self, runtime: ControlToolContext, arguments: dict) -> dict:
        _validate_write(arguments)
        return runtime.invoke(self.host_method, dict(arguments))


def _validate_write(arguments):
    if normalized_scope(arguments.get("scope")) == "profile":
        raise ValueError(_PROFILE_WRITE_ERROR)
    validate_grounding(
        arguments.get("evidence_tier", "observed"),
        arguments.get("evidence_refs"),
        arguments.get("evidence"),
    )


def execute_memory_host(
    host_method, arguments, *, data_dir, project_id=None, frame_id=None, store=None
):
    """Bind project and frame to host context; caller-supplied IDs cannot rebind them."""
    memory = EvidenceMemory(data_dir, store=store)
    args = dict(arguments)
    project = project_id or "default"
    if host_method == MemorySearchTool.host_method:
        principal = execution_principal.current()
        allow_profile = (
            (principal is None and not execution_principal.team_mode_active())
            or (principal is not None and principal.unrestricted)
        )
        return {
            "memories": memory.recall_items(
                args.get("query", ""),
                project_id=project,
                frame_id=frame_id,
                artifact_ids=args.get("artifact_ids", ()),
                limit=args.get("limit", 6),
                include_profile=allow_profile,
            )
        }
    if host_method == MemoryWriteTool.host_method:
        _validate_write(args)
        return {
            "memory": memory.add_memory(
                args.get("body"),
                args.get("evidence_tier", "observed"),
                project_id=project,
                scope=args.get("scope", "project"),
                source_frame_id=frame_id,
                frame_id=frame_id
                if normalized_scope(args.get("scope")) == "frame"
                else None,
                artifact_id=args.get("artifact_id"),
                evidence=args.get("evidence"),
                evidence_refs=args.get("evidence_refs"),
            )
        }
    if host_method == MemorySupersedeTool.host_method:
        _validate_write(args)
        old = memory.get_memory(args["old_id"])
        if old is None or (old["scope"] == "frame" and old["frame_id"] != frame_id):
            raise KeyError("memory not found in this frame")
        if old["scope"] == "profile":
            raise ValueError(_PROFILE_WRITE_ERROR)
        return {
            "memory": memory.supersede_memory(
                args["old_id"],
                args["new_body"],
                args["evidence_tier"],
                project_id=project,
                scope=args.get("scope"),
                artifact_id=args.get("artifact_id"),
                evidence=args.get("evidence"),
                evidence_refs=args.get("evidence_refs"),
            )
        }
    raise ValueError(f"unknown evidence memory method: {host_method}")


__all__ = ["MemorySearchTool", "MemoryWriteTool", "MemorySupersedeTool"]
