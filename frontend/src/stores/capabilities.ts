import { field } from "./signal-field";

/**
 * Client-side capability flags the app.js S-field table does not carry.
 *
 * `localProjectFolders`: the daemon serves local project folders. A reverse
 * proxy that cannot reach them answers `/local-folders` with 403
 * `local_project_folders_only`; the picker then hides until reload. Default
 * on, so a plain install keeps its picker even before any capability read
 * lands.
 */
export const localProjectFolders = field(() => true);

/**
 * Background async review is DEFAULT ON: an answer is delivered first and
 * reviewed afterwards, so a daemon that has not advertised the flag (older
 * build, capability read still in flight) keeps the delivery-first posture.
 * `features/sessions/boot.ts` seeds this from `capabilities.async_review_enabled`;
 * the toggle's own `/review/async-config` read stays the server truth.
 */
export const asyncReviewEnabled = field(() => true);
