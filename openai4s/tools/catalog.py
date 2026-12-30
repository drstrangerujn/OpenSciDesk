"""Session-scoped composition of built-in and sandboxed dynamic tools."""

from __future__ import annotations

import copy
import re
import threading
from typing import Any, Callable, Iterable, Mapping, Sequence

from openai4s.tools.base import Tool
from openai4s.tools.dynamic import DynamicToolManifest, DynamicToolRegistry
from openai4s.tools.native import ToolSpec, control_tool_specs
from openai4s.tools.registry import all_tools

_GROUPS: tuple[dict[str, Any], ...] = (
    {
        "id": "capabilities",
        "always": True,
        "description": "Active discovery for progressively disclosed tools.",
        "keywords": (),
    },
    {
        "id": "core",
        "always": True,
        "description": "Workspace, environment, and Web primitives.",
        "keywords": (),
    },
    {
        "id": "skills",
        "always": True,
        "description": "Progressive Skill discovery and loading.",
        "keywords": (),
    },
    {
        "id": "dynamic",
        "always": True,
        "description": "Session dynamic-tool lifecycle and active proxies.",
        "keywords": (),
    },
    {
        "id": "artifacts",
        "always": False,
        "description": "Versioned artifact discovery and registration.",
        "keywords": (
            "artifact",
            "output file",
            "result file",
            "report",
            "dataset",
            "table",
            "plot",
            "figure",
            "csv",
            "docx",
            "pdf",
            "xlsx",
            "h5ad",
            "anndata",
            "parquet",
            "spreadsheet",
            "产物",
            "结果文件",
            "报告",
            "数据集",
            "表格",
            "图表",
            "工作表",
        ),
    },
    {
        "id": "delegation",
        "always": False,
        "description": "Sub-agent delegation and live steering.",
        "keywords": (
            "delegate",
            "sub-agent",
            "subagent",
            "specialist",
            "parallel",
            "fan out",
            "research",
            "investigate",
            "子代理",
            "委派",
            "专家",
            "并行",
            "研究",
            "调查",
        ),
    },
    {
        "id": "data",
        "always": False,
        "description": "Read-only Store queries, frame history, and lineage.",
        "keywords": (
            "sql",
            "database",
            "query schema",
            "table schema",
            "frame history",
            "session history",
            "lineage",
            "provenance",
            "upstream artifact",
            "downstream artifact",
            "数据库",
            "数据查询",
            "数据表",
            "会话记录",
            "谱系",
            "血缘",
            "溯源",
        ),
    },
    {
        "id": "science",
        "always": False,
        "description": "Schema-normalized public scientific database search.",
        "keywords": (
            "scientific database",
            "zenodo",
            "dataset search",
            "数据集检索",
            "uniprot",
            "protein database",
            "pdb",
            "ensembl",
            "gene database",
            "chembl",
            "pubchem",
            "bindingdb",
            "binding affinity",
            "compound database",
            "arxiv",
            "openalex",
            "string-db",
            "string database",
            "protein-protein interaction",
            "paper search",
            "literature database",
            "citation",
            "doi",
            "elisa",
            "stat",
            "survival",
            "paired",
            "contingency",
            "style_lint",
            "科学数据库",
            "蛋白数据库",
            "蛋白互作",
            "基因数据库",
            "化合物数据库",
            "结合亲和力",
            "论文检索",
            "引用",
            "文献",
            "统计",
        ),
    },
    {
        "id": "background",
        "always": False,
        "description": "Long-running background execution and job control.",
        "keywords": (
            "background job",
            "background execution",
            "long-running",
            "asynchronous",
            "async job",
            "job status",
            "peek job",
            "interrupt job",
            "后台任务",
            "后台执行",
            "长时间运行",
            "异步任务",
            "任务状态",
            "中断任务",
        ),
    },
    {
        "id": "workflow",
        "always": False,
        "description": "Todo and approved-plan progress.",
        "keywords": (
            "plan",
            "freeze",
            "clarify",
            "todo",
            "step",
            "progress",
            "workflow",
            "multi-step",
            "计划",
            "冻结",
            "澄清",
            "待办",
            "步骤",
            "进度",
            "工作流",
        ),
    },
    {
        "id": "session",
        "always": False,
        "description": "Session status, checkpoints, branches, and approvals.",
        "keywords": (
            "session status",
            "checkpoint",
            "branch",
            "fork session",
            "revert preview",
            "pending permission",
            "human approval",
            "memory",
            "recall",
            "supersede",
            "archive",
            "handoff",
            "ro-crate",
            "export",
            "specialist",
            "persona",
            "expert",
            "writing profile",
            "writing rule",
            "tone",
            "forbidden phrase",
            "会话状态",
            "检查点",
            "分支",
            "派生会话",
            "回退预览",
            "待审批",
            "人工审批",
            "记忆",
            "归档",
            "导出",
            "专家",
            "人设",
            "角色",
            "写作",
            "文风",
            "风格",
            "禁用词",
        ),
    },
    {
        "id": "mcp",
        "always": False,
        "description": "MCP connector discovery and calls.",
        "keywords": (
            "mcp",
            "connector",
            "external service",
            "slack",
            "github",
            "notion",
            "drive",
            "calendar",
            "database",
            "连接器",
            "外部服务",
            "日历",
            "数据库",
        ),
    },
    {
        "id": "network",
        "always": False,
        "description": "Human-approved egress policy changes.",
        "keywords": (
            "network access",
            "allowlist",
            "egress",
            "domain blocked",
            "permission denied",
            "网络访问",
            "白名单",
            "域名",
            "权限被拒",
        ),
    },
    {
        "id": "remote",
        "always": False,
        "description": (
            "Remote GPU capability inspection, registration, and job lifecycle."
        ),
        "keywords": (
            "gpu",
            "remote",
            "ssh",
            "remote compute",
            "compute job",
            "job result",
            "cancel job",
            "protein structure",
            "protein",
            "sequence",
            "mutation",
            "fold",
            "bionemo",
            "runbook",
            "nvidia",
            "nim",
            "远程",
            "显卡",
            "蛋白结构",
            "蛋白",
            "序列",
            "突变",
            "折叠",
        ),
    },
)
_GROUP_BY_ID = {group["id"]: group for group in _GROUPS}
_TOOL_GROUP = {
    "search_capabilities": "capabilities",
    **{
        name: "core"
        for name in (
            "list_dir",
            "read_text_file",
            "write_file",
            "glob_files",
            "content_search",
            "edit_file",
            "project_list_dir",
            "project_read_file",
            "project_glob",
            "project_grep",
            "project_import_file",
            "request_host_access",
            "host_import_file",
            "manage_packages",
            "env_list",
            "env_use",
            "env_create",
            "web_search",
            "web_fetch",
        )
    },
    "list_skills": "skills",
    "search_skills": "skills",
    "load_skill": "skills",
    "read_skill_file": "skills",
    "skill_status": "skills",
    "skill_history": "skills",
    "rollback_skill_version": "skills",
    "list_artifacts": "artifacts",
    "get_artifact_metadata": "artifacts",
    "list_artifact_versions": "artifacts",
    "save_artifact": "artifacts",
    "restore_artifact_version": "artifacts",
    "query_schema": "data",
    "query": "data",
    "frames": "data",
    "lineage_get": "data",
    "lineage_graph": "data",
    "science_list_dbs": "science",
    "science_search": "science",
    "science_import_dataset": "science",
    "read_todos": "workflow",
    "write_todos": "workflow",
    "read_plan": "workflow",
    "review_status": "workflow",
    "update_plan_step": "workflow",
    "session_status": "session",
    "create_checkpoint": "session",
    "fork_session": "session",
    "revert_preview": "session",
    "pending_permissions": "session",
    "delegate_task": "delegation",
    "list_children": "delegation",
    "collect_children": "delegation",
    "stop_child": "delegation",
    "send_child_message": "delegation",
    "exec_background": "background",
    "exec_list": "background",
    "exec_peek": "background",
    "exec_interrupt": "background",
    "list_mcp_servers": "mcp",
    "list_mcp_tools": "mcp",
    "list_mcp_resources": "mcp",
    "read_mcp_resource": "mcp",
    "list_mcp_prompts": "mcp",
    "get_mcp_prompt": "mcp",
    "call_mcp_tool": "mcp",
    "request_network_access": "network",
    "stage_model_asset": "remote",
    "accelerator_status": "remote",
    "remote_gpu_status": "remote",
    "register_remote_capability": "remote",
    "compute_submit": "remote",
    "compute_status": "remote",
    "compute_result": "remote",
    "compute_cancel": "remote",
    "compute_close": "remote",
    "define_dynamic_tool": "dynamic",
    "list_dynamic_tools": "dynamic",
    "promote_dynamic_tool": "dynamic",
    "list_dynamic_tool_versions": "dynamic",
    "activate_dynamic_tool_version": "dynamic",
    "rollback_dynamic_tool_version": "dynamic",
    "memory_search": "session",
    "memory_write": "session",
    "memory_supersede": "session",
    "archive_search": "session",
    "archive_read": "session",
    "handoff_export": "session",
    "switch_specialist": "session",
    "manage_specialist": "session",
    "update_writing_profile": "session",
    "freeze_analysis_plan": "workflow",
    "ask_user": "workflow",
    "stat_sanity": "science",
    "artifact_schema_diff": "artifacts",
    "citation_verify": "science",
    "literature_ledger": "science",
    "literature_matrix": "science",
    "docx_inspect": "artifacts",
    "docx_edit": "artifacts",
    "pdf_search_quote": "artifacts",
    "table_inspect": "artifacts",
    "matrix_inspect": "artifacts",
    "style_lint": "science",
    "bionemo_catalog": "remote",
    "bionemo_infer": "remote",
    "bionemo_poll": "remote",
    "compute_runbook_read": "remote",
    "compute_runbook_update": "remote",
}


class SessionToolCatalog:
    """One non-global tool view used by model declaration and execution.

    Built-ins remain the immutable instances created only by ``registry.py``.
    Dynamic proxies are derived from this session's isolated manifest registry
    and never mutate the process-global registry.
    """

    def __init__(
        self,
        dynamic_registry: DynamicToolRegistry | None = None,
        *,
        builtins: Iterable[Tool] | None = None,
        tool_filter: Callable[[Tool], bool] | None = None,
    ) -> None:
        self.dynamic_registry = dynamic_registry
        self._builtins = tuple(all_tools() if builtins is None else builtins)
        self._tool_filter = tool_filter
        self._lock = threading.RLock()
        self._active_groups = {
            str(group["id"]) for group in _GROUPS if bool(group["always"])
        }
        names = [tool.name for tool in self._builtins]
        methods = [tool.host_method for tool in self._builtins]
        if len(set(names)) != len(names) or len(set(methods)) != len(methods):
            raise ValueError("session tool catalog contains duplicate built-ins")
        self._builtin_names = frozenset(names)
        self._builtin_methods = frozenset(methods)
        self.load_errors: list[str] = []
        if dynamic_registry is not None:
            dynamic_names = {tool.name for tool in dynamic_registry.tools()}
            collisions = sorted(dynamic_names & self._builtin_names)
            for name in collisions:
                message = (
                    f"dynamic tool {name!r} ignored because it collides with a built-in"
                )
                self.load_errors.append(message)
                recorder = getattr(dynamic_registry, "_record_load_error", None)
                if callable(recorder):
                    recorder(message)

    def tools(self) -> tuple[Tool, ...]:
        with self._lock:
            dynamic = (
                tuple(
                    tool
                    for tool in self.dynamic_registry.tools()
                    if tool.name not in self._builtin_names
                    and tool.host_method not in self._builtin_methods
                )
                if self.dynamic_registry is not None
                else ()
            )
            tools = (*self._builtins, *dynamic)
            if self._tool_filter is not None:
                tools = tuple(tool for tool in tools if self._tool_filter(tool))
            return tools

    def specs(self) -> tuple[ToolSpec, ...]:
        return control_tool_specs(self.tools())

    @staticmethod
    def _keyword_matches(keyword: str, text: str) -> bool:
        kw = str(keyword).casefold()
        if not kw:
            return False
        # Pure ASCII single words use word boundaries so "state" does not
        # activate "stat" and "minimum" does not activate "nim".
        if kw.isascii() and re.fullmatch(r"[a-z0-9_-]+", kw):
            return re.search(rf"(?<![a-z0-9_]){re.escape(kw)}(?![a-z0-9_])", text) is not None
        return kw in text

    def specs_for(
        self,
        messages: Sequence[Mapping[str, Any]],
    ) -> tuple[ToolSpec, ...]:
        """Return a monotonic, task-aware progressive tool projection."""

        text = self._message_text(messages)
        with self._lock:
            for group in _GROUPS:
                if group["always"]:
                    continue
                if any(
                    self._keyword_matches(keyword, text)
                    for keyword in group["keywords"]
                ):
                    self._active_groups.add(str(group["id"]))
            selected = tuple(
                tool
                for tool in self.tools()
                if self._group_for(tool) in self._active_groups
            )
        return control_tool_specs(selected)

    def activate_groups(self, *group_ids: str) -> None:
        """Explicit runtime seam for a router/UI to enable known groups."""

        unknown = sorted(set(group_ids) - set(_GROUP_BY_ID))
        if unknown:
            raise ValueError("unknown tool groups: " + ", ".join(unknown))
        with self._lock:
            self._active_groups.update(group_ids)

    def group_metadata(self) -> tuple[dict[str, Any], ...]:
        """Stable group metadata for diagnostics and future capability search."""

        tools = self.tools()
        return tuple(
            {
                "id": group["id"],
                "always": bool(group["always"]),
                "active": group["id"] in self._active_groups,
                "description": group["description"],
                "keywords": list(group["keywords"]),
                "tools": [
                    tool.name for tool in tools if self._group_for(tool) == group["id"]
                ],
            }
            for group in _GROUPS
        )

    def search_capabilities(
        self,
        query: str,
        *,
        offered: Callable[[Tool], bool] | None = None,
    ) -> dict[str, Any]:
        """Find and monotonically activate matching progressive groups.

        ``offered`` is the caller's model-facing tool projection. When given,
        ``matched_groups[*].tools`` and ``visible_tools`` name only tools it
        offers, and ``unavailable_tools`` (present only when non-empty) names
        the rest of the active groups' tools with the reason, so a model is
        never told a tool is visible that its provider ``tools=`` list lacks.
        Matching and activation stay unfiltered. Unset, the result is exactly
        the historical one.
        """

        normalized = str(query or "").strip().casefold()
        if not normalized:
            raise ValueError("capability query must be a non-empty string")
        terms = tuple(
            dict.fromkeys(
                part
                for part in re.findall(r"[\w-]+", normalized, flags=re.UNICODE)
                if part
            )
        )
        matches: list[tuple[int, dict[str, Any]]] = []
        with self._lock:
            tools = self.tools()
            for group in _GROUPS:
                group_tools = [
                    tool.name for tool in tools if self._group_for(tool) == group["id"]
                ]
                fields = (
                    str(group["id"]),
                    str(group["description"]),
                    *(str(keyword) for keyword in group["keywords"]),
                    *group_tools,
                )
                haystack = "\n".join(fields).casefold()
                term_hits = sum(term in haystack for term in terms)
                exact = normalized == str(group["id"]).casefold()
                phrase = normalized in haystack
                if not (exact or phrase or term_hits):
                    continue
                score = (100 if exact else 0) + (20 if phrase else 0) + term_hits
                matches.append(
                    (
                        score,
                        {
                            "id": group["id"],
                            "description": group["description"],
                            "keywords": list(group["keywords"]),
                            "tools": group_tools,
                        },
                    )
                )
            matches.sort(key=lambda item: (-item[0], str(item[1]["id"])))
            before = set(self._active_groups)
            self._active_groups.update(str(item[1]["id"]) for item in matches)
            active = [
                str(group["id"])
                for group in _GROUPS
                if str(group["id"]) in self._active_groups
            ]
            active_tools = [
                tool for tool in tools if self._group_for(tool) in self._active_groups
            ]
        visible_tools = [tool.name for tool in active_tools]
        hidden: list[Tool] = []
        if offered is not None:
            # Outside the lock: the projection reads permission state.
            hidden = [tool for tool in active_tools if not offered(tool)]
            if hidden:
                excluded = {tool.name for tool in hidden}
                visible_tools = [name for name in visible_tools if name not in excluded]
                for _score, group in matches:
                    group["tools"] = [
                        name for name in group["tools"] if name not in excluded
                    ]
        result: dict[str, Any] = {
            "query": normalized,
            "matched_groups": [item[1] for item in matches],
            "activated_group_ids": [
                item[1]["id"] for item in matches if item[1]["id"] not in before
            ],
            "active_group_ids": active,
            "visible_tools": visible_tools,
        }
        if hidden:
            result["unavailable_tools"] = [
                {
                    "name": tool.name,
                    "reason": (
                        "native_capture_unavailable"
                        if getattr(tool, "requires_native_capture", False)
                        else "approval_unreachable"
                    ),
                }
                for tool in hidden
            ]
        return result

    def get(self, name: str) -> Tool | None:
        with self._lock:
            for tool in self._builtins:
                if tool.name == name:
                    if self._tool_filter is None or self._tool_filter(tool):
                        return tool
                    return None
        return next((tool for tool in self.tools() if tool.name == name), None)

    def get_by_host_method(self, host_method: str) -> Tool | None:
        with self._lock:
            for tool in self._builtins:
                if tool.host_method == host_method:
                    if self._tool_filter is None or self._tool_filter(tool):
                        return tool
                    return None
        return next(
            (tool for tool in self.tools() if tool.host_method == host_method),
            None,
        )

    def define(
        self,
        spec: Mapping[str, Any],
        *,
        approved: bool = False,
    ) -> dict[str, Any]:
        registry = self._required_dynamic_registry()
        if not approved:
            raise PermissionError("dynamic tool definition requires Host approval")
        name = str(spec.get("name") or "")
        with self._lock:
            if name in self._builtin_names:
                raise ValueError(f"tool name conflicts with a built-in: {name!r}")
            if registry.session_manifest(name) is not None:
                raise ValueError(f"session dynamic tool already exists: {name!r}")
        prepare = getattr(registry, "prepare_define", None)
        commit = getattr(registry, "commit_define", None)
        if callable(prepare) and callable(commit):
            # Run validation and the worker smoke test outside the catalog lock
            # so unrelated tool lookups do not block for up to timeout_s.
            manifest = prepare(spec)
            with self._lock:
                if manifest.name in self._builtin_names:
                    raise ValueError(
                        f"tool name conflicts with a built-in: {manifest.name!r}"
                    )
                if registry.session_manifest(manifest.name) is not None:
                    raise ValueError(
                        f"session dynamic tool already exists: {manifest.name!r}"
                    )
                manifest = commit(manifest)
        else:
            with self._lock:
                manifest = registry.define(spec)
        return self._public_manifest(manifest)

    def list_dynamic(self) -> list[dict[str, Any]]:
        registry = self._required_dynamic_registry()
        with self._lock:
            manifests = [
                tool.manifest
                for tool in registry.tools()
                if tool.name not in self._builtin_names
                and tool.host_method not in self._builtin_methods
            ]
        return [self._public_manifest(manifest) for manifest in manifests]

    def promote(
        self,
        name: str,
        scope: str,
        *,
        approved: bool = False,
    ) -> dict[str, Any]:
        registry = self._required_dynamic_registry()
        if not approved:
            raise PermissionError("dynamic tool promotion requires Host approval")
        with self._lock:
            promote_with_event = getattr(registry, "promote_with_event", None)
            if callable(promote_with_event):
                manifest, event = promote_with_event(name, scope, approved=True)
            else:
                manifest = registry.promote(name, scope, approved=True)
                event = registry.last_audit_event
        return {
            **self._public_manifest(manifest),
            "audit": event,
        }

    def list_dynamic_versions(
        self,
        *,
        name: str | None = None,
        scope: str | None = None,
    ) -> dict[str, Any]:
        registry = self._required_dynamic_registry()
        with self._lock:
            result = registry.versions(name=name, scope=scope)
        return {
            "count": len(result["versions"]),
            "versions": result["versions"],
            "audit": result["events"],
        }

    def activate_dynamic_version(
        self,
        name: str,
        scope: str,
        manifest_id: str,
        *,
        approved: bool = False,
    ) -> dict[str, Any]:
        registry = self._required_dynamic_registry()
        if not approved:
            raise PermissionError("dynamic tool activation requires Host approval")
        with self._lock:
            activate_with_event = getattr(registry, "activate_with_event", None)
            if callable(activate_with_event):
                manifest, event = activate_with_event(
                    name,
                    scope,
                    manifest_id,
                    approved=True,
                )
            else:
                manifest = registry.activate(
                    name,
                    scope,
                    manifest_id,
                    approved=True,
                )
                event = registry.last_audit_event
        return {
            **self._public_manifest(manifest),
            "audit": event,
        }

    def rollback_dynamic_version(
        self,
        name: str,
        scope: str,
        *,
        approved: bool = False,
    ) -> dict[str, Any]:
        registry = self._required_dynamic_registry()
        if not approved:
            raise PermissionError("dynamic tool rollback requires Host approval")
        with self._lock:
            rollback_with_event = getattr(registry, "rollback_with_event", None)
            if callable(rollback_with_event):
                manifest, event = rollback_with_event(name, scope, approved=True)
            else:
                manifest = registry.rollback(name, scope, approved=True)
                event = registry.last_audit_event
        return {
            **self._public_manifest(manifest),
            "audit": event,
        }

    def execute(self, name: str, context: Any, arguments: Mapping[str, Any]) -> Any:
        """Execute one resolved tool after the caller's Host policy envelope."""

        tool = self.get(name)
        if tool is None:
            raise KeyError(f"unknown session tool {name!r}")
        spec = dict(arguments)
        error = tool.validation_error(spec)
        if error is not None:
            raise ValueError(error)
        precheck = tool.native_precheck(spec)
        if precheck:
            raise ValueError(precheck)
        return tool.execute(context, spec)

    def _required_dynamic_registry(self) -> DynamicToolRegistry:
        if self.dynamic_registry is None:
            raise RuntimeError("dynamic tools are unavailable in this session")
        return self.dynamic_registry

    @staticmethod
    def _group_for(tool: Tool) -> str:
        if tool.name in _TOOL_GROUP:
            return _TOOL_GROUP[tool.name]
        if tool.host_method.startswith("dynamic:"):
            return "dynamic"
        # A future trusted built-in must stay reachable until it declares a
        # stable group here; omission must not silently remove capability.
        return "core"

    @staticmethod
    def _message_text(messages: Sequence[Mapping[str, Any]]) -> str:
        values: list[str] = []
        for message in messages[-24:]:
            if str(message.get("role") or "") == "system":
                continue
            content = message.get("content")
            if isinstance(content, str):
                values.append(content.casefold())
        return "\n".join(values)

    @staticmethod
    def _public_manifest(manifest: DynamicToolManifest) -> dict[str, Any]:
        return {
            "name": manifest.name,
            "description": manifest.description,
            "input_schema": copy.deepcopy(dict(manifest.input_schema)),
            "output_schema": copy.deepcopy(dict(manifest.output_schema)),
            "imports": list(manifest.imports),
            "scope": manifest.scope,
            "scope_id": manifest.scope_id,
            "session_id": manifest.session_id,
            "ttl_s": manifest.ttl_s,
            "created_at": manifest.created_at,
            "expires_at": manifest.expires_at,
            "manifest_id": manifest.manifest_id,
            "source_manifest_id": manifest.source_manifest_id,
            "source_project_id": manifest.source_project_id,
            "source_root_frame_id": manifest.source_root_frame_id,
        }


__all__ = ["SessionToolCatalog"]
