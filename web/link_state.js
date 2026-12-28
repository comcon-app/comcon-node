/**
 * link_state.js - THE one reading of "is this computer connected?" for the ComfyUI panel (2.3.115).
 *
 * The logo dot, its tooltip, the card's headline and text, and the card's main button all come from linkState().
 * Only facts go in: what the node answered (/comcon/status or /comcon/pair/state), whether ComfyUI answered at all,
 * and how long the panel itself has been waiting. No percentages, no countdowns.
 *
 * Free of ComfyUI imports, so it is unit-testable (tests/link_state.test.mjs).
 */

export const SLOW_AFTER_MS = 10000;      // "taking longer than usual"
export const WAIT_POLL_MS = 1000;        // the status read while a connection is being made

// button: "ready" = the card's own button (Open dashboard / Link and open dashboard), "busy" = greyed with a spinner,
// "off" = the card's own button greyed, "retry" = Try now, "login" = Log in again, "none" = no main button.
const view = (phase, dot, title, body, button, busyLabel = "") =>
    ({ phase, dot, title, body, button, busyLabel, waiting: button === "busy" || phase === "comfy_down" });

const signInAgain = () => view("sign_in_again", "red", "Sign in again",
    "comcon.run no longer accepts this computer’s sign-in.", "login");

const BY_DETAIL = {
    backend_unreachable: () => view("unreachable", "red", "Can't reach comcon.run",
        "Check this computer’s internet. Comcon keeps trying by itself.", "retry"),
    auth_rejected: signInAgain,
    not_registered: signInAgain,
    clock_skew: () => view("clock", "red", "This computer’s clock is wrong",
        "Turn on automatic date and time, then try again.", "retry"),
    duplicate_connection: () => view("duplicate", "red", "Already connected elsewhere",
        "Another ComfyUI is using this computer’s connection. Close it first.", "retry"),
    secondary_instance: () => view("secondary", "grey", "Connected through another ComfyUI",
        "Another ComfyUI on this computer holds the Comcon connection.", "none"),
    insecure_server: (texts) => view("insecure", "red", "Can't connect", texts.insecure_server || "", "none"),
    // signed in, yet the node holds no usable connection settings: never a wait that cannot end
    not_configured: (texts) => view("not_configured", "red", "Can't connect", texts.not_configured || "", "login"),
    // no live link by choice (config "transport": "poll"): the node asks the server for work
    polling: () => view("polling", "green", "Connected",
        "This computer checks for work every few seconds.", "ready"),
};

// POST /comcon/reconnect needs this browser's session: without one the card shows no "Try now".
function forBrowser(v, f) {
    if (f.canRetry !== false || v.button !== "retry") return v;
    const body = v.phase === "clock" ? "Turn on automatic date and time. Comcon keeps trying by itself." : v.body;
    return { ...v, body, button: "off" };
}

/**
 * @param {object} f
 * @param {boolean} [f.known]      false until the node has answered once
 * @param {boolean} [f.reachable]  false when ComfyUI did not answer the last read
 * @param {boolean} [f.signedIn]   this computer is signed in to an account
 * @param {boolean} [f.accepted]   the server answered this connection's hello (an open socket is not enough)
 * @param {string}  [f.detail]     state.connection_detail
 * @param {boolean} [f.relogin]    the server asked this computer to sign in again
 * @param {boolean} [f.wasConnected]  this page has seen it connected since the sign-in
 * @param {number}  [f.waitedMs]   how long this page has been waiting
 * @param {boolean} [f.canRetry]   false when this browser has no session
 * @param {object}  [f.texts]      the panel's text per detail code
 */
export function linkState(f = {}) {
    if (f.reachable === false) {
        return view("comfy_down", "grey", "Waiting for ComfyUI…",
            "ComfyUI is not answering. This updates when it is back.", "off");
    }
    if (!f.known) return view("unknown", "grey", "", "", "off");
    if (f.relogin) return signInAgain();
    if (f.detail === "removed_from_account") {
        return view("removed", "red", "This computer was removed",
            "It is no longer on your account. Log in to add it back.", "login");
    }
    if (!f.signedIn) return view("signed_out", "grey", "", "", "none");
    if (f.accepted) return view("connected", "green", "Connected", "This computer is ready.", "ready");
    if (Object.hasOwn(BY_DETAIL, f.detail)) return forBrowser(BY_DETAIL[f.detail](f.texts || {}), f);
    if (f.wasConnected) {
        return view("reconnecting", "amber", "Reconnecting…",
            "The connection to comcon.run dropped. Comcon is restoring it.", "busy", "Reconnecting…");
    }
    if ((f.waitedMs || 0) >= SLOW_AFTER_MS) {
        return view("slow", "amber", "Still connecting…",
            "This is taking longer than usual. Comcon keeps trying.", "busy", "Connecting…");
    }
    return view("connecting", "amber", "Connecting to comcon.run…",
        "This usually takes a few seconds.", "busy", "Connecting…");
}

/** The dot's tooltip: nothing while connected. */
export function linkTooltip(v, detail, texts = {}) {
    if (v.phase === "connected") return "";
    if (v.phase === "comfy_down") return v.body;
    if (v.phase === "signed_out") return texts.not_configured || "";
    if (v.phase === "connecting" || v.phase === "slow" || v.phase === "reconnecting") return v.title;
    return texts[detail] || v.title || "Disconnected from comcon.run";
}

/**
 * The page's memory between reads: since when it has been waiting, and whether it has seen a connection.
 * `read(facts, now)` returns the view; a sign-out forgets both.
 */
export function linkTracker() {
    let waitingSince = null;
    let wasConnected = false;
    return {
        read(facts, now = Date.now()) {
            const v = linkState({ ...facts, wasConnected,
                waitedMs: waitingSince === null ? 0 : now - waitingSince });
            if (v.phase === "connected") wasConnected = true;
            if (v.phase === "signed_out" || v.phase === "removed" || v.phase === "sign_in_again") wasConnected = false;
            if (v.phase === "connecting" || v.phase === "slow") waitingSince ??= now;
            else waitingSince = null;
            return v;
        },
    };
}
