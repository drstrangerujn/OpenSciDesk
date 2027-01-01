"""Frozen v0.6.3 SQLite schema DDL and minimal seed store (zero ``openai4s`` imports).

Used by v1.0 migrator tests to construct byte-exact v0.6.3 SQLite databases
(matching ``openscidesk/store/v063_plan.toml`` schema SHA-256 and user_version=47)
without importing the legacy ``openai4s`` package.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import sqlite3
import time
import uuid
from typing import Any

V063_USER_VERSION: int = 47

V063_DDL_STATEMENTS: tuple[str, ...] = ('CREATE TABLE frames (\n'
 '    frame_id      TEXT PRIMARY KEY,\n'
 '    parent_id     TEXT,\n'
 "    project_id    TEXT NOT NULL DEFAULT 'default',\n"
 '    root_frame_id TEXT,\n'
 "    kind          TEXT,               -- 'turn' | 'delegate' | 'compaction_fork'\n"
 '    name          TEXT,\n'
 '    task_summary  TEXT,               -- auto one-line summary shown in the UI\n'
 '    model         TEXT,\n'
 '    effort        TEXT,\n'
 '    service_tier  TEXT,\n'
 "    status        TEXT,               -- 'processing'|'done'|'failed'|'awaiting_user_response'\n"
 '    runtime_env   TEXT,\n'
 '    depth         INTEGER NOT NULL DEFAULT 0,\n'
 '    input_tokens  INTEGER,\n'
 '    output_tokens INTEGER,\n'
 '    cost_usd      REAL,\n'
 '    created_at    INTEGER NOT NULL,\n'
 '    updated_at    INTEGER NOT NULL\n'
 ', folder_id TEXT, model_profile_id TEXT, model_profile_revision INTEGER)',
 'CREATE INDEX ix_frames_parent  ON frames(parent_id)',
 'CREATE INDEX ix_frames_project ON frames(project_id)',
 'CREATE TABLE projects (\n'
 '    project_id    TEXT PRIMARY KEY,\n'
 '    name          TEXT,\n'
 '    description   TEXT,\n'
 '    context       TEXT,               -- agent context prepended to prompts\n'
 '    folder_path   TEXT,               -- explicit read-only local source folder\n'
 '    is_example    INTEGER NOT NULL DEFAULT 0,\n'
 '    created_at    INTEGER NOT NULL,\n'
 '    updated_at    INTEGER NOT NULL\n'
 ')',
 'CREATE TABLE messages (\n'
 '    message_id    TEXT PRIMARY KEY,\n'
 '    root_frame_id TEXT NOT NULL,\n'
 '    branch_id     TEXT,\n'
 '    frame_id      TEXT,\n'
 '    seq           INTEGER NOT NULL,\n'
 "    role          TEXT NOT NULL,      -- 'user' | 'assistant'\n"
 '    content       TEXT,               -- plain text (may be markdown)\n'
 '    metadata      TEXT,               -- JSON blob (optional)\n'
 '    created_at    INTEGER NOT NULL\n'
 ')',
 'CREATE INDEX ix_msg_root ON messages(root_frame_id)',
 'CREATE TABLE execution_log (\n'
 '    producing_cell_id TEXT PRIMARY KEY,\n'
 '    frame_id      TEXT,\n'
 '    root_frame_id TEXT,\n'
 "    project_id    TEXT NOT NULL DEFAULT 'default',\n"
 '    cell_seq      INTEGER,\n'
 '    cell_index    INTEGER,\n'
 '    state_revision INTEGER,\n'
 '    kernel_id     TEXT,\n'
 '    language      TEXT,\n'
 '    status        TEXT,\n'
 '    origin        TEXT,\n'
 '    code          TEXT NOT NULL,\n'
 '    code_hash     TEXT NOT NULL,\n'
 "    visibility    TEXT NOT NULL DEFAULT 'scientific'\n"
 "                  CHECK (visibility IN ('scientific','scratch','recovery','system')),\n"
 '    pin           INTEGER NOT NULL DEFAULT 0 CHECK (pin IN (0,1)),\n'
 "    replay_policy TEXT NOT NULL DEFAULT 'conditional'\n"
 "                  CHECK (replay_policy IN ('safe','conditional','never')),\n"
 "    variable_reads TEXT NOT NULL DEFAULT '[]',\n"
 "    variable_writes TEXT NOT NULL DEFAULT '[]',\n"
 "    variable_deletes TEXT NOT NULL DEFAULT '[]',\n"
 '    mutation_uncertain INTEGER NOT NULL DEFAULT 0\n'
 '                  CHECK (mutation_uncertain IN (0,1)),\n'
 '    stdout        TEXT,\n'
 '    stderr        TEXT,\n'
 '    error         TEXT,\n'
 '    figures       TEXT,               -- JSON list of artifact filenames\n'
 '    files_read    TEXT,               -- JSON list of relative paths\n'
 '    files_written TEXT,               -- JSON list of relative paths\n'
 '    interrupted   INTEGER NOT NULL DEFAULT 0,\n'
 '    wall_s        REAL,\n'
 '    cpu_s         REAL,\n'
 '    peak_rss_kb   INTEGER,\n'
 '    created_at    INTEGER NOT NULL,\n'
 '    -- v28: the kernel generation that ran a directly-recorded Cell. Web\n'
 '    -- cells derive theirs from execution_attempts; delegated children have\n'
 '    -- no attempt row, so the log row itself may carry the binding. Last so\n'
 '    -- fresh and ALTER-upgraded databases agree on column order.\n'
 '    generation_id TEXT\n'
 ')',
 'CREATE INDEX ix_exec_frame ON execution_log(frame_id)',
 'CREATE INDEX ix_exec_root  ON execution_log(root_frame_id)',
 'CREATE TABLE artifacts (\n'
 '    artifact_id   TEXT PRIMARY KEY,\n'
 "    project_id    TEXT NOT NULL DEFAULT 'default',\n"
 '    root_frame_id TEXT,\n'
 '    filename      TEXT NOT NULL,\n'
 '    content_type  TEXT,\n'
 '    is_user_upload INTEGER NOT NULL DEFAULT 0,\n'
 '    priority      INTEGER NOT NULL DEFAULT 0,\n'
 '    latest_version_id TEXT,\n'
 '    created_at    INTEGER NOT NULL,\n'
 '    updated_at    INTEGER NOT NULL\n'
 ')',
 'CREATE TABLE artifact_versions (\n'
 '    version_id    TEXT PRIMARY KEY,\n'
 '    artifact_id   TEXT NOT NULL,\n'
 '    filename      TEXT,\n'
 '    content_type  TEXT,\n'
 '    size_bytes    INTEGER,\n'
 '    checksum      TEXT,\n'
 '    path          TEXT NOT NULL,\n'
 '    snapshot_path TEXT,\n'
 '    producing_cell_id TEXT,\n'
 '    frame_id      TEXT,\n'
 '    created_at    INTEGER NOT NULL,\n'
 '    -- Where the data came from, when a version was derived from retrieved\n'
 '    -- data rather than computed from nothing. JSON: the retrieval provenance\n'
 '    -- envelope (database, source, retrieved_at, request_url, query,\n'
 '    -- normalization_version, per-response hashes). This is a property of the\n'
 '    -- VERSION, not the artifact: rerunning the same analysis a month later\n'
 '    -- produces the same file from a different retrieval.\n'
 '    source        TEXT\n'
 ', env_snapshot_id TEXT)',
 'CREATE INDEX ix_ver_artifact ON artifact_versions(artifact_id)',
 'CREATE TABLE env_snapshots (\n'
 '    snapshot_id    TEXT PRIMARY KEY,\n'
 '    created_at     INTEGER NOT NULL,\n'
 '    kind           TEXT,              -- the RUNTIME: "python" | "r"\n'
 '    python_version TEXT,              -- NULL unless the kernel was this interpreter\n'
 '    implementation TEXT,\n'
 '    platform       TEXT,\n'
 '    package_count  INTEGER,\n'
 '    packages_json  TEXT,\n'
 '    remote_json    TEXT,              -- JSON list of remote-GPU job provenance\n'
 '    -- Which kernel this actually describes. Without these two, an R kernel and\n'
 '    -- a Python one in a conda env are indistinguishable rows, and the identity\n'
 '    -- of the environment is exactly what provenance is for.\n'
 '    interpreter    TEXT,\n'
 '    environment_name TEXT,\n'
 '    -- The generation that produced the artifact, and why a package list may be\n'
 '    -- absent (an R kernel has no Python distributions; a foreign interpreter\n'
 '    -- may refuse to be read). Absence with a reason beats a borrowed list.\n'
 '    generation_id  TEXT,\n'
 "    -- How far the generation above can be trusted. `verified` means the row's\n"
 '    -- own address includes it, so it cannot have been shared by a second\n'
 '    -- kernel; `legacy_unverified` means it was written before that was true --\n'
 '    -- the named generation did produce this environment, but it may not be the\n'
 '    -- only one that did. Kept and labelled rather than cleared: a missing\n'
 '    -- attribution is not more honest than a qualified one, it is just emptier.\n'
 '    generation_confidence TEXT,\n'
 '    packages_unavailable TEXT,\n'
 '    -- Whether this row was measured from a kernel generation or assumed from\n'
 '    -- the daemon. The fallback path has always set this and it was dropped at\n'
 '    -- the INSERT, so the one marker separating a measured environment from a\n'
 '    -- guessed one never reached the record a reader actually sees.\n'
 '    provenance     TEXT\n'
 ')',
 'CREATE TABLE compaction_archives (\n'
 '    archive_id    TEXT PRIMARY KEY,\n'
 '    frame_id      TEXT,\n'
 "    project_id    TEXT NOT NULL DEFAULT 'default',\n"
 '    branch_id     TEXT,\n'
 '    ledger_cursor TEXT,\n'
 '    recovery_pointer TEXT,\n'
 '    generation_id TEXT,\n'
 '    metadata      TEXT,\n'
 '    summary       TEXT,\n'
 '    handoff       TEXT,\n'
 '    compacted     TEXT,               -- JSON of the raw slice\n'
 '    n_messages    INTEGER,\n'
 '    context_before TEXT,\n'
 '    context_after TEXT,\n'
 '    artifact_refs TEXT,\n'
 '    created_at    INTEGER NOT NULL\n'
 ')',
 'CREATE TABLE agents (\n'
 '    name          TEXT PRIMARY KEY,   -- UPPER_SNAKE (2-32)\n'
 '    description   TEXT,\n'
 '    skill_names   TEXT,               -- JSON list or NULL (=unrestricted)\n'
 '    connectors    TEXT,               -- JSON list\n'
 '    unrestricted  INTEGER NOT NULL DEFAULT 1,\n'
 '    created_at    INTEGER NOT NULL,\n'
 '    updated_at    INTEGER NOT NULL\n'
 ', system_prompt TEXT, kind TEXT)',
 'CREATE TABLE custom_skills (\n'
 '    name          TEXT PRIMARY KEY,\n'
 '    origin        TEXT,\n'
 '    skill_md      TEXT,\n'
 '    created_at    INTEGER NOT NULL,\n'
 '    updated_at    INTEGER NOT NULL\n'
 ')',
 'CREATE TABLE capability_states (\n'
 '    kind            TEXT NOT NULL,\n'
 '    name            TEXT NOT NULL,\n'
 '    normalized_name TEXT NOT NULL,\n'
 '    scope           TEXT NOT NULL,       -- global | project | session\n'
 "    scope_id        TEXT NOT NULL DEFAULT '',\n"
 '    enabled         INTEGER NOT NULL,\n'
 '    metadata        TEXT,                -- JSON, non-secret manifest hints\n'
 '    created_at      INTEGER NOT NULL,\n'
 '    updated_at      INTEGER NOT NULL,\n'
 '    PRIMARY KEY(kind, normalized_name, scope, scope_id)\n'
 ')',
 'CREATE TABLE capability_events (\n'
 '    event_id        TEXT PRIMARY KEY,\n'
 '    kind            TEXT NOT NULL,\n'
 '    name            TEXT NOT NULL,\n'
 '    normalized_name TEXT NOT NULL,\n'
 '    scope           TEXT NOT NULL,\n'
 "    scope_id        TEXT NOT NULL DEFAULT '',\n"
 '    event           TEXT NOT NULL,       -- enabled | disabled | sidecar_loaded\n'
 '    enabled         INTEGER,\n'
 '    metadata        TEXT,\n'
 '    created_at      INTEGER NOT NULL\n'
 ')',
 'CREATE INDEX ix_capability_events_lookup\n'
 '    ON capability_events(kind, normalized_name, created_at)',
 'CREATE TABLE capability_manifests (\n'
 '    manifest_id TEXT PRIMARY KEY,\n'
 '    session_id  TEXT NOT NULL,\n'
 '    project_id  TEXT,\n'
 '    kind        TEXT NOT NULL,\n'
 '    entries     TEXT NOT NULL,            -- JSON snapshot, loaded=false initially\n'
 '    created_at  INTEGER NOT NULL\n'
 ')',
 'CREATE INDEX ix_capability_manifest_session\n'
 '    ON capability_manifests(session_id, kind, created_at)',
 'CREATE TABLE memories (\n'
 '    memory_id     TEXT PRIMARY KEY,\n'
 "    project_id    TEXT NOT NULL DEFAULT 'default',\n"
 '    block         TEXT,               -- memory block name\n'
 '    content       TEXT,\n'
 '    created_at    INTEGER NOT NULL,\n'
 '    updated_at    INTEGER,            -- last edit; NULL means never edited\n'
 '    root_frame_id TEXT                -- owning session root; NULL means project-wide\n'
 ')',
 'CREATE TABLE managed_endpoints (\n'
 '    name          TEXT PRIMARY KEY,\n'
 '    url           TEXT,\n'
 '    skill         TEXT,\n'
 '    port          INTEGER,\n'
 "    status        TEXT,               -- 'registered'|'starting'|'live'|'stopped'\n"
 '    credential    TEXT,\n'
 '    start_script  TEXT,\n'
 '    stop_script   TEXT,\n'
 '    live_route    TEXT,\n'
 '    created_at    INTEGER NOT NULL,\n'
 '    updated_at    INTEGER NOT NULL\n'
 ')',
 'CREATE TABLE notes (\n'
 '    note_id       TEXT PRIMARY KEY,\n'
 "    project_id    TEXT NOT NULL DEFAULT 'default',\n"
 '    title         TEXT,\n'
 '    body          TEXT,\n'
 '    created_at    INTEGER NOT NULL\n'
 ')',
 'CREATE TABLE lineage_edges (\n'
 '    edge_id           TEXT PRIMARY KEY,\n'
 '    input_version_id  TEXT NOT NULL,\n'
 '    output_version_id TEXT NOT NULL,\n'
 '    producing_cell_id TEXT,\n'
 '    frame_id          TEXT,\n'
 '    created_at        INTEGER NOT NULL\n'
 ')',
 'CREATE INDEX ix_edge_out ON lineage_edges(output_version_id)',
 'CREATE INDEX ix_edge_in  ON lineage_edges(input_version_id)',
 'CREATE TABLE host_call_log (\n'
 '    call_id       TEXT PRIMARY KEY,\n'
 '    frame_id      TEXT,\n'
 '    action_group_id TEXT,\n'
 '    action_id     TEXT,\n'
 '    permission_decision_id TEXT,\n'
 '    method        TEXT NOT NULL,\n'
 '    args_preview  TEXT,\n'
 '    result_preview TEXT,\n'
 '    result_digest TEXT,\n'
 '    side_effect_class TEXT,\n'
 '    resource_keys TEXT,\n'
 '    ok            INTEGER NOT NULL DEFAULT 1,\n'
 '    created_at    INTEGER NOT NULL\n'
 ')',
 'CREATE TABLE settings (\n'
 '    key           TEXT PRIMARY KEY,\n'
 '    value         TEXT,\n'
 '    updated_at    INTEGER NOT NULL\n'
 ')',
 'CREATE TABLE folders (\n'
 '    folder_id     TEXT PRIMARY KEY,\n'
 "    project_id    TEXT NOT NULL DEFAULT 'default',\n"
 '    name          TEXT NOT NULL,\n'
 '    created_at    INTEGER NOT NULL\n'
 ')',
 'CREATE TABLE connectors (\n'
 '    connector_id  TEXT PRIMARY KEY,   -- slug\n'
 '    name          TEXT NOT NULL,\n'
 '    description   TEXT,\n'
 '    command       TEXT NOT NULL,      -- JSON list argv OR a shell string\n'
 '    args          TEXT,               -- JSON list\n'
 '    env           TEXT,               -- JSON dict\n'
 '    enabled       INTEGER NOT NULL DEFAULT 1,\n'
 '    created_at    INTEGER NOT NULL,\n'
 '    updated_at    INTEGER NOT NULL\n'
 ')',
 'CREATE TABLE compute_jobs (\n'
 '    job_id          TEXT PRIMARY KEY,\n'
 '    -- Stable across a resubmit of the same logical work. Reconciliation looks\n'
 '    -- a job up by this before submitting, so a crash between "provider\n'
 '    -- accepted" and "we recorded it" cannot become a double-charge.\n'
 '    idempotency_key TEXT,\n'
 '    provider        TEXT NOT NULL,     -- "ssh:<alias>" | "byoc:<id>"\n'
 '    status          TEXT NOT NULL,     -- see compute/states.py; enforced on write\n'
 '    alias           TEXT,              -- ssh\n'
 '    workdir         TEXT,              -- ssh\n'
 '    pid             TEXT,              -- ssh\n'
 '    -- The remote process GROUP, read back from the host at submit rather than\n'
 '    -- assumed from `$!`. Cancellation signals this; a NULL means we never\n'
 '    -- confirmed one and must not guess (see migration 6).\n'
 '    pgid            TEXT,              -- ssh\n'
 '    sandbox_id      TEXT,              -- byoc\n'
 "    -- The provider's own acknowledgement of the submit. Evidence the job\n"
 '    -- exists remotely, independent of anything we chose to believe.\n'
 '    receipt         TEXT,\n'
 '    outputs         TEXT,              -- JSON: declared output globs\n'
 '    -- Exact Artifact versions staged into the remote job.  This is separate\n'
 '    -- from `outputs`: it survives daemon restart and is copied onto every\n'
 "    -- harvested version's provenance record.\n"
 '    input_versions  TEXT,              -- JSON: ordered version ids\n'
 '    -- Which session/workspace submitted this job. `_rehydrate` filters on it so\n'
 "    -- a restart does not hand one session's live jobs — and their harvested\n"
 '    -- outputs — to whichever session happens to build a manager first. NULL is\n'
 '    -- the CLI / global context (see migration 9).\n'
 '    owner_key       TEXT,\n'
 '    exit_code       INTEGER,\n'
 '    reason          TEXT,              -- free-text detail, provider-supplied\n'
 '    -- Coded cause, from compute/states.py. `failed` because outputs could not\n'
 '    -- be verified is a different fact from `failed` because the command\n'
 '    -- exited non-zero, and the status alone cannot carry that.\n'
 '    termination_reason TEXT,\n'
 '    -- What the harvest actually produced: JSON [{path,size,sha256}] and one\n'
 '    -- digest over the whole record. A job that declared `outputs` and\n'
 '    -- produced none of them used to report success; these are what make that\n'
 '    -- checkable, and the only way to see a transfer truncated at rc==0.\n'
 '    artifact_manifest TEXT,\n'
 '    integrity_sha256  TEXT,\n'
 '    created_at      INTEGER NOT NULL,\n'
 '    updated_at      INTEGER NOT NULL,\n'
 '    submitted_at    INTEGER,\n'
 '    terminal_at     INTEGER\n'
 ')',
 'CREATE INDEX ix_compute_jobs_status ON compute_jobs(status)',
 'CREATE TABLE compute_job_events (\n'
 '    job_id   TEXT NOT NULL,\n'
 '    seq      INTEGER NOT NULL,\n'
 '    kind     TEXT NOT NULL,\n'
 '    at       INTEGER NOT NULL,\n'
 '    payload  TEXT,                     -- JSON\n'
 '    PRIMARY KEY (job_id, seq)\n'
 ')',
 'CREATE TABLE frame_steps (\n'
 '    step_id       TEXT PRIMARY KEY,\n'
 '    frame_id      TEXT NOT NULL,\n'
 '    seq           INTEGER NOT NULL,\n'
 '    kind          TEXT NOT NULL,      -- '
 'search|plan|env|skill|bash|edit|write|read|files|artifact|delegate|mcp|fetch|code\n'
 '    title         TEXT,\n'
 '    summary       TEXT,               -- one-line result summary (shown as meta)\n'
 '    input         TEXT,               -- JSON\n'
 '    output        TEXT,               -- JSON\n'
 '    status        TEXT,               -- running|done|warning|error\n'
 '    created_at    INTEGER NOT NULL,\n'
 '    updated_at    INTEGER NOT NULL\n'
 ')',
 'CREATE INDEX idx_frame_steps_frame ON frame_steps(frame_id, seq)',
 'CREATE TABLE annotations (\n'
 '    annotation_id  TEXT PRIMARY KEY,\n'
 '    root_frame_id  TEXT NOT NULL,\n'
 '    artifact_id    TEXT NOT NULL,\n'
 '    artifact_name  TEXT,\n'
 '    rel_x          REAL NOT NULL,      -- 0..1 fraction of image width\n'
 '    rel_y          REAL NOT NULL,      -- 0..1 fraction of image height\n'
 '    -- The artifact VERSION the pin was taken against, and the sha256 of that\n'
 '    -- version\'s bytes. A pin means "this point on the picture I am looking at";\n'
 "    -- without these the send path resolved the artifact's latest version, so\n"
 '    -- re-plotting between the pin and the send silently sent a different image\n'
 '    -- under the old coordinates. NULL on rows created before this existed.\n'
 '    version_id     TEXT,\n'
 '    checksum       TEXT,\n'
 '    number         INTEGER NOT NULL,   -- pin ordinal within (frame,artifact)\n'
 '    body           TEXT NOT NULL,      -- the comment\n'
 '    -- Which in-flight request holds this pin. Admission is exactly-once: a\n'
 '    -- request claims `open` rows atomically into `reserved` under its own id,\n'
 '    -- and only what it claimed is quoted into the prompt. NULL whenever the\n'
 '    -- row is not held.\n'
 '    reservation_id TEXT,\n'
 "    status         TEXT NOT NULL DEFAULT 'open',   -- open|reserved|sent|resolved|dismissed\n"
 '    created_at     INTEGER NOT NULL,\n'
 '    updated_at     INTEGER NOT NULL,\n'
 '    -- Stage 9 workbench locators. Image pins stay on rel_x/rel_y; PDF/HTML\n'
 '    -- comments name a quote or element. NULL on rows created before this.\n'
 '    kind           TEXT,\n'
 '    locator        TEXT\n'
 ')',
 'CREATE TABLE annotation_admissions (\n'
 '    reservation_id TEXT PRIMARY KEY,\n'
 '    root_frame_id  TEXT NOT NULL,\n'
 '    annotation_ids TEXT NOT NULL,      -- JSON array, the exact claimed set\n'
 '    request_id     TEXT,\n'
 '    job_id         TEXT,\n'
 '    message_id     TEXT,\n'
 '    state          TEXT NOT NULL,      -- reserved|sent|pending|released\n'
 '    created_at     INTEGER NOT NULL,\n'
 '    updated_at     INTEGER NOT NULL\n'
 ')',
 'CREATE INDEX ix_admission_frame\n    ON annotation_admissions(root_frame_id)',
 'CREATE INDEX ix_admission_state\n    ON annotation_admissions(state)',
 'CREATE INDEX ix_annot_frame    ON annotations(root_frame_id)',
 'CREATE INDEX ix_annot_artifact ON annotations(artifact_id)',
 'CREATE TABLE plans (\n'
 '    plan_id       TEXT PRIMARY KEY,\n'
 '    frame_id      TEXT NOT NULL,\n'
 "    project_id    TEXT NOT NULL DEFAULT 'default',\n"
 '    title         TEXT,\n'
 '    rationale     TEXT,\n'
 "    confidence    TEXT,               -- 'high'|'medium'|'low' (or a 0..1 string)\n"
 '    steps         TEXT NOT NULL,      -- JSON [{id,title,detail,deliverables:[...]}]\n'
 "    status        TEXT NOT NULL DEFAULT 'draft',   -- see storage/plans.py PLAN_STATUSES\n"
 '    step_status   TEXT,               -- JSON {step_id: {status, note, updated_at}}\n'
 '    artifact_id   TEXT,               -- the plan_*.json artifact (so revises re-version it)\n'
 '    created_at    INTEGER NOT NULL,\n'
 '    updated_at    INTEGER NOT NULL\n'
 ')',
 'CREATE INDEX idx_plans_frame ON plans(frame_id, created_at)',
 'CREATE TABLE permission_rules (\n'
 '    rule_id       TEXT PRIMARY KEY,\n'
 '    scope         TEXT NOT NULL,               -- global | project | conversation\n'
 "    scope_id      TEXT NOT NULL DEFAULT '',    -- '' for global; project_id; root_frame_id\n"
 "    tool          TEXT NOT NULL,               -- host method name, or '*'\n"
 "    pattern       TEXT NOT NULL DEFAULT '*',   -- glob matched against the tool target\n"
 '    decision      TEXT NOT NULL,               -- allow | ask | deny\n'
 '    created_at    INTEGER NOT NULL,\n'
 '    updated_at    INTEGER NOT NULL\n'
 ')',
 'CREATE UNIQUE INDEX ux_perm ON permission_rules(scope, scope_id, tool, pattern)',
 'CREATE INDEX ix_perm_scope ON permission_rules(scope, scope_id)',
 'CREATE TABLE permission_requests (\n'
 '    decision_id    TEXT PRIMARY KEY,\n'
 '    root_frame_id  TEXT,\n'
 '    frame_id       TEXT,\n'
 '    project_id     TEXT,\n'
 '    action_group_id TEXT,\n'
 '    action_id      TEXT,\n'
 '    tool_call_id   TEXT,\n'
 '    tool           TEXT NOT NULL,\n'
 "    target         TEXT NOT NULL DEFAULT '',\n"
 '    side_effect_class TEXT,\n'
 '    resource_keys  TEXT,\n'
 '    payload        TEXT,\n'
 '    dangerous      INTEGER NOT NULL DEFAULT 0,\n'
 '    canonical_arguments_sha256 TEXT,\n'
 '    action_digest  TEXT,\n'
 "    state          TEXT NOT NULL DEFAULT 'pending',\n"
 '    scope          TEXT,\n'
 '    pattern        TEXT,\n'
 '    message        TEXT,\n'
 '    resolution_context TEXT,\n'
 '    continuation_required INTEGER NOT NULL DEFAULT 0,\n'
 '    continuation_expires_at INTEGER,\n'
 '    continuation_consumed_at INTEGER,\n'
 '    created_at     INTEGER NOT NULL,\n'
 '    expires_at     INTEGER,\n'
 '    resolved_at    INTEGER\n'
 ')',
 'CREATE INDEX ix_permission_request_root\n'
 '    ON permission_requests(root_frame_id, state, created_at)',
 'CREATE TABLE shares (\n'
 '    share_id       TEXT PRIMARY KEY,\n'
 '    root_frame_id  TEXT NOT NULL,\n'
 '    title          TEXT,\n'
 "    status         TEXT NOT NULL DEFAULT 'publishing'\n"
 "                   CHECK (status IN ('publishing','ready','failed','revoked')),\n"
 '    snapshot_id    TEXT,\n'
 '    pending_snapshot_id TEXT,\n'
 '    bundle_sha256  TEXT,\n'
 '    bundle_size    INTEGER,\n'
 '    projection_id  TEXT,\n'
 '    counts_json    TEXT,\n'
 '    created_at     INTEGER NOT NULL,\n'
 '    updated_at     INTEGER NOT NULL,\n'
 '    revoked_at     INTEGER,\n'
 '    expires_at     INTEGER\n'
 ')',
 'CREATE UNIQUE INDEX ux_shares_active_frame\n'
 "    ON shares(root_frame_id) WHERE status IN ('publishing','ready')",
 'CREATE INDEX ix_shares_root ON shares(root_frame_id)',
 'CREATE TABLE schema_migrations (\n'
 '  version    INTEGER PRIMARY KEY,\n'
 '  name       TEXT NOT NULL,\n'
 '  checksum   TEXT NOT NULL,\n'
 '  applied_at INTEGER NOT NULL\n'
 ')',
 'CREATE INDEX ix_msg_branch ON messages(root_frame_id,branch_id,seq)',
 "CREATE UNIQUE INDEX ix_compute_jobs_idem_owner ON compute_jobs(COALESCE(owner_key,''), "
 'idempotency_key) WHERE idempotency_key IS NOT NULL',
 'CREATE UNIQUE INDEX ux_annot_reservation_row ON annotations(reservation_id, annotation_id) WHERE '
 'reservation_id IS NOT NULL',
 'CREATE INDEX ix_annot_reservation ON annotations(reservation_id) WHERE reservation_id IS NOT '
 'NULL',
 'CREATE TABLE datapro_index_batches (\n'
 '        batch_id           TEXT PRIMARY KEY,\n'
 '        query              TEXT NOT NULL,\n'
 "        project_id         TEXT NOT NULL DEFAULT 'default',\n"
 '        root_frame_id      TEXT,\n'
 '        artifact_id        TEXT,\n'
 '        structured_content TEXT NOT NULL,\n'
 '        search_text        TEXT NOT NULL,\n'
 '        source_leaf_count  INTEGER NOT NULL,\n'
 '        indexed_leaf_count INTEGER NOT NULL,\n'
 '        source_digest      TEXT NOT NULL,\n'
 '        indexed_digest     TEXT NOT NULL,\n'
 '        entry_count        INTEGER NOT NULL,\n'
 '        created_at         INTEGER NOT NULL,\n'
 '        updated_at         INTEGER NOT NULL\n'
 '    )',
 'CREATE INDEX ix_datapro_batches_scope\n'
 '       ON datapro_index_batches(project_id, root_frame_id, created_at)',
 'CREATE INDEX ix_datapro_batches_artifact\n       ON datapro_index_batches(artifact_id)',
 'CREATE TABLE datapro_index_entries (\n'
 '        entry_id      TEXT PRIMARY KEY,\n'
 '        batch_id      TEXT NOT NULL,\n'
 '        json_pointer  TEXT NOT NULL,\n'
 '        content_json  TEXT NOT NULL,\n'
 '        context_json  TEXT,\n'
 '        search_text   TEXT NOT NULL,\n'
 '        created_at    INTEGER NOT NULL,\n'
 '        UNIQUE(batch_id, json_pointer),\n'
 '        FOREIGN KEY(batch_id) REFERENCES datapro_index_batches(batch_id)\n'
 '            ON DELETE CASCADE\n'
 '    )',
 'CREATE INDEX ix_datapro_entries_batch\n       ON datapro_index_entries(batch_id, json_pointer)',
 'CREATE TABLE users (\n'
 '    id            TEXT PRIMARY KEY,\n'
 '    username      TEXT UNIQUE NOT NULL,\n'
 '    display_name  TEXT,\n'
 "    role          TEXT NOT NULL CHECK (role IN ('admin','member','guest')),\n"
 '    password_hash BLOB NOT NULL,\n'
 '    password_salt BLOB NOT NULL,\n'
 '    iterations    INTEGER NOT NULL,\n'
 '    disabled      INTEGER NOT NULL DEFAULT 0,\n'
 '    created_at    INTEGER NOT NULL\n'
 ')',
 'CREATE TABLE auth_sessions (\n'
 '    token_hash   TEXT PRIMARY KEY,\n'
 '    user_id      TEXT NOT NULL,\n'
 '    created_at   INTEGER NOT NULL,\n'
 '    expires_at   INTEGER NOT NULL,\n'
 '    last_seen_at INTEGER\n'
 ')',
 'CREATE INDEX ix_auth_sessions_user ON auth_sessions(user_id)',
 'CREATE TABLE team_audit_log (\n'
 '    id           INTEGER PRIMARY KEY AUTOINCREMENT,\n'
 '    ts           INTEGER NOT NULL,\n'
 '    actor        TEXT NOT NULL,\n'
 '    delegated_by TEXT,\n'
 '    user_id      TEXT,\n'
 '    project_id   TEXT,\n'
 '    action       TEXT NOT NULL,\n'
 '    target       TEXT,\n'
 '    detail       TEXT\n'
 ')',
 'CREATE INDEX ix_team_audit_ts ON team_audit_log(ts)',
 'CREATE INDEX ix_team_audit_actor ON team_audit_log(actor)',
 'CREATE TABLE session_owners (\n'
 '    session_id TEXT PRIMARY KEY,\n'
 '    user_id    TEXT NOT NULL,\n'
 '    project_id TEXT,\n'
 "    visibility TEXT NOT NULL DEFAULT 'project'\n"
 "               CHECK (visibility IN ('project','private'))\n"
 ')',
 'CREATE INDEX ix_session_owners_user ON session_owners(user_id)',
 'CREATE TABLE project_members (\n'
 '    project_id TEXT NOT NULL,\n'
 '    user_id    TEXT NOT NULL,\n'
 "    role       TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('member','guest')),\n"
 '    UNIQUE (project_id, user_id)\n'
 ')',
 'CREATE INDEX ix_project_members_user ON project_members(user_id)',
 'CREATE TABLE invites (\n'
 '    token_hash TEXT PRIMARY KEY,\n'
 '    project_id TEXT NOT NULL,\n'
 '    created_by TEXT NOT NULL,\n'
 '    expires_at INTEGER NOT NULL,\n'
 '    used_at    INTEGER\n'
 ')',
 'CREATE TABLE usage_ledger (\n'
 '    id         INTEGER PRIMARY KEY AUTOINCREMENT,\n'
 '    ts         INTEGER NOT NULL,\n'
 '    user_id    TEXT NOT NULL,\n'
 '    project_id TEXT,\n'
 '    kind       TEXT NOT NULL,\n'
 '    amount     REAL NOT NULL,\n'
 '    ref        TEXT\n'
 ')',
 'CREATE INDEX ix_usage_user_kind_ts ON usage_ledger(user_id, kind, ts)',
 'CREATE INDEX ix_usage_project_kind_ts\n    ON usage_ledger(project_id, kind, ts)',
 'CREATE TABLE quotas (\n'
 "    scope        TEXT NOT NULL CHECK (scope IN ('user','project')),\n"
 '    scope_id     TEXT NOT NULL,\n'
 '    kind         TEXT NOT NULL,\n'
 '    limit_amount REAL NOT NULL,\n'
 "    window       TEXT NOT NULL CHECK (window IN ('day','week','month')),\n"
 '    UNIQUE (scope, scope_id, kind, window)\n'
 ')',
 'CREATE TABLE workloads (\n'
 '    id             TEXT PRIMARY KEY,\n'
 "    kind           TEXT NOT NULL CHECK (kind IN ('SESSION','BATCH')),\n"
 '    owner_user_id  TEXT NOT NULL,\n'
 '    project_id     TEXT,\n'
 "    backend        TEXT NOT NULL DEFAULT 'local',\n"
 '    spec_json      TEXT NOT NULL,\n'
 '    spec_revision  INTEGER NOT NULL DEFAULT 1,\n'
 '    desired_state  TEXT NOT NULL,\n'
 '    phase          TEXT NOT NULL,\n'
 '    execution_epoch INTEGER NOT NULL DEFAULT 0,\n'
 '    reason         TEXT,\n'
 '    created_at     INTEGER NOT NULL,\n'
 '    updated_at     INTEGER NOT NULL\n'
 ')',
 'CREATE INDEX ix_workloads_owner ON workloads(owner_user_id)',
 'CREATE INDEX ix_workloads_phase ON workloads(phase)',
 'CREATE TABLE allocations (\n'
 '    id               TEXT PRIMARY KEY,\n'
 '    workload_id      TEXT NOT NULL,\n'
 '    epoch            INTEGER NOT NULL,\n'
 '    phase            TEXT NOT NULL,\n'
 '    external_backend TEXT,\n'
 '    external_ns      TEXT,\n'
 '    external_id      TEXT,\n'
 '    submission_token TEXT UNIQUE NOT NULL,\n'
 '    reason           TEXT,\n'
 '    observed_json    TEXT,\n'
 '    created_at       INTEGER NOT NULL,\n'
 '    released_at      INTEGER,\n'
 '    UNIQUE (workload_id, epoch)\n'
 ')',
 'CREATE UNIQUE INDEX ux_active_allocation\n'
 '    ON allocations(workload_id) WHERE phase IN '
 "('SUBMITTING','PENDING','GRANTED','ACTIVE','RELEASING')",
 'CREATE INDEX ix_allocations_workload ON allocations(workload_id)',
 'CREATE TABLE leases (\n'
 '    workload_id    TEXT PRIMARY KEY,\n'
 '    created_at     INTEGER NOT NULL,\n'
 '    last_active_at INTEGER NOT NULL,\n'
 '    idle_ttl_s     INTEGER NOT NULL,\n'
 '    max_lifetime_s INTEGER NOT NULL,\n'
 '    released_at    INTEGER\n'
 ')',
 'CREATE INDEX ix_leases_live ON leases(released_at)',
 'CREATE TABLE session_workloads (\n'
 '    session_id  TEXT PRIMARY KEY,\n'
 '    workload_id TEXT NOT NULL UNIQUE,\n'
 '    created_at  INTEGER NOT NULL\n'
 ')',
 'CREATE TABLE user_llm_keys (\n'
 '    user_id    TEXT NOT NULL,\n'
 '    provider   TEXT NOT NULL,\n'
 '    secret_ref TEXT NOT NULL,\n'
 '    created_at INTEGER NOT NULL,\n'
 '    updated_at INTEGER NOT NULL,\n'
 '    PRIMARY KEY (user_id, provider)\n'
 ')',
 'CREATE TABLE artifact_capture_observations (\n'
 '    ordinal               INTEGER PRIMARY KEY AUTOINCREMENT,\n'
 '    observation_id        TEXT NOT NULL UNIQUE,\n'
 '    artifact_id           TEXT NOT NULL,\n'
 '    version_id            TEXT NOT NULL,\n'
 '    producing_cell_id     TEXT NOT NULL,\n'
 '    frame_id              TEXT,\n'
 '    capture_kind          TEXT NOT NULL CHECK (\n'
 '        capture_kind IN (\n'
 "            'version_created',\n"
 "            'same_cell_merge',\n"
 "            'head_checksum_reused'\n"
 '        )\n'
 '    ),\n'
 '    filename              TEXT NOT NULL,\n'
 '    content_type          TEXT,\n'
 '    size_bytes            INTEGER,\n'
 '    checksum              TEXT,\n'
 '    path                  TEXT NOT NULL,\n'
 '    snapshot_path         TEXT,\n'
 '    env_snapshot_id       TEXT,\n'
 '    source                TEXT,\n'
 "    input_version_ids_json TEXT NOT NULL DEFAULT '[]',\n"
 '    created_at            INTEGER NOT NULL,\n'
 '    updated_at            INTEGER NOT NULL,\n'
 '    FOREIGN KEY (artifact_id) REFERENCES artifacts(artifact_id)\n'
 '        ON DELETE CASCADE,\n'
 '    FOREIGN KEY (version_id) REFERENCES artifact_versions(version_id)\n'
 '        ON DELETE CASCADE\n'
 ')',
 'CREATE UNIQUE INDEX ux_artifact_capture_observation_producer\n'
 'ON artifact_capture_observations(\n'
 '    version_id,\n'
 '    producing_cell_id\n'
 ')',
 'CREATE INDEX ix_artifact_capture_observations_artifact\n'
 'ON artifact_capture_observations(artifact_id, ordinal)',
 'CREATE INDEX ix_artifact_capture_observations_version\n'
 'ON artifact_capture_observations(version_id, ordinal)',
 'CREATE TABLE completion_deliveries (\n'
 '    delivery_id      TEXT PRIMARY KEY,\n'
 '    idempotency_key  TEXT NOT NULL,\n'
 '    root_frame_id    TEXT NOT NULL,\n'
 '    branch_id        TEXT NOT NULL,\n'
 '    frame_id         TEXT,\n'
 '    message_id       TEXT NOT NULL UNIQUE,\n'
 '    manifest_json    TEXT NOT NULL,\n'
 '    manifest_sha256  TEXT NOT NULL,\n'
 '    content_sha256   TEXT NOT NULL,\n'
 '    status           TEXT NOT NULL\n'
 "                     CHECK (status IN ('committed','published')),\n"
 '    created_at       INTEGER NOT NULL,\n'
 '    published_at     INTEGER,\n'
 '    UNIQUE (root_frame_id, branch_id, idempotency_key),\n'
 '    FOREIGN KEY (message_id) REFERENCES messages(message_id) ON DELETE CASCADE\n'
 ')',
 'CREATE INDEX ix_completion_deliveries_pending\n'
 '    ON completion_deliveries(status, created_at, delivery_id)',
 'CREATE INDEX ix_completion_deliveries_session\n'
 '    ON completion_deliveries(root_frame_id, branch_id, created_at, delivery_id)',
 'CREATE TABLE completion_delivery_artifacts (\n'
 '    delivery_id      TEXT NOT NULL,\n'
 '    ordinal          INTEGER NOT NULL,\n'
 '    artifact_id      TEXT NOT NULL,\n'
 '    version_id       TEXT NOT NULL,\n'
 '    size_bytes       INTEGER NOT NULL,\n'
 '    sha256           TEXT NOT NULL,\n'
 '    PRIMARY KEY (delivery_id, ordinal),\n'
 '    UNIQUE (delivery_id, version_id),\n'
 '    FOREIGN KEY (delivery_id) REFERENCES completion_deliveries(delivery_id)\n'
 '        ON DELETE CASCADE,\n'
 '    FOREIGN KEY (artifact_id) REFERENCES artifacts(artifact_id)\n'
 '        ON DELETE RESTRICT,\n'
 '    FOREIGN KEY (version_id) REFERENCES artifact_versions(version_id)\n'
 '        ON DELETE RESTRICT\n'
 ')',
 'CREATE INDEX ix_completion_delivery_artifacts_version\n'
 '    ON completion_delivery_artifacts(version_id, delivery_id)',
 'CREATE INDEX ix_completion_delivery_artifacts_artifact\n'
 '    ON completion_delivery_artifacts(artifact_id, delivery_id)',
 'CREATE TABLE auto_mode_selections (\n'
 "    scope_kind TEXT NOT NULL CHECK(scope_kind IN ('frame','project')),\n"
 '    scope_id TEXT NOT NULL,\n'
 '    is_set INTEGER NOT NULL CHECK(is_set IN (0,1)),\n'
 "    preset TEXT CHECK(preset IS NULL OR preset IN ('off','autonomous')),\n"
 '    result_review_mode TEXT CHECK(result_review_mode IS NULL OR result_review_mode IN '
 "('off','review_only','auto_fix')),\n"
 '    approvals_reviewer TEXT CHECK(approvals_reviewer IS NULL OR approvals_reviewer IN '
 "('user','auto_review')),\n"
 '    budgets_json TEXT,\n'
 '    revision INTEGER NOT NULL CHECK(revision >= 1),\n'
 '    updated_at INTEGER NOT NULL,\n'
 '    PRIMARY KEY(scope_kind,scope_id)\n'
 ')',
 'CREATE TABLE auto_mode_runs (\n'
 '    run_id TEXT PRIMARY KEY,\n'
 '    idempotency_key TEXT NOT NULL,\n'
 '    root_frame_id TEXT NOT NULL,\n'
 '    branch_id TEXT NOT NULL,\n'
 '    turn_id TEXT NOT NULL,\n'
 '    execution_id TEXT NOT NULL,\n'
 "    mode TEXT NOT NULL CHECK(mode IN ('off','review_only','auto_fix')),\n"
 '    selection_json TEXT NOT NULL,\n'
 '    budgets_json TEXT NOT NULL,\n'
 '    request_sha256 TEXT NOT NULL,\n'
 '    owner_instance_id TEXT NOT NULL,\n'
 "    trust_state TEXT NOT NULL DEFAULT 'local' CHECK(trust_state IN "
 "('local','quarantined_import')),\n"
 '    status TEXT NOT NULL CHECK(status IN '
 "('running','candidate','reviewing','repairing','verified','completed_with_issues','review_unavailable','blocked_by_guardian','cancelled','failed','paused','unverified_import')),\n"
 '    state_revision INTEGER NOT NULL DEFAULT 1 CHECK(state_revision >= 1),\n'
 '    candidate_id TEXT,\n'
 '    candidate_snapshot_sha256 TEXT,\n'
 '    evidence_snapshot_sha256 TEXT,\n'
 '    artifact_set_sha256 TEXT,\n'
 "    candidate_artifact_ids_json TEXT NOT NULL DEFAULT '[]',\n"
 "    candidate_version_ids_json TEXT NOT NULL DEFAULT '[]',\n"
 '    terminal_reason TEXT,\n'
 '    stop_reason TEXT,\n'
 '    terminal_idempotency_key TEXT,\n'
 '    terminal_request_sha256 TEXT,\n'
 '    source_claimed_status TEXT,\n'
 '    source_terminal_reason TEXT,\n'
 '    abandoned_at INTEGER,\n'
 '    abandoned_by_checkpoint_id TEXT,\n'
 '    created_at INTEGER NOT NULL,\n'
 '    updated_at INTEGER NOT NULL,\n'
 '    finished_at INTEGER,\n'
 '    UNIQUE(root_frame_id,idempotency_key),\n'
 '    UNIQUE(root_frame_id,branch_id,turn_id,execution_id),\n'
 '    UNIQUE(run_id,root_frame_id,branch_id,turn_id,execution_id)\n'
 ')',
 'CREATE INDEX ix_auto_mode_runs_root\n'
 '    ON auto_mode_runs(root_frame_id,branch_id,created_at,run_id)',
 'CREATE UNIQUE INDEX ux_auto_mode_active_branch\n'
 '    ON auto_mode_runs(root_frame_id,branch_id)\n'
 "    WHERE trust_state='local' AND finished_at IS NULL AND abandoned_at IS NULL",
 'CREATE TABLE auto_mode_events (\n'
 '    event_id TEXT PRIMARY KEY,\n'
 '    root_frame_id TEXT NOT NULL,\n'
 '    event_cursor INTEGER NOT NULL CHECK(event_cursor >= 1),\n'
 '    run_id TEXT NOT NULL,\n'
 '    branch_id TEXT NOT NULL,\n'
 '    turn_id TEXT NOT NULL,\n'
 '    execution_id TEXT NOT NULL,\n'
 '    sequence INTEGER NOT NULL CHECK(sequence >= 1),\n'
 '    idempotency_key TEXT NOT NULL,\n'
 '    type TEXT NOT NULL CHECK(type IN '
 "('auto_run_started','candidate_ready','auto_audit_started','auto_audit_completed','repair_started','repair_completed','auto_run_terminal')),\n"
 '    request_sha256 TEXT NOT NULL,\n'
 '    payload_json TEXT NOT NULL,\n'
 '    payload_sha256 TEXT NOT NULL,\n'
 '    created_at INTEGER NOT NULL,\n'
 '    UNIQUE(root_frame_id,event_cursor),\n'
 '    UNIQUE(run_id,sequence),\n'
 '    UNIQUE(run_id,idempotency_key),\n'
 '    FOREIGN KEY(run_id,root_frame_id,branch_id,turn_id,execution_id)\n'
 '      REFERENCES auto_mode_runs(run_id,root_frame_id,branch_id,turn_id,execution_id)\n'
 '      ON DELETE CASCADE\n'
 ')',
 'CREATE INDEX ix_auto_mode_events_branch\n'
 '    ON auto_mode_events(root_frame_id,branch_id,event_cursor)',
 'CREATE UNIQUE INDEX ux_auto_mode_terminal\n'
 "    ON auto_mode_events(run_id) WHERE type='auto_run_terminal'",
 'CREATE TABLE review_runs (\n'
 '    review_run_id TEXT PRIMARY KEY,\n'
 '    audit_id TEXT NOT NULL UNIQUE,\n'
 '    run_id TEXT NOT NULL,\n'
 '    root_frame_id TEXT NOT NULL,\n'
 '    branch_id TEXT NOT NULL,\n'
 '    turn_id TEXT NOT NULL,\n'
 '    execution_id TEXT NOT NULL,\n'
 '    start_idempotency_key TEXT NOT NULL,\n'
 '    start_request_sha256 TEXT NOT NULL,\n'
 '    completion_idempotency_key TEXT,\n'
 '    completion_request_sha256 TEXT,\n'
 '    candidate_id TEXT NOT NULL,\n'
 '    candidate_snapshot_sha256 TEXT NOT NULL,\n'
 '    evidence_snapshot_json TEXT NOT NULL,\n'
 '    evidence_snapshot_sha256 TEXT NOT NULL,\n'
 '    round_index INTEGER NOT NULL CHECK(round_index >= 0),\n'
 '    attempt INTEGER NOT NULL CHECK(attempt >= 1),\n'
 '    reviewer_json TEXT NOT NULL,\n'
 '    audit_request_digest TEXT NOT NULL,\n'
 '    status TEXT NOT NULL CHECK(status IN '
 "('started','completed','unavailable','failed','unverified_import')),\n"
 '    verdict TEXT,\n'
 '    assessment_json TEXT,\n'
 '    assessment_envelope_json TEXT,\n'
 '    assessment_digest TEXT,\n'
 '    usage_json TEXT,\n'
 '    public_summary TEXT,\n'
 '    started_at INTEGER NOT NULL,\n'
 '    completed_at INTEGER,\n'
 '    UNIQUE(run_id,start_idempotency_key),\n'
 '    UNIQUE(run_id,completion_idempotency_key),\n'
 '    UNIQUE(review_run_id,run_id,root_frame_id,branch_id,turn_id,execution_id),\n'
 '    FOREIGN KEY(run_id,root_frame_id,branch_id,turn_id,execution_id)\n'
 '      REFERENCES auto_mode_runs(run_id,root_frame_id,branch_id,turn_id,execution_id)\n'
 '      ON DELETE CASCADE\n'
 ')',
 'CREATE INDEX ix_review_runs_run ON review_runs(run_id,started_at)',
 'CREATE TABLE review_findings (\n'
 '    finding_id TEXT PRIMARY KEY,\n'
 '    review_run_id TEXT NOT NULL,\n'
 '    run_id TEXT NOT NULL,\n'
 '    root_frame_id TEXT NOT NULL,\n'
 '    branch_id TEXT NOT NULL,\n'
 '    turn_id TEXT NOT NULL,\n'
 '    execution_id TEXT NOT NULL,\n'
 '    candidate_id TEXT NOT NULL,\n'
 '    finding_ordinal INTEGER NOT NULL CHECK(finding_ordinal >= 0),\n'
 '    fingerprint TEXT NOT NULL,\n'
 '    severity TEXT NOT NULL,\n'
 '    category TEXT NOT NULL,\n'
 '    claim TEXT NOT NULL,\n'
 '    evidence_refs_json TEXT NOT NULL,\n'
 '    artifact_ids_json TEXT NOT NULL,\n'
 '    version_ids_json TEXT NOT NULL,\n'
 '    cell_ids_json TEXT NOT NULL,\n'
 "    status TEXT NOT NULL DEFAULT 'open',\n"
 '    created_at INTEGER NOT NULL,\n'
 '    updated_at INTEGER NOT NULL,\n'
 '    UNIQUE(review_run_id,fingerprint),\n'
 '    UNIQUE(review_run_id,finding_ordinal),\n'
 '    FOREIGN KEY(review_run_id,run_id,root_frame_id,branch_id,turn_id,execution_id)\n'
 '      REFERENCES review_runs(review_run_id,run_id,root_frame_id,branch_id,turn_id,execution_id)\n'
 '      ON DELETE CASCADE\n'
 ')',
 'CREATE INDEX ix_review_findings_run ON review_findings(run_id,status)',
 'CREATE TABLE repair_runs (\n'
 '    repair_run_id TEXT PRIMARY KEY,\n'
 '    run_id TEXT NOT NULL,\n'
 '    root_frame_id TEXT NOT NULL,\n'
 '    branch_id TEXT NOT NULL,\n'
 '    turn_id TEXT NOT NULL,\n'
 '    execution_id TEXT NOT NULL,\n'
 '    start_idempotency_key TEXT NOT NULL,\n'
 '    start_request_sha256 TEXT NOT NULL,\n'
 '    completion_idempotency_key TEXT,\n'
 '    completion_request_sha256 TEXT,\n'
 '    finding_ids_json TEXT NOT NULL,\n'
 '    before_version_ids_json TEXT NOT NULL,\n'
 '    after_version_ids_json TEXT,\n'
 '    execution_group_ids_json TEXT,\n'
 '    verification_review_run_id TEXT,\n'
 '    checkpoint_id TEXT,\n'
 '    status TEXT NOT NULL CHECK(status IN '
 "('started','completed','failed','outcome_unknown','unverified_import')),\n"
 '    started_at INTEGER NOT NULL,\n'
 '    completed_at INTEGER,\n'
 '    UNIQUE(run_id,start_idempotency_key),\n'
 '    UNIQUE(run_id,completion_idempotency_key),\n'
 '    UNIQUE(repair_run_id,run_id,root_frame_id,branch_id,turn_id,execution_id),\n'
 '    FOREIGN KEY(run_id,root_frame_id,branch_id,turn_id,execution_id)\n'
 '      REFERENCES auto_mode_runs(run_id,root_frame_id,branch_id,turn_id,execution_id)\n'
 '      ON DELETE CASCADE\n'
 ')',
 'CREATE INDEX ix_repair_runs_run ON repair_runs(run_id,started_at)',
 'CREATE TABLE repair_execution_groups (\n'
 '    repair_run_id TEXT NOT NULL,\n'
 '    action_group_id TEXT NOT NULL,\n'
 '    binding_ordinal INTEGER NOT NULL CHECK(binding_ordinal >= 0),\n'
 '    action_group_kind TEXT NOT NULL CHECK(length(trim(action_group_kind)) > 0),\n'
 '    run_id TEXT NOT NULL,\n'
 '    root_frame_id TEXT NOT NULL,\n'
 '    branch_id TEXT NOT NULL,\n'
 '    turn_id TEXT NOT NULL,\n'
 '    execution_id TEXT NOT NULL,\n'
 '    idempotency_key TEXT NOT NULL,\n'
 '    request_sha256 TEXT NOT NULL,\n'
 '    bound_at INTEGER NOT NULL,\n'
 '    ledger_event_count INTEGER,\n'
 '    ledger_sha256 TEXT,\n'
 '    sealed_at INTEGER,\n'
 '    PRIMARY KEY(repair_run_id,action_group_id),\n'
 '    UNIQUE(action_group_id),\n'
 '    UNIQUE(repair_run_id,binding_ordinal),\n'
 '    UNIQUE(repair_run_id,idempotency_key),\n'
 '    FOREIGN KEY(repair_run_id,run_id,root_frame_id,branch_id,turn_id,execution_id)\n'
 '      REFERENCES repair_runs(repair_run_id,run_id,root_frame_id,branch_id,turn_id,execution_id)\n'
 '      ON DELETE CASCADE,\n'
 '    FOREIGN KEY(action_group_id) REFERENCES action_groups(group_id) ON DELETE RESTRICT\n'
 ')',
 'CREATE TABLE permission_review_assessments (\n'
 '    assessment_id TEXT PRIMARY KEY,\n'
 '    audit_id TEXT NOT NULL UNIQUE,\n'
 '    run_id TEXT NOT NULL,\n'
 '    root_frame_id TEXT NOT NULL,\n'
 '    branch_id TEXT NOT NULL,\n'
 '    turn_id TEXT NOT NULL,\n'
 '    execution_id TEXT NOT NULL,\n'
 '    decision_id TEXT NOT NULL,\n'
 '    action_digest TEXT NOT NULL,\n'
 '    policy_version TEXT NOT NULL,\n'
 '    start_idempotency_key TEXT NOT NULL,\n'
 '    start_request_sha256 TEXT NOT NULL,\n'
 '    completion_idempotency_key TEXT,\n'
 '    completion_request_sha256 TEXT,\n'
 '    audit_request_digest TEXT NOT NULL,\n'
 '    assessment_json TEXT,\n'
 '    assessment_envelope_json TEXT,\n'
 '    assessment_digest TEXT,\n'
 '    outcome TEXT,\n'
 '    risk TEXT,\n'
 '    public_summary TEXT,\n'
 '    status TEXT NOT NULL CHECK(status IN '
 "('started','completed','unavailable','failed','unverified_import')),\n"
 '    started_at INTEGER NOT NULL,\n'
 '    completed_at INTEGER,\n'
 '    UNIQUE(decision_id),\n'
 '    UNIQUE(run_id,start_idempotency_key),\n'
 '    UNIQUE(run_id,completion_idempotency_key),\n'
 '    UNIQUE(assessment_id,run_id,root_frame_id,branch_id,turn_id,execution_id),\n'
 '    FOREIGN KEY(run_id,root_frame_id,branch_id,turn_id,execution_id)\n'
 '      REFERENCES auto_mode_runs(run_id,root_frame_id,branch_id,turn_id,execution_id)\n'
 '      ON DELETE CASCADE\n'
 ')',
 'CREATE INDEX ix_permission_review_run\n    ON permission_review_assessments(run_id,started_at)',
 'CREATE TRIGGER trg_permission_action_immutable BEFORE UPDATE OF '
 'root_frame_id,frame_id,project_id,action_group_id,action_id,tool_call_id,tool,target,side_effect_class,resource_keys,payload,dangerous,canonical_arguments_sha256,action_digest,created_at,expires_at '
 "ON permission_requests BEGIN SELECT RAISE(ABORT,'permission action identity is immutable'); END",
 'CREATE TRIGGER trg_review_audit_id_global BEFORE INSERT ON review_runs WHEN EXISTS(SELECT 1 FROM '
 "permission_review_assessments WHERE audit_id=NEW.audit_id) BEGIN SELECT RAISE(ABORT,'duplicate "
 "global Auto Mode audit_id'); END",
 'CREATE TRIGGER trg_permission_audit_id_global BEFORE INSERT ON permission_review_assessments '
 'WHEN EXISTS(SELECT 1 FROM review_runs WHERE audit_id=NEW.audit_id) BEGIN SELECT '
 "RAISE(ABORT,'duplicate global Auto Mode audit_id'); END",
 'CREATE INDEX ix_repair_execution_run ON '
 'repair_execution_groups(run_id,repair_run_id,binding_ordinal)',
 'CREATE UNIQUE INDEX ux_repair_execution_ordinal ON '
 'repair_execution_groups(repair_run_id,binding_ordinal)',
 'CREATE TABLE auto_mode_budget_state (\n'
 '    run_id TEXT PRIMARY KEY,\n'
 '    root_run_id TEXT NOT NULL,\n'
 '    revision INTEGER NOT NULL CHECK(revision >= 1),\n'
 '    started_at INTEGER NOT NULL,\n'
 '    initial_turn_tokens INTEGER NOT NULL DEFAULT 0 CHECK(initial_turn_tokens >= 0),\n'
 '    computed_extra_token_limit INTEGER NOT NULL DEFAULT 0 CHECK(computed_extra_token_limit >= '
 '0),\n'
 '    review_rounds INTEGER NOT NULL DEFAULT 0 CHECK(review_rounds >= 0),\n'
 '    repair_rounds INTEGER NOT NULL DEFAULT 0 CHECK(repair_rounds >= 0),\n'
 '    repair_turns INTEGER NOT NULL DEFAULT 0 CHECK(repair_turns >= 0),\n'
 '    extra_cells INTEGER NOT NULL DEFAULT 0 CHECK(extra_cells >= 0),\n'
 '    same_action_streak INTEGER NOT NULL DEFAULT 0 CHECK(same_action_streak >= 0),\n'
 '    no_progress_turns INTEGER NOT NULL DEFAULT 0 CHECK(no_progress_turns >= 0),\n'
 '    last_action_sha256 TEXT,\n'
 '    last_delta_cursor TEXT\n'
 ')',
 'CREATE INDEX ix_auto_mode_budget_state_root\n    ON auto_mode_budget_state(root_run_id, run_id)',
 'CREATE TABLE auto_mode_budget_reservations (\n'
 '    admission_id TEXT PRIMARY KEY,\n'
 '    run_id TEXT NOT NULL,\n'
 '    root_run_id TEXT NOT NULL,\n'
 '    consumer TEXT NOT NULL,\n'
 '    action_group_id TEXT NOT NULL,\n'
 '    reserved_amount INTEGER NOT NULL CHECK(reserved_amount >= 0),\n'
 '    committed_amount INTEGER NOT NULL DEFAULT 0 CHECK(committed_amount >= 0),\n'
 '    state TEXT NOT NULL CHECK(state IN '
 "('reserved','committed','released','unknown','consumed')),\n"
 '    created_at INTEGER NOT NULL,\n'
 '    updated_at INTEGER NOT NULL,\n'
 '    UNIQUE(run_id,consumer,action_group_id)\n'
 ')',
 'CREATE INDEX ix_auto_mode_budget_reservations_root\n'
 '    ON auto_mode_budget_reservations(root_run_id, consumer, state)',
 'CREATE TABLE auto_mode_budget_events (\n'
 '    event_id TEXT PRIMARY KEY,\n'
 '    run_id TEXT NOT NULL,\n'
 '    root_run_id TEXT NOT NULL,\n'
 '    admission_id TEXT,\n'
 '    type TEXT NOT NULL CHECK(type IN '
 "('reserve','commit','release','unknown','reconcile','circuit_trip','delta','freeze')),\n"
 '    payload_json TEXT NOT NULL,\n'
 '    created_at INTEGER NOT NULL\n'
 ')',
 'CREATE INDEX ix_auto_mode_budget_events_run\n'
 '    ON auto_mode_budget_events(run_id, created_at, event_id)',
 'CREATE TABLE delegation_sessions (\n'
 '    root_frame_id TEXT PRIMARY KEY,\n'
 '    budget_limit INTEGER NOT NULL CHECK (budget_limit > 0),\n'
 '    spawned INTEGER NOT NULL DEFAULT 0 CHECK (spawned >= 0),\n'
 '    active INTEGER NOT NULL DEFAULT 0 CHECK (active >= 0),\n'
 '    child_sequence INTEGER NOT NULL DEFAULT 0 CHECK (child_sequence >= 0),\n'
 '    owner_instance_id TEXT NOT NULL,\n'
 '    runner_instance_id TEXT NOT NULL,\n'
 '    created_at INTEGER NOT NULL,\n'
 '    updated_at INTEGER NOT NULL\n'
 ')',
 'CREATE TABLE delegation_children (\n'
 '    root_frame_id TEXT NOT NULL,\n'
 '    child_id TEXT NOT NULL,\n'
 '    parent_child_id TEXT,\n'
 '    parent_frame_id TEXT,\n'
 '    frame_id TEXT,\n'
 '    name TEXT,\n'
 '    depth INTEGER NOT NULL CHECK (depth >= 0),\n'
 '    status TEXT NOT NULL CHECK (\n'
 "        status IN ('pending','running','done','failed','stopped')\n"
 '    ),\n'
 '    owner_instance_id TEXT NOT NULL,\n'
 '    runner_instance_id TEXT NOT NULL,\n'
 "    overrides_json TEXT NOT NULL DEFAULT '{}',\n"
 '    result_json TEXT,\n'
 '    error TEXT,\n'
 '    stop_reason TEXT,\n'
 '    task_status TEXT,\n'
 '    turn_boundary INTEGER NOT NULL DEFAULT 0 CHECK (turn_boundary >= 0),\n'
 '    max_turns INTEGER,\n'
 '    last_progress_at REAL,\n'
 '    created_at REAL NOT NULL,\n'
 '    started_at REAL,\n'
 '    finished_at REAL,\n'
 '    PRIMARY KEY(root_frame_id, child_id)\n'
 ')',
 'CREATE INDEX ix_delegation_children_root\n'
 '    ON delegation_children(root_frame_id, created_at, child_id)',
 'CREATE INDEX ix_delegation_children_live\n'
 '    ON delegation_children(root_frame_id, status, runner_instance_id)',
 'CREATE TABLE delegation_steering (\n'
 '    root_frame_id TEXT NOT NULL,\n'
 '    message_id TEXT NOT NULL,\n'
 '    child_id TEXT NOT NULL,\n'
 '    status TEXT NOT NULL CHECK (\n'
 "        status IN ('queued','delivered','discarded')\n"
 '    ),\n'
 "    text_preview TEXT NOT NULL DEFAULT '',\n"
 '    queued_at REAL NOT NULL,\n'
 '    delivered_at REAL,\n'
 '    boundary INTEGER,\n'
 '    owner_instance_id TEXT NOT NULL,\n'
 '    runner_instance_id TEXT NOT NULL,\n'
 '    PRIMARY KEY(root_frame_id, message_id)\n'
 ')',
 'CREATE INDEX ix_delegation_steering_child\n'
 '    ON delegation_steering(root_frame_id, child_id, queued_at, message_id)',
 'CREATE TABLE delegation_requests (\n'
 '    request_id TEXT PRIMARY KEY,\n'
 '    root_frame_id TEXT NOT NULL,\n'
 '    parent_action_group_id TEXT NOT NULL,\n'
 '    native_call_id TEXT NOT NULL,\n'
 '    request_sha256 TEXT NOT NULL,\n'
 '    child_id TEXT NOT NULL,\n'
 '    created_at INTEGER NOT NULL,\n'
 "    payload_json TEXT NOT NULL DEFAULT '{}',\n"
 '    UNIQUE(root_frame_id, parent_action_group_id, native_call_id)\n'
 ')',
 'CREATE INDEX ix_delegation_requests_child\n    ON delegation_requests(root_frame_id, child_id)',
 'CREATE TABLE delegation_attempts (\n'
 '    attempt_id TEXT PRIMARY KEY,\n'
 '    request_id TEXT NOT NULL,\n'
 '    attempt_no INTEGER NOT NULL CHECK (attempt_no > 0),\n'
 '    previous_attempt_id TEXT,\n'
 '    child_id TEXT NOT NULL,\n'
 '    state TEXT NOT NULL CHECK (\n'
 "        state IN ('pending','running','done','failed','stopped')\n"
 '    ),\n'
 '    created_at INTEGER NOT NULL,\n'
 '    updated_at INTEGER NOT NULL,\n'
 '    artifact_refs_json TEXT,\n'
 '    UNIQUE(request_id, attempt_no)\n'
 ')',
 'CREATE INDEX ix_delegation_attempts_request\n    ON delegation_attempts(request_id, attempt_no)',
 'CREATE INDEX ix_delegation_attempts_child\n    ON delegation_attempts(child_id)',
 'CREATE TABLE model_capability_receipts (\n'
 '    receipt_id TEXT PRIMARY KEY,\n'
 '    profile_id TEXT NOT NULL,\n'
 '    revision INTEGER NOT NULL,\n'
 '    endpoint_sha256 TEXT NOT NULL,\n'
 '    model TEXT NOT NULL,\n'
 '    wire TEXT NOT NULL,\n'
 '    probe_version INTEGER NOT NULL,\n'
 '    reachable INTEGER NOT NULL CHECK(reachable IN (0, 1)),\n'
 "    native_tool_call TEXT NOT NULL CHECK(native_tool_call IN ('true','false','unknown')),\n"
 "    streaming TEXT NOT NULL CHECK(streaming IN ('true','false','unknown')),\n"
 '    context_window_tokens INTEGER,\n'
 '    max_output_tokens INTEGER,\n'
 '    observed_at INTEGER NOT NULL,\n'
 '    receipt_sha256 TEXT NOT NULL,\n'
 '    UNIQUE(profile_id, revision, endpoint_sha256, model, wire, probe_version)\n'
 ')',
 'CREATE INDEX ix_mcr_profile\n    ON model_capability_receipts(profile_id, revision)',
 'CREATE INDEX ix_artifacts_project_created ON artifacts(project_id, created_at DESC, artifact_id '
 'DESC)',
 'CREATE TABLE background_exec_receipts (\n'
 '    exec_id TEXT PRIMARY KEY,\n'
 '    root_frame_id TEXT NOT NULL,\n'
 '    frame_id TEXT,\n'
 '    owner_user_id TEXT,\n'
 '    daemon_instance TEXT NOT NULL,\n'
 '    origin TEXT,\n'
 '    code_sha256 TEXT NOT NULL,\n'
 '    code_chars INTEGER NOT NULL,\n'
 '    env_generation TEXT,\n'
 '    status TEXT NOT NULL CHECK(status IN (\n'
 "        'launching','running','done','failed','interrupted',\n"
 "        'launch_failed','outcome_unknown'\n"
 '    )),\n'
 '    error TEXT,\n'
 '    interrupted INTEGER NOT NULL DEFAULT 0,\n'
 "    output TEXT NOT NULL DEFAULT '',\n"
 '    output_bytes INTEGER NOT NULL DEFAULT 0,\n'
 '    output_truncated INTEGER NOT NULL DEFAULT 0,\n'
 '    created_at INTEGER NOT NULL,\n'
 '    updated_at INTEGER NOT NULL,\n'
 '    started_at INTEGER,\n'
 '    ended_at INTEGER\n'
 ')',
 'CREATE INDEX ix_background_exec_root\n    ON background_exec_receipts(root_frame_id, created_at)',
 'CREATE INDEX ix_background_exec_status\n    ON background_exec_receipts(status, ended_at)',
 'CREATE TABLE dataset_verification_receipts (\n'
 '            version_id TEXT PRIMARY KEY,\n'
 '            source_sha256 TEXT NOT NULL,\n'
 '            checksum TEXT NOT NULL,\n'
 '            size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),\n'
 '            snapshot_path TEXT NOT NULL,\n'
 '            root_frame_id TEXT,\n'
 '            project_id TEXT NOT NULL,\n'
 '            verified_at INTEGER NOT NULL,\n'
 '            FOREIGN KEY(version_id) REFERENCES artifact_versions(version_id)\n'
 '                ON DELETE CASCADE\n'
 '        )',
 'CREATE INDEX ix_artifacts_root ON artifacts(root_frame_id, filename, created_at)',
 'CREATE INDEX ix_ver_frame ON artifact_versions(frame_id)',
 'CREATE INDEX ix_frames_root ON frames(root_frame_id)',
 'CREATE INDEX ix_host_calls_frame ON host_call_log(frame_id, created_at)',
 'CREATE INDEX ix_memories_project_frame ON memories(project_id, root_frame_id)',
 'CREATE INDEX ix_compute_jobs_owner_created ON compute_jobs(owner_key, created_at DESC, job_id '
 'DESC)',
 'CREATE INDEX ix_exec_root_order ON execution_log(root_frame_id, COALESCE(state_revision, '
 'cell_index), created_at, producing_cell_id)',
 'CREATE INDEX ix_frames_parent_created ON frames(parent_id, created_at DESC, frame_id DESC)',
 'CREATE INDEX ix_artifacts_root_created ON artifacts(root_frame_id, created_at DESC)',
 'CREATE TABLE action_groups (\n'
 '    group_id           TEXT PRIMARY KEY,\n'
 '    root_frame_id      TEXT NOT NULL,\n'
 '    branch_id          TEXT NOT NULL,\n'
 '    turn_id            TEXT NOT NULL,\n'
 '    ordinal            INTEGER NOT NULL CHECK (ordinal >= 0),\n'
 '    kind               TEXT NOT NULL,\n'
 '    provider           TEXT,\n'
 '    model              TEXT,\n'
 '    wire_state         TEXT,\n'
 '    assistant_content  TEXT,\n'
 '    assistant_message  TEXT,\n'
 '    usage              TEXT,\n'
 '    cost_usd           REAL,\n'
 '    created_at         INTEGER NOT NULL\n'
 ')',
 'CREATE UNIQUE INDEX ux_action_group_ordinal\n'
 '    ON action_groups(root_frame_id, branch_id, ordinal)',
 'CREATE INDEX ix_action_group_turn\n'
 '    ON action_groups(root_frame_id, branch_id, turn_id, ordinal)',
 'CREATE TABLE action_events (\n'
 '    event_id             TEXT PRIMARY KEY,\n'
 '    group_id             TEXT NOT NULL,\n'
 '    sequence             INTEGER NOT NULL CHECK (sequence >= 0),\n'
 '    type                 TEXT NOT NULL,\n'
 '    action_id            TEXT,\n'
 '    tool_call_id         TEXT,\n'
 '    wire_id              TEXT,\n'
 '    canonical_arguments  TEXT,\n'
 '    raw_arguments        TEXT,\n'
 '    result               TEXT,\n'
 '    side_effect_class    TEXT,\n'
 '    resource_keys        TEXT,\n'
 '    created_at           INTEGER NOT NULL\n'
 ')',
 'CREATE UNIQUE INDEX ux_action_event_sequence\n    ON action_events(group_id, sequence)',
 'CREATE INDEX ix_action_event_action\n    ON action_events(action_id, created_at)',
 'CREATE INDEX ix_action_event_tool_call\n    ON action_events(tool_call_id, created_at)',
 'CREATE TABLE execution_attempts (\n'
 '    attempt_id             TEXT PRIMARY KEY,\n'
 '    group_id               TEXT NOT NULL,\n'
 '    producing_cell_id      TEXT NOT NULL,\n'
 '    attempt_ordinal        INTEGER NOT NULL CHECK (attempt_ordinal >= 0),\n'
 '    state_revision         INTEGER CHECK (state_revision >= 1),\n'
 '    generation_id          TEXT,\n'
 '    owner_instance_id      TEXT,\n'
 '    allocated_at           INTEGER NOT NULL,\n'
 '    started_at             INTEGER,\n'
 '    response_at            INTEGER,\n'
 '    capture_at             INTEGER,\n'
 '    finished_at            INTEGER,\n'
 '    terminal_state         TEXT,\n'
 '    error                  TEXT,\n'
 '    replayed_from_cell_id  TEXT\n'
 ')',
 'CREATE UNIQUE INDEX ux_execution_attempt_ordinal\n'
 '    ON execution_attempts(producing_cell_id, attempt_ordinal)',
 'CREATE INDEX ix_execution_attempt_group\n    ON execution_attempts(group_id, attempt_ordinal)',
 'CREATE TRIGGER trg_repair_ledger_sealed BEFORE INSERT ON action_events WHEN EXISTS(SELECT 1 FROM '
 'repair_execution_groups WHERE action_group_id=NEW.group_id AND sealed_at IS NOT NULL) BEGIN '
 "SELECT RAISE(ABORT,'repair action ledger is sealed'); END",
 'CREATE TRIGGER trg_repair_event_update_sealed BEFORE UPDATE ON action_events WHEN EXISTS(SELECT '
 '1 FROM repair_execution_groups WHERE action_group_id=OLD.group_id AND sealed_at IS NOT NULL) OR '
 'EXISTS(SELECT 1 FROM repair_execution_groups WHERE action_group_id=NEW.group_id AND sealed_at IS '
 "NOT NULL) BEGIN SELECT RAISE(ABORT,'repair action ledger is sealed'); END",
 'CREATE TRIGGER trg_repair_event_delete_sealed BEFORE DELETE ON action_events WHEN EXISTS(SELECT '
 '1 FROM repair_execution_groups WHERE action_group_id=OLD.group_id AND sealed_at IS NOT NULL) '
 "BEGIN SELECT RAISE(ABORT,'repair action ledger is sealed'); END",
 'CREATE TRIGGER trg_repair_attempt_insert_sealed BEFORE INSERT ON execution_attempts WHEN '
 'EXISTS(SELECT 1 FROM repair_execution_groups WHERE action_group_id=NEW.group_id AND sealed_at IS '
 "NOT NULL) BEGIN SELECT RAISE(ABORT,'repair action ledger is sealed'); END",
 'CREATE TRIGGER trg_repair_attempt_update_sealed BEFORE UPDATE ON execution_attempts WHEN '
 'EXISTS(SELECT 1 FROM repair_execution_groups WHERE action_group_id=OLD.group_id AND sealed_at IS '
 'NOT NULL) OR EXISTS(SELECT 1 FROM repair_execution_groups WHERE action_group_id=NEW.group_id AND '
 "sealed_at IS NOT NULL) BEGIN SELECT RAISE(ABORT,'repair action ledger is sealed'); END",
 'CREATE TRIGGER trg_repair_attempt_delete_sealed BEFORE DELETE ON execution_attempts WHEN '
 'EXISTS(SELECT 1 FROM repair_execution_groups WHERE action_group_id=OLD.group_id AND sealed_at IS '
 "NOT NULL) BEGIN SELECT RAISE(ABORT,'repair action ledger is sealed'); END",
 'CREATE TABLE kernel_generations (\n'
 '    generation_id               TEXT PRIMARY KEY,\n'
 '    root_frame_id               TEXT NOT NULL,\n'
 '    branch_id                   TEXT NOT NULL,\n'
 '    language                    TEXT NOT NULL,\n'
 '    ordinal                     INTEGER NOT NULL CHECK (ordinal >= 0),\n'
 '    parent_generation_id        TEXT,\n'
 '    environment_manifest_id     TEXT,\n'
 '    bootstrap_manifest_id       TEXT,\n'
 '    environment_json            TEXT,\n'
 '    bootstrap_json              TEXT,\n'
 '    worker_pid                  INTEGER,\n'
 '    owner_instance_id           TEXT,\n'
 '    state                       TEXT NOT NULL,\n'
 '    started_at                  INTEGER NOT NULL,\n'
 '    last_activity_at            INTEGER NOT NULL,\n'
 '    ended_at                    INTEGER,\n'
 '    ended_reason                TEXT,\n'
 '    recovered_from_generation_id TEXT\n'
 ')',
 'CREATE UNIQUE INDEX ux_kernel_generation_ordinal\n'
 '    ON kernel_generations(root_frame_id, branch_id, language, ordinal)',
 'CREATE INDEX ix_kernel_generation_root\n'
 '    ON kernel_generations(root_frame_id, language, ordinal)',
 'CREATE INDEX ix_kernel_generation_live\n'
 '    ON kernel_generations(state, ended_at, owner_instance_id)',
 'CREATE TABLE checkpoint_state_snapshots (\n'
 '    checkpoint_id          TEXT PRIMARY KEY,\n'
 '    root_frame_id          TEXT NOT NULL,\n'
 '    branch_id              TEXT NOT NULL,\n'
 '    project_id             TEXT NOT NULL,\n'
 '    schema_version         INTEGER NOT NULL,\n'
 '    state_json             TEXT NOT NULL,\n'
 '    state_sha256           TEXT NOT NULL,\n'
 '    source_checkpoint_id   TEXT,\n'
 "    trust_state            TEXT NOT NULL DEFAULT 'local',\n"
 '    import_source_sha256   TEXT,\n'
 '    created_at             INTEGER NOT NULL\n'
 ')',
 'CREATE INDEX ix_checkpoint_state_root\n'
 '    ON checkpoint_state_snapshots(root_frame_id, branch_id, created_at)',
 'CREATE TABLE session_branches (\n'
 '    branch_id             TEXT PRIMARY KEY,\n'
 '    root_frame_id         TEXT NOT NULL,\n'
 '    parent_branch_id      TEXT,\n'
 '    base_checkpoint_id    TEXT,\n'
 '    head_checkpoint_id    TEXT,\n'
 '    name                  TEXT,\n'
 '    created_at            INTEGER NOT NULL,\n'
 '    updated_at            INTEGER NOT NULL\n'
 ')',
 'CREATE INDEX ix_session_branch_root\n    ON session_branches(root_frame_id, created_at)',
 'CREATE TABLE session_checkpoints (\n'
 '    checkpoint_id         TEXT PRIMARY KEY,\n'
 '    root_frame_id         TEXT NOT NULL,\n'
 '    branch_id             TEXT NOT NULL,\n'
 '    parent_checkpoint_id  TEXT,\n'
 '    source_kind           TEXT,\n'
 '    source_id             TEXT,\n'
 '    internal              INTEGER NOT NULL DEFAULT 0,\n'
 '    reason                TEXT NOT NULL,\n'
 '    action_cursor         INTEGER,\n'
 '    message_cursor        INTEGER,\n'
 '    cell_cursor           INTEGER,\n'
 '    auto_event_cursor     INTEGER NOT NULL DEFAULT 0,\n'
 '    workspace_tree_id     TEXT,\n'
 '    artifact_versions     TEXT NOT NULL,\n'
 '    environment_pins      TEXT NOT NULL,\n'
 '    generation_refs       TEXT NOT NULL,\n'
 '    capability_state      TEXT NOT NULL,\n'
 '    permission_state      TEXT NOT NULL,\n'
 '    recovery_recipe       TEXT NOT NULL,\n'
 '    metadata              TEXT NOT NULL,\n'
 '    created_at            INTEGER NOT NULL\n'
 ')',
 'CREATE INDEX ix_session_checkpoint_branch\n'
 '    ON session_checkpoints(root_frame_id, branch_id, created_at)',
 'CREATE TABLE snapshot_operations (\n'
 '    operation_id          TEXT PRIMARY KEY,\n'
 '    root_frame_id         TEXT NOT NULL,\n'
 '    branch_id             TEXT NOT NULL,\n'
 '    kind                  TEXT NOT NULL,\n'
 '    source_checkpoint_id  TEXT,\n'
 '    target_checkpoint_id  TEXT,\n'
 '    status                TEXT NOT NULL,\n'
 '    preview               TEXT NOT NULL,\n'
 '    error                 TEXT,\n'
 '    created_at            INTEGER NOT NULL,\n'
 '    finished_at           INTEGER\n'
 ')',
 'CREATE INDEX ix_snapshot_operation_branch\n'
 '    ON snapshot_operations(root_frame_id, branch_id, created_at)',
 'CREATE TABLE session_recipe_parts (\n'
 '    part_id               INTEGER PRIMARY KEY AUTOINCREMENT,\n'
 '    root_frame_id         TEXT NOT NULL,\n'
 '    digest                BLOB NOT NULL,\n'
 '    body                  TEXT NOT NULL,\n'
 '    UNIQUE(root_frame_id, digest)\n'
 ')',
 'CREATE UNIQUE INDEX ux_session_checkpoint_source ON '
 'session_checkpoints(root_frame_id,source_kind,source_id) WHERE source_kind IS NOT NULL AND '
 'source_id IS NOT NULL',
 'CREATE TABLE session_branch_selection (\n'
 '    root_frame_id       TEXT PRIMARY KEY,\n'
 '    current_branch_id   TEXT NOT NULL,\n'
 '    updated_at          INTEGER NOT NULL\n'
 ')',
 'CREATE INDEX ix_session_branch_selection_branch\n'
 '    ON session_branch_selection(current_branch_id)',
 'CREATE TABLE recovery_journal (\n'
 '    entry_id              TEXT PRIMARY KEY,\n'
 '    recovery_id           TEXT NOT NULL,\n'
 '    root_frame_id         TEXT NOT NULL,\n'
 '    branch_id             TEXT NOT NULL,\n'
 '    sequence              INTEGER NOT NULL CHECK (sequence >= 0),\n'
 '    source_generation_id  TEXT,\n'
 '    candidate_generation_id TEXT,\n'
 '    phase                 TEXT NOT NULL,\n'
 '    status                TEXT NOT NULL,\n'
 '    detail                TEXT NOT NULL,\n'
 '    created_at            INTEGER NOT NULL\n'
 ')',
 'CREATE UNIQUE INDEX ux_recovery_journal_sequence\n    ON recovery_journal(recovery_id, sequence)',
 'CREATE INDEX ix_recovery_journal_session\n'
 '    ON recovery_journal(root_frame_id, branch_id, created_at)',
 'CREATE TABLE skill_blobs (\n'
 '    sha256       TEXT PRIMARY KEY,\n'
 '    size_bytes   INTEGER NOT NULL,\n'
 '    content      BLOB NOT NULL,\n'
 '    created_at   INTEGER NOT NULL\n'
 ')',
 'CREATE TABLE skill_versions (\n'
 '    version_id       TEXT PRIMARY KEY,\n'
 '    manifest_sha256  TEXT NOT NULL UNIQUE,\n'
 '    name             TEXT NOT NULL,\n'
 '    normalized_name  TEXT NOT NULL,\n'
 '    slug             TEXT NOT NULL,\n'
 '    origin           TEXT NOT NULL,\n'
 '    document_sha256  TEXT NOT NULL,\n'
 '    sidecar_sha256   TEXT,\n'
 '    manifest         TEXT NOT NULL,\n'
 '    created_at       INTEGER NOT NULL\n'
 ')',
 'CREATE INDEX ix_skill_versions_name\n    ON skill_versions(normalized_name, created_at)',
 'CREATE TABLE skill_version_files (\n'
 '    version_id   TEXT NOT NULL,\n'
 '    path         TEXT NOT NULL,\n'
 '    blob_sha256  TEXT NOT NULL,\n'
 '    size_bytes   INTEGER NOT NULL,\n'
 '    PRIMARY KEY(version_id, path),\n'
 '    FOREIGN KEY(version_id) REFERENCES skill_versions(version_id),\n'
 '    FOREIGN KEY(blob_sha256) REFERENCES skill_blobs(sha256)\n'
 ')',
 'CREATE TABLE skill_installations (\n'
 '    installation_id       TEXT PRIMARY KEY,\n'
 '    scope                 TEXT NOT NULL,\n'
 "    scope_id              TEXT NOT NULL DEFAULT '',\n"
 '    name                  TEXT NOT NULL,\n'
 '    normalized_name       TEXT NOT NULL,\n'
 '    slug                  TEXT NOT NULL,\n'
 '    active_version_id     TEXT,\n'
 '    created_at            INTEGER NOT NULL,\n'
 '    updated_at            INTEGER NOT NULL,\n'
 '    UNIQUE(scope, scope_id, normalized_name),\n'
 '    FOREIGN KEY(active_version_id) REFERENCES skill_versions(version_id)\n'
 ')',
 'CREATE INDEX ix_skill_installations_active\n'
 '    ON skill_installations(scope, scope_id, active_version_id)',
 'CREATE UNIQUE INDEX ux_skill_installations_active_slug\n'
 '    ON skill_installations(scope, scope_id, slug)\n'
 '    WHERE active_version_id IS NOT NULL',
 'CREATE TABLE skill_installation_events (\n'
 '    event_id          TEXT PRIMARY KEY,\n'
 '    installation_id   TEXT NOT NULL,\n'
 '    event             TEXT NOT NULL,\n'
 '    from_version_id   TEXT,\n'
 '    to_version_id     TEXT,\n'
 '    metadata          TEXT NOT NULL,\n'
 '    created_at        INTEGER NOT NULL,\n'
 '    FOREIGN KEY(installation_id) REFERENCES skill_installations(installation_id)\n'
 ')',
 'CREATE INDEX ix_skill_installation_events\n'
 '    ON skill_installation_events(installation_id, created_at)')


def _now_ms() -> int:
    return int(time.time() * 1000)


class V063SeedStore:
    """Minimal zero-``openai4s`` v0.6.3 SQLite database builder for migrator tests."""

    def __init__(self, db_path: str | pathlib.Path) -> None:
        self.db_path = pathlib.Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self._init_schema()
        self._msg_seq: dict[str, int] = {}
        self._cell_seq: dict[str, int] = {}

    def _init_schema(self) -> None:
        if self.conn.execute("PRAGMA user_version").fetchone()[0] == V063_USER_VERSION:
            return
        with self.conn:
            for sql in V063_DDL_STATEMENTS:
                self.conn.execute(sql)
            self.conn.execute(f"PRAGMA user_version = {V063_USER_VERSION}")

    def close(self) -> None:
        self.conn.close()

    def create_project(
        self,
        *,
        name: str,
        description: str = "",
        context: str = "",
        folder_path: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        pid = project_id or f"p-{uuid.uuid4().hex[:12]}"
        now = _now_ms()
        with self.conn:
            self.conn.execute(
                "INSERT INTO projects(project_id, name, description, context, folder_path, is_example, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
                (pid, name, description, context, folder_path, now, now),
            )
        return {
            "project_id": pid,
            "name": name,
            "description": description,
            "folder_path": folder_path,
            "created_at": now,
            "updated_at": now,
        }

    def new_frame(
        self,
        *,
        project_id: str = "default",
        name: str = "",
        parent_id: str | None = None,
        root_frame_id: str | None = None,
        kind: str = "turn",
        frame_id: str | None = None,
    ) -> str:
        fid = frame_id or f"f-{uuid.uuid4().hex[:12]}"
        root = root_frame_id or fid
        now = _now_ms()
        depth = 0 if parent_id is None else 1
        with self.conn:
            self.conn.execute(
                "INSERT INTO frames(frame_id, parent_id, project_id, root_frame_id, kind, name, status, depth, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'done', ?, ?, ?)",
                (fid, parent_id, project_id, root, kind, name, depth, now, now),
            )
        return fid

    def add_message(
        self,
        *,
        root_frame_id: str,
        frame_id: str,
        role: str,
        content: str,
        branch_id: str | None = None,
        metadata: dict[str, Any] | str | None = None,
        message_id: str | None = None,
    ) -> str:
        mid = message_id or f"m-{uuid.uuid4().hex[:12]}"
        seq = self._msg_seq.get(root_frame_id, 0) + 1
        self._msg_seq[root_frame_id] = seq
        meta_str = (
            json.dumps(metadata, ensure_ascii=False)
            if isinstance(metadata, dict)
            else metadata
        )
        now = _now_ms()
        with self.conn:
            self.conn.execute(
                "INSERT INTO messages(message_id, root_frame_id, branch_id, frame_id, seq, role, content, metadata, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    mid,
                    root_frame_id,
                    branch_id or root_frame_id,
                    frame_id,
                    seq,
                    role,
                    content,
                    meta_str,
                    now,
                ),
            )
        return mid

    def log_cell(
        self,
        *,
        frame_id: str,
        root_frame_id: str,
        project_id: str = "default",
        code: str,
        result: dict[str, Any] | None = None,
        language: str = "python",
        cell_id: str | None = None,
    ) -> str:
        cid = cell_id or f"c-{uuid.uuid4().hex[:12]}"
        seq = self._cell_seq.get(root_frame_id, 0) + 1
        self._cell_seq[root_frame_id] = seq
        res = result or {}
        err = res.get("error")
        status = "error" if err else "ok"
        code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()[:16]
        now = _now_ms()
        with self.conn:
            self.conn.execute(
                "INSERT INTO execution_log(producing_cell_id, frame_id, root_frame_id, project_id, "
                "cell_seq, cell_index, language, status, code, code_hash, stdout, stderr, error, interrupted, wall_s, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (
                    cid,
                    frame_id,
                    root_frame_id,
                    project_id,
                    seq,
                    seq - 1,
                    language,
                    status,
                    code,
                    code_hash,
                    res.get("stdout", ""),
                    res.get("stderr", ""),
                    err,
                    res.get("wall_s"),
                    now,
                ),
            )
        return cid

    def save_artifact(
        self,
        *,
        path: str,
        filename: str,
        content_type: str = "application/octet-stream",
        size_bytes: int = 0,
        checksum: str = "",
        producing_cell_id: str | None = None,
        frame_id: str | None = None,
        root_frame_id: str | None = None,
        project_id: str = "default",
        artifact_id: str | None = None,
        version_id: str | None = None,
    ) -> dict[str, Any]:
        aid = artifact_id or f"a-{uuid.uuid4().hex[:12]}"
        vid = version_id or f"av-{uuid.uuid4().hex[:12]}"
        now = _now_ms()
        with self.conn:
            self.conn.execute(
                "INSERT INTO artifacts(artifact_id, project_id, root_frame_id, filename, content_type, is_user_upload, priority, latest_version_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?, ?)",
                (aid, project_id, root_frame_id, filename, content_type, vid, now, now),
            )
            self.conn.execute(
                "INSERT INTO artifact_versions(version_id, artifact_id, filename, content_type, size_bytes, checksum, path, producing_cell_id, frame_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (vid, aid, filename, content_type, size_bytes, checksum, path, producing_cell_id, frame_id, now),
            )
        return {"artifact_id": aid, "version_id": vid, "filename": filename, "checksum": checksum}

    def add_memory(
        self,
        *,
        content: str,
        block: str = "general",
        project_id: str = "default",
        root_frame_id: str | None = None,
        memory_id: str | None = None,
    ) -> dict[str, Any]:
        mid = memory_id or f"mem-{uuid.uuid4().hex[:12]}"
        now = _now_ms()
        with self.conn:
            self.conn.execute(
                "INSERT INTO memories(memory_id, project_id, block, content, created_at, updated_at, root_frame_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (mid, project_id, block, content, now, now, root_frame_id),
            )
        return {"memory_id": mid, "project_id": project_id, "block": block, "content": content}

    def add_note(
        self,
        *,
        project_id: str = "default",
        title: str = "",
        content: str = "",
        note_id: str | None = None,
    ) -> dict[str, Any]:
        nid = note_id or f"n-{uuid.uuid4().hex[:12]}"
        now = _now_ms()
        with self.conn:
            self.conn.execute(
                "INSERT INTO notes(note_id, project_id, title, body, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (nid, project_id, title, content, now),
            )
        return {"note_id": nid, "project_id": project_id, "title": title, "body": content}

    def set_setting(self, key: str, value: str) -> None:
        now = _now_ms()
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO settings(key, value, updated_at) VALUES (?, ?, ?)",
                (key, value, now),
            )

    def upsert_connector(
        self,
        *,
        connector_id: str,
        name: str,
        command: list[str] | str,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
        description: str = "",
        enabled: bool = True,
    ) -> None:
        now = _now_ms()
        cmd_val = json.dumps(command, ensure_ascii=False) if isinstance(command, list) else str(command)
        args_val = json.dumps(args or [], ensure_ascii=False)
        env_val = json.dumps(env or {}, ensure_ascii=False)
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO connectors(connector_id, name, description, command, args, env, enabled, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (connector_id, name, description, cmd_val, args_val, env_val, 1 if enabled else 0, now, now),
            )
