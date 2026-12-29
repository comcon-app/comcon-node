/**
 * Comcon — ComfyUI Extension
 * ===========================
 * Injects a Comcon button into the ComfyUI sidebar (after Templates).
 * Clicking the Comcon icon opens a small overlay: the pairing box while this browser is not paired (2.3.89),
 * the sign-in form while the worker is signed out, else the Comcon card (Open dashboard in a new tab, pairing,
 * the model servers this worker may use). Nothing is framed. Also POSTs /comcon/reconnect to wake the
 * backend state machine from DORMANT mode.
 *
 * Icon: official Comcon C-mark (steel-blue gradient, same path as favicon.svg).
 *
 * Architecture (future-proof):
 *   comcon_config.json (in AppData)  →  server_url  (ws://host:port/...)
 *        ↓  api_routes.py derives dashboard_url
 *   GET /comcon/status  →  { dashboard_url: "http://host:port" }   (401 until this browser is paired)
 *
 * Config lives in platform AppData (survives reinstall/update):
 *   Win: %APPDATA%/Comcon/  |  Mac: ~/Library/Application Support/Comcon/  |  Linux: ~/.config/Comcon/
 * No changes needed in this file.
 *
 * All product logic (Simple tab, Advanced tab, trial gating, login) lives
 * inside the dashboard — this file is only a launcher.
 */

import { app } from "../../scripts/app.js";
import { comconLog } from "./comcon_log.js";
import { DEFAULT_DASHBOARD_ORIGIN } from "./dashboard_origin.js";
import { mustSignInAgain, signInStep, waitForSignIn } from "./pair_state.js";
import { WAIT_POLL_MS, linkState, linkTooltip, linkTracker } from "./link_state.js";

// ---------------------------------------------------------------------------
// Comcon C-mark logo — official favicon path, steel-blue gradient fill
// viewBox 0 0 64 64, filled C with pointy chevron tips
// ---------------------------------------------------------------------------

const BRAND = "#1e6ff5";
const BRAND_TEXT = "#4186f6"; // blue text on dark (DESIGN_SYSTEM --brand-text)

// Official Comcon C-mark — exact favicon.svg (steel-blue gradient C)
const CMARK_SVG_COLORED = [
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">',
    '<defs><linearGradient id="b" x1="12" y1="8" x2="52" y2="56" gradientUnits="userSpaceOnUse">',
    '<stop offset="0%" stop-color="#60a5fa"/><stop offset="100%" stop-color="#1e6ff5"/>',
    '</linearGradient></defs>',
    '<path d="M 51.28 54.98 A 30 30 0 1 0 51.28 9.02 L 43.57 18.21 A 18 18 0 1 1 43.57 45.79 Z" fill="url(#b)"/>',
    '</svg>',
].join('');
const CMARK_URL_COLORED = `url("data:image/svg+xml,${encodeURIComponent(CMARK_SVG_COLORED)}")`;

// Mask-only variant (white silhouette for error state)
const CMARK_SVG_MASK = [
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">',
    '<path d="M 51.28 54.98 A 30 30 0 1 0 51.28 9.02 L 43.57 18.21 A 18 18 0 1 1 43.57 45.79 Z" fill="white"/>',
    '</svg>',
].join('');
const CMARK_URL_MASK = `url("data:image/svg+xml,${encodeURIComponent(CMARK_SVG_MASK)}")`;

// ---------------------------------------------------------------------------
// Module state — minimal
// ---------------------------------------------------------------------------

let _dashboardUrl    = "";   // populated on setup() from /comcon/status
let _bootAutostart = null;   // NODE-BOOT-AUTOSTART: /comcon/status boot_autostart block
// 2.3.115: what the node last said about the link; linkState() turns it into the dot, the words and the button.
let _facts           = { known: false, reachable: true, signedIn: false, accepted: false, detail: "", relogin: false };
let _email           = "";     // the account, shown only to a browser the node gave it to
const _tracker       = linkTracker();
let _view            = linkState(_facts);
let _waitTimer       = null;   // the 1 s read while a connection is being made
let _reading         = false;
let _updateAvailable = false;
let _loggedIn        = false;
let _overlayEl       = null;
let _injected        = false;
let _telemetryEnabled = true;  // default, updated from status
let _statusInterval  = null;   // setInterval handle for fetchStatus polling
let _welcomeShown    = false;  // prevent repeat auto-open per page load
let _reloginRequired = false;  // the server asked this worker to sign in again (status relogin_required, pair/state relogin)
let _paired          = null;   // 2.3.89: null = unknown, false = /comcon/status answered 401 (pairing_required)

// 2.3.89 pairing + model-server words (approved 2026-12-03).
const PAIR_COPY = {
    title:      "Pair this browser",                                                              // P2
    body:       "Type the pairing code from the terminal window ComfyUI was started from.",       // P3
    placeholder: "ABCD-EFGH",                                                                     // P4
    button:     "Pair",                                                                           // P5
    why:        "So only someone at this computer can control Comcon.",                           // P6
    noTerminal: "No terminal window? The code is also in the file comcon-pairing-code.txt in the Comcon data folder. The setup guide says where that folder is.", // P7
    wrong:      "That code did not match. Check the terminal window and try again.",              // P8
    expired:    "That code has expired. A new code is in the terminal window.",                   // P9
    renewed:    "Too many wrong codes. A new code is in the terminal window.",                    // P10
    locked:     "Too many wrong codes. Restart ComfyUI to get a new code.",                       // P11
    wait:       "Please wait a moment, then try again.",                                          // P12
};
// 2.3.90 SIMPLE LINK: the sign-in is the pairing; the code box above is only the
// fallback for a never-linked ComfyUI opened from another computer.
const LINK_COPY = {
    button:  "Link and open dashboard",
    signOut: "Sign out",
    linked:  "This ComfyUI is linked.",
    unlink:  "To unlink, remove this worker in the dashboard.",
};
const PAIR_ERROR = { wrong: PAIR_COPY.wrong, expired: PAIR_COPY.expired, renewed: PAIR_COPY.renewed,
                     locked: PAIR_COPY.locked, wait: PAIR_COPY.wait, no_code: PAIR_COPY.expired };
const WELCOME_SEEN_KEY = "comcon_welcome_seen";

// Browser storage can be blocked (private window, policy): then the overlay
// opens once per page load.
function welcomeSeen() {
    try { return localStorage.getItem(WELCOME_SEEN_KEY) === "1"; } catch (_) { return false; }
}

function markWelcomeSeen() {
    try { localStorage.setItem(WELCOME_SEEN_KEY, "1"); } catch (_) { /* storage blocked */ }
}

const STATE_WELCOME    = "welcome";
const STATE_EXPIRED    = "expired";
const STATE_LOGIN      = "login";
const STATE_REGISTER   = "register";
const STATE_LOADING    = "loading";
const STATE_HOME       = "home";       // signed in + paired: the Comcon card
const STATE_PAIR       = "pair";       // the code fallback (never-linked worker, browser on another computer)
const STATE_LINK       = "link";       // 2.3.90: a confirmed sign-in waits for the Link click (no other signed-in state)
const STATE_LINKED     = "linked";     // a linked worker, this browser has no session (it never signed in here)
let _relink            = false;  // the waiting link re-links a machine linked before (sign-in answer / pair/state)
let _workerLinked      = null;   // pair/state "linked" (no account detail), read once per page load
const STATE_ERROR      = "error";
const STATE_VERIFY     = "verify";
const STATE_REMOTE     = "remote";

let _currentState = null;

// ---------------------------------------------------------------------------
// Fetch dashboard URL from ComfyUI node backend
// ---------------------------------------------------------------------------

function isIpHost(hostname) {
    return /^\d{1,3}(\.\d{1,3}){3}$/.test(hostname) || hostname.startsWith("[");
}

const NOT_RESPONDING = "ComfyUI is not responding. Make sure ComfyUI is running and the Comcon node is installed.";

// The node said no, or answered with an error: the card that says so. A 403 with a policy is not "not responding"
// -- the page was opened from another computer, or through a name the node cannot trust (e.g. a hostname:
// DNS-rebinding defence). Say how to reach it instead. Always false, so no caller draws another card over it.
async function showRefusal(r, draw) {
    let message = NOT_RESPONDING;
    let card = null;
    if (r.status === 403) {
        let body = null;
        try { body = await r.json(); } catch (_) { body = null; }
        if (body && (body.policy === "PAGE" || body.policy === "PAIR")) {   // PAIR: pair/state says it
            if (isIpHost(location.hostname) || location.hostname === "localhost") {
                // Another computer, or a container (localhost there is not this machine): the panel answers only on its own.
                card = [STATE_REMOTE, { url: `${DEFAULT_DASHBOARD_ORIGIN}/dashboard` }];
            } else {
                const port = location.port || (location.protocol === "https:" ? "443" : "80");
                message = `Open ComfyUI at http://localhost:${port} (or this machine's IP address) to use Comcon. ` +
                    "For your security the Comcon panel does not work through a hostname.";
            }
        }
    }
    if (draw && _overlayEl) renderOverlayState(...(card || [STATE_ERROR, { message }]));
    updateStatusDot();
    return false;
}

// Returns "unpaired" when this browser has no session, false when the node refused or failed (the card is shown).
// `draw`: only opening the panel may put a card there. The 10 s check must not wipe a form someone is typing in.
async function fetchStatus(draw = false) {
    try {
        const r = await fetch("/comcon/status");
        if (r.status === 401) {
            // every panel route needs this browser's session (2.3.90: only from a sign-in here + the Link click);
            // pair/state says, with no account detail, whether this worker is linked and connected (the logo dot)
            try {
                const r2 = await fetch("/comcon/pair/state");
                if (!r2.ok) {
                    _facts = { ..._facts, known: false, reachable: true };
                    return await showRefusal(r2, draw);
                }
                const ps = await r2.json();
                _workerLinked = ps.linked === true;
                _reloginRequired = ps.relogin === true;
                _email = ps.email || "";
                _facts = { known: true, reachable: true, signedIn: ps.linked === true || ps.link === true,
                           accepted: ps.accepted === true, detail: ps.detail || "", relogin: _reloginRequired, canRetry: false };
            } catch (_) {
                if (_workerLinked === null) _workerLinked = false;
                _facts = { ..._facts, known: false };
            }
            _paired = false;
            updateStatusDot();
            return "unpaired";
        }
        if (!r.ok) return await showRefusal(r, draw);
        const d = await r.json();
        _paired = true;
        _dashboardUrl    = d.dashboard_url    || "";
        _updateAvailable = d.update_available || false;
        _loggedIn        = d.logged_in        || false;
        _reloginRequired = d.relogin_required === true;
        _email           = d.user_email || "";
        // logged_in is false too while the server cannot be reached; a stored account still means signed in
        _facts = { known: true, reachable: true, signedIn: _loggedIn || !!_email, accepted: d.accepted === true,
                   detail: d.connection_detail || "", relogin: _reloginRequired };
        if (d.telemetry_enabled !== undefined) _telemetryEnabled = d.telemetry_enabled;
        if (d.boot_autostart) _bootAutostart = d.boot_autostart;
        // Toggle brand dot badge on sidebar icon
        const dot = document.getElementById("cc-update-dot");
        if (dot) dot.style.display = _updateAvailable ? "block" : "none";
        updateStatusDot();
    } catch (_) {
        // ComfyUI did not answer (restarting, or not ready yet) — will retry on next poll
        _facts = { ..._facts, reachable: false };
        updateStatusDot();
    }
}

// Human text for the node's single connection
// authority (state.connection_detail, served by /comcon/status).
export const CONNECTION_DETAIL_TEXT = {
    connecting:           "Connecting to comcon.run…",
    backend_unreachable:  "Can't reach comcon.run — retrying automatically.",
    auth_rejected:        "comcon.run refused this worker's credentials. Log in again from this panel.",
    clock_skew:           "comcon.run refused the connection: this computer's clock is wrong. Turn on automatic date & time.",
    duplicate_connection: "Another ComfyUI on this machine is already connected with the same worker.",
    not_registered:       "This worker isn't linked to an account. Log in from this panel.",
    removed_from_account: "This worker was removed from your account. Re-add it from the dashboard.",
    not_configured:       "Not logged in. Log in from this panel to connect.",
    secondary_instance:   "Another ComfyUI on this computer holds the Comcon connection.",
    // core/config.INSECURE_SERVER_MESSAGE (pinned equal by test_nodepub_secure_server.py)
    insecure_server:      "Comcon needs a secure (https) server address. Check server_url in comcon_config.json.",
    loop_restarting:      "Connection restarting…",
};

const DOT_COLORS = { green: "#22c55e", amber: "#f59e0b", red: "#ef4444", grey: "#6b7280" };

// The one painter: the logo dot, its tooltip and the open card all show the same view.
function updateStatusDot() {
    _view = _tracker.read({ ..._facts, texts: CONNECTION_DETAIL_TEXT });
    paintCard();
    keepWatching();
    const dot = document.getElementById("cc-status-dot");
    if (!dot) return;
    dot.title = linkTooltip(_view, _facts.detail, CONNECTION_DETAIL_TEXT);
    dot.style.display = "block";
    dot.style.background = DOT_COLORS[_view.dot];
    dot.classList.toggle("cc-dot-busy", _view.dot === "amber");
}

// Read every second while a connection is being made; the 10 s poll does the rest.
function keepWatching() {
    if (_view.waiting && _waitTimer === null) {
        _waitTimer = setInterval(async () => {
            if (_reading) return;
            _reading = true;
            try { await fetchStatus(); } finally { _reading = false; }
        }, WAIT_POLL_MS);
    } else if (!_view.waiting && _waitTimer !== null) {
        clearInterval(_waitTimer);
        _waitTimer = null;
    }
}

// A card's status block and main button. `own` is the card's own button: its words and what a press does.
function buildLinkStatus(el, own, account) {
    const head = document.createElement("div");
    head.className = "cc-link-head";
    head.setAttribute("role", "status");
    const body = document.createElement("div");
    body.className = "cc-auth-body-text cc-link-body";
    const who = document.createElement("div");
    who.className = "cc-link-account";
    const btn = document.createElement("button");
    btn.className = "cc-btn-primary cc-link-main";
    btn.addEventListener("click", async () => {
        if (_view.button === "ready") await own.press(btn);
        else if (_view.button === "login") showLoginForm("login");
        else if (_view.button === "retry") {
            try { await fetch("/comcon/reconnect", { method: "POST" }); } catch (_) {}
            await fetchStatus();
        }
    });
    el.append(head, body, who, btn);
    el._ccLink = { head, body, who, btn, own, account };
    paintOne(el._ccLink);
}

// Written only on a change: a screen reader hears each state once, and focus stays put.
function setText(node, text) { if (node.textContent !== text) node.textContent = text; }

function paintOne({ head, body, who, btn, own, account }) {
    const v = _view;
    setText(head, v.title);
    head.style.setProperty("--cc-dot", DOT_COLORS[v.dot]);
    head.style.display = v.title ? "" : "none";
    setText(body, v.body);
    body.style.display = v.body ? "" : "none";
    const email = account ? _email : "";
    const line = email ? `Signed in as ${email}` : "";
    setText(who, line);
    who.style.display = line ? "" : "none";
    const label = v.button === "busy" ? v.busyLabel
        : v.button === "retry" ? "Try now"
        : v.button === "login" ? "Log in again"
        : own.label;
    setText(btn, label);
    btn.classList.toggle("cc-busy", v.button === "busy");
    btn.disabled = v.button === "busy" || v.button === "off" || btn.dataset.pressed === "1";
    btn.style.display = v.button === "none" ? "none" : "";
}

function paintCard() {
    const card = _overlayEl?.firstElementChild;
    if (card?._ccLink) paintOne(card._ccLink);
}

// ---------------------------------------------------------------------------
// CSS
// ---------------------------------------------------------------------------

function injectStyles() {
    if (document.getElementById("cc-styles")) return;
    const s = document.createElement("style");
    s.id = "cc-styles";
    s.textContent = `
        /* ── Sidebar button ───────────────────────────────────── */
        #cc-btn {
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            gap: 3px;
            width: 100%;
            padding: 8px 4px 6px;
            border: none;
            background: transparent;
            cursor: pointer;
            color: var(--p-text-muted-color, #888);
            font-size: 0.6rem;
            font-family: inherit;
            letter-spacing: normal;
            text-transform: capitalize;
            line-height: 1;
            outline: none;
            transition: color 0.15s;
        }
        #cc-btn:hover,
        #cc-btn.cc-active {
            color: ${BRAND_TEXT};
        }
        #cc-btn .cc-icon {
            display: inline-block;
            width: 20px;
            height: 20px;
            background-image: ${CMARK_URL_COLORED};
            background-size: contain;
            background-repeat: no-repeat;
            background-position: center;
            flex-shrink: 0;
            position: relative;
        }
        #cc-update-dot {
            display: none;
            position: absolute;
            top: -2px;
            right: -2px;
            width: 7px;
            height: 7px;
            border-radius: 50%;
            background: ${BRAND};
            border: 1px solid var(--p-surface-ground, #1a1a1a);
        }
        #cc-status-dot {
            display: none;
            position: absolute;
            left: 73%;
            top: 50%;
            transform: translate(-48%, -50%);
            width: 6px;
            height: 6px;
            border-radius: 50%;
            background: #6b7280;
            border: 1px solid var(--p-surface-ground, #1a1a1a);
        }
        #cc-status-dot.cc-dot-busy { animation: cc-pulse 1.2s ease-in-out infinite; }
        @keyframes cc-pulse { 50% { opacity: 0.35; } }

        /* ── Connection state on a card (link_state.js) ────────── */
        .cc-link-head { font-size: 17px; font-weight: 600; color: #fff; line-height: 1.35; }
        .cc-link-head::before {
            content: ""; display: inline-block; width: 9px; height: 9px; border-radius: 50%;
            margin-right: 8px; vertical-align: middle; background: var(--cc-dot, #6b7280);
        }
        .cc-link-account { font-size: 12px; color: #999; overflow-wrap: anywhere; max-width: 300px; }
        .cc-btn-primary:disabled, .cc-btn-primary:disabled:hover { background: #232a36; color: #8a93a3; cursor: default; }
        .cc-btn-primary.cc-busy::before {
            content: ""; display: inline-block; width: 13px; height: 13px; margin-right: 8px; vertical-align: -2px;
            border: 2px solid #4a5366; border-top-color: ${BRAND_TEXT}; border-radius: 50%;
            animation: cc-spin 0.7s linear infinite;
        }
        @media (prefers-reduced-motion: reduce) {
            #cc-status-dot.cc-dot-busy, .cc-btn-primary.cc-busy::before { animation: none; }
        }

        /* ── Overlay — narrow drawer (auth states) ─────────────── */
        .cc-overlay {
            position: fixed;
            top: 0;
            left: var(--cc-comfy-sidebar-w, 64px);
            width: 400px;
            max-width: calc(100vw - var(--cc-comfy-sidebar-w, 64px));
            box-sizing: border-box;
            height: 100%;
            z-index: 99999;
            background: #1a1a1a;
            border-right: 1px solid #333;
            display: flex;
            flex-direction: column;
            overflow: hidden;
            box-shadow: 4px 0 24px rgba(0,0,0,0.4);
            animation: cc-slide-in 0.2s ease-out;
        }
        @keyframes cc-slide-in {
            from { transform: translateX(-100%); }
            to   { transform: translateX(0); }
        }
        /* ── Error / not-configured state ────────────────────── */
        .cc-error {
            flex: 1;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            gap: 14px;
            font-family: "Inter", system-ui, sans-serif;
            text-align: center;
            padding: 40px 20px;
        }
        .cc-error-cmark {
            width: 48px;
            height: 48px;
            background-color: #333;
            -webkit-mask-image: ${CMARK_URL_MASK};
                    mask-image: ${CMARK_URL_MASK};
            -webkit-mask-size: contain;
                    mask-size: contain;
            -webkit-mask-repeat: no-repeat;
                    mask-repeat: no-repeat;
            -webkit-mask-position: center;
                    mask-position: center;
        }
        .cc-error-title {
            font-size: 16px;
            font-weight: 700;
            color: #555;
        }
        .cc-error-body {
            font-size: 12px;
            color: #444;
            max-width: 380px;
            line-height: 1.7;
        }
        .cc-error-code {
            font-family: monospace;
            font-size: 11px;
            color: #666;
            background: #141414;
            border: 1px solid #222;
            border-radius: 4px;
            padding: 6px 14px;
        }

        /* ── Login / Register form ──────────────────────────────── */
        .cc-auth-wrap {
            flex: 1;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            font-family: "Inter", system-ui, sans-serif;
            padding: 40px 20px;
        }
        .cc-auth-logo {
            width: 56px;
            height: 56px;
            background-image: ${CMARK_URL_COLORED};
            background-size: contain;
            background-repeat: no-repeat;
            background-position: center;
            margin-bottom: 24px;
        }
        .cc-auth-title {
            font-size: 18px;
            font-weight: 700;
            color: #ccc;
            margin-bottom: 6px;
        }
        .cc-auth-subtitle {
            font-size: 12px;
            color: #666;
            margin-bottom: 24px;
        }
        .cc-auth-form {
            display: flex;
            flex-direction: column;
            gap: 12px;
            width: 100%;
            max-width: 320px;
        }
        .cc-auth-input {
            width: 100%;
            padding: 10px 12px;
            font-size: 13px;
            font-family: inherit;
            color: #ccc;
            background: #141414;
            border: 1px solid #333;
            border-radius: 6px;
            outline: none;
            transition: border-color 0.15s;
            box-sizing: border-box;
        }
        .cc-auth-input:focus {
            border-color: ${BRAND};
        }
        .cc-auth-input::placeholder {
            color: #555;
        }
        .cc-auth-btn {
            width: 100%;
            padding: 10px;
            font-size: 13px;
            font-weight: 600;
            font-family: inherit;
            color: #fff;
            background: ${BRAND};
            border: none;
            border-radius: 6px;
            cursor: pointer;
            transition: opacity 0.15s;
        }
        .cc-auth-btn:hover { opacity: 0.9; }
        .cc-auth-btn:disabled {
            opacity: 0.5;
            cursor: not-allowed;
        }
        .cc-auth-error {
            font-size: 12px;
            color: #ef4444;
            text-align: center;
            min-height: 18px;
        }
        .cc-auth-switch {
            font-size: 12px;
            color: #666;
            text-align: center;
            margin-top: 8px;
        }
        .cc-auth-link {
            color: ${BRAND_TEXT};
            background: none;
            border: none;
            cursor: pointer;
            font-size: 12px;
            font-family: inherit;
            text-decoration: underline;
            padding: 0;
        }
        .cc-auth-link:hover { opacity: 0.8; }

        /* ── Auth panel content (welcome / expired states) ────── */
        .cc-auth-panel {
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            padding: 40px 32px;
            gap: 16px;
            flex: 1;
            text-align: center;
            font-family: "Inter", system-ui, sans-serif;
        }
        .cc-auth-panel .cc-auth-logo-row {
            display: flex;
            align-items: center;
            gap: 8px;
            margin-bottom: 8px;
        }
        .cc-auth-panel .cc-auth-brand {
            font-size: 18px;
            font-weight: 600;
            color: #fff;
        }
        .cc-auth-icon { font-size: 36px; margin-bottom: 4px; }
        .cc-auth-headline {
            font-size: 20px;
            font-weight: 600;
            color: #fff;
            line-height: 1.3;
        }
        .cc-auth-body-text {
            font-size: 13px;
            color: #999;
            line-height: 1.7;
            max-width: 300px;
        }
        .cc-btn-primary {
            background: ${BRAND};
            color: #fff;
            border: none;
            border-radius: 6px;
            padding: 10px 24px;
            font-size: 14px;
            font-weight: 500;
            cursor: pointer;
            width: 100%;
            max-width: 280px;
            transition: background 0.15s;
            font-family: inherit;
        }
        .cc-btn-primary:hover { background: #2563eb; }
        .cc-btn-secondary {
            background: transparent;
            color: #aaa;
            border: 1px solid #444;
            border-radius: 6px;
            padding: 9px 24px;
            font-size: 13px;
            cursor: pointer;
            width: 100%;
            max-width: 280px;
            transition: all 0.15s;
            font-family: inherit;
        }
        .cc-btn-secondary:hover { border-color: #666; color: #ccc; }
        .cc-auth-note { font-size: 11px; color: #555; }

        /* ── OAuth social buttons ─────────────────────────────── */
        .cc-auth-divider {
            display: flex;
            align-items: center;
            gap: 12px;
            width: 100%;
            max-width: 280px;
            margin: 4px 0;
            color: #555;
            font-size: 12px;
        }
        .cc-auth-divider::before,
        .cc-auth-divider::after {
            content: "";
            flex: 1;
            height: 1px;
            background: #333;
        }
        .cc-auth-social-btns {
            display: flex;
            flex-direction: column;
            gap: 8px;
            width: 100%;
            max-width: 280px;
        }
        .cc-social-btn {
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 10px;
            width: 100%;
            padding: 9px 16px;
            background: #2a2a2a;
            border: 1px solid #444;
            border-radius: 6px;
            color: #ddd;
            font-size: 13px;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
            cursor: pointer;
            transition: background 0.15s, border-color 0.15s;
        }
        .cc-social-btn:hover { background: #333; border-color: #555; }
        .cc-social-btn:disabled { cursor: not-allowed; }

        /* ── Loading state ─────────────────────────────────────── */
        .cc-loading-state {
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            gap: 16px;
            flex: 1;
            color: #666;
            font-size: 13px;
            font-family: "Inter", system-ui, sans-serif;
        }
        .cc-loading-dot {
            width: 28px;
            height: 28px;
            border: 2px solid #333;
            border-top-color: ${BRAND};
            border-radius: 50%;
            animation: cc-spin 0.7s linear infinite;
        }

        .cc-auth-spinner {
            display: inline-block;
            width: 16px;
            height: 16px;
            border: 2px solid #555;
            border-top-color: ${BRAND};
            border-radius: 50%;
            animation: cc-spin 0.6s linear infinite;
            vertical-align: middle;
            margin-right: 6px;
        }
        @keyframes cc-spin { to { transform: rotate(360deg); } }

    `;
    document.head.appendChild(s);
}

// ---------------------------------------------------------------------------
// Overlay
// ---------------------------------------------------------------------------

// ── STATE BUILDERS ──────────────────────────────────────────────

const _LOGO_SVG_SMALL = `<svg width="28" height="28" viewBox="0 0 64 64" fill="none" xmlns="http://www.w3.org/2000/svg">
    <defs><linearGradient id="bl" x1="12" y1="8" x2="52" y2="56" gradientUnits="userSpaceOnUse">
    <stop offset="0%" stop-color="#60a5fa"/><stop offset="100%" stop-color="#1e6ff5"/>
    </linearGradient></defs>
    <path d="M 51.28 54.98 A 30 30 0 1 0 51.28 9.02 L 43.57 18.21 A 18 18 0 1 1 43.57 45.79 Z" fill="url(#bl)"/>
</svg>`;

function _logoRow() {
    const row = document.createElement("div");
    row.className = "cc-auth-logo-row";
    row.innerHTML = _LOGO_SVG_SMALL + '<span class="cc-auth-brand">Comcon</span>';
    return row;
}

function buildWelcomeState() {
    const el = document.createElement("div");
    el.className = "cc-auth-panel";

    el.appendChild(_logoRow());

    const h = document.createElement("div");
    h.className = "cc-auth-headline";
    h.textContent = "Control ComfyUI from anywhere.";
    el.appendChild(h);

    const sub = document.createElement("div");
    sub.className = "cc-auth-body-text";
    sub.textContent = "Batch generations, remote monitoring and more, right from your browser.";
    el.appendChild(sub);

    const btnStart = document.createElement("button");
    btnStart.className = "cc-btn-primary";
    btnStart.textContent = "Get started free";
    btnStart.addEventListener("click", () => showLoginForm("register"));
    el.appendChild(btnStart);

    const btnLogin = document.createElement("button");
    btnLogin.className = "cc-btn-secondary";
    btnLogin.textContent = "I already have an account";
    btnLogin.addEventListener("click", () => showLoginForm("login"));
    el.appendChild(btnLogin);

    const note = document.createElement("div");
    note.className = "cc-auth-note";
    note.textContent = "14-day free trial \u00b7 No credit card required";
    el.appendChild(note);

    return el;
}

function buildExpiredState() {
    const el = document.createElement("div");
    el.className = "cc-auth-panel";

    el.appendChild(_logoRow());

    const icon = document.createElement("div");
    icon.className = "cc-auth-icon";
    icon.textContent = "\uD83D\uDD12";
    el.appendChild(icon);

    const h = document.createElement("div");
    h.className = "cc-auth-headline";
    h.textContent = "Welcome back, session renewed for security.";
    el.appendChild(h);

    const body = document.createElement("div");
    body.className = "cc-auth-body-text";
    body.textContent = "Your projects and workflows are exactly where you left them.";
    el.appendChild(body);

    const btn = document.createElement("button");
    btn.className = "cc-btn-primary";
    btn.textContent = "Continue \u2192 Log in";
    btn.addEventListener("click", () => showLoginForm("login"));
    el.appendChild(btn);

    return el;
}

function buildVerifyEmailState(email) {
    const el = document.createElement("div");
    el.className = "cc-auth-panel";

    el.appendChild(_logoRow());

    const h = document.createElement("div");
    h.className = "cc-auth-headline";
    h.textContent = "Check your email to verify";

    const body = document.createElement("div");
    body.className = "cc-auth-body-text";
    body.textContent = `We sent an email to ${email || "your address"}. Verify it, then log in here to connect this machine.`;

    const btn = document.createElement("button");
    btn.className = "cc-btn-primary";
    btn.textContent = "Log In";
    btn.addEventListener("click", () => showLoginForm("login"));

    el.append(h, body, btn);
    return el;
}

function buildLoadingState(text = "Signing in…") {
    const el = document.createElement("div");
    el.className = "cc-loading-state";
    el.innerHTML = `<div class="cc-loading-dot"></div><div>${text}</div><div>Checking your account.</div>`;
    return el;
}

function renderOverlayState(nextState, opts = {}) {
    if (!_overlayEl) return;

    while (_overlayEl.firstChild) _overlayEl.removeChild(_overlayEl.firstChild);

    switch (nextState) {
        case STATE_WELCOME:
            _overlayEl.appendChild(buildWelcomeState());
            break;
        case STATE_EXPIRED:
            _overlayEl.appendChild(buildExpiredState());
            break;
        case STATE_LOGIN:
            _overlayEl.appendChild(buildAuthForm("login", opts && opts.error, opts && opts.email));
            break;
        case STATE_REGISTER:
            _overlayEl.appendChild(buildAuthForm("register", opts && opts.error, opts && opts.email));
            break;
        case STATE_VERIFY:
            _overlayEl.appendChild(buildVerifyEmailState(opts && opts.email));
            break;
        case STATE_LOADING:
            _overlayEl.appendChild(buildLoadingState(opts && opts.text));
            break;
        case STATE_HOME:
            _overlayEl.appendChild(buildHomeState(opts));
            break;
        case STATE_PAIR:
            _overlayEl.appendChild(buildPairState(opts));
            break;
        case STATE_LINK:
            _overlayEl.appendChild(buildLinkState());
            break;
        case STATE_LINKED:
            _overlayEl.appendChild(buildLinkedState());
            break;
        case STATE_REMOTE:
            _overlayEl.appendChild(buildRemoteState(opts && opts.url));
            break;
        case STATE_ERROR:
            _overlayEl.appendChild(buildNetworkErrorState((opts && opts.message) || "An error occurred."));
            break;
    }

    _currentState = nextState;
}

function showLoginForm(tab) {
    renderOverlayState(tab === "register" ? STATE_REGISTER : STATE_LOGIN);
}

// 2.3.90: Open dashboard is a plain link to comcon.run -- no token handoff and no token in any URL; the user's own
// browser session is used, or they sign in on comcon.run as usual.
function dashboardHref() {
    return _dashboardUrl || `${DEFAULT_DASHBOARD_ORIGIN}/dashboard`;
}

function openDashboardTab() {
    window.open(dashboardHref(), "_blank", "noopener,noreferrer");
    closeOverlay();
}

// After a sign-in in this panel: the Comcon card (its Open dashboard opens the new tab).
async function _transitionToDashboard() {
    if (!_overlayEl) return;
    renderOverlayState(STATE_HOME);
}

async function openOverlay() {
    if (_overlayEl) return;
    try { window.__comconRemeasureSidebar?.(); } catch (_) {}

    const overlay = document.createElement("div");
    overlay.className = "cc-overlay";
    _overlayEl = overlay;

    const onKey = (e) => { if (e.key === "Escape") closeOverlay(); };
    overlay._onKey = onKey;
    document.addEventListener("keydown", onKey);

    document.body.appendChild(overlay);
    document.getElementById("cc-btn")?.classList.add("cc-active");

    fetch("/comcon/reconnect", { method: "POST" }).catch(() => {});
    await showForCurrentState();
}

// The one choice of what the open overlay shows: the pairing box, the sign-in states, else the Comcon card.
async function showForCurrentState() {
    const status = await fetchStatus(true);
    if (status === false) return;                       // refused or failed: its card is on screen
    if (status === "unpaired") {
        renderOverlayState(await _unpairedState());
        return;
    }

    // ComfyUI stopped with its page still open: nothing is known, so never the welcome card
    if (_facts.reachable === false && (!_facts.signedIn || _reloginRequired)) {
        renderOverlayState(STATE_ERROR, { message: NOT_RESPONDING });
        return;
    }

    // logged_in is false while the server is out of reach: that computer gets its card, which says so
    if (!_facts.signedIn || _reloginRequired) {
        try {
            const sr = await fetch("/comcon/status").then(r => r.json());
            if (sr.user_email) {
                renderOverlayState(STATE_EXPIRED);
            } else {
                renderOverlayState(STATE_WELCOME);
            }
        } catch (_) {
            renderOverlayState(STATE_WELCOME);
        }
        return;
    }

    renderOverlayState(STATE_HOME);
}

// A browser without a session: the Link click after a confirmed sign-in, the code box when the node asked for
// it (never-linked worker, browser on another computer), else the usual sign-in.
async function _unpairedState() {
    try {
        const ps = await fetch("/comcon/pair/state").then(r => r.json());
        const step = signInStep(ps);             // the one reading of this browser's sign-in step (pair_state.js)
        if (step === "pair") return STATE_PAIR;  // step 2.5: the code before the Link click
        if (step === "link") { _relink = ps.relink === true; return STATE_LINK; }
        if (mustSignInAgain(ps.linked ? STATE_LINKED : null, ps.relogin)) return STATE_EXPIRED;
        if (ps.linked) return STATE_LINKED;      // linked worker, this browser has no session: no Sign out here
    } catch (_) { /* the sign-in */ }
    return STATE_WELCOME;
}

// 2.3.90: signing in here exists only to link this worker. Not linked = signed out: closing the panel or
// leaving the page drops the waiting link (POST /comcon/unpair drops the session and the link cookie).
function _dropLink() {
    try { navigator.sendBeacon ? navigator.sendBeacon("/comcon/unpair") : fetch("/comcon/unpair", { method: "POST", keepalive: true }); }
    catch (_) { /* the link expires by itself */ }
}
window.addEventListener("pagehide", () => { if (_currentState === STATE_LINK && _paired !== true) _dropLink(); });

function closeOverlay() {
    if (!_overlayEl) return;
    if (_currentState === STATE_LINK && _paired !== true) _dropLink();
    document.removeEventListener("keydown", _overlayEl._onKey);
    _overlayEl.remove();
    _overlayEl = null;
    _currentState = null;
    document.getElementById("cc-btn")?.classList.remove("cc-active");
}


function buildAuthForm(defaultTab = "login", initialError = "", initialEmail = "") {
    let isRegister = defaultTab === "register" || defaultTab === "signup";

    const wrap = document.createElement("div");
    wrap.className = "cc-auth-wrap cc-auth-panel";

    const logoRow = _logoRow();

    const title = document.createElement("div");
    title.className = "cc-auth-title";
    title.textContent = isRegister ? "Create Account" : "Log in to Comcon";

    const subtitle = document.createElement("div");
    subtitle.className = "cc-auth-subtitle";
    subtitle.textContent = isRegister ? "Sign up to connect this machine" : "Connect this machine to your account";

    const form = document.createElement("div");
    form.className = "cc-auth-form";

    const emailInput = document.createElement("input");
    emailInput.className = "cc-auth-input";
    emailInput.type = "email";
    emailInput.placeholder = "Email";
    emailInput.autocomplete = "email";
    emailInput.value = initialEmail || "";

    const passInput = document.createElement("input");
    passInput.className = "cc-auth-input";
    passInput.type = "password";
    passInput.placeholder = "Password";
    passInput.autocomplete = "current-password";

    const confirmInput = document.createElement("input");
    confirmInput.className = "cc-auth-input";
    confirmInput.type = "password";
    confirmInput.placeholder = "Confirm Password";
    confirmInput.autocomplete = "new-password";
    confirmInput.style.display = isRegister ? "" : "none";
    if (isRegister) passInput.autocomplete = "new-password";

    const errorEl = document.createElement("div");
    errorEl.className = "cc-auth-error";

    const submitBtn = document.createElement("button");
    submitBtn.className = "cc-auth-btn";
    submitBtn.textContent = isRegister ? "Create Account" : "Log In";

    const switchWrap = document.createElement("div");
    switchWrap.className = "cc-auth-switch";

    form.append(emailInput, passInput, confirmInput, errorEl, submitBtn, switchWrap);
    wrap.append(logoRow, title, subtitle, form);

    // ── OAuth social buttons ────────────────────────────────────
    const divider = document.createElement("div");
    divider.className = "cc-auth-divider";
    const dividerSpan = document.createElement("span");
    dividerSpan.textContent = "or";
    divider.appendChild(dividerSpan);

    const socialWrap = document.createElement("div");
    socialWrap.className = "cc-auth-social-btns";

    const googleBtn = document.createElement("button");
    googleBtn.type = "button";
    googleBtn.className = "cc-social-btn cc-social-btn-google";
    googleBtn.innerHTML = `<svg viewBox="0 0 24 24" width="18" height="18"><path fill="#4285F4" d="M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92c-.26 1.37-1.04 2.53-2.21 3.31v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.09z"/><path fill="#34A853" d="M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z"/><path fill="#FBBC05" d="M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.07H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.93l2.85-2.22.81-.62z"/><path fill="#EA4335" d="M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 7.07l3.66 2.84c.87-2.6 3.3-4.53 6.16-4.53z"/></svg> Continue with Google`;

    const githubBtn = document.createElement("button");
    githubBtn.type = "button";
    githubBtn.className = "cc-social-btn cc-social-btn-github";
    githubBtn.innerHTML = `<svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor"><path d="M12 2C6.477 2 2 6.484 2 12.017c0 4.425 2.865 8.18 6.839 9.504.5.092.682-.217.682-.483 0-.237-.008-.868-.013-1.703-2.782.605-3.369-1.343-3.369-1.343-.454-1.158-1.11-1.466-1.11-1.466-.908-.62.069-.608.069-.608 1.003.07 1.531 1.032 1.531 1.032.892 1.53 2.341 1.088 2.91.832.092-.647.35-1.088.636-1.338-2.22-.253-4.555-1.113-4.555-4.951 0-1.093.39-1.988 1.029-2.688-.103-.253-.446-1.272.098-2.65 0 0 .84-.27 2.75 1.026A9.564 9.564 0 0112 6.844c.85.004 1.705.115 2.504.337 1.909-1.296 2.747-1.027 2.747-1.027.546 1.379.202 2.398.1 2.651.64.7 1.028 1.595 1.028 2.688 0 3.848-2.339 4.695-4.566 4.943.359.309.678.92.678 1.855 0 1.338-.012 2.419-.012 2.747 0 .268.18.58.688.482A10.019 10.019 0 0022 12.017C22 6.484 17.522 2 12 2z"/></svg> Continue with GitHub`;

    socialWrap.append(googleBtn, githubBtn);
    wrap.append(divider, socialWrap);

    async function handleOAuthBtn(provider) {
        try {
            const btn = provider === "google" ? googleBtn : githubBtn;
            const origHTML = btn.innerHTML;
            btn.disabled = true;
            btn.style.opacity = "0.6";

            // The popup navigates to start ITSELF (top-level, first-party), so the node's
            // single-use flow cookie is set even when this panel is inside a
            // cross-site iframe; start answers 302 to the provider. Opened
            // synchronously in the click, so popup blockers allow it.
            const popup = window.open(`/comcon/oauth/${provider}/start?nav=1`, "comcon-oauth",
                "width=500,height=700,scrollbars=yes,resizable=yes");
            if (!popup) throw new Error("popup_blocked");
            btn.innerHTML = `<span style="opacity:0.7">Connecting with ${provider === "google" ? "Google" : "GitHub"}…</span>`;

            // 2.3.91: read the node's sign-in state while the popup is open (pair_state.js), so the panel moves on
            // the moment the sign-in lands even if the popup stays open or hidden; the popup closing with nothing
            // landed is the "gave up" signal. Not postMessage: a targetOrigin mismatch silently drops it when the
            // opener is http://127.0.0.1:8188 and the target is https://comcon.run.
            const { outcome } = await waitForSignIn({
                popup,
                readState: async () => {
                    const r = await fetch("/comcon/pair/state", { cache: "no-store" });
                    if (!r.ok) throw new Error(`pair/state ${r.status}`);
                    return r.json();
                },
                stillWaiting: () => btn.isConnected,
            });
            if (outcome === "gone") return;                 // the panel already left this form
            if (outcome === "signed_in") {
                await fetchStatus();
                renderOverlayState(await _unpairedState());
                return;
            }
            btn.disabled = false;
            btn.style.opacity = "";
            btn.innerHTML = origHTML;
            errorEl.textContent = outcome === "timeout"
                ? "Sign-in timed out. Please try again."
                : "Sign-in failed. Please try again.";
        } catch (e) {
            comconLog.error("SIGN_IN_FAILED", e);
            const msg = e.message === "popup_blocked"
                ? "Popup was blocked. Please allow popups for this page."
                : "Sign-in unavailable. Please try email/password.";
            errorEl.textContent = msg;
        }
    }

    googleBtn.addEventListener("click", () => handleOAuthBtn("google"));
    githubBtn.addEventListener("click", () => handleOAuthBtn("github"));

    // Toggle between login and register mode
    function setMode(register) {
        isRegister = register;
        errorEl.textContent = "";
        if (register) {
            title.textContent = "Create Account";
            subtitle.textContent = "Sign up to connect this machine";
            confirmInput.style.display = "";
            passInput.autocomplete = "new-password";
            submitBtn.textContent = "Create Account";
            switchWrap.textContent = "";
            const backLink = document.createElement("button");
            backLink.className = "cc-auth-link";
            backLink.textContent = "Back to Login";
            backLink.addEventListener("click", () => setMode(false));
            switchWrap.append(document.createTextNode("Already have an account? "), backLink);
        } else {
            title.textContent = "Log in to Comcon";
            subtitle.textContent = "Connect this machine to your account";
            confirmInput.style.display = "none";
            confirmInput.value = "";
            passInput.autocomplete = "current-password";
            submitBtn.textContent = "Log In";
            switchWrap.textContent = "";
            const createLink = document.createElement("button");
            createLink.className = "cc-auth-link";
            createLink.textContent = "Create Account";
            createLink.addEventListener("click", () => setMode(true));
            switchWrap.append(document.createTextNode("No account? "), createLink);
        }
    }

    // Initialize switch link for the current mode
    setMode(isRegister);
    // After setMode, which clears the line: a failed sign-in must stay visible.
    errorEl.textContent = initialError;

    // Submit handler
    async function handleSubmit() {
        const email = emailInput.value.trim();
        const password = passInput.value;
        errorEl.textContent = "";

        if (!email || !password) {
            errorEl.textContent = "Email and password are required.";
            return;
        }
        if (isRegister) {
            if (password !== confirmInput.value) {
                errorEl.textContent = "Passwords do not match.";
                return;
            }
            if (password.length < 8) {
                errorEl.textContent = "Password must be at least 8 characters.";
                return;
            }
        }

        submitBtn.disabled = true;
        submitBtn.innerHTML = '<span class="cc-auth-spinner"></span>' +
            (isRegister ? "Creating account..." : "Logging in...");

        const _isRegister = isRegister;
        renderOverlayState(STATE_LOADING, {
            text: _isRegister ? "Creating your account…" : "Signing in…"
        });

        try {
            const endpoint = _isRegister ? "/comcon/auth/register" : "/comcon/auth/login";
            const r = await fetch(endpoint, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ email, password }),
            });
            const d = await r.json();

            if (!r.ok) {
                renderOverlayState(
                    _isRegister ? STATE_REGISTER : STATE_LOGIN,
                    { error: d.error || d.detail || "Something went wrong. Please try again.", email }
                );
                return;
            }

            if (_isRegister && d.verify_email) {
                renderOverlayState(STATE_VERIFY, { email: d.email });
                return;
            }

            if (d.link) {
                _relink = d.relink === true;
                await fetchStatus();
                renderOverlayState(d.code ? STATE_PAIR : STATE_LINK);   // the code only for a never-linked LAN worker
                return;
            }
            // Success — refresh status to get cloud_token, then transition to dashboard
            await fetchStatus();
            await _transitionToDashboard();
        } catch (err) {
            renderOverlayState(
                _isRegister ? STATE_REGISTER : STATE_LOGIN,
                { error: "Could not reach server. Check your connection.", email }
            );
        }
    }

    submitBtn.addEventListener("click", handleSubmit);
    // Enter key submits from any input
    [emailInput, passInput, confirmInput].forEach(input => {
        input.addEventListener("keydown", (e) => {
            if (e.key === "Enter") handleSubmit();
        });
    });

    return wrap;
}


function buildNetworkErrorState(message) {
    const el = document.createElement("div");
    el.className = "cc-auth-panel";

    el.appendChild(_logoRow());

    const icon = document.createElement("div");
    icon.style.cssText = "font-size: 32px; margin-bottom: 4px;";
    icon.textContent = "\u26A0";
    el.appendChild(icon);

    const h = document.createElement("div");
    h.className = "cc-auth-headline";
    h.textContent = "Can\u2019t reach Comcon";
    el.appendChild(h);

    const body = document.createElement("div");
    body.className = "cc-auth-body-text";
    body.textContent = message;
    el.appendChild(body);

    const retryBtn = document.createElement("button");
    retryBtn.className = "cc-btn-primary";
    retryBtn.textContent = "Retry";
    retryBtn.addEventListener("click", () => {
        closeOverlay();
        openOverlay();
    });
    el.appendChild(retryBtn);

    const closeBtn = document.createElement("button");
    closeBtn.className = "cc-btn-secondary";
    closeBtn.textContent = "Close";
    closeBtn.addEventListener("click", () => closeOverlay());
    el.appendChild(closeBtn);

    return el;
}

function buildRemoteState(url) {
    const el = document.createElement("div");
    el.className = "cc-auth-panel";

    el.appendChild(_logoRow());

    const body = document.createElement("div");
    body.className = "cc-auth-body-text";
    body.textContent = "The Comcon panel opens only on the computer that runs ComfyUI. From here, use the dashboard in its own tab.";
    el.appendChild(body);

    if (/^https?:\/\//.test(String(url || ""))) {
        const link = document.createElement("a");
        link.className = "cc-btn-primary";
        link.textContent = "Open dashboard";
        link.href = url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.style.cssText = "display:block;text-align:center;text-decoration:none;";
        el.appendChild(link);
    }

    const closeBtn = document.createElement("button");
    closeBtn.className = "cc-btn-secondary";
    closeBtn.textContent = "Close";
    closeBtn.addEventListener("click", () => closeOverlay());
    el.appendChild(closeBtn);

    return el;
}

// 2.3.89: the pairing box (POST /comcon/pair). The code is never in a page or an answer: only in the terminal.
// 2.3.90: one click after a sign-in the Comcon server confirmed for this worker; it makes this browser's session.
function buildLinkState() {
    const el = document.createElement("div");
    el.className = "cc-auth-panel";
    el.appendChild(_logoRow());
    async function press(btn) {
        btn.dataset.pressed = "1";
        btn.disabled = true;
        const tab = window.open("", "_blank");          // inside the click, so no popup blocker; filled in below
        if (tab) tab.opener = null;
        let why = "Sign-in failed. Please try again.";
        try {
            const r = await fetch("/comcon/link", { method: "POST" });
            if (r.ok) {
                _paired = true;
                await fetchStatus();
                if (tab) tab.location.href = dashboardHref(); else window.open(dashboardHref(), "_blank", "noopener,noreferrer");
                closeOverlay();                 // linked: the panel shows Open dashboard next time
                return;
            }
        } catch (_) { why = "Could not reach server. Check your connection."; }
        if (tab) tab.close();
        renderOverlayState(STATE_LOGIN, { error: why });
    }
    buildLinkStatus(el, { label: _relink ? "Open dashboard" : LINK_COPY.button, press }, true);
    const signOut = document.createElement("button");
    signOut.className = "cc-btn-secondary";
    signOut.textContent = LINK_COPY.signOut;
    signOut.addEventListener("click", async () => { _dropLink(); await fetchStatus(); renderOverlayState(await _unpairedState()); });
    el.appendChild(signOut);
    return el;
}

// A linked worker in a browser without a session: nothing to sign in to here, and no account detail is shown.
function buildLinkedState() {
    const el = document.createElement("div");
    el.className = "cc-auth-panel";
    el.appendChild(_logoRow());
    const line = document.createElement("div");
    line.className = "cc-auth-body-text";
    line.textContent = LINK_COPY.linked;
    el.appendChild(line);
    buildLinkStatus(el, { label: "Open dashboard",
                          press: () => { window.open(dashboardHref(), "_blank", "noopener,noreferrer"); } }, false);
    const note = document.createElement("div");
    note.className = "cc-auth-note";
    note.textContent = LINK_COPY.unlink;
    el.appendChild(note);
    return el;
}

function buildPairState() {
    const el = document.createElement("div");
    el.className = "cc-auth-panel";
    el.appendChild(_logoRow());

    const title = document.createElement("div");
    title.className = "cc-auth-headline";
    title.textContent = PAIR_COPY.title;
    el.appendChild(title);


    const body = document.createElement("div");
    body.className = "cc-auth-body-text";
    body.textContent = PAIR_COPY.body;
    el.appendChild(body);

    const form = document.createElement("form");
    form.className = "cc-auth-form";
    const input = document.createElement("input");
    input.className = "cc-auth-input";
    input.type = "text";
    input.autocomplete = "off";
    input.spellcheck = false;
    input.maxLength = 12;
    input.placeholder = PAIR_COPY.placeholder;
    input.setAttribute("aria-label", PAIR_COPY.title);
    const error = document.createElement("div");
    error.className = "cc-auth-error";
    error.setAttribute("role", "alert");
    error.style.display = "none";
    const btn = document.createElement("button");
    btn.type = "submit";
    btn.className = "cc-btn-primary";
    btn.textContent = PAIR_COPY.button;
    form.append(input, error, btn);
    el.appendChild(form);

    form.addEventListener("submit", async (e) => {
        e.preventDefault();
        btn.disabled = true;
        let why = "wrong";
        try {
            const r = await fetch("/comcon/pair", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ code: input.value }),
            });
            if (r.ok) {
                _paired = true;
                let linkWaits = false;
                try { linkWaits = (await fetch("/comcon/pair/state").then(r2 => r2.json())).link === true; } catch (_) {}
                if (linkWaits) { await fetchStatus(); renderOverlayState(STATE_LINK); return; }   // then "Link and open dashboard"
                await showForCurrentState();
                return;
            }
            try { why = (await r.json()).error || "wrong"; } catch (_) { why = "wrong"; }
        } catch (_) {
            why = "wrong";
        }
        btn.disabled = false;
        input.value = "";
        error.textContent = PAIR_ERROR[why] || PAIR_COPY.wrong;
        error.style.display = "block";
        input.focus();
    });

    const why = document.createElement("div");
    why.className = "cc-auth-note";
    why.textContent = PAIR_COPY.why;
    el.appendChild(why);

    const hint = document.createElement("div");
    hint.className = "cc-auth-note";
    hint.textContent = PAIR_COPY.noTerminal;
    el.appendChild(hint);

    setTimeout(() => input.focus(), 0);
    return el;
}

// Signed in (2.3.90): Open dashboard (a new tab, through the node) and Sign out (ends this browser's session).
function buildHomeState() {
    const el = document.createElement("div");
    el.className = "cc-auth-panel";
    el.appendChild(_logoRow());

    buildLinkStatus(el, { label: "Open dashboard", press: () => { void openDashboardTab(); } }, true);

    const signOut = document.createElement("button");
    signOut.className = "cc-btn-secondary";
    signOut.textContent = LINK_COPY.signOut;
    signOut.addEventListener("click", async () => {
        // as in 2.3.88: Sign out signs this worker out of the account (the worker goes offline, keeps its machine
        // identity; signing in again re-links it) and ends every browser session here (auth/logout)
        let failed = "";
        try {
            const r = await fetch("/comcon/auth/logout", { method: "POST" });
            if (r.status >= 500) {
                failed = "Something went wrong. Please try again.";
                failed = (await r.json()).error || failed;   // the node's own sentence: what to do about it
            }
        } catch (_) { /* no answer, or no JSON in it */ }
        try { await fetch("/comcon/unpair", { method: "POST" }); } catch (_) {}
        _paired = false;
        _loggedIn = false;
        _email = "";
        await fetchStatus();
        if (failed) renderOverlayState(STATE_LOGIN, { error: failed });
        else renderOverlayState(await _unpairedState());
    });
    el.appendChild(signOut);

    return el;
}

function buildErrorState() {
    const wrap = document.createElement("div");
    wrap.className = "cc-error";
    wrap.innerHTML = `
        <div class="cc-error-cmark"></div>
        <div class="cc-error-title">Dashboard not configured</div>
        <div class="cc-error-body">
            Set <code>server_url</code> in <code>comcon_config.json</code> to your
            Comcon server address, then restart ComfyUI.
        </div>
        <div class="cc-error-code">Config location: %APPDATA%/Comcon/ (Win) · ~/.config/Comcon/ (Linux) · ~/Library/Application Support/Comcon/ (Mac)</div>
    `;
    return wrap;
}

// ---------------------------------------------------------------------------
// Sidebar button injection
// ---------------------------------------------------------------------------

function buildButton() {
    const btn = document.createElement("button");
    btn.id = "cc-btn";
    btn.title = "Comcon";

    const icon = document.createElement("div");
    icon.className = "cc-icon";

    const dot = document.createElement("div");
    dot.id = "cc-update-dot";
    dot.title = "Update available";
    if (_updateAvailable) dot.style.display = "block";
    icon.appendChild(dot);

    const statusDot = document.createElement("div");
    statusDot.id = "cc-status-dot";
    statusDot.style.display = "none";
    icon.appendChild(statusDot);

    const label = document.createElement("span");
    label.textContent = "Comcon";

    btn.append(icon, label);
    btn.addEventListener("click", async () => {
        if (_overlayEl) {
            closeOverlay();
        } else {
            try { await fetch("/comcon/reconnect", { method: "POST" }); } catch (_) {}
            await fetchStatus();
            openOverlay();
        }
    });
    updateStatusDot();
    return btn;
}

// The element in the vertical bar that holds the Templates button. Newer ComfyUI
// wraps that button in a horizontal row; a sibling inside the row would make the
// row twice as wide as the bar (both icons cut off).
function sidebarSlot(el) {
    for (let up = 0; up < 3; up++) {
        const parent = el.parentElement;
        if (!parent || parent === document.body) break;
        const style = getComputedStyle(parent);
        if (!style.display.endsWith("flex") || !(style.flexDirection || "row").startsWith("row")) break;
        el = parent;
    }
    return el;
}

// The logo dot shows from page load: buildButton() colours it before the button is in the DOM, so
// once it is, colour it and ask for the state now (the 10-s poll keeps it current).
function _dotFromLoad() {
    updateStatusDot();
    void fetchStatus();
}

// A pop-up (ComfyUI opens its Templates one on a first visit) takes our button away when it closes.
const inPopup = (el) => !!el.closest('[role="dialog"], [aria-modal="true"], dialog, .p-dialog');

// `again`: ComfyUI redrew its bar without our button. Then only a Templates BUTTON will do: while
// the bar is hidden, the looser matches below could find some other part of the page.
function tryInjectButton(again = false) {
    if (_injected && document.getElementById("cc-btn")) return true;
    _injected = false;
    document.getElementById("cc-btn")?.remove();

    const btn = buildButton();

    // Strategy 1: insert after the Templates button (title/text match)
    const allBtns = Array.from(
        document.querySelectorAll(again ? "button" : "button, li[role='tab'], li[role='menuitem']")
    ).filter(b => !inPopup(b));
    const templateBtn = allBtns.findLast(b => {
        const t = (b.title || b.getAttribute("aria-label") || b.textContent || "")
            .toLowerCase().trim();
        return t.includes("template") && !t.includes("comcon");
    });
    if (templateBtn) {
        sidebarSlot(templateBtn).insertAdjacentElement("afterend", btn);
        _injected = true;
        _dotFromLoad();
        return true;
    }

    if (again) return false;

    // Strategy 2: append to any sidebar container
    const first = (sel) => Array.from(document.querySelectorAll(sel)).find(el => !inPopup(el));
    const sidebar =
        first(".side-bar-tab-bar") ||
        first('[class*="sideBar"]')  ||
        first('[class*="sidebar"]')  ||
        first(".p-tabmenu-nav")       ||
        first('[role="tablist"]');
    if (sidebar) {
        sidebar.appendChild(btn);
        _injected = true;
        _dotFromLoad();
        return true;
    }

    return false;
}

// ---------------------------------------------------------------------------
// Extension entry point
// ---------------------------------------------------------------------------

app.registerExtension({
    name: "Comcon.Launcher",

    async setup() {
        injectStyles();

        // Initial status fetch
        await fetchStatus();

        // Refresh dashboard URL every 10 s (handles config changes without restart)
        _statusInterval = setInterval(async () => {
            if (!document.getElementById("cc-btn")) tryInjectButton(true);
            await fetchStatus();
            if (_overlayEl && mustSignInAgain(_currentState, _reloginRequired)) renderOverlayState(STATE_EXPIRED);
        }, 10_000);

        // Clean up poll interval and panel if the ComfyUI tab is closed
        window.addEventListener("beforeunload", () => {
            if (_statusInterval !== null) {
                clearInterval(_statusInterval);
                _statusInterval = null;
            }
            if (_overlayEl) closeOverlay();
        });

        // Inject sidebar button after Templates — retry until ComfyUI sidebar renders
        if (!tryInjectButton()) {
            let attempts = 0;
            const timer = setInterval(() => {
                attempts++;
                if (tryInjectButton() || attempts > 80) {
                    clearInterval(timer);
                    if (attempts > 80) {
                        comconLog.diag(
                            "Could not inject sidebar button. " +
                            "Buttons found:",
                            Array.from(document.querySelectorAll("button"))
                                .map(b => b.title || b.textContent?.trim().slice(0, 20))
                                .filter(Boolean)
                        );
                    }
                }
            }, 250);
        }

        // Auto-open the welcome overlay ONCE per browser while not signed in, so a
        // new user finds Comcon; after that only the sidebar button opens it.
        if (!_welcomeShown && !_loggedIn && !_workerLinked && !welcomeSeen()) {
            _welcomeShown = true;
            markWelcomeSeen();
            setTimeout(() => {
                if (!_overlayEl) openOverlay();
            }, 800);
        }
    },
});
