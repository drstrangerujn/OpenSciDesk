# frontend/src/components/customize

[中文说明](README_zh.md)

F-19 Customize modal. Nine tab components, a nested editor overlay, and `vendors/` cards. Class names (`#cust`, `.cust-tab`, `.prof-row`, `.cust-row`, `.toggle`) match the E2E contract. Tab unmount disposes the timer lease.

## Files

| File | Responsibility |
| --- | --- |
| [`ComputeTab.tsx`](ComputeTab.tsx) | Compute, remote GPU, jobs. One job poll chain, 1500ms on the lease; a newer read supersedes an older one. The readiness card is onboarding's `EnvironmentCard`; the status comes from send's `refreshEnvironmentStatus`. |
| [`ComputeTab.test.tsx`](ComputeTab.test.tsx) | Submit and Cancel re-read the job list without starting a second poll chain; an older read that answers late is dropped. |
| [`ConnectorsTab.tsx`](ConnectorsTab.tsx) | Connector directory and custom entries. |
| [`Customize.tsx`](Customize.tsx) | `#cust` shell, tablist, Esc / backdrop close. |
| [`Customize.test.tsx`](Customize.test.tsx) | A selection drag that ends on the Customize or nested-editor backdrop keeps the dialog open; a press on the backdrop still closes it. The modal does not re-render for a settling load or a nested editor, and the Skills and Memory tabs re-render for a change of project, not for every session-list update. |
| [`GeneralTab.tsx`](GeneralTab.tsx) | Theme previews, layout, language, API-key shortcut, the "Version and updates" row and the local-updates FAQ. A theme, layout or language pick updates its own control in place; the theme control is an accessible radio group of miniature light/dark/system previews (fixed-palette minis with Chinese UI copy, bound to the persisted `os-theme` preference); the language control also offers following the system (the browser's language order), which is what it shows until a language is picked. |
| [`GeneralTab.test.tsx`](GeneralTab.test.tsx) | Picking a theme or layout moves its own control without remounting or re-reading the tab; the language control offers "System", shows it while nothing is saved, and passes each pick to `setLang`. |
| [`UpdateCheck.tsx`](UpdateCheck.tsx) | U2 "Version and updates" row over appendix B.2: mount reads only the local `GET /updates/status`; "Check for updates" posts `{refresh:false}` and "Force a fresh check" `{refresh:true}`. It shows the running/latest version, channel, cache age, check time, the two-word trust summary (authorship always "not verified") and, for `unknown`, the reason code plus the last known answer with its time; only `up_to_date` says "this is the latest version". Channel refusal commands are copyable text and are never executed — there is no download, install, restart, one-click upgrade or polling. |
| [`UpdateCheck.test.tsx`](UpdateCheck.test.tsx) | Vitest against an HTTP stand-in: mount is one local GET with no POST; the two buttons post `{refresh:false}` / `{refresh:true}` exactly once; a double click sends one POST; 429 shows the bounded wait; `unknown` shows the reason and the previous answer; an `admin_only` refusal hides the buttons; a malformed payload degrades to "could not read"; the refusal command is copyable and no install/download/restart action exists; an answer after unmount is dropped. |
| [`ProductUpdate.tsx`](ProductUpdate.tsx) | "Version and updates" row over the local `/osd/updates` service: mount reads only `GET /osd/updates/status`; "Check for updates" re-reads it, "Update and restart" posts `/osd/updates/apply` only when the service says `can_apply`, then waits (bounded) for the restarted service to reconnect. A member refused (403) sees "updates are managed by an administrator"; 409 names active tasks or local changes; a changed running version offers "Reload page". No remote account service — the update source is configured on this machine. |
| [`ProductUpdate.test.tsx`](ProductUpdate.test.tsx) | Shows the real running version and applies only on click, reconnecting after the restart; a refused member gets no apply path; unknown/malformed state is never reported as current; a failed update shows the actual running version after rollback. |
| [`DiagnosticsTab.tsx`](DiagnosticsTab.tsx) | Passive security posture, explicit checks, and redacted support-bundle download. Mounted from General. |
| [`DiagnosticsTab.test.tsx`](DiagnosticsTab.test.tsx) | Page load is a single status GET; checks and bundle wait for a click; the request id copies over plain http, and a copy that did not happen is reported. |
| [`MemoryTab.tsx`](MemoryTab.tsx) | Memory enable / add / edit / delete with explicit scope. |
| [`MemoryTab.test.tsx`](MemoryTab.test.tsx) | The first read asks for its four lists at once; Save adds a memory once however often it is pressed while the write is in flight. |
| [`ModelsTab.tsx`](ModelsTab.tsx) | Profiles, local scan, probe, capability-receipt badges, and the plan/API-key + empty-model-list FAQ. With no active profile it shows the live `GET /config/llm` model (environment or saved settings) as the active row. Deleting a profile is an inline two-step confirmation in that row (question + confirm/cancel, Escape or a timeout disarms); the whole-project delete keeps its stronger confirm elsewhere. |
| [`ModelsTab.test.tsx`](ModelsTab.test.tsx) | An `.env`-configured install with no profiles shows its active model instead of "No models configured yet"; no extra row when a profile is active; an unreadable config does not hide profiles; a profile on the environment key is labelled so, not "No key"; a local model is added once however often Add is pressed while the write is in flight; adding, deleting (arm, then confirm) or adding a local profile re-reads the composer's `#model-select` list. |
| [`ThemePreview.tsx`](ThemePreview.tsx) | Accessible miniature theme previews for General: a radio group (native arrows/Space/touch) of fixed-palette light, dark, and split system minis with Chinese UI copy, bound to `setTheme`/`getTheme`. |
| [`ThemePreview.test.tsx`](ThemePreview.test.tsx) | The group is three same-named radios whose check follows the value; a pick reports the mode; the minis are decorative and the labels come from the theme dictionary. |
| [`TwoStepDelete.tsx`](TwoStepDelete.tsx) | Inline two-step delete for small reversible losses (model profile rows, retained drafts): first press swaps the trigger for the row's question with confirm/cancel; Escape, Cancel or a 6s timeout disarms and refocuses the trigger. Per-instance state, so the armed question always belongs to the pressed row. Whole-project deletion keeps its stronger confirm. |
| [`TwoStepDelete.test.tsx`](TwoStepDelete.test.tsx) | Idle is the trigger only; the first press shows the question; confirm deletes once; Cancel and Escape disarm without deleting; the timeout disarms by itself; two rows arm independently and confirming one never fires the other. |
| [`NestedEditor.tsx`](NestedEditor.tsx) | Skill / specialist / connector / job-output overlay. An edit form cannot save until its first read has succeeded. |
| [`NestedEditor.test.tsx`](NestedEditor.test.tsx) | A failed Skill or specialist read is shown with Retry and blocks Save, so blank fields are never saved over the server copy. |
| [`SkillImport.test.tsx`](SkillImport.test.tsx) | Import review shows requirements, network mode, and readiness before enable; the Skills list behind it re-reads as soon as the import lands, however the review is dismissed. |
| [`NetworkTab.tsx`](NetworkTab.tsx) | Allowlist, search engines and telemetry. |
| [`PermissionsTab.tsx`](PermissionsTab.tsx) | Per-scope approval rules. A rule's decision is optimistic and goes back when the server refuses it. |
| [`SearchEngines.tsx`](SearchEngines.tsx) | Network tab's search-engine order: engines reorderable (drag or arrows) and switchable, Tavily / You.com keys. |
| [`PermissionsTab.test.tsx`](PermissionsTab.test.tsx) | A decision the server took stays shown; a refused one goes back to the rule's decision (a render is asked for, so the select resets). |
| [`refresh.test.tsx`](refresh.test.tsx) | A write that answers after the user moved to another tab, or opened another nested editor, leaves them where they are; a write on the tab still shown re-reads it in place without remounting it. |
| [`SkillsTab.tsx`](SkillsTab.tsx) | Personal / project / collection skills. |
| [`SpecialistsTab.tsx`](SpecialistsTab.tsx) | Custom specialists and builtin roles. |
| [`switches.test.tsx`](switches.test.tsx) | The Network egress and Memory switches stay disabled until the first read lands, ignore a click while a write is in flight, and go back to the confirmed value when a write fails. The Skill, specialist and connector row switches show what a later read brings and keep a write the server took over an older read. |
| [`customize.css`](customize.css) | Lane-local modal chrome until F-21 ports `style.css`. |
| [`icons.tsx`](icons.tsx) | `Icon`: draws from the shared `features/icons/paths.ts` table and keeps no drawings of its own. |
| [`icons.test.tsx`](icons.test.tsx) | Every name the modal paints is drawn, a shared name comes from the shared table, an unknown name draws nothing. |
| [`hooks.ts`](hooks.ts) | `useTabRead`: a tab's reads, on mount and again in place after a write (`refreshCustTab`); only the newest read applies, the first settles the pane's load status. `useOptimistic` / `useOptimisticToggle`: a control bound to one server setting is disabled until the tab's first read lands (`null`), moves at once, allows one write at a time, and goes back to the confirmed value when a write fails. |
| [`index.ts`](index.ts) | Re-exports `Customize`. |
| [`ui.tsx`](ui.tsx) | Shared `Hdr` / `CustRow` / `Seg` / `Toggle` / `Pill`. |
| [`use-timer-lease.ts`](use-timer-lease.ts) | `useTimerLease` / `useAlive` bound to unmount. |
| [`ExperimentsTab.tsx`](ExperimentsTab.tsx) | Experimental semantic-judgment block on General: disclosure, capability toggles, TypeSafe key, connection probe. |
| [`ExperimentsTab.test.tsx`](ExperimentsTab.test.tsx) | Disclosure must be acknowledged before enable; `env_off` disables toggles; key is never echoed; probe shows ok / unavailable / disabled. |

## Subdirectories

| Directory | Responsibility |
| --- | --- |
