/**
 * console_messages.js - the ONE catalog of comcon-node's browser-console
 * error lines (NODE-CONSOLE-SSOT-001 lane 3, the browser half of V-261).
 *
 * Only REAL failures get an entry; everything else in web/*.js is
 * debug-gated diagnostics (comconLog.diag, silent unless comcon_debug=1).
 * The lines are emitted ONLY by comcon_log.js (comconLog.error(MSG_ID,
 * detail)), with the one prefix "[Comcon]".
 *
 * Golden mirror: comcon-node/tests/golden/console_catalog_js.json (pinned by
 * tests/console_log.test.mjs). Any add/remove/reword needs the copy approval
 * token in the
 * commit range (scripts/check_node_console.py --approval). An entry with
 * `approved: null` is PENDING review, but as of 2026-10-09 the gate
 * no longer lets a changed/added PENDING entry through for free -- every
 * change needs the token, `approved: null` or not.
 *
 * Import-free so ComfyUI can
 * auto-load it.
 */

export const CONSOLE_PREFIX = "[Comcon]";

export const CONSOLE_MESSAGES = Object.freeze({
    PUSH_FAILED: Object.freeze({ text: "Could not send the workflow to Comcon.", approved: "founder 2026-10-09" }),
    PREVIEW_FAILED: Object.freeze({ text: "Could not capture the graph preview.", approved: "founder 2026-10-09" }),
    POLL_FAILED: Object.freeze({ text: "Could not check for commands from Comcon.", approved: "founder 2026-10-09" }),
    COMMAND_PARSE_FAILED: Object.freeze({ text: "Could not read a workflow sent by Comcon.", approved: "founder 2026-10-09" }),
    SIGN_IN_FAILED: Object.freeze({ text: "Sign-in failed.", approved: "founder 2026-10-09" }),
});
