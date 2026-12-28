"""Session prompt synthesis for Domain Packs, remote compute runbooks, and evidence discipline."""

from __future__ import annotations

import json
import sqlite3
from html import escape
from pathlib import Path
from typing import Any, Iterable, Mapping

from openai4s import execution_principal

_RUNBOOKS_SETTING_KEY = "osd.compute.runbooks"
_KNOWLEDGE_DB = "osd_knowledge.db"
_MAX_MEMORY_CHARS = 1200

_SCIENTIFIC_PARTNER_PROTOCOL = """\
# Scientific Collaborator Workflow & Action Contracts (OpenSciDesk)
1. **Silent Context Grounding & Same-Project Continuity (Read-Only First Action)**: Before asking background questions or writing code, inspect current workspace files, project summary, recalled memory, and compute runbooks. When a new conversation in the current project continues prior work or references earlier analyses, call `memory_search` and `archive_search` / `archive_read` first to retrieve recorded context, prior sessions, code, and decisions within this project instead of asking the user to repeat them.
2. **Upfront Feasibility Gate**: Before long pipelines or multi-section reports, verify that sample sizes, resolution, metadata, and target compute/database routes support the claim. If evidence is insufficient or an environment/host is unreachable, stop immediately, state the concrete bottleneck, and propose degraded fallback options instead of fabricating weak analyses.
3. **Write-on-Confirm Discipline**: Only after explicit user confirmation of a permanent redline, environment quirk, or preference rule, persist it (`memory_write` for project/frame/artifact facts with `[stated]`/`[observed]`, `compute_runbook_update` for remote hosts, `update_writing_profile` for writing rules). Researcher profile entries require confirmation through profile settings or the admin API. Never treat passive assistant output as confirmed user intent, and never duplicate file contents into memory.
4. **Structured Branch Decisions (`ask_user` Sole Call)**: Never ask open-ended "should I proceed?" prose questions. At a genuine scientific fork, call `ask_user` ALONE (never bundled with other tool calls in the same turn) with concrete options, placing the strongest choice first with `(Recommended)` and brief rationale, then wait for the user reply.
5. **Scripted Wide Tables & Receipt-Backed `{{artifact:ID}}` Citations**: Never eyeball truncated previews or wide tables (`>5` columns); write Python/R scripts indexing exact column names. Always re-read saved artifact files before citing numbers, and cite only verified IDs/version IDs from execution receipts via `{{artifact:ID}}`.
6. **Lab-Notebook Prose, BLUF & Signpost Headers**: Lead sections with quantitative conclusions and effect sizes (BLUF), use conclusion-bearing signpost headers over empty labels, write cohesive argument prose over bullet dumps, declare any sampling or protocol `deviations`, omit self-congratulatory verification filler or engineering jargon, and verify primary claims against fetched source excerpts.
7. **Four-Tier Evidence Labels & Live Personalization**: Distinguish non-trivial claims using `[stated]`, `[observed]`, `[inferred]`, and `[hypothesis]`. Use `manage_specialist` / `switch_specialist` to create or activate tailored specialists conversationally."""


def _iter_setting_runbooks(raw: str | None) -> Iterable[Mapping[str, Any]]:
    if not raw:
        return ()
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    if isinstance(parsed, Mapping):
        rows = []
        for host, entry in parsed.items():
            if isinstance(entry, Mapping):
                row = dict(entry)
                row.setdefault("name", host)
                rows.append(row)
        return rows
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, Mapping)]
    return ()


def _iter_knowledge_runbooks(data_dir: Path) -> Iterable[Mapping[str, Any]]:
    db_path = data_dir / _KNOWLEDGE_DB
    if not db_path.is_file():
        return ()
    uri = f"file:{db_path.resolve()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.Error:
        return ()
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='osd_compute_runbooks'"
        ).fetchone()
        if not has_table:
            return ()
        rows = conn.execute(
            "SELECT name, family, scheduler, scratch_root, memory_md "
            "FROM osd_compute_runbooks ORDER BY id ASC"
        ).fetchall()
    except sqlite3.Error:
        return ()
    finally:
        conn.close()
    return [
        {
            "name": row[0],
            "family": row[1],
            "scheduler": row[2],
            "scratch_root": row[3],
            "memory_md": row[4],
        }
        for row in rows
        if row and row[0]
    ]


def _format_runbook(row: Mapping[str, Any]) -> str:
    name = str(row.get("name") or row.get("host") or "").strip()
    if not name:
        return ""
    meta = []
    family = str(row.get("family") or "").strip()
    scheduler = str(row.get("scheduler") or "").strip()
    scratch = str(row.get("scratch_root") or "").strip()
    if family:
        meta.append(f"family={family}")
    if scheduler:
        meta.append(f"scheduler={scheduler}")
    if scratch:
        meta.append(f"scratch_root={scratch}")
    header = f"## 远端算力节点：{name}" + (f" ({', '.join(meta)})" if meta else "")
    notes = str(row.get("memory_md") or row.get("notes") or "").strip()
    if not notes:
        return header
    if len(notes) > _MAX_MEMORY_CHARS:
        notes = notes[:_MAX_MEMORY_CHARS].rstrip() + "\n..."
    return f"{header}\n{notes}"


def _summarize_runbooks(cfg: Any, store: Any) -> str:
    data_dir = Path(getattr(cfg, "data_dir", "") or ".").expanduser()
    collected: dict[str, str] = {}
    if store is not None and callable(getattr(store, "get_setting", None)):
        for row in _iter_setting_runbooks(store.get_setting(_RUNBOOKS_SETTING_KEY)):
            name = str(row.get("name") or row.get("host") or "").strip()
            formatted = _format_runbook(row)
            if name and formatted:
                collected[name] = formatted
    for row in _iter_knowledge_runbooks(data_dir):
        name = str(row.get("name") or "").strip()
        if name and name not in collected:
            formatted = _format_runbook(row)
            if formatted:
                collected[name] = formatted
    if not collected:
        return ""
    return "# 已保存远端算力 Runbook\n" + "\n\n".join(collected.values())


def _render_domain_pack(
    cfg: Any, store: Any, project_id: str | None, session_id: str | None
) -> str:
    data_dir = getattr(cfg, "data_dir", None)
    if not data_dir:
        return ""
    from openscidesk.domain_packs.registry import DomainPackRegistry, runtime_owner

    owner = runtime_owner(
        store, session_id, team_mode=bool(getattr(cfg, "team_mode", False))
    )
    return DomainPackRegistry(data_dir, owner=owner).render_prompt(
        project_id=project_id,
        session_id=session_id,
    )


def _render_memory_block(
    tag: str, rows: Iterable[tuple[str, str]], max_chars: int
) -> str:
    from openscidesk.migration.evidence_memory import escaped_excerpt

    opening, closing = f"<{tag}>\n", f"\n</{tag}>"
    remaining = max_chars - len(opening) - len(closing)
    lines: list[str] = []
    for label, body in rows:
        budget = remaining - len(label) - bool(lines)
        if budget <= 0:
            break
        line = label + escaped_excerpt(" ".join(body.split()), budget)
        remaining -= len(line) + bool(lines)
        lines.append(line)
    return opening + "\n".join(lines) + closing if lines else ""


def build_turn_memory_context(
    *,
    cfg: Any,
    store: Any,
    project_id: str | None = None,
    session_id: str | None = None,
    user_query: str | None = None,
    artifact_ids: Iterable[str] = (),
    max_chars: int = 2000,
) -> str:
    """The bounded, replaceable memory section for the current user turn."""
    get_setting = getattr(store, "get_setting", None)
    if callable(get_setting) and str(get_setting("memory_enabled")).strip().lower() in (
        "0",
        "false",
        "off",
        "no",
        "disabled",
    ):
        return ""
    data_dir = getattr(cfg, "data_dir", None)
    if not data_dir or max_chars <= 0:
        return ""
    from openscidesk.migration.evidence_memory import EvidenceMemory, escaped_excerpt

    get_project = getattr(store, "get_project", None)
    project = get_project(project_id) if project_id and callable(get_project) else None
    summary = ""
    if project:
        detail = str(project.get("description") or project.get("context") or "").strip()
        if detail:
            label, end = "<project_summary>", "</project_summary>"
            budget = min(400, max_chars // 3) - len(label) - len(end)
            if budget > 0:
                summary = label + escaped_excerpt(detail, budget) + end
    if not (Path(data_dir) / _KNOWLEDGE_DB).is_file():
        return summary
    memory = EvidenceMemory(data_dir)
    principal = execution_principal.current()
    allow_profile = (
        (principal is None and not execution_principal.team_mode_active())
        or (principal is not None and principal.unrestricted)
    )
    parts = [summary] if summary else []
    remaining = max_chars - len(summary) - bool(summary)
    profile_rows = (
        [row for row in memory.list_memories(scope="profile") if not row.get("project_id")]
        if allow_profile
        else []
    )
    profile = _render_memory_block(
        "researcher_profile",
        (("- ", row["body"]) for row in profile_rows),
        min(remaining, max(80, min(600, max_chars // 3))),
    )
    if profile:
        parts.append(profile)
        remaining -= len(profile) + 1
    evidence_rows = memory.recall_items(
        user_query or "",
        project_id=project_id,
        frame_id=session_id,
        artifact_ids=artifact_ids,
        limit=6,
        max_body_chars=max(0, remaining) + 1,
        include_profile=False,
    )[:6]
    recall = _render_memory_block(
        "memory_recall",
        (
            (f"[{row['scope']}] [{row['evidence_tier']}] {escape(row['age'])} — ", row["body"])
            for row in evidence_rows
        ),
        remaining,
    )
    if recall:
        parts.append(recall)
    return "\n".join(parts)


def _session_specialist_prompt(store: Any, session_id: str | None) -> str:
    if store is None or not session_id or not callable(getattr(store, "get_setting", None)):
        return ""
    raw = store.get_setting(f"osd.session_specialist.{session_id}")
    if not raw:
        return ""
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return ""
    if not isinstance(parsed, Mapping) or not parsed.get("name"):
        return ""
    requested = str(parsed["name"]).strip()
    name = requested
    desc = ""
    instr = ""
    resolved = False

    get_agent = getattr(store, "get_agent", None)
    if callable(get_agent):
        custom = get_agent(requested, session_id=session_id, include_disabled=True)
        if custom is not None:
            if custom.get("enabled", True) is False:
                return ""
            name = str(custom.get("name") or requested).strip()
            desc = str(custom.get("description") or "").strip()
            instr = str(custom.get("system_prompt") or custom.get("instructions") or "").strip()
            resolved = True

    if not resolved:
        try:
            from openai4s.specialists import builtin_specialist

            profile = builtin_specialist(requested)
        except Exception:  # noqa: BLE001
            profile = None
        if profile is not None:
            profiles_svc = getattr(store, "specialist_profiles", None)
            if callable(profiles_svc):
                try:
                    if not profiles_svc(session_id=session_id).enabled(profile.name):
                        return ""
                except Exception:  # noqa: BLE001
                    pass
            name = profile.name
            desc = profile.description
            instr = profile.system_prompt
            resolved = True

    if not resolved:
        # Backward compatibility only for fixtures writing an inline snapshot without an agent row.
        desc = str(parsed.get("description") or "").strip()
        instr = str(parsed.get("instructions") or "").strip()
        if not desc and not instr:
            return ""

    lines = [f"# Active Specialist Persona: {name}"]
    if desc:
        lines.append(f"Role: {desc}")
    if instr:
        lines.append(instr)
    return "\n".join(lines)


def _writing_profile_prompt(store: Any) -> str:
    if store is None:
        return ""
    try:
        from openscidesk.lab_profile import DEFAULT_ACADEMIC_WRITING_PROFILE
        from openscidesk.review.writing_profile import (
            WRITING_PROFILE_SETTING,
            load_writing_profile,
            render_writing_profile_prompt,
        )

        get_setting = getattr(store, "get_setting", None)
        raw = get_setting(WRITING_PROFILE_SETTING) if callable(get_setting) else None
        if not raw:
            return render_writing_profile_prompt(DEFAULT_ACADEMIC_WRITING_PROFILE)
        return render_writing_profile_prompt(load_writing_profile(store))
    except Exception:  # noqa: BLE001
        return ""


def _lab_system_prompt(store: Any) -> str:
    if store is None or not callable(getattr(store, "get_setting", None)):
        return ""
    try:
        raw = store.get_setting("osd.lab_profile.system_prompt")
        return raw.strip() if isinstance(raw, str) and raw.strip() else ""
    except Exception:  # noqa: BLE001
        return ""


def build_turn_memory_addendum(
    *,
    cfg: Any,
    store: Any,
    project_id: str | None = None,
    session_id: str | None = None,
    user_query: str | None = None,
    artifact_ids: Iterable[str] = (),
    max_chars: int = 2000,
) -> str:
    """Return dynamic per-turn project summary and recalled evidence memories."""
    return build_turn_memory_context(
        cfg=cfg,
        store=store,
        project_id=project_id,
        session_id=session_id,
        user_query=user_query,
        artifact_ids=artifact_ids,
        max_chars=max_chars,
    )


def _mcp_tool_guidance(store: Any) -> str:
    if store is None:
        return ""
    enabled = False
    get_connector = getattr(store, "get_connector", None)
    if callable(get_connector):
        row = get_connector("osd-mcp-tooluniverse")
        enabled = bool(row and row.get("enabled"))
    if not enabled:
        try:
            from openscidesk.mcp_registry.manager import MCPRegistryManager

            server = MCPRegistryManager(store).get_server("tooluniverse")
            enabled = bool(server and server.get("enabled"))
        except Exception:  # noqa: BLE001 - optional registry guidance
            enabled = False
    if not enabled:
        return ""
    return (
        "# ToolUniverse Scientific MCP (Compact Mode)\n"
        "- The `osd-mcp-tooluniverse` MCP connector is enabled (2,700+ biomedical, chemistry, clinical, and genomics tools).\n"
        "- Use `list_mcp_tools(\"osd-mcp-tooluniverse\")` once, then call its Compact Mode meta-tools via `mcp_call` "
        "(e.g. `find_tools` / `get_tool_info` / `execute_tool`) for specialized queries beyond the 62 built-in connectors."
    )


def build_session_context_addendum(
    *,
    cfg: Any,
    store: Any,
    project_id: str | None = None,
    session_id: str | None = None,
    user_query: str | None = None,
    artifact_ids: Iterable[str] = (),
    max_chars: int = 2000,
    include_turn_memory: bool = True,
) -> str:
    """Synthesize Domain Pack rules, active specialist, runbooks, writing profile, and optional memory."""
    parts: list[str] = []
    pack_prompt = _render_domain_pack(cfg, store, project_id, session_id).strip()
    if pack_prompt:
        parts.append(pack_prompt)
    specialist = _session_specialist_prompt(store, session_id).strip()
    if specialist:
        parts.append(specialist)
    runbooks = _summarize_runbooks(cfg, store).strip()
    if runbooks:
        parts.append(runbooks)
    mcp_guidance = _mcp_tool_guidance(store).strip()
    if mcp_guidance:
        parts.append(mcp_guidance)
    parts.append(_SCIENTIFIC_PARTNER_PROTOCOL)
    lab_prompt = _lab_system_prompt(store)
    if lab_prompt:
        parts.append(lab_prompt)
    writing = _writing_profile_prompt(store).strip()
    if writing:
        parts.append(writing)
    if include_turn_memory:
        memory = build_turn_memory_context(
            cfg=cfg,
            store=store,
            project_id=project_id,
            session_id=session_id,
            user_query=user_query,
            artifact_ids=artifact_ids,
            max_chars=max_chars,
        )
        if memory:
            parts.append(memory)
    return "\n\n".join(parts)
