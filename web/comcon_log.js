/**
 * comcon_log.js - the ONE browser-console writer for comcon-node's web/*.js
 * (the browser half of the console catalog).
 *
 *   comconLog.diag(...args)        diagnostics. Printed ONLY when debug is on:
 *                                  localStorage "comcon_debug" === "1" or the
 *                                  page URL has ?comcon_debug=1 (read once).
 *   comconLog.error(MSG_ID, detail) a real failure, always printed as
 *                                  "[Comcon] <catalog text>" + detail. Text
 *                                  comes from console_messages.js only. The
 *                                  same id prints at most once per 60 s; the
 *                                  repeats go to diag (a 2 s poll must not
 *                                  flood devtools).
 *
 * No other web/*.js file may call console.* (a build check enforces it). Import-free apart from the catalog, so it
 * is unit-testable in node and safe for ComfyUI to auto-load.
 */
import { CONSOLE_MESSAGES, CONSOLE_PREFIX } from "./console_messages.js";

export const DEBUG_KEY = "comcon_debug";
export const ERROR_REPEAT_MS = 60_000;

/** True when the debug switch is on. Never throws (storage can be blocked). */
export function readDebugFlag(env = globalThis) {
    try {
        const search = env && env.location && env.location.search;
        if (search && new URLSearchParams(search).get(DEBUG_KEY) === "1") return true;
    } catch (_e) { /* a malformed URL is "off" */ }
    try {
        const ls = env && env.localStorage;
        if (ls && ls.getItem(DEBUG_KEY) === "1") return true;
    } catch (_e) { /* storage disabled / sandboxed iframe is "off" */ }
    return false;
}

/** Build a logger. Tests inject a fake console / clock / debug flag. */
export function createComconLog({ console: out = globalThis.console, debug = readDebugFlag(), now = Date.now } = {}) {
    const lastShown = new Map();
    const diag = (...args) => {
        if (!debug || !out) return;
        out.log(CONSOLE_PREFIX, ...args);
    };
    const error = (msgId, ...detail) => {
        const m = CONSOLE_MESSAGES[msgId];
        const text = m ? m.text : msgId;
        const t = now();
        const last = lastShown.get(msgId);
        if (last !== undefined && t - last < ERROR_REPEAT_MS) {
            diag("(repeat)", text, ...detail);
            return;
        }
        lastShown.set(msgId, t);
        if (out) out.error(CONSOLE_PREFIX + " " + text, ...detail);
    };
    return Object.freeze({ diag, error, debug });
}

/** The page's logger (debug flag read once, at module load). */
export const comconLog = createComconLog();
