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
 *   GET /comcon/open-dashboard  →  the node opens the dashboard, signed in, in this computer's browser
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
let _connectionDetail = "";  // why the link is (not) up
let _bootAutostart = null;   // NODE-BOOT-AUTOSTART: /comcon/status boot_autostart block
let _connected       = null;   // null = initial/unknown, true = connected, false = disconnected
let _updateAvailable = false;
let _loggedIn        = false;
let _overlayEl       = null;
let _injected        = false;
let _telemetryEnabled = true;  // default, updated from status
let _statusInterval  = null;   // setInterval handle for fetchStatus polling
let _welcomeShown    = false;  // prevent repeat auto-open per page load
let _paired          = null;   // 2.3.89: null = unknown, false = /comcon/status answered 401 (pairing_required)
let _wasPaired       = false;  // this page was paired before (the session ended since: P16)
let _pairShown       = false;  // auto-open the pairing box once per page load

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
    paired:     "This browser is paired.",                                                        // P13
    unpair:     "Unpair this browser",                                                            // P14
    another:    "Pair another browser",                                                           // P15
    newCode:    "A new code is in the terminal window.",                                          // P15
    ended:      "Pair this browser again to keep using Comcon here.",                             // P16
};
const PAIR_ERROR = { wrong: PAIR_COPY.wrong, expired: PAIR_COPY.expired, renewed: PAIR_COPY.renewed,
                     locked: PAIR_COPY.locked, wait: PAIR_COPY.wait, no_code: PAIR_COPY.expired };
const LLM_HOSTS_COPY = {
    label:  "Model servers on your network",                                                      // P17
    help:   "Comi may use a model server on this computer. To use one on another computer, add its address here.", // P18
    field:  "One address per line, for example 192.168.0.20",                                    // P19
    save:   "Save",                                                                               // P20
    refused: "Enter only a host name or IP address, without http:// or a port.",                  // P21
};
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
const STATE_PAIR       = "pair";       // 2.3.89: this browser is not paired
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

// Returns false when the node refuses this page (the panel shows why).
async function fetchStatus() {
    try {
        const r = await fetch("/comcon/status");
        if (r.status === 401) {
            // 2.3.89: every panel route needs this browser's pairing session first.
            _paired = false;
            if (_overlayEl && _currentState !== STATE_PAIR) renderOverlayState(STATE_PAIR);
            updateStatusDot();
            return false;
        }
        if (!r.ok) {
            // A 403 with {"policy":"PAGE"} is not "not responding" -- this page was opened
            // through a name the node cannot trust (e.g. a hostname: DNS-rebinding
            // defence). Say how to reach it instead.
            let message = "ComfyUI is not responding. Make sure ComfyUI is running and the Comcon node is installed.";
            if (r.status === 403) {
                let body = null;
                try { body = await r.json(); } catch (_) { body = null; }
                if (body && body.policy === "PAGE") {
                    if (isIpHost(location.hostname)) {
                        // Another computer on the network: the node answers the panel only on its own machine.
                        if (_overlayEl) renderOverlayState(STATE_REMOTE, { url: `${DEFAULT_DASHBOARD_ORIGIN}/dashboard` });
                        updateStatusDot();
                        return false;
                    }
                    const port = location.port || (location.protocol === "https:" ? "443" : "80");
                    message = `Open ComfyUI at http://localhost:${port} (or this machine's IP address) to use Comcon. ` +
                        "For your security the Comcon panel does not work through a hostname.";
                }
            }
            if (_overlayEl) {
                renderOverlayState(STATE_ERROR, { message });
            }
            updateStatusDot();
            return false;
        }
        const d = await r.json();
        _paired = true;
        _wasPaired = true;
        _dashboardUrl    = d.dashboard_url    || "";
        _connected       = d.connected        || false;
        _connectionDetail = d.connection_detail || "";
        _updateAvailable = d.update_available || false;
        _loggedIn        = d.logged_in        || false;
        if (d.telemetry_enabled !== undefined) _telemetryEnabled = d.telemetry_enabled;
        if (d.boot_autostart) _bootAutostart = d.boot_autostart;
        // Toggle brand dot badge on sidebar icon
        const dot = document.getElementById("cc-update-dot");
        if (dot) dot.style.display = _updateAvailable ? "block" : "none";
        updateStatusDot();
    } catch (_) {
        // Node not ready yet — will retry on next poll
        updateStatusDot();
    }
}

// Human text for the node's single connection
// authority (state.connection_detail, served by /comcon/status).
const CONNECTION_DETAIL_TEXT = {
    connecting:           "Connecting to comcon.run…",
    backend_unreachable:  "Can't reach comcon.run — retrying automatically.",
    auth_rejected:        "comcon.run refused this worker's credentials. Log in again from this panel.",
    clock_skew:           "comcon.run refused the connection: this computer's clock is wrong. Turn on automatic date & time.",
    duplicate_connection: "Another ComfyUI on this machine is already connected with the same worker.",
    not_registered:       "This worker isn't linked to an account. Log in from this panel.",
    removed_from_account: "This worker was removed from your account. Re-add it from the dashboard.",
    not_configured:       "Not logged in. Log in from this panel to connect.",
    // core/config.INSECURE_SERVER_MESSAGE (pinned equal by test_nodepub_secure_server.py)
    insecure_server:      "Comcon needs a secure (https) server address. Check server_url in comcon_config.json.",
    loop_restarting:      "Connection restarting…",
};

function updateStatusDot() {
    const dot = document.getElementById("cc-status-dot");
    if (!dot) return;
    dot.title = _connected === true ? "" : (CONNECTION_DETAIL_TEXT[_connectionDetail] || "Disconnected from comcon.run");
    if (_connected === true) {
        // No problem — hide the dot entirely
        dot.style.display = "none";
    } else if (_connected === false) {
        // Disconnected — show red
        dot.style.display = "block";
        dot.style.background = "#ef4444";
    } else {
        // null — boot/unknown — show grey
        dot.style.display = "block";
        dot.style.background = "#6b7280";
    }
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

        /* ── Overlay — narrow drawer (auth states) ─────────────── */
        .cc-overlay {
            position: fixed;
            top: 0;
            left: var(--cc-comfy-sidebar-w, 64px);
            width: 400px;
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
    sub.textContent = "Batch generations, remote monitoring, and more \u2014 right from your browser.";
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

function buildLoadingState(text = "Connecting to Comcon…") {
    const el = document.createElement("div");
    el.className = "cc-loading-state";
    el.innerHTML = `<div class="cc-loading-dot"></div><div>${text}</div>`;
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
            _overlayEl.appendChild(buildAuthForm("login", opts && opts.error));
            break;
        case STATE_REGISTER:
            _overlayEl.appendChild(buildAuthForm("register", opts && opts.error));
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

// 2.3.89: the dashboard is never framed here. The node opens it, signed in, in this computer's browser
// (GET /comcon/open-dashboard keeps the one-time sign-in link out of this page); a machine without a browser
// the node can open gets the plain dashboard in a new tab from here.
async function openDashboardTab() {
    let status = null;
    try {
        const r = await fetch("/comcon/open-dashboard");
        if (r.status === 401) { _paired = false; renderOverlayState(STATE_PAIR); return; }
        status = (await r.json()).status;
    } catch (_) { status = null; }
    if (status !== "opened" && status !== "opened_plain" && status !== "opened_login") {
        window.open(_dashboardUrl || `${DEFAULT_DASHBOARD_ORIGIN}/dashboard`, "_blank", "noopener,noreferrer");
    }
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
    if (await fetchStatus() === false) {
        if (_paired === false && _currentState !== STATE_PAIR) renderOverlayState(STATE_PAIR);
        return;
    }

    if (!_loggedIn) {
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

function closeOverlay() {
    if (!_overlayEl) return;
    document.removeEventListener("keydown", _overlayEl._onKey);
    _overlayEl.remove();
    _overlayEl = null;
    _currentState = null;
    document.getElementById("cc-btn")?.classList.remove("cc-active");
}


function buildAuthForm(defaultTab = "login", initialError = "") {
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

            // Poll popup.closed every 500ms rather than listening for postMessage
            // (a targetOrigin mismatch silently drops the message when the opener
            // is http://127.0.0.1:8188 and the target is https://comcon.run).
            let pollCount = 0;
            const maxPolls = 240; // 2 minutes at 500ms
            const pollId = setInterval(async () => {
                pollCount++;
                if (!popup.closed && pollCount < maxPolls) return;
                clearInterval(pollId);

                if (pollCount >= maxPolls && !popup.closed) {
                    // Timed out — close popup and restore button
                    try { popup.close(); } catch (_) {}
                    btn.disabled = false;
                    btn.style.opacity = "";
                    btn.innerHTML = origHTML;
                    errorEl.textContent = "OAuth timed out. Please try again.";
                    return;
                }

                // Popup closed — check if login succeeded by fetching status
                try {
                    const sr = await fetch("/comcon/status").then(r2 => r2.json());
                    if (sr.logged_in) {
                        renderOverlayState(STATE_LOADING, {
                            text: `Connecting with ${provider === "google" ? "Google" : "GitHub"}…`
                        });
                        await fetchStatus();
                        _transitionToDashboard();
                    } else {
                        btn.disabled = false;
                        btn.style.opacity = "";
                        btn.innerHTML = origHTML;
                        errorEl.textContent = "Sign-in failed. Please try again.";
                    }
                } catch (_) {
                    btn.disabled = false;
                    btn.style.opacity = "";
                    btn.innerHTML = origHTML;
                    errorEl.textContent = "Sign-in failed. Please try again.";
                }
            }, 500);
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
                    { error: d.error || d.detail || "Something went wrong. Please try again." }
                );
                return;
            }

            if (_isRegister && d.verify_email) {
                renderOverlayState(STATE_VERIFY, { email: d.email });
                return;
            }

            // Success — refresh status to get cloud_token, then transition to dashboard
            await fetchStatus();
            await _transitionToDashboard();
        } catch (err) {
            renderOverlayState(
                _isRegister ? STATE_REGISTER : STATE_LOGIN,
                { error: "Could not reach server. Check your connection." }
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
function buildPairState() {
    const el = document.createElement("div");
    el.className = "cc-auth-panel";
    el.appendChild(_logoRow());

    const title = document.createElement("div");
    title.className = "cc-auth-headline";
    title.textContent = PAIR_COPY.title;
    el.appendChild(title);

    if (_wasPaired) {
        const ended = document.createElement("div");
        ended.className = "cc-auth-body-text";
        ended.textContent = PAIR_COPY.ended;
        el.appendChild(ended);
    }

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

// Signed in + paired: Open dashboard (a new tab, through the node), this browser's pairing, and the model
// servers this worker may dial (GET/POST /comcon/llm-hosts; the server's choice must be on this list).
function buildHomeState() {
    const el = document.createElement("div");
    el.className = "cc-auth-panel";
    el.appendChild(_logoRow());

    const open = document.createElement("button");
    open.className = "cc-btn-primary";
    open.textContent = "Open dashboard";
    open.addEventListener("click", () => { void openDashboardTab(); });
    el.appendChild(open);

    const paired = document.createElement("div");
    paired.className = "cc-auth-body-text";
    paired.textContent = PAIR_COPY.paired;
    el.appendChild(paired);

    const unpair = document.createElement("button");
    unpair.className = "cc-btn-secondary";
    unpair.textContent = PAIR_COPY.unpair;
    unpair.addEventListener("click", async () => {
        try { await fetch("/comcon/unpair", { method: "POST" }); } catch (_) {}
        _paired = false;
        _wasPaired = false;
        renderOverlayState(STATE_PAIR);
    });
    el.appendChild(unpair);

    const another = document.createElement("button");
    another.className = "cc-btn-secondary";
    another.textContent = PAIR_COPY.another;
    const newCode = document.createElement("div");
    newCode.className = "cc-auth-note";
    newCode.style.display = "none";
    newCode.textContent = PAIR_COPY.newCode;
    another.addEventListener("click", async () => {
        try {
            const r = await fetch("/comcon/pair/new-code", { method: "POST" });
            if (r.ok) newCode.style.display = "block";
        } catch (_) {}
    });
    el.append(another, newCode);

    const label = document.createElement("div");
    label.className = "cc-auth-headline";
    label.textContent = LLM_HOSTS_COPY.label;
    const help = document.createElement("div");
    help.className = "cc-auth-note";
    help.textContent = LLM_HOSTS_COPY.help;
    const hosts = document.createElement("textarea");
    hosts.className = "cc-auth-input";
    hosts.rows = 3;
    hosts.spellcheck = false;
    hosts.placeholder = LLM_HOSTS_COPY.field;
    hosts.setAttribute("aria-label", LLM_HOSTS_COPY.label);
    const refused = document.createElement("div");
    refused.className = "cc-auth-error";
    refused.setAttribute("role", "alert");
    refused.style.display = "none";
    refused.textContent = LLM_HOSTS_COPY.refused;
    const save = document.createElement("button");
    save.className = "cc-btn-secondary";
    save.textContent = LLM_HOSTS_COPY.save;
    save.addEventListener("click", async () => {
        save.disabled = true;
        refused.style.display = "none";
        try {
            const r = await fetch("/comcon/llm-hosts", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ hosts: hosts.value.split("\n").map((h) => h.trim()).filter(Boolean) }),
            });
            const d = await r.json();
            if (r.ok && Array.isArray(d.hosts)) hosts.value = d.hosts.join("\n");
            else refused.style.display = "block";
        } catch (_) {
            refused.style.display = "block";
        }
        save.disabled = false;
    });
    el.append(label, help, hosts, refused, save);
    fetch("/comcon/llm-hosts").then((r) => (r.ok ? r.json() : null)).then((d) => {
        if (d && Array.isArray(d.hosts)) hosts.value = d.hosts.join("\n");
    }).catch(() => {});

    const closeBtn = document.createElement("button");
    closeBtn.className = "cc-btn-secondary";
    closeBtn.textContent = "Close";
    closeBtn.addEventListener("click", () => closeOverlay());
    el.appendChild(closeBtn);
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

function tryInjectButton() {
    if (_injected && document.getElementById("cc-btn")) return true;
    _injected = false;
    document.getElementById("cc-btn")?.remove();

    const btn = buildButton();

    // Strategy 1: insert after the Templates button (title/text match)
    const allBtns = Array.from(
        document.querySelectorAll("button, li[role='tab'], li[role='menuitem']")
    );
    const templateBtn = allBtns.findLast(b => {
        const t = (b.title || b.getAttribute("aria-label") || b.textContent || "")
            .toLowerCase().trim();
        return t.includes("template") && !t.includes("comcon");
    });
    if (templateBtn) {
        sidebarSlot(templateBtn).insertAdjacentElement("afterend", btn);
        _injected = true;
        return true;
    }

    // Strategy 2: append to any sidebar container
    const sidebar =
        document.querySelector(".side-bar-tab-bar") ||
        document.querySelector('[class*="sideBar"]')  ||
        document.querySelector('[class*="sidebar"]')  ||
        document.querySelector(".p-tabmenu-nav")       ||
        document.querySelector('[role="tablist"]');
    if (sidebar) {
        sidebar.appendChild(btn);
        _injected = true;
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
        _statusInterval = setInterval(fetchStatus, 10_000);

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

        // 2.3.89: an unpaired browser gets the pairing box once per page load (the panel and workflow sync
        // need it; jobs keep running without it).
        if (_paired === false && !_pairShown) {
            _pairShown = true;
            setTimeout(() => {
                if (!_overlayEl) openOverlay();
            }, 800);
            return;
        }

        // Auto-open the welcome overlay ONCE per browser while not signed in, so a
        // new user finds Comcon; after that only the sidebar button opens it.
        if (!_welcomeShown && !_loggedIn && !welcomeSeen()) {
            _welcomeShown = true;
            markWelcomeSeen();
            setTimeout(() => {
                if (!_overlayEl) openOverlay();
            }, 800);
        }
    },
});
