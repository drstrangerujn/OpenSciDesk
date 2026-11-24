# OpenSciDesk review contract

## REV-01 · Independent model slots

L2 runs a separate inference call. An empty reviewer ID selects an available
configured profile at review time. Automatic selection prefers a different
model identity and favours Fast models. With one available identity it uses
that identity for the new call. An explicit selection can use any available
profile, including the author. A missing or unavailable explicit binding is
reported to the caller. The policy, requested and effective profile IDs and
same-identity flag are available independently of the review verdict.

Identity is a fingerprint of the canonical provider, endpoint and model.
Profile aliases and credentials do not establish independent model identities.

## REV-02 · Deterministic checks

Before the first audit and after every repair, OpenSciDesk checks DOI and
PMID existence and retraction, artifact presence and SHA-256, CSV/TSV
shape and missing or infinite values, Word citation fields, and scientific
style. The deterministic receipt reports `tokens_used: 0`. An unavailable
citation resolver yields an unverified citation finding. An explicit `N=`
count is compared with the named table, or the sole readable table when the
text names none. DOCX checks inspect complex and simple fields in the body,
footnotes, and endnotes. Style positions use 1-based lines and columns,
0-based paragraphs and character offsets.

## REV-03 · Cold audit and probe scope

The initial audit receives the user prompt, project redlines, frozen plan
hash, candidate text, deterministic receipt, and bounded `evidence_bundle`
(recent cell stdout/stderr excerpts, adapted artifact summaries, and declared
omissions). A reviewer may request up to
three probes for declared workspace artifacts. The service returns a CSV or
TSV slice with finite numerical summaries and sample standard deviation, a
1-based PDF page, or a 0-based DOCX paragraph with its Zotero field count.
PDF text extraction uses optional `pypdf`.

For automatic turn reviews the per-audit output allowance is
`min(2048, max(256, int(author_tokens * reviewer_token_ratio_cap)))` when
`reviewer_token_ratio_cap` yields at least 256 tokens (with
`reviewer_token_ratio_cap <= 0.15`). When `short_turn_min_tokens` is explicitly
configured (`256..512`, default `0`), short turns with non-empty scientific text
or `author_tokens > 0` floor the per-audit budget to `short_turn_min_tokens`
instead of returning `review_budget_below_minimum`. All probe
requests and the verdict share this output budget. Codex subscription reviewers use the Responses transport. The subscription endpoint
reports output usage after inference. An over-budget response terminates the audit
and the receipt records the measured spend.

## REV-04 · Review trigger and modes

Short exchanges under 120 combined characters skip LLM review when they have
no numerical, citation, code, or artifact signals. The `off` mode leaves the
delivery in `candidate` status. The `review_only` mode runs the two layers.
The `auto_fix` mode also permits bounded repair.

## REV-05 · Findings and repair

A model finding includes a severity, category, claim reference, evidence,
suggested fix, and anchor with `kind`, `target`, and integer `index`.
The anchor kinds are `docx_paragraph`, `markdown_line`, `pdf_page`, and
`csv_cell`. CSV anchors use 1-based row indices. High or medium findings
may trigger up to two repair attempts. An unchanged finding fingerprint
between audit rounds stops repair with `loop_detected` and
`completed_with_issues`. The fingerprint derives from category and claim
reference so rewording does not reset the repair budget.

## REV-06 · Verified delivery

`verified` requires a passing deterministic receipt, a Fast verdict of
`pass`, no open high or medium findings, and a delivered-text SHA-256 that
matches `reviewed_candidate_sha256`. A malformed or unavailable reviewer
response leaves `completed_with_issues`. The response includes the retained
findings, gate and audit receipts, and the stop reason.

## REV-07 · Frozen analysis plans

Freezing appends a record scoped to a project and session. The first
`prev_hash` is the empty string. Each `plan_hash` is SHA-256 over the prior
hash followed by UTF-8 canonical JSON of the plan, with sorted keys and compact
separators. Append and list validate the sequence and links within the scope.
A check scoped to a session works against the current frozen plan hash. An
independently retained head hash can also detect truncation or replacement
of the chain.

## HTTP endpoints

All paths are relative to `/api/v1/osd`.

| Method and path | Request and result |
| --- | --- |
| GET `/models/catalog` (also `/models`) | Configured provider endpoints and their available models. |
| GET `/models/chatgpt-plan` | Owner-only status and account-specific `models` (`slug`, `display_name`). Team mode reports `team_disabled` and an empty catalog. |
| POST `/models/chatgpt-plan/disconnect` | Owner-only disconnect. Reports `revocation_confirmed` and preserves existing model profiles and slot bindings. |
| GET `/models/profiles` | Configured profiles and any retained slot binding with public metadata. |
| POST `/models/profiles` | `provider`, `model`, optional `id`, `base_url`, `api_key`. Creates a profile. |
| GET, PUT `/models/slots` | Returns `slots`, resolved `author`, and `reviewer`. PUT accepts profile IDs and review settings. |
| POST `/models/discover` | `base_url`, provider or wire `protocol`, optional `api_key`. Returns discovered model IDs or preset IDs. |
| POST `/models/probe` | `profile_id` or inline profile. Returns reachability and latency. |
| POST `/models/compare` | `profile_ids` (two to four) and `prompt`. Returns completion `text` in request order. |
| POST `/review/check` | `user_prompt`, `candidate_text`, optional `author_tokens`, `project_redlines`, `domain_pack`, and `declared_artifacts`. Use `project_id` and `session_id` for artifact reads and frozen plan lookup. Returns the review result. |
| POST `/review/lint-style` | `text`, optional `domain_pack`, `custom_banned`. Returns `passed` and `violations`. |
| POST `/review/freeze-plan` | `project_id`, `session_id`, `plan`. Appends and returns the frozen record. |
| GET `/review/plans` | `project_id` and `session_id` query parameters. Returns `plans`, verification status, and the current head hash. |
