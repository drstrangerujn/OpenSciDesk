"""Candidate-bound OpenSciDesk assessments for the scientific review owner."""

from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any

from openscidesk.dual_slot.profiles import (
    ModelProfile,
    ModelSlotConfig,
    model_fingerprint,
    resolve_reviewer_selection,
)
from openscidesk.dual_slot.routes import load_profiles

from .deterministic_gates import blocks_review, run_deterministic_gates
from .fast_auditor import finding_fingerprint, run_fast_audit, should_trigger_review
from .plan_freeze import list_analysis_plans, verify_plan_chain
from .prompt_config import load_review_prompt_config

_STATE_LOCK = Lock()
_ACTIVE_TURNS: set[str] = set()


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _session(snapshot: Mapping) -> str:
    return str(
        (snapshot.get("identity") or {}).get("root_frame_id")
        or snapshot.get("session_id")
        or ""
    )


def _artifacts(snapshot: Mapping) -> dict:
    result = {}
    for item in snapshot.get("artifacts") or ():
        if isinstance(item, str):
            result[item] = {}
        elif isinstance(item, Mapping) and item.get("filename"):
            result[item["filename"]] = item
    return result


@contextmanager
def _workspace(snapshot: Mapping, store: Any, workspace: Any):
    """Use the immutable Store versions on the web path, also for Fast probes."""
    if workspace is not None or not _artifacts(snapshot) or store is None:
        yield Path(workspace) if workspace is not None else None
        return
    with TemporaryDirectory(prefix="osd-review-") as temp:
        root = Path(temp)
        for name, item in _artifacts(snapshot).items():
            path = Path(name)
            if path.is_absolute() or ".." in path.parts or not path.parts:
                continue
            version = item.get("version_id") or item.get("latest_version_id")
            if not version or not hasattr(store, "version_meta"):
                continue
            meta = store.version_meta(version) or {}
            source = meta.get("snapshot_path")
            if not source or not Path(source).is_file():
                continue
            target = root / path
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
            except OSError:
                if target.is_file():
                    target.unlink(missing_ok=True)
        yield root


def _resolve_active_pack(
    snapshot: Mapping,
    *,
    store: Any = None,
    data_dir: Any = None,
    team_mode: bool | None = None,
) -> dict | None:
    if not data_dir:
        return None
    from openai4s.execution_principal import team_mode_active
    from openscidesk.domain_packs.registry import DomainPackRegistry, runtime_owner

    session = _session(snapshot)
    project = snapshot.get("project_id")
    if store is not None and session and hasattr(store, "get_frame"):
        project = (store.get_frame(session) or {}).get("project_id") or project
    domain = snapshot.get("domain_pack")
    owner = runtime_owner(
        store, session, team_mode=team_mode_active() if team_mode is None else team_mode
    )
    packs = DomainPackRegistry(data_dir, owner=owner)
    selected = packs.get(domain) if domain else None
    return selected.to_dict() if selected else packs.resolve(project, session)


def _merge_redlines(*sources: Any) -> str | list[str]:
    lines: list[str] = []
    for source in sources:
        if isinstance(source, str):
            items = [line.strip() for line in source.splitlines() if line.strip()]
        elif isinstance(source, (list, tuple)):
            items = [str(item).strip() for item in source if str(item).strip()]
        else:
            items = []
        for item in items:
            if item not in lines:
                lines.append(item)
    return "\n".join(lines)


def run_osd_precheck(
    snapshot,
    *,
    store=None,
    data_dir=None,
    workspace=None,
    citation_resolver=None,
    team_mode=None,
) -> dict:
    """Inspect the candidate and plan chain without making a model call."""
    text = str(snapshot.get("candidate_answer") or "")
    artifacts = _artifacts(snapshot)
    session = _session(snapshot)
    project = snapshot.get("project_id")
    if store is not None and session and hasattr(store, "get_frame"):
        project = (store.get_frame(session) or {}).get("project_id") or project

    @lru_cache(maxsize=1)
    def ledger_refs():
        from openscidesk.connectors.literature_ledger import LiteratureLedger
        from openscidesk.connectors.routes import _scope_path

        refs = {}
        if getattr(store, "db_path", None):
            for scope in (session, project):
                path = _scope_path(store, scope)
                if path and path.is_file():
                    for row in LiteratureLedger(path):
                        for key in ("doi", "pmid"):
                            if not row.get(key):
                                continue
                            ident = (key, str(row[key]).lower())
                            retracted = row.get("is_retracted")
                            existing = refs.get(ident)
                            if existing is None:
                                refs[ident] = {
                                    "exists": True,
                                    "is_retracted": retracted,
                                }
                            else:
                                # A session and project ledger can name the same
                                # paper. Never let a clean copy downgrade a
                                # retraction recorded in the other scope.
                                if retracted is True or existing["is_retracted"] is None:
                                    existing["is_retracted"] = retracted
        return refs

    domain = "general_science"
    banned: list[str] = []
    pack = _resolve_active_pack(
        snapshot, store=store, data_dir=data_dir, team_mode=team_mode
    )
    if pack is not None:
        domain = pack.get("id") or domain
        for phrase in pack.get("banned_phrases") or ():
            if isinstance(phrase, str) and phrase.strip() and phrase not in banned:
                banned.append(phrase)
    if store is not None:
        from .writing_profile import load_writing_profile

        for phrase in load_writing_profile(store).get("dont_use_words") or ():
            if phrase not in banned:
                banned.append(phrase)
    with _workspace(snapshot, store, workspace) as root:
        gate = run_deterministic_gates(
            text,
            root,
            list(artifacts),
            # An automatic check may use an authorized resolver. Without one,
            # unresolved identifiers remain visible as unverified citations.
            citation_resolver
            if citation_resolver is not None
            else lambda kind, value: ledger_refs().get((kind, value.lower())),
            domain or "general_science",
            custom_banned=banned or None,
        )

    def issue(category, claim, message):
        gate["findings"].append(
            {
                "severity": "high",
                "category": category,
                "claim_ref": claim,
                "evidence": message,
                "anchor": {"kind": "candidate", "target": "candidate", "index": 1},
                # A mismatched version or a broken plan chain is repairable
                # from evidence already present; no user input is missing.
                "repairability": "actionable_fix",
            }
        )
        gate["passed"] = False

    for row in gate["artifacts"]:
        expected = artifacts[row["path"]].get("checksum")
        if expected and expected.removeprefix("sha256:") != row["sha256"]:
            issue(
                "artifact_version_mismatch",
                row["path"],
                "Artifact bytes differ from the frozen version.",
            )
    paths = [
        a.get("filename")
        for a in snapshot.get("artifacts") or ()
        if isinstance(a, Mapping) and a.get("filename")
    ]
    if len(set(paths)) != len(paths):
        issue(
            "ambiguous_artifact_version",
            "artifacts",
            "Multiple artifact versions share the same review path.",
        )
    head = None
    if store is not None and project and session:
        try:
            plans = list_analysis_plans(store, project, session)
            valid = verify_plan_chain(plans, project_id=project, session_id=session)
            if valid and plans:
                head = plans[-1]["plan_hash"]
        except (ValueError, TypeError, RecursionError):
            valid = False
        if not valid or (
            "frozen_plan_hash" in snapshot and snapshot["frozen_plan_hash"] != head
        ):
            issue(
                "invalid_frozen_plan",
                "analysis_plan",
                "The stored plan chain or expected head failed verification.",
            )
    return {
        "findings": gate["findings"],
        "gate_receipt": gate,
        "coverage": review_coverage(gate),
        "frozen_plan_hash": head,
    }


def _project_evidence_bundle(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    bundle: dict[str, Any] = {}
    cells = []
    for raw in list(snapshot.get("cells") or ())[-8:]:
        if not isinstance(raw, Mapping):
            continue
        item: dict[str, Any] = {}
        for key in ("cell_id", "id", "language", "status"):
            if raw.get(key):
                item[key] = raw[key]
        stdout = raw.get("stdout") or raw.get("output")
        if isinstance(stdout, str) and stdout.strip():
            item["stdout"] = stdout.strip()[:1200]
        stderr = raw.get("stderr")
        if isinstance(stderr, str) and stderr.strip():
            item["stderr"] = stderr.strip()[:800]
        if item:
            cells.append(item)
    if cells:
        bundle["cells"] = cells

    adapters = []
    for raw in list(snapshot.get("adapters") or ())[:12]:
        if not isinstance(raw, Mapping):
            continue
        adapters.append(
            {
                "artifact_id": raw.get("artifact_id"),
                "version_id": raw.get("version_id"),
                "adapter": raw.get("adapter"),
                "complete": raw.get("complete"),
                **({"omission_reason": raw["omission_reason"]} if raw.get("omission_reason") else {}),
                "summary": raw.get("summary") or {},
            }
        )
    if adapters:
        bundle["adapters"] = adapters

    omissions = [
        dict(item)
        for item in list(snapshot.get("omissions") or ())[:12]
        if isinstance(item, Mapping)
    ]
    if omissions:
        bundle["omissions"] = omissions

    if isinstance(snapshot.get("truncation"), Mapping) and snapshot["truncation"]:
        bundle["truncation"] = dict(snapshot["truncation"])
    return bundle


def empty_review(session_id: str) -> dict:
    return {
        "ok": True,
        "session_id": session_id,
        "status": "not_reviewed",
        "stop_reason": None,
        "repair_rounds": 0,
        "reviewed_candidate_sha256": None,
        "frozen_plan_hash": None,
        "budget": {},
        "gate_receipt": None,
        # Mirrors the gate's own coverage so a caller can tell "inspected and
        # clean" from "nothing was inspected" without reaching into the receipt.
        "coverage": None,
        "audit": None,
        "findings": [],
        # Requested "" means automatic; the effective choice is reported so
        # the UI never has to guess what actually ran.
        "requested_reviewer_profile_id": "",
        "effective_reviewer_profile_id": None,
        "reviewer_selection": "",
        "reviewer_same_identity": False,
    }


def review_coverage(gate: Mapping[str, Any] | None) -> dict | None:
    """The receipt's coverage, promoted to the review result's top level."""
    coverage = (gate or {}).get("coverage")
    return dict(coverage) if isinstance(coverage, Mapping) else None


def latest_review(store, session_id: str) -> dict:
    raw = store.get_setting(f"osd.review.latest:{session_id}")
    review = json.loads(raw) if raw else empty_review(session_id)
    if not isinstance(review, dict):
        raise ValueError("invalid stored review receipt")
    if review.get("gates_completion") is False:
        return review
    # Older gated projections included a review id but no gates_completion
    # flag. An earlier in-memory evaluation could also leave an unbound pass.
    if "review_run_id" not in review and not review.get("gates_completion"):
        if review.get("status") == "verified":
            review.update(status="unavailable", stop_reason="delivery_proof_missing")
        return review
    assessment = review.pop("assessment_status", review.get("status"))
    if review.get("review_proof_closed") is False:
        review.update(status="unavailable", stop_reason="durable_review_proof_missing")
        return review
    terminal = store.review_terminal(
        session_id, review.get("review_run_id"), review.get("candidate_id")
    )
    if terminal is None:
        review.update(status="candidate", stop_reason="awaiting_delivery")
    elif terminal["status"] == "verified":
        promotion = terminal.get("message_promotion_receipt") or {}
        if (
            assessment == "verified"
            and promotion.get("review_status") == "verified"
            and promotion.get("content_sha256")
            == review.get("reviewed_candidate_sha256")
        ):
            review.update(status="verified", message_id=promotion["message_id"])
        else:
            review.update(status="unavailable", stop_reason="delivery_proof_missing")
    elif terminal["status"] == "completed_with_issues":
        review["status"] = (
            assessment
            if assessment in {"skipped", "l1_only_no_fast_slot"}
            else "completed_with_issues"
        )
    else:
        review.update(
            status="unavailable",
            stop_reason=terminal.get("terminal_reason") or terminal["status"],
        )
    return review


def project_review(store, result) -> None:
    if store is not None and result["session_id"]:
        store.set_setting(
            f"osd.review.latest:{result['session_id']}",
            json.dumps(result, ensure_ascii=False),
        )


def measured_author_tokens(store, identity) -> int:
    """Only charge a percentage of measured author output from this turn."""
    if (
        store is None
        or not identity.get("turn_id")
        or not hasattr(store, "list_action_groups")
    ):
        return 0

    rows = store.list_action_groups(
        identity["root_frame_id"],
        branch_id=identity.get("branch_id"),
        turn_id=identity["turn_id"],
        include_events=False,
    )
    # The action ledger already vetted these counters at append time.
    total = 0
    for row in rows:
        usage = row.get("usage") or {}
        count = usage.get("output_tokens", usage.get("completion_tokens", 0))
        if type(count) is int and count > 0:
            total += count
    return total


def _matches_runtime(profile, config):
    # Native profiles may travel over a shared Chat wire. Preserve the actual
    # endpoint/model when converting the transport's provider name to the slot.
    provider = config["provider"]
    if provider == profile.runtime_provider:
        provider = profile.provider
    return (
        model_fingerprint(provider, config["base_url"], config["model"])
        == profile.fingerprint
    )


def _identity(profile: ModelProfile | Mapping[str, Any]) -> str:
    if isinstance(profile, ModelProfile):
        return profile.fingerprint
    return model_fingerprint(
        profile["provider"], profile.get("base_url", ""), profile["model"]
    )


def run_osd_turn_review(
    snapshot,
    *,
    store=None,
    data_dir=None,
    workspace=None,
    slots=None,
    author_profile=None,
    reviewer_profile=None,
    reviewer_selection=None,
    actual_author=None,
    actual_reviewer=None,
    author_tokens=None,
    reviewer_fn: Callable | None = None,
    repair_fn: Callable | None = None,
    citation_resolver=None,
    project_redlines="",
    persist=True,
    team_mode=None,
) -> dict:
    """Assess one turn. The caller alone owns delivery and durable promotion.

    The reserved Fast output allowance and probe count survive Stage 5
    re-evaluation. A lost response spends the allowance reserved before I/O.
    """
    slots = slots or (
        ModelSlotConfig.load(store, data_dir)
        if store is not None or data_dir is not None
        else ModelSlotConfig()
    )
    identity = snapshot.get("identity") or {}
    session = _session(snapshot)
    turn = str(identity.get("turn_id") or "")
    text = str(snapshot.get("candidate_answer") or "")
    prompt = str(snapshot.get("user_request") or "")
    paths = list(_artifacts(snapshot))
    if author_tokens is None:
        author_tokens = snapshot.get("author_tokens")
    if author_tokens is None:
        author_tokens = measured_author_tokens(store, identity)
    if type(author_tokens) is not int or author_tokens < 0:
        raise ValueError("author_tokens must be a nonnegative integer")
    # The 256-token minimum must fit inside the measured output ratio unless short-turn opt-in is enabled.
    cap = min(2048, int(author_tokens * Fraction(str(slots.reviewer_token_ratio_cap))))
    if (
        slots.short_turn_min_tokens > 0
        and (author_tokens > 0 or bool(text.strip()))
        and cap < 256
    ):
        cap = min(2048, max(256, int(slots.short_turn_min_tokens)))
    state_key = "osd.review.turn:" + _digest(
        json.dumps([session, identity.get("branch_id"), turn])
    )
    durable = store is not None and bool(session and turn)
    with _STATE_LOCK:
        prior = store.get_setting(state_key) if durable else None
        state = (
            json.loads(prior)
            if prior
            else {
                **({"session_id": session} if session else {}),
                "cap": cap,
                "spent": 0,
                "probes": 0,
                "candidates": [],
                "fingerprints": [],
            }
        )
        if session and isinstance(state, dict):
            state.setdefault("session_id", session)
        result = {
            **empty_review(session),
            "turn_id": turn,
            "status": "candidate",
            "repair_rounds": max(0, len(state["candidates"]) - 1),
        }

        def finish(status, reason):
            result.update(
                status=status,
                stop_reason=reason,
                budget={
                    "author_tokens": author_tokens,
                    "max_tokens": state["cap"],
                    "tokens_used": state["spent"],
                    "probe_calls": state["probes"],
                },
            )
            if persist:
                project_review(store, result)
            return result

        if slots.review_mode == "off":
            return finish("skipped", "review_off")
        if not should_trigger_review(prompt, text, paths) and not snapshot.get("plan"):
            return finish("skipped", "casual_chat")
        if durable and state_key in _ACTIVE_TURNS:
            return finish("unavailable", "review_in_progress")
        if durable:
            _ACTIVE_TURNS.add(state_key)

    try:
        requested_reviewer = slots.reviewer_profile_id
        provided = reviewer_selection if isinstance(reviewer_selection, Mapping) else None
        if provided is not None:
            # A caller such as the core dispatcher already resolved the choice
            # against the actual author. Honour it instead of re-resolving here.
            selection_name = str(provided.get("selection") or "unavailable")
            reviewer_profile = reviewer_profile or provided.get("profile")
            effective_profile_id = provided.get("profile_id")
            same_identity = bool(provided.get("same_identity"))
        else:
            selection_name = "off" if slots.review_mode == "off" else "explicit"
            if slots.review_mode != "off" and (
                author_profile is None or reviewer_profile is None
            ):
                profiles = load_profiles(store)
                if author_profile is None and slots.author_profile_id:
                    author_profile = profiles.get(slots.author_profile_id)
                if reviewer_profile is None:
                    if requested_reviewer:
                        # An explicit binding is preserved. A stale or
                        # unavailable one is reported, never replaced with
                        # another model.
                        reviewer_profile = profiles.get(requested_reviewer)
                        if reviewer_profile is None:
                            selection_name = "missing"
                        elif not reviewer_profile.available:
                            selection_name = "unavailable"
                        else:
                            selection_name = "explicit"
                    else:
                        resolved = resolve_reviewer_selection(
                            slots,
                            profiles,
                            author_profile=author_profile or actual_author,
                        )
                        reviewer_profile = resolved["profile"]
                        selection_name = resolved["selection"]
            author_identity = author_profile or actual_author
            same_identity = bool(
                reviewer_profile is not None
                and author_identity is not None
                and _identity(author_identity) == reviewer_profile.fingerprint
            )
            if same_identity and selection_name == "explicit":
                # The caller bound or supplied the reviewer directly; keep the
                # separate-call semantics but label the identity truthfully.
                selection_name = "explicit_same_identity"
            effective_profile_id = (
                reviewer_profile.id if reviewer_profile is not None else None
            )
        if selection_name in {"off", "missing", "unavailable"}:
            # A missing, stale, or disabled reviewer has no effective identity.
            effective_profile_id = None
        result.update(
            requested_reviewer_profile_id=requested_reviewer,
            effective_reviewer_profile_id=effective_profile_id,
            reviewer_selection=selection_name,
            reviewer_same_identity=same_identity,
        )
        if selection_name in {"off", "missing", "unavailable"}:
            # Report the requested/effective identity above, but never call a
            # profile that is absent or has no usable credential, and never
            # substitute an unrelated one.
            reviewer_profile = None
        prompt_cfg = load_review_prompt_config(store)
        active_pack = _resolve_active_pack(
            snapshot, store=store, data_dir=data_dir, team_mode=team_mode
        )
        effective_redlines = _merge_redlines(
            prompt_cfg.get("project_redlines", ""), project_redlines
        )
        domain_checklist = (
            active_pack.get("review_checklist", ()) if active_pack else ()
        )
        domain_rules = active_pack.get("system_rules", ()) if active_pack else ()
        with _workspace(snapshot, store, workspace) as root:
            while True:
                digest = _digest(text)
                result.update(
                    run_osd_precheck(
                        {
                            **snapshot,
                            "candidate_answer": text,
                            **(
                                {"frozen_plan_hash": state["plan_hash"]}
                                if "plan_hash" in state
                                else {}
                            ),
                        },
                        store=store,
                        data_dir=data_dir,
                        workspace=root,
                        citation_resolver=citation_resolver,
                        team_mode=team_mode,
                    )
                )
                state.setdefault("plan_hash", result["frozen_plan_hash"])
                if digest in state["candidates"]:
                    return finish("completed_with_issues", "loop_detected")
                if len(state["candidates"]) > slots.max_repair_rounds:
                    return finish("completed_with_issues", "repair_limit")
                state["candidates"].append(digest)
                result.update(
                    repair_rounds=len(state["candidates"]) - 1,
                    reviewed_candidate_sha256=digest,
                    audit=None,
                )
                gate = result["gate_receipt"]
                if author_profile is None or reviewer_profile is None:
                    if any(f["severity"] == "high" for f in gate["findings"]):
                        return finish("completed_with_issues", "l1_failed")
                    return finish("l1_only_no_fast_slot", "l1_only_no_fast_slot")
                if actual_reviewer is not None:
                    if not _matches_runtime(reviewer_profile, actual_reviewer):
                        return finish("unavailable", "reviewer_slot_changed")
                if not blocks_review(gate):
                    available = max(0, state["cap"] - state["spent"])
                    probes = 3 - state["probes"]
                    if state["cap"] < 256:
                        return finish("unavailable", "review_budget_below_minimum")
                    if not available:
                        return finish("unavailable", "review_budget_exhausted")
                    if durable:
                        store.set_setting(
                            state_key,
                            json.dumps({**state, "spent": state["cap"], "probes": 3}),
                        )
                    audit = run_fast_audit(
                        prompt,
                        text,
                        author_profile=author_profile,
                        reviewer_profile=reviewer_profile,
                        author_tokens=author_tokens,
                        gate_receipt=gate,
                        reviewer_fn=reviewer_fn,
                        project_redlines=effective_redlines,
                        frozen_plan_hash=result["frozen_plan_hash"],
                        workspace_dir=root,
                        artifacts=paths,
                        review_mode=slots.review_mode,
                        reviewer_token_ratio_cap=slots.reviewer_token_ratio_cap,
                        remaining_tokens=available,
                        remaining_probes=probes,
                        domain_checklist=domain_checklist,
                        domain_rules=domain_rules,
                        rigor_profile=prompt_cfg["rigor_profile"],
                        custom_reviewer_prompt=prompt_cfg["custom_reviewer_prompt"],
                        short_turn_min_tokens=slots.short_turn_min_tokens,
                        evidence_bundle=_project_evidence_bundle(snapshot) or None,
                    )
                    state["spent"] += audit["reviewer_tokens_reserved"]
                    state["probes"] += audit["probe_calls"]
                    merged_findings = [
                        *audit["findings"],
                        *(f for f in gate["findings"] if f not in audit["findings"]),
                    ]
                    result.update(audit=audit, findings=merged_findings)
                    if audit["verdict"] == "unavailable":
                        return finish("unavailable", audit["stop_reason"])
                material = [
                    f for f in result["findings"] if f["severity"] in {"high", "medium"}
                ]
                if not material:
                    if result["audit"] and result["audit"]["verdict"] == "pass":
                        return finish("verified", "verified")
                    return finish("completed_with_issues", "review_failed")
                prints = {finding_fingerprint(f) for f in material}
                if prints.intersection(state["fingerprints"]):
                    return finish("completed_with_issues", "loop_detected")
                state["fingerprints"].extend(sorted(prints))
                # The author cannot repair a reference nobody could look up.
                repairable = [f for f in material if f["category"] != "citation_unverified"]
                if slots.review_mode != "auto_fix" or repair_fn is None or not repairable:
                    return finish(
                        "completed_with_issues",
                        "l1_failed" if blocks_review(gate) else "review_only",
                    )
                if result["repair_rounds"] >= slots.max_repair_rounds:
                    return finish("completed_with_issues", "repair_limit")
                revised = repair_fn(text, repairable)
                if not isinstance(revised, str) or not revised.strip():
                    return finish("completed_with_issues", "repair_failed")
                text = revised
                result["candidate_text"] = text
    finally:
        if durable:
            with _STATE_LOCK:
                try:
                    store.set_setting(state_key, json.dumps(state))
                finally:
                    _ACTIVE_TURNS.discard(state_key)
