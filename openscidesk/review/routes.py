"""HTTP review, style lint, and scoped analysis plan routes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from openai4s.server import team_policy
from openai4s.server.errors import GatewayError
from openscidesk.domain_packs.builtin_packs import GENERAL_SCIENCE
from openscidesk.domain_packs.registry import (
    DomainPackRegistry,
    owner_in_session,
    request_owner,
)
from openscidesk.dual_slot.profiles import (
    ModelSlotConfig,
    complete_profile,
    resolve_reviewer_selection,
)
from openscidesk.dual_slot.routes import default_author, load_profiles

from .async_review import (
    AsyncReviewCoordinator,
    get_async_review_config,
    set_async_review_config,
)
from .bridge import latest_review
from .deterministic_gates import is_internal_plumbing_artifact
from .fast_auditor import (
    build_audit_instructions,
    build_repair_instructions,
    run_review_and_repair_loop,
)
from .plan_freeze import freeze_analysis_plan, list_analysis_plans, verify_plan_chain
from .prompt_config import (
    REVIEW_RIGOR_PROFILES,
    load_review_prompt_config,
    save_review_prompt_config,
)
from .style_lint import lint_scientific_style
from .writing_profile import (
    WRITING_SURFACES,
    WRITING_TONES,
    load_writing_profile,
    render_writing_profile_prompt,
    save_writing_profile,
)


def _text(body: dict, key: str, default: str = "") -> str:
    value = body.get(key, default)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    return value


def _strings(body: dict, key: str) -> list[str]:
    value = body.get(key, [])
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise ValueError(f"{key} must be a list of non-empty strings")
    return value


def _scope(
    handler: Any, store: Any, project_id: str | None, session_id: str, *, control: bool
) -> dict:
    if not session_id or project_id == "":
        raise ValueError("project_id and session_id are required")
    frame = store.get_frame(session_id)
    identity = getattr(handler, "_team_identity", None)
    if (
        frame is None
        or (frame.get("root_frame_id") or session_id) != session_id
        or frame.get("parent_id") is not None
        or (project_id is not None and frame.get("project_id") != project_id)
        or not team_policy.may_use_session(store, identity, session_id)
    ):
        raise GatewayError(404, "session not found in this project")
    if control and not team_policy.may_control_session(store, identity, session_id):
        raise GatewayError(
            403,
            "only the session owner or an administrator may review or freeze a plan",
        )
    return frame


def _plan_receipt(store: Any, project: str, session: str) -> dict:
    plans = list_analysis_plans(store, project, session)
    return {
        "plans": plans,
        "verified": verify_plan_chain(plans, project_id=project, session_id=session),
        "head_hash": plans[-1].get("plan_hash")
        if plans and isinstance(plans[-1], dict)
        else None,
    }


def _resolve_pack_info(
    handler: Any,
    cfg: Any,
    store: Any,
    domain_pack: str = "",
    project: str = "",
    session: str = "",
) -> dict:
    owner = request_owner(handler, cfg)
    if session and getattr(handler, "_team_identity", None) is not None:
        owner = owner_in_session(store, session, owner)
    data_dir = getattr(cfg, "data_dir", None)
    if not data_dir:
        if domain_pack and domain_pack != GENERAL_SCIENCE.id:
            raise GatewayError(404, "domain pack not found")
        return GENERAL_SCIENCE.to_dict()
    registry = DomainPackRegistry(data_dir, owner=owner)
    if domain_pack:
        pack = registry.get(domain_pack)
        if pack is None:
            raise GatewayError(404, "domain pack not found")
        return pack.to_dict()
    return registry.resolve(project or None, session or None)


def _prompt_payload(
    handler: Any,
    cfg: Any,
    store: Any,
    *,
    domain_pack: str = "",
    project: str = "",
    session: str = "",
) -> dict:
    prompt_cfg = load_review_prompt_config(store)
    pack = _resolve_pack_info(handler, cfg, store, domain_pack, project, session)
    return {
        "ok": True,
        "config": prompt_cfg,
        "profiles": list(REVIEW_RIGOR_PROFILES.values()),
        "active_domain_pack": {
            "id": pack.get("id") or "general_science",
            "name_zh": pack.get("name_zh") or pack.get("id") or "",
            "name_en": pack.get("name_en") or pack.get("id") or "",
            "review_checklist": list(pack.get("review_checklist") or ()),
            "system_rules": list(pack.get("system_rules") or ()),
        },
        "effective_system_prompt": build_audit_instructions(
            rigor_profile=prompt_cfg["rigor_profile"],
            domain_checklist=pack.get("review_checklist") or (),
            domain_rules=pack.get("system_rules") or (),
            custom_reviewer_prompt=prompt_cfg["custom_reviewer_prompt"],
            allow_probes=True,
        ),
        "effective_repair_prompt": build_repair_instructions(
            enable_pushback_protocol=prompt_cfg["enable_pushback_protocol"]
        ),
    }


def _merge_prompt_redlines(saved: str, provided: str | list[str]) -> str:
    items: list[str] = []
    sources: list[Any] = [saved, provided]
    for source in sources:
        lines = source.splitlines() if isinstance(source, str) else list(source or ())
        for line in lines:
            cleaned = str(line).strip()
            if cleaned and cleaned not in items:
                items.append(cleaned)
    return "\n".join(items)


def _check(handler: Any, body: dict, cfg: Any, store: Any, runner: Any) -> dict:
    user_prompt = _text(body, "user_prompt")
    candidate_text = _text(body, "candidate_text")
    if not candidate_text.strip():
        raise ValueError("candidate_text is required")
    project, session = _text(body, "project_id"), _text(body, "session_id")
    domain_pack = _text(body, "domain_pack", "")
    artifacts = _strings(body, "declared_artifacts")
    requested_hash = (
        _text(body, "frozen_plan_hash")
        if body.get("frozen_plan_hash") is not None
        else ""
    )
    redlines = body.get("project_redlines", "")
    if not isinstance(redlines, str):
        redlines = _strings(body, "project_redlines")
    tokens = body.get("author_tokens", 0)
    if type(tokens) is not int or tokens < 0:
        raise ValueError("author_tokens must be a nonnegative integer")

    workspace = None
    frozen_hash = None
    if project or session or artifacts or requested_hash:
        _scope(handler, store, project, session, control=True)
        plan_receipt = _plan_receipt(store, project, session)
        if not plan_receipt["verified"]:
            raise GatewayError(409, "stored analysis plan chain failed verification")
        frozen_hash = plan_receipt["head_hash"]
        if requested_hash and requested_hash != frozen_hash:
            raise GatewayError(
                409, "frozen plan hash differs from the session's current plan"
            )
        if artifacts:
            workspace = Path(runner.active_workspace_for(session))
    elif getattr(handler, "_team_identity", None) is not None:
        raise ValueError("project_id and session_id are required for team review")

    prompt_cfg = load_review_prompt_config(store)
    pack = _resolve_pack_info(handler, cfg, store, domain_pack, project, session)
    effective_domain = str(pack.get("id") or "general_science")
    merged_redlines = _merge_prompt_redlines(prompt_cfg["project_redlines"], redlines)
    slots = ModelSlotConfig.load(store, cfg.data_dir)
    profiles = load_profiles(store, cfg) if slots.review_mode != "off" else {}
    author = default_author(slots, profiles, store, cfg)
    resolved = resolve_reviewer_selection(slots, profiles, author_profile=author)
    reviewer = resolved["profile"]
    effective_reviewer_profile_id = resolved["profile_id"]
    if resolved["selection"] in {"off", "missing", "unavailable"}:
        reviewer = None
    repair = None
    repair_system_prompt = build_repair_instructions(
        enable_pushback_protocol=prompt_cfg["enable_pushback_protocol"]
    )
    if slots.review_mode == "auto_fix" and author is not None and author.available:

        def repair(candidate: str, findings: list[dict]) -> str:
            messages = [
                {
                    "role": "system",
                    "content": repair_system_prompt,
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "user_prompt": user_prompt,
                            "project_redlines": merged_redlines,
                            "frozen_plan_hash": frozen_hash,
                            "candidate_text": candidate,
                            "findings": findings,
                        },
                        ensure_ascii=False,
                    ),
                },
            ]
            return complete_profile(
                author, messages, max_tokens=min(16_384, max(512, tokens))
            )["content"]

    writing_cfg = load_writing_profile(store)
    merged_banned = list(pack.get("banned_phrases") or ())
    for phrase in writing_cfg.get("dont_use_words") or ():
        if phrase not in merged_banned:
            merged_banned.append(phrase)

    result = run_review_and_repair_loop(
        user_prompt,
        candidate_text,
        author_profile=author,
        reviewer_profile=reviewer,
        author_tokens=tokens,
        repair_fn=repair,
        workspace_dir=workspace,
        artifacts=artifacts,
        domain_pack=effective_domain,
        project_redlines=merged_redlines,
        frozen_plan_hash=frozen_hash,
        review_mode=slots.review_mode,
        reviewer_token_ratio_cap=slots.reviewer_token_ratio_cap,
        max_repair_rounds=slots.max_repair_rounds,
        domain_checklist=pack.get("review_checklist") or (),
        domain_rules=pack.get("system_rules") or (),
        rigor_profile=prompt_cfg["rigor_profile"],
        custom_reviewer_prompt=prompt_cfg["custom_reviewer_prompt"],
        custom_banned=merged_banned or None,
        short_turn_min_tokens=slots.short_turn_min_tokens,
    )
    return {
        **result,
        "requested_reviewer_profile_id": resolved["requested_profile_id"],
        "effective_reviewer_profile_id": effective_reviewer_profile_id,
        "reviewer_selection": resolved["selection"],
        "reviewer_same_identity": resolved["same_identity"],
        "findings": [
            {**finding, "message": finding["evidence"]}
            for finding in result["findings"]
        ],
        "frozen_plan_hash": frozen_hash,
    }


def _writing_payload(store: Any) -> dict:
    profile = load_writing_profile(store)
    return {
        "ok": True,
        "profile": profile,
        "tones": list(WRITING_TONES.values()),
        "surfaces": list(WRITING_SURFACES.values()),
        "rendered_prompt": render_writing_profile_prompt(profile),
    }


def _async_config_payload(store: Any) -> dict:
    return {"ok": True, **get_async_review_config(store)}


def _resolve_latest_turn_target(
    store: Any,
    session_id: str,
    *,
    branch_id: str | None = None,
    artifact_id: str = "",
    version_id: str = "",
    task_brief: str = "",
    user_request: str = "",
    candidate_answer: str = "",
) -> dict[str, Any]:
    list_branch_boundaries = (
        getattr(store, "list_branch_message_boundaries", None)
        if store is not None
        else None
    )
    list_boundaries = (
        getattr(store, "list_message_boundaries", None)
        if store is not None
        else None
    )
    if callable(list_branch_boundaries):
        messages = list_branch_boundaries(
            session_id, branch_id=branch_id, limit=None
        )
    elif callable(list_boundaries):
        try:
            messages = list_boundaries(session_id, branch_id=branch_id)
        except TypeError:
            messages = list_boundaries(session_id)
    elif store is not None:
        try:
            messages = store.list_messages(session_id, branch_id=branch_id)
        except TypeError:
            messages = store.list_messages(session_id)
    else:
        messages = []
    resolved_user = user_request.strip()
    resolved_answer = candidate_answer.strip()
    message_id: str | None = None
    turn_id = ""
    resolved_branch: str | None = branch_id
    pending_followup = False
    asst_idx: int | None = None
    for idx in range(len(messages) - 1, -1, -1):
        msg = messages[idx]
        role = msg.get("role")
        content = str(msg.get("content") or "").strip()
        if role not in ("user", "assistant") or not content:
            continue
        if role == "user":
            pending_followup = True
            break
        asst_idx = idx
        message_id = msg.get("message_id") or msg.get("id")
        raw_meta = msg.get("metadata")
        if isinstance(raw_meta, str) and raw_meta.strip():
            try:
                raw_meta = json.loads(raw_meta)
            except (TypeError, ValueError):
                raw_meta = {}
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        turn_id = str(meta.get("turn_id") or "")
        resolved_branch = branch_id or msg.get("branch_id")
        if not resolved_answer:
            resolved_answer = content
        break
    user_message_at = None
    if asst_idx is not None:
        for idx in range(asst_idx - 1, -1, -1):
            msg = messages[idx]
            if msg.get("role") == "user" and str(msg.get("content") or "").strip():
                user_message_at = msg.get("created_at")
                if not resolved_user:
                    resolved_user = str(msg.get("content") or "").strip()
                break

    artifacts: list[dict[str, Any]] = []
    if store is not None:
        listed = store.list_artifacts({"root_frame_id": session_id})
        if artifact_id:
            for item in listed:
                if (item.get("artifact_id") or item.get("id")) == artifact_id:
                    entry = dict(item)
                    if version_id:
                        entry["version_id"] = version_id
                    artifacts.append(entry)
                    break
        else:
            artifacts = [
                dict(item)
                for item in listed
                if (item.get("priority") or 0) >= 0
                and not is_internal_plumbing_artifact(str(item.get("filename") or ""))
            ]
            assistant_message_at = (
                messages[asst_idx].get("created_at") if asst_idx is not None else None
            )
            if isinstance(user_message_at, int) and isinstance(assistant_message_at, int):
                recent = []
                for artifact in artifacts:
                    produced_at = artifact.get("version_created_at") or artifact.get(
                        "created_at"
                    )
                    if (
                        not artifact.get("is_user_upload")
                        and isinstance(produced_at, int)
                        and user_message_at <= produced_at <= assistant_message_at
                    ):
                        recent.append(artifact)
                artifacts = recent or artifacts
    if task_brief.strip():
        resolved_user = f"{resolved_user}\n\n[Task brief] {task_brief.strip()}".strip()
    return {
        "user_request": resolved_user,
        "candidate_answer": resolved_answer,
        "message_id": message_id,
        "turn_id": turn_id,
        "branch_id": resolved_branch,
        "pending_followup": pending_followup,
        "artifacts": artifacts,
    }


def _run_on_demand_review(
    handler: Any,
    body: dict,
    cfg: Any,
    store: Any,
    runner: Any,
) -> dict:
    project_id = _text(body, "project_id", "").strip()
    session_id = _text(body, "session_id", "").strip()
    if not session_id:
        raise ValueError("session_id is required")
    frame = _scope(handler, store, project_id or None, session_id, control=True)
    effective_project = project_id or str(frame.get("project_id") or "default")
    artifact_id = _text(body, "artifact_id", "").strip()
    version_id = _text(body, "version_id", "").strip()
    task_brief = _text(body, "task_brief", "")
    user_request = _text(body, "user_request", "")
    candidate_answer = _text(body, "candidate_answer", "")
    force_tier = _text(body, "force_tier", "").strip() or None
    expected_gen = (
        runner._review_generation(session_id)
        if runner is not None and callable(getattr(runner, "_review_generation", None))
        else None
    )
    expected_active_branch = (
        runner._active_branch_for_review(session_id)
        if runner is not None
        and callable(getattr(runner, "_active_branch_for_review", None))
        else (
            getattr(runner._existing_state(session_id), "branch_id", None)
            if runner is not None and callable(getattr(runner, "_existing_state", None))
            else None
        )
        or (
            store.active_session_branch(session_id)
            if store is not None and callable(getattr(store, "active_session_branch", None))
            else None
        )
    )
    target = _resolve_latest_turn_target(
        store,
        session_id,
        branch_id=expected_active_branch,
        artifact_id=artifact_id,
        version_id=version_id,
        task_brief=task_brief,
        user_request=user_request,
        candidate_answer=candidate_answer,
    )
    if not candidate_answer.strip() and not artifact_id:
        if target.get("pending_followup"):
            raise ValueError(
                "cannot review previous turn while a newer user request is pending"
            )
        executions = getattr(runner, "executions", None)
        snap_fn = (
            getattr(executions, "snapshot", None) if executions is not None else None
        )
        if callable(snap_fn):
            snap = snap_fn(session_id)
            if isinstance(snap, dict) and snap.get("owner"):
                raise ValueError(
                    "cannot review previous turn while a newer turn is in progress"
                )
    if not target["candidate_answer"] and not target["artifacts"]:
        raise ValueError("candidate_answer or target artifact is required")
    expected_branch = expected_active_branch or target["branch_id"]
    explicit_message_id = _text(body, "message_id", "").strip()
    if explicit_message_id and store is not None:
        list_branch_b = getattr(store, "list_branch_message_boundaries", None)
        list_plain_b = getattr(store, "list_message_boundaries", None)
        msg_rows = None
        if expected_branch is not None and callable(list_branch_b):
            msg_rows = list_branch_b(session_id, branch_id=expected_branch, limit=None)
        elif callable(list_plain_b):
            try:
                msg_rows = list_plain_b(session_id, branch_id=expected_branch, limit=None)
            except TypeError:
                msg_rows = list_plain_b(session_id)
        elif callable(list_branch_b):
            msg_rows = list_branch_b(session_id, branch_id=expected_branch, limit=None)
        if msg_rows is not None:
            matched_row = next(
                (
                    row
                    for row in msg_rows
                    if (row.get("message_id") or row.get("id")) == explicit_message_id
                ),
                None,
            )
            if matched_row is None:
                raise GatewayError(404, "message not found in this session")
            if (
                candidate_answer.strip()
                and str(matched_row.get("content") or "").strip()
                != candidate_answer.strip()
            ):
                raise GatewayError(
                    409, "message content does not match candidate_answer"
                )
    coordinator = getattr(runner, "async_review", None)
    temp_coordinator = None
    if coordinator is None:
        temp_coordinator = AsyncReviewCoordinator(
            cfg=cfg,
            store=store,
            emit_for=lambda fid: (
                runner.hub.emitter(fid)
                if runner is not None and getattr(runner, "hub", None) is not None
                else (lambda _evt: None)
            ),
            workspace_for=lambda fid: (
                runner.active_workspace_for(fid)
                if runner is not None and callable(getattr(runner, "active_workspace_for", None))
                else None
            ),
        )
        coordinator = temp_coordinator
    try:
        has_guarded_commit = runner is not None and callable(
            getattr(runner, "_commit_async_prose_v2", None)
        )
        has_guarded_reviser = runner is not None and callable(
            getattr(runner, "_run_async_artifact_revision", None)
        )
        review = coordinator.run_on_demand(
            root_frame_id=session_id,
            project_id=effective_project,
            branch_id=expected_branch,
            turn_id=_text(body, "turn_id", "").strip() or target["turn_id"],
            message_id=explicit_message_id or target["message_id"],
            user_request=target["user_request"],
            candidate_answer=target["candidate_answer"],
            artifacts=target["artifacts"],
            force_tier=force_tier,
            expected_generation=expected_gen,
            generation_fn=(
                (lambda rid=session_id: runner._review_generation(rid))
                if expected_gen is not None
                else None
            ),
            branch_fn=(
                (lambda rid=session_id: runner._active_branch_for_review(rid))
                if runner is not None
                and callable(getattr(runner, "_active_branch_for_review", None))
                else (
                    (
                        lambda rid=session_id: store.active_session_branch(rid)
                        or getattr(runner._existing_state(rid), "branch_id", None)
                    )
                    if runner is not None and store is not None
                    else None
                )
            ),
            commit_v2_fn=(
                (
                    lambda msg, rid=session_id, br=expected_branch, gen=expected_gen: runner._commit_async_prose_v2(
                        rid,
                        expected_branch=br,
                        expected_generation=int(gen or 0),
                        message=msg,
                    )
                )
                if has_guarded_commit and expected_gen is not None
                else None
            ),
            artifact_reviser=(
                (
                    lambda ctx, br=expected_branch, gen=expected_gen: runner._run_async_artifact_revision(
                        {**ctx, "branch_id": br, "expected_generation": gen}
                    )
                )
                if has_guarded_reviser and expected_gen is not None
                else None
            ),
        )
    finally:
        if temp_coordinator is not None:
            temp_coordinator.close(wait=False)
    return {"ok": True, "session_id": session_id, **review}


def handle(
    handler: Any, method: str, rest: str, query: dict, cfg: Any, store: Any, runner: Any
) -> bool:
    if (method, rest) not in {
        ("POST", "/check"),
        ("POST", "/run"),
        ("POST", "/lint-style"),
        ("POST", "/freeze-plan"),
        ("GET", "/plans"),
        ("GET", "/session-latest"),
        ("GET", "/prompt"),
        ("PUT", "/prompt"),
        ("GET", "/writing-profile"),
        ("PUT", "/writing-profile"),
        ("GET", "/async-config"),
        ("PUT", "/async-config"),
    }:
        return False
    body = handler._body() if method in {"POST", "PUT"} else {}
    try:
        if rest == "/async-config" and method == "GET":
            payload = _async_config_payload(store)
        elif rest == "/async-config" and method == "PUT":
            if not team_policy.may_change_instance_config(handler):
                raise GatewayError(
                    403, "only an administrator may change async review configuration"
                )
            enabled = body.get("enabled")
            if enabled is not None and not isinstance(enabled, bool):
                raise ValueError("enabled must be a boolean")
            clear_model = "reviewer_model" in body and body.get("reviewer_model") is None
            model = body.get("reviewer_model") if not clear_model else None
            updated = set_async_review_config(
                store,
                enabled=enabled,
                reviewer_model=model,
                clear_reviewer_model=clear_model,
            )
            payload = {"ok": True, **updated}
        elif rest == "/run":
            payload = _run_on_demand_review(handler, body, cfg, store, runner)
        elif rest == "/writing-profile" and method == "GET":
            payload = _writing_payload(store)
        elif rest == "/writing-profile" and method == "PUT":
            if not team_policy.may_change_instance_config(handler):
                raise GatewayError(
                    403, "only an administrator may change writing profile configuration"
                )
            save_writing_profile(store, body)
            payload = _writing_payload(store)
        elif rest == "/prompt" and method == "GET":
            domain_pack = query.get("domain_pack", [""])[0]
            project = query.get("project_id", [""])[0]
            session = query.get("session_id", [""])[0]
            if session:
                frame = _scope(handler, store, project or None, session, control=False)
                project = frame.get("project_id") or ""
            elif project and not team_policy.may_read_project(
                store, getattr(handler, "_team_identity", None), project
            ):
                raise GatewayError(404, "project not found")
            payload = _prompt_payload(
                handler, cfg, store, domain_pack=domain_pack,
                project=project, session=session,
            )
        elif rest == "/prompt" and method == "PUT":
            if not team_policy.may_change_instance_config(handler):
                raise GatewayError(
                    403, "only an administrator may change review prompt configuration"
                )
            domain_pack = _text(body, "domain_pack").strip()
            _resolve_pack_info(handler, cfg, store, domain_pack)
            save_review_prompt_config(store, body)
            payload = _prompt_payload(handler, cfg, store, domain_pack=domain_pack)
        elif rest == "/lint-style":
            text = _text(body, "text")
            pack = _resolve_pack_info(handler, cfg, store, _text(body, "domain_pack"))
            custom = [*pack.get("banned_phrases", ()), *_strings(body, "custom_banned")]
            for phrase in load_writing_profile(store).get("dont_use_words") or ():
                if phrase not in custom:
                    custom.append(phrase)
            violations = lint_scientific_style(text, pack["id"], custom)
            payload = {"ok": True, "passed": not violations, "violations": violations}
        elif rest == "/check":
            payload = _check(handler, body, cfg, store, runner)
        elif rest == "/freeze-plan":
            project, session = _text(body, "project_id"), _text(body, "session_id")
            _scope(handler, store, project, session, control=True)
            payload = {
                "ok": True,
                "record": freeze_analysis_plan(
                    store, project, session, body.get("plan")
                ),
            }
        elif rest == "/session-latest":
            session = query.get("session_id", [""])[0]
            if not session:
                raise ValueError("session_id is required")
            _scope(handler, store, None, session, control=False)
            identity = getattr(handler, "_team_identity", None)
            if identity is not None and not owner_in_session(store, session, identity.user_id):
                raise GatewayError(404, "review not found")
            payload = latest_review(store, session)
        else:
            project = query.get("project_id", [""])[0]
            session = query.get("session_id", [""])[0]
            _scope(handler, store, project, session, control=False)
            payload = {"ok": True, **_plan_receipt(store, project, session)}
    except GatewayError as exc:
        handler._json({"ok": False, "error": exc.message}, exc.code)
        return True
    except (TypeError, ValueError, RecursionError) as exc:
        message = (
            str(exc)
            if isinstance(exc, ValueError)
            else "invalid review request fields"
        )
        handler._json({"ok": False, "error": message}, 400)
        return True
    handler._json(payload, 200)
    return True
