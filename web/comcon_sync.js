/**
 * Comcon Live Sync Extension
 *
 * Syncs the Comcon tab's workflow and canvas picture to the Comcon server via
 * the Python node's local HTTP endpoints. Every push goes through one gate
 * (_pushGate): only the proven "Comcon preview" tab is sent, never a tab of the
 * user's own. Three layers notice changes to that tab:
 *
 *   LAYER 1 — loadGraphData patch
 *     Wraps app.loadGraphData(), which ComfyUI calls for EVERY workflow load:
 *       • Startup restore (last open workflow)
 *       • Drag-and-drop a .json file onto the canvas
 *       • File → Open workflow menu
 *       • Tab switching (each tab calls loadGraphData when activated)
 *       • LOAD_WORKFLOW commands we send from Comcon
 *     Without this patch, none of the above would sync to Comcon until the
 *     user manually changed something afterward.
 *
 *   LAYER 2 — graph.afterChange + graphChanged event
 *     LiteGraph fires afterChange on every in-place graph mutation:
 *       • Moving / connecting / disconnecting nodes
 *       • Changing widget values (sliders, dropdowns, text fields)
 *       • Bypassing / renaming nodes
 *     This catches all interactive edits while a workflow is already loaded.
 *
 *   LAYER 3 — hash-based periodic safety net (every 5 seconds)
 *     Every 5 seconds the current workflow is serialized, hashed, and compared
 *     to the last pushed hash. If different, it pushes. This catches:
 *       • Any edge-case ComfyUI build where the above hooks fire differently
 *       • Custom node extensions that modify the graph without triggering events
 *       • Future ComfyUI API changes that break the hook points
 *     It does NOT push if nothing changed (hash is identical), so it is cheap.
 *
 *   POLLING — LOAD_WORKFLOW pull (every 2 seconds)
 *     Polls /comcon/workflow-pull for commands sent from the Comcon frontend.
 *     When a command arrives, it calls app.loadGraphData() which Layer 1 then
 *     picks up and echoes back to confirm the load.
 */
import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";
import { comconLog } from "./comcon_log.js";
import { startPollClock } from "./poll_clock.js";
import { createTabRefresh, dialogIsOpen } from "./tab_refresh.js";
import {
    comconLoadLineage, graphContentHash, installUserInputWatch, loadIntoComconTab, ownedActiveComconGraph,
    proveComconOwnership, refreshComconStamp, settleComconTab,
} from "./comcon_tab.js";
import { apiWorkflowToGraph, unwrapApiWorkflow } from "./comcon_api_graph.js";
import { syncBeaconUrl, syncFetch } from "./comcon_sync_token.js";

const PUSH_ENDPOINT    = "/comcon/workflow-push";

// Detect embedded mode via URL parameter from ComfyEditorPanel.tsx
const _isEmbedded = new URLSearchParams(location.search).get("comcon_embed") === "1";

const PULL_ENDPOINT    = _isEmbedded ? "/comcon/workflow-pull?embed=1" : "/comcon/workflow-pull";

const WORKFLOW_DEBOUNCE_MS  = 500;   // debounce for afterChange / graphChanged
const PNG_DEBOUNCE_MS       = 2000;  // debounce for PNG capture after changes
const SAFETY_NET_INTERVAL   = 5000;  // hash check interval (ms)
const PNG_INTERVAL_MS       = 10_000;// periodic PNG regardless of changes
const POLL_INTERVAL_MS      = 2000;  // LOAD_WORKFLOW poll interval
const PNG_QUALITY           = 0.7;

// ---------------------------------------------------------------------------
// Auth token (belt-and-suspenders alongside the server-side _NO_AUTH_PATHS)
// ---------------------------------------------------------------------------

// No X-Comcon-Token header is sent: no node route reads one, and /comcon/status
// never returns cloud_token.
// This file's own version, sent on every pull so the
// node (and the editor) can tell which comcon_sync.js the tab runs. Pinned
// equal to core/state.py COMCON_VERSION by tests/test_web_version_pin.py.
const COMCON_WEB_VERSION = "2.3.111";
let _embedModeActive = false;
// In embedded mode, suppress all workflow pushes until we receive the first
// LOAD_WORKFLOW command. Without this, ComfyUI's auto-loaded startup workflow
// gets pushed as WORKFLOW_CHANGED, causing the panel to save stale data.
let _embedLoadReceived = false;
// Set to true by checkPendingCommand() while the editor load + fit + capture
// cycle is in progress. Layer-1's loadGraphData patch checks this flag and
// skips its own captureAndPushPng() call to avoid pushing a premature snapshot
// (with the workflow's original uncentered viewport) before _fitNodesToView()
// has run.  Without this guard the frontend polling accepts the T+300ms
// snapshot instead of the fitted T+1300ms one, causing overlay misalignment.
// Counter (not boolean) so nested suppression callers don't prematurely clear.
let _suppressLayerOneCaptureDepth = 0;
function _isLayerOneSuppressed() { return _suppressLayerOneCaptureDepth > 0; }
function _pushLayerOneSuppression() { _suppressLayerOneCaptureDepth += 1; }

// AbortController for the PULL_ENDPOINT poll. The setInterval poll fires
// every POLL_INTERVAL_MS; if a pull stalls (slow network, backend mid-deploy)
// longer than the interval, the next tick would start a second fetch while the
// first is still in flight, piling up overlapping requests. Cancel the prior
// in-flight pull before issuing a new one so at most one is ever outstanding.
// AbortController + fetch{signal} works on both ComfyUI 0.18.1 and 0.20.1 host
// browsers (Chromium) - no version-specific API used.
let _pollAbortController = null;

// Concurrency lock for checkPendingCommand.
//
// The poll fires every POLL_INTERVAL_MS (2000 ms). The /comcon/pending-command
// endpoint returns the SAME pending command on each poll until the ACK arrives,
// and the ACK happens at the END of the handler. On a slow GPU the hi-res
// capture pipeline takes 4-7 seconds, longer than the poll interval. Without
// this lock each poll spawns a NEW handler for the SAME command; their
// `app.loadGraphData` + `_fitNodesToView` + `_captureCanvasAtFactor` calls run
// concurrently on the live canvas, corrupt each other's transforms and produce
// tiny low-res snapshots.
//
// Lock semantics: set `_processingCommandId` at the top of the handler;
// subsequent polls returning the same `cmd_id` return early. Cleared in
// the handler's finally so the next genuinely-new command can be processed.
let _processingCommandId = null;

// The processing lock above cannot see a poll that was ANSWERED before our ACK
// cleared the command but DELIVERED after the handler's finally released the
// lock. Polls are never awaited by the clock (poll_clock.runPollTick), and on a
// busy page (a 453-node hi-res capture on a slow GPU) several are in flight at
// once, so the late one would re-run the SAME load_workflow end to end and ACK
// it again after the editor had queued its next command ("command-ack ignored").
//
// The ledger is keyed on cmd_id, not on a global
// ACK counter (the counter also dropped a GENUINELY NEW command answered while
// an older ACK was in flight - one poll late, up to ~60 s on a throttled page).
// comcon-node's cmd_id is monotonic per node process; every pending-command
// answer carries that process's `boot` id, so a node restart (ids start again
// at 1) resets the ledger instead of silencing the new commands.
//   doneId   highest cmd_id this page has FINISHED (set just before its ACK).
//            An answer with cmd_id <= doneId is stale by construction and is
//            dropped; anything newer runs at once.
//   unacked  {cmd_id, extra} of a finished command whose ACK did not land
//            (network error / non-2xx). The ACK is retried on the next poll
//            that still shows that command - the work is never re-run.
let _cmdLedger = { boot: null, doneId: 0, unacked: null };
let _ackInFlight = null; // cmd_id whose ACK POST is on the wire (no retry meanwhile)

// Two ComfyUI pages open on one node (two tabs, or two browsers) both poll the
// SAME pending command; without a claim each would run it (two loads, two Comcon
// tabs, two captures racing into one cache).
// Before running a command a page claims it on the node
// (POST /comcon/command-claim {cmd_id, page_id}); the first claim wins and the
// other pages skip it. `_pageId` is also sent on every pending-command poll so
// the node can hand a claim over when its holder went silent (page closed).
//
// A per-page-load `_pageId` alone would make a page reloaded (F5) mid-command a
// stranger to its own claim - refused for CLAIM_TAKEOVER_SILENT_S (75 s) while
// nothing else ran the command. So:
//   - pagehide leaves the id in sessionStorage as a one-shot HAND-OFF, and the
//     next page load in the same browser tab (the reload) takes it, so a
//     reload keeps its claim. A one-shot hand-off, not "the tab's id": a
//     Duplicate-tab copies sessionStorage while this page is still alive (no
//     pagehide, no hand-off), so the duplicate gets a fresh id and stays a
//     second page (one runner per command);
//   - pagehide also RELEASES a claim held for a command still in progress
//     (navigator.sendBeacon, which survives the unload), so another open page
//     can take it at once instead of after 75 s.
const _PAGE_HANDOFF_KEY = "comcon.pageIdHandoff";
function _freshPageId() {
    try { if (globalThis.crypto && typeof crypto.randomUUID === "function") return crypto.randomUUID(); } catch (_) {}
    return "p" + Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
}
function _sessionStore() {
    try { return typeof sessionStorage !== "undefined" ? sessionStorage : null; } catch (_) { return null; }
}
const _pageId = (() => {
    const ss = _sessionStore();
    let id = "";
    try {
        const handoff = ss ? ss.getItem(_PAGE_HANDOFF_KEY) : null;
        if (ss) ss.removeItem(_PAGE_HANDOFF_KEY);
        if (typeof handoff === "string" && /^[\w-]{6,64}$/.test(handoff)) id = handoff;
    } catch (_) { id = ""; }
    return id || _freshPageId();
})();
/** pagehide: hand the id to this tab's next page load, and release a claim
 *  held for an unfinished command. A page kept in the back/forward cache
 *  (persisted) keeps its claim: it resumes the command if restored. */
function _onPageHide(e) {
    const ss = _sessionStore();
    try { if (ss) ss.setItem(_PAGE_HANDOFF_KEY, _pageId); } catch (_) {}
    if (e && e.persisted) return;
    const cmdId = _processingCommandId;
    if (cmdId === null || cmdId === undefined) return;
    try {
        const body = JSON.stringify({ cmd_id: cmdId, page_id: _pageId, release: true });
        navigator.sendBeacon(syncBeaconUrl("/comcon/command-claim"), new Blob([body], { type: "application/json" }));
    } catch (_) { /* best effort; the node's 75 s silent hand-over is the backstop */ }
}
/** pageshow from the back/forward cache: this page lives on - withdraw the
 *  hand-off so a later Duplicate-tab cannot inherit its id. */
function _onPageShow(e) {
    if (!e || !e.persisted) return;
    const ss = _sessionStore();
    try { if (ss && ss.getItem(_PAGE_HANDOFF_KEY) === _pageId) ss.removeItem(_PAGE_HANDOFF_KEY); } catch (_) {}
}
const _CLAIMED_COMMAND_TYPES = new Set([
    "probe_freshness_hash", "load_workflow", "clear_workflow", "close_managed_tab", "set_close_after_render",
]);

/** Two animation frames + a short quiet period, at most ~1 s (no rAF in a
 *  background tab). The settle point before ownership is re-checked. */
function _settleFrames() {
    const frames = new Promise((resolve) => {
        try {
            requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(resolve, 300)));
        } catch (_) { resolve(); }
    });
    return Promise.race([frames, new Promise((r) => setTimeout(r, 1000))]);
}

/** POST the ACK for `entry` ({cmd_id, extra}). True when the node answered 2xx
 *  (applied, or ignored as superseded - either way it has the answer). */
async function _sendCommandAck(entry) {
    if (_ackInFlight === entry.cmd_id) return false;
    _ackInFlight = entry.cmd_id;
    try {
        const r = await syncFetch('/comcon/command-ack', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ cmd_id: entry.cmd_id, ...(entry.extra || {}) }),
        });
        if (r && r.ok) {
            if (_cmdLedger.unacked && _cmdLedger.unacked.cmd_id === entry.cmd_id) _cmdLedger.unacked = null;
            return true;
        }
    } catch (_) { /* kept in _cmdLedger.unacked; retried next poll */ } finally {
        if (_ackInFlight === entry.cmd_id) _ackInFlight = null;
    }
    comconLog.diag("command-ack for cmd_id=" + entry.cmd_id + " did not land; will retry");
    return false;
}

/** Claim `cmdId` for this page. True = run it. A 404 is a node without the
 *  claim step (run it); any other failure = skip this poll (retry). */
async function _claimCommand(cmdId) {
    try {
        const r = await syncFetch('/comcon/command-claim', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ cmd_id: cmdId, page_id: _pageId }),
        });
        if (r && r.status === 404) return true;
        if (!r || !r.ok) return false;
        const b = await r.json();
        if (b && b.claimed === true) return true;
        comconLog.diag("cmd_id=" + cmdId + " is being run by another ComfyUI page (" + (b && b.reason) + ") - skipped");
        return false;
    } catch (_) {
        return false;
    }
}
function _popLayerOneSuppression() { _suppressLayerOneCaptureDepth = Math.max(0, _suppressLayerOneCaptureDepth - 1); }
/** Run `fn` with the Layer-1/2 capture suppression held (sync). Comcon's own
 *  stamp / mark-clean calls ChangeTracker.checkState(), which dispatches
 *  graphChanged SYNCHRONOUSLY (ChangeTracker.updateModified, both bundles);
 *  inside this window that event schedules no push. */
function _withPushSuppressed(fn) {
    _pushLayerOneSuppression();
    try { return fn(); } catch (_) { return undefined; } finally { _popLayerOneSuppression(); }
}

// ---------------------------------------------------------------------------
// Comcon-managed workflow tab tracking + release helper
// ---------------------------------------------------------------------------

// The ONE ComfyUI workflow tab Comcon owns on this page
// ("Comcon preview"). `ref` is the remembered ComfyWorkflow; resolution
// (reuse / adopt after reload / create) lives in comcon_tab.js. Both editor
// load paths go through loadIntoComconTab() with this state. It never holds the
// user's activeWorkflow, or editor loads would overwrite user tabs.
const _comconTabState = { ref: null };

// Set to true by the set_close_after_render pending command (checkPendingCommand).
// When the execution_success event fires and this flag is set, the managed tab is closed.
let _pendingCloseAfterRender = false;

/**
 * The single accessor for ComfyUI's workflow store.
 *
 * The real workflow manager lives at `app.extensionManager.workflow` (a Pinia
 * store), with an identical surface on ComfyUI 0.18.1 and 0.20.1. Methods
 * exposed: activeWorkflow, openWorkflows[], openWorkflow, closeWorkflow,
 * createNewTemporary, getWorkflowByPath, etc.
 *
 * NOTE: `app.workflowManager` (no `extensionManager.` prefix) is an EMPTY
 * fallback object on BOTH versions — closeWorkflow / openWorkflows / etc.
 * are all undefined there. All sites must use this helper instead.
 */
function _getWorkflowStore() {
    try {
        return window.app?.extensionManager?.workflow ?? null;
    } catch (e) {
        return null;
    }
}

/**
 * Release our reference to the comcon-managed tab.
 *
 * This does NOT call `closeWorkflow()`: the Comcon tab may by now be the tab
 * the user is looking at, and closing it would yank it from under them.
 *
 * Instead this clears `_comconTabState.ref`. The tab is Comcon's own "Comcon
 * preview" tab (never the user's), and the next load re-adopts it by name while
 * it is open and unedited, so releasing the ref never creates a second tab.
 *
 * @param {string} reason - Label for log messages (e.g. "editor-clear", "render-complete").
 * @returns {Promise<boolean>} true when a ref was cleared, false when none was held.
 */
async function closeComconManagedTab(reason = "render-complete") {
    if (_comconTabState.ref == null) {
        comconLog.diag("no comcon-managed tab ref to release");
        return false;
    }
    _comconTabState.ref = null;
    comconLog.diag("released comcon-managed tab ref (" + reason + ")");
    return true;
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/**
 * The ONE raw POST to comcon-node's push endpoint - errors are logged, never
 * thrown upward. Returns true on a 2xx. Called ONLY by _pushContent (the gated
 * workflow / PNG pushes); the node test comcon_tab.test.mjs pins that no other
 * caller exists.
 */
async function _postPush(payload) {
    try {
        const headers = { "Content-Type": "application/json" };
        const response = await syncFetch(PUSH_ENDPOINT, {
            method: "POST",
            headers,
            body: JSON.stringify(payload),
        });
        // fetch only rejects on a network error, so a non-2xx response (e.g. a
        // 403 auth failure) must be logged explicitly with status, path and a
        // truncated body. We do NOT throw upward -- the 2s sync loop must keep
        // running -- but the failure is not silent.
        if (!response.ok) {
            let body = "";
            try {
                body = (await response.text()).slice(0, 200);
            } catch (_e) {
                body = "<unreadable body>";
            }
            comconLog.error("PUSH_FAILED", response.status, PUSH_ENDPOINT, body);
            return false;
        }
        return true;
    } catch (err) {
        comconLog.error("PUSH_FAILED", err);
        return false;
    }
}

/**
 * THE gate for every workflow_json and PNG push.
 *
 * While the editor has a workflow pinned (`_currentWorkflowId` = P, set by
 * its load and kept until clear_workflow), a push is allowed ONLY when the
 * ACTIVE tab is PROVEN Comcon's (ownedActiveComconGraph: temporary, Comcon
 * name, stamp for THIS tab, content = what Comcon loaded or its no-input
 * normalisation). Otherwise it is SKIPPED - never sent under P, and not sent
 * untagged either: the backend keeps ONE snapshot + ONE workflow per worker
 * (live_sessions.cache_snapshot / cache_workflow), so an untagged push of the
 * user's tab would still evict P's hi-res snapshot (the editor then reads
 * identity_mismatch until it times out) and overwrite current_workflow_cache
 * (the last pushed graph). The user switching to or
 * editing their own tab therefore pushes nothing while P is pinned.
 *
 * Unpinned too, only the proven Comcon tab is pushed (untagged). The user's
 * own tabs are never sent to Comcon.
 * @returns {{ok: boolean, workflowId: string, graph: object|null, reason: string}}
 *   graph = the proven Comcon tab's serialized root graph (null when refused).
 */
function _pushGate() {
    const workflowId = _currentWorkflowId || "";
    let graph = null;
    try { graph = ownedActiveComconGraph(app, _getWorkflowStore()); } catch (_) { graph = null; }
    if (!graph) {
        return { ok: false, workflowId, graph: null, reason: workflowId ? "pinned-not-comcon-tab" : "not-comcon-tab" };
    }
    return { ok: true, workflowId, graph, reason: "" };
}

/**
 * Every workflow / PNG push goes through here: gate, then build, then POST.
 * `build(gate)` runs SYNCHRONOUSLY right after the gate decided (no await in
 * between), so the payload - the serialized graph, or the canvas capture,
 * which is synchronous - is of exactly the tab the gate proved. It returns the
 * payload, or null to push nothing. A PNG payload's workflow_id is set HERE
 * from the gate (never from a caller).
 * @returns {Promise<{ok: boolean}|null>} null = nothing was sent.
 */
async function _pushContent(build) {
    const gate = _pushGate();
    if (!gate.ok) {
        if (gate.workflowId) {
            comconLog.diag("push skipped: editor workflow " + gate.workflowId
                + " is pinned and the active tab is not the Comcon tab (" + gate.reason + ")");
        }
        return null;
    }
    const payload = build(gate);
    if (!payload || typeof payload !== "object") return null;
    if ("png_data_url" in payload || "png_base64" in payload) payload.workflow_id = gate.workflowId;
    const ok = await _postPush(payload);
    return { ok };
}

// The last PNG that LANDED
// ({workflowId, lineage, factor}). A capture at a LOWER factor of the same
// lineage under the same workflow_id is never pushed: it would replace the
// load's hi-res snapshot with a factor-1 one of the same content (ComfyUI's
// graphChanged after our mark-clean, an extension's late normalisation, the
// user switching back to the Comcon tab).
let _lastPngPush = { workflowId: "", lineage: "", factor: 0, inPicture: null };
function _isResolutionDowngrade(workflowId, lineage, factor) {
    const last = _lastPngPush;
    return !!workflowId && !!lineage && last.workflowId === workflowId && last.lineage === lineage
        && Number(factor) < Number(last.factor);
}

/**
 * Capture the ComfyUI canvas and push it as a GRAPH_SNAPSHOT payload.
 *
 * API Contract 1 (GRAPH_SNAPSHOT): in addition to the rendered PNG we send
 * the canvas dimensions and LiteGraph's DragAndScale viewport transform.
 * Together these let the Comcon frontend convert a node's graph coordinates
 * (`node.pos`) into pixel positions on the snapshot image — i.e. position the
 * per-node hotspot overlay (see `nodeHotspot()` in the frontend).
 *
 * Field sources (all read off `app.canvas`, the live LGraphCanvas):
 *   • lc.canvas         — the underlying <canvas> DOM element
 *   • lc.ds             — the DragAndScale instance (viewport zoom + pan)
 *   • lc.ds.scale       — current zoom factor of the viewport
 *   • lc.ds.offset[0|1] — current pan offset (graph units) of the viewport
 *
 * `png_base64` is still sent for backward compatibility: an older Comcon
 * backend (and the comcon-node forwarder) only understands `png_base64`.
 * A newer backend reads `png_data_url` + the five metadata fields and falls
 * back to `png_base64` when they are absent.
 */
/**
 * Workflow-identity binding for snapshots.
 *
 * `_currentWorkflowId` is the project id (UUID) of the workflow the editor
 * just asked comcon-node to load. It is set from the LOAD_WORKFLOW command's
 * payload at the moment `app.loadGraphData` runs (see `checkPendingCommand`
 * / `_processCommand`), and persists across subsequent captures until the
 * next LOAD_WORKFLOW replaces it. Plain ComfyUI usage (no editor load yet)
 * leaves it empty (""), and the backend then skips identity gating.
 *
 * The captured PNG carries this id in `workflow_id` so the backend can refuse
 * to serve the snapshot to a frontend asking for a DIFFERENT workflow (a PNG of
 * an unrelated workflow would otherwise render under the editor's hotspot
 * overlay).
 */
let _currentWorkflowId = "";

// ── High-resolution capture infrastructure ──────────────────────────────────
//
// At fit-to-view on a large workflow (a 453-node one fits at scale ≈ 0.098),
// each node's title text renders at ~1.4 CSS px — illegible. Capturing the
// canvas at its native resolution means the editor can't show readable detail
// no matter how the user zooms.
//
// So pick a per-workflow resolution factor based on node count and render INTO
// A HIGHER-RESOLUTION canvas buffer before capturing. The resulting PNG/WebP
// has factor² more pixels, so when the editor zooms the image the browser has
// real pixel data to interpolate from.
//
// The fit-scale itself (set by `_fitNodesToView`) is independent: small
// workflows that already fit at scale > 0.9 keep their natural scale.

/** Factor ladder by node count (the shipped ladder is listed below). Exported for unit tests.
 *
 * The cap is factor 8. Measured on a 453-node workflow
 * (1600×900 viewport):
 *   factor  6:  4M MP  3.6 MB  WebP   draw  2.9 s   ✓
 *   factor  8:  75 MP  4.2 MB  WebP   draw  4.0 s   ✓ (current cap)
 *   factor 10: 118 MP  7.1 MB  WebP   draw 17.8 s   ✓ but slow
 *   factor 12: 170 MP   0 B    (toDataURL silently fails)  ✗
 *   factor 15: 265 MP   0 B    (toDataURL silently fails)  ✗
 * Browsers cap canvas-to-blob conversion around 100–150 MP; above that
 * `toDataURL` returns "data:," with no data, so a higher cap would silently
 * produce blank PNGs on very large workflows. Cap at 8 keeps every step of the
 * ladder verified working.
 *
 * For very large workflows we also bump the WebP quality to 0.98 (from
 * 0.95) since the buffer is the bottleneck, not the encoded size — see
 * `_captureCanvasAtFactor`.
 *
 * SHIPPED LADDER (keep this in step with the code below):
 *   nodeCount < 300  -> 4   (the ×4 floor)
 *   nodeCount < 450  -> 6
 *   otherwise        -> 8   (cap) */
function captureFactor(nodeCount) {
    // Floor of ×4 even for small workflows. A 9-node workflow captured at
    // factor 1 gives a ~1500×800 px snapshot that's pristine at 100% zoom but
    // pixelated the moment the user zooms in to inspect a subgraph node's inner
    // widgets. Small workflows are cheap to capture at high factor (the canvas
    // is small to begin with).
    if (nodeCount < 300) return 4;   // ×4 FLOOR
    if (nodeCount < 450) return 6;
    return 8;  // cap — factor 10+ either too slow or silently fails toDataURL
}

/**
 * Compute a stable djb2 content hash of the currently-loaded workflow.
 *
 * NODE-ONLY. It drives the skip-unchanged guard in captureAndPushPng and NEVER
 * leaves the node: it is not sent in the GRAPH_SNAPSHOT payload and the backend
 * does not store it.
 * There is NO frontend counterpart and NO backend gate on it: a frontend djb2
 * would hash the RAW SAVED workflow STRING while this hashes
 * JSON.stringify(app.graph.serialize()) -- the graph AFTER ComfyUI has loaded
 * and MUTATED it (key order, injected defaults, widget coercion, viewport
 * extras) -- so the two would never agree. Do not build a cross-side comparison on this hash
 * without normalizing the INPUT first and proving it on a 453-node workflow.
 *
 * djb2 matches `hashString()` used by the Layer-3 safety-net change detector
 * so the hash domain is consistent across this module.
 */
function _computeWorkflowContentHash() {
    try {
        const graphData = app.graph?.serialize?.();
        if (!graphData) return "";
        const json = JSON.stringify(graphData);
        let h = 5381;
        for (let i = 0; i < json.length; i++) {
            h = ((h << 5) + h) ^ json.charCodeAt(i);
        }
        return (h >>> 0).toString(16);
    } catch (_) {
        return "";
    }
}

/**
 * Compute a DEDICATED "freshness hash" of the currently-loaded workflow.
 *
 * This is ADDITIVE and completely independent of the node-only djb2
 * content hash above. It exists solely as the freshness probe for
 * the persistent editor-image cache; it does NOT
 * participate in the skip-unchanged guard or the existing reuse probe.
 *
 * It is WORKER-ONLY: computed here, forwarded by comcon-node, persisted by the
 * backend, and surfaced read-only on the metadata endpoint. The backend and
 * frontend NEVER recompute it, so there is zero cross-side algorithm-divergence
 * risk and a plain synchronous hash is sufficient (no async / Web Crypto /
 * secure-context dependency).
 *
 * Algorithm: FNV-1a-64 (BigInt for 64-bit correctness), iterating UTF-16 code
 * units like djb2 above, returned as zero-padded 16-char lowercase hex.
 * Golden self-check vector: FNV-1a-64 over the ASCII string "foobar" is
 * 85944171f73967e8.
 */
function _computeFreshnessHash() {
    try {
        const graphData = app.graph?.serialize?.();
        if (!graphData) return "";
        const json = JSON.stringify(graphData);
        const OFFSET = 0xcbf29ce484222325n;   // FNV-1a 64-bit offset basis
        const PRIME  = 0x100000001b3n;        // FNV-1a 64-bit prime
        const MASK   = 0xffffffffffffffffn;   // keep it 64-bit
        let h = OFFSET;
        for (let i = 0; i < json.length; i++) {
            h ^= BigInt(json.charCodeAt(i));   // iterate UTF-16 code units, like djb2 above
            h = (h * PRIME) & MASK;
        }
        return h.toString(16).padStart(16, "0");   // zero-padded 16-char lowercase hex
    } catch (_) {
        return "";
    }
}

/**
 * What a kept editor picture is compared by: the workflow, and the version of this script, because the picture
 * is its drawing. Without the version, a picture drawn wrongly by an older node was shown again after the update.
 */
function _pictureFreshness() {
    const hash = _computeFreshnessHash();
    return hash && hash + "-" + COMCON_WEB_VERSION;
}

// Skip captures when nothing meaningful changed since last push.
// Tracks the workflow content hash + ds.scale/offset of the LAST snapshot we
// successfully pushed. captureAndPushPng compares both before doing CPU work.
let _lastCapturedContentHash = "";
let _lastCapturedDsKey = "";
// Timestamp of last SUCCESSFUL push. The skip-unchanged guard above is sound
// for steady-state, but the backend's snapshot cache is in-memory and clears on
// backend restart. With no force refresh, comcon_sync.js silently never pushes
// again (hash matches), and the editor button stays gray forever until the user
// reloads ComfyUI. We bypass skip-unchanged when more than FORCE_PUSH_INTERVAL_MS
// has elapsed since the last successful push, a fresh push lands in the
// (possibly empty) backend cache and the editor button re-enables on the next
// frontend poll.
let _lastSuccessfulPushAt = 0;
const FORCE_PUSH_INTERVAL_MS = 60_000;

// Inflight capture coalescing. Layer-2 (graph.afterChange) and
// Layer-3 (hash safety net) can both fire near-simultaneously on a graph edit;
// without this guard, two synchronous toDataURL calls run back-to-back on a
// 6× upscaled buffer (~2 seconds CPU on a 453-node workflow). Concurrent callers
// await the single in-flight Promise; subsequent ticks see the freshly-cached
// _lastCaptured* values and skip (skip-unchanged).
let _captureInflight = null;

/**
 * Detect whether ComfyUI is actively executing a prompt right now.
 * While a job runs the canvas redraws constantly (progress
 * bars, executing-node highlights). Captures during that window are
 * noisy AND consume CPU we should leave for the GPU job. Read whichever
 * exec-state flag the running ComfyUI build exposes.
 */
function _isComfyExecuting() {
    try {
        if (!app) return false;
        // ComfyUI v1.x exposed `app.runningNodeId` (non-null = a node is currently executing).
        if (app.runningNodeId != null) return true;
        // Newer builds may use a boolean flag.
        if (app.executingPrompt === true) return true;
        // app.lastNodeErrors is set briefly after a failed execution; harmless
        // to capture then, so no check needed here.
        return false;
    } catch (_) {
        return false;
    }
}

/**
 * High-resolution capture core. Returns a data-URL string in either
 * WebP (factor > 1) or PNG (factor == 1, or WebP unsupported by browser).
 *
 * Strategy: temporarily inflate the canvas's drawing-buffer size to
 * `cssW * factor × cssH * factor` and multiply ds.scale/offset by factor
 * so the rendered graph fills the new buffer. Call lc.draw(true, true)
 * synchronously, capture via toDataURL, then restore the original buffer
 * size, ds.scale, ds.offset, and redraw. The whole operation is wrapped
 * in try/finally to guarantee restoration even on throw.
 *
 * The canvas's CSS dimensions (`style.width/height`) are NOT changed —
 * the user's viewport stays the same logical size, just briefly with
 * more pixels per CSS px. Browsers typically render this in <1 frame so
 * there's no visible flicker.
 *
 * NOTE: setting `canvas.width = N` clears the canvas per the HTML spec.
 * The subsequent lc.draw(true, true) re-renders the scene at the new
 * resolution. The restoration `canvas.width = origW` clears again; the
 * second lc.draw redraws at original resolution. Both draws are
 * synchronous on LiteGraph so the visible canvas content is restored
 * before the next animation frame.
 */
/**
 * Bounding box of the graph's nodes in graph units, used to fit the graph into
 * the high-res buffer (see `_renderCanvasAtFactor`). Nodes without a usable
 * pos/size are skipped or given a default size; an empty graph gets a
 * 1000x1000 box.
 */
function _computeGraphBBox(graph) {
    const nodes = graph?._nodes || graph?.nodes || [];
    if (!nodes.length) return { minX: 0, minY: 0, maxX: 1000, maxY: 1000, width: 1000, height: 1000 };
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    const DEFAULT_W = 240, DEFAULT_H = 120;
    for (const n of nodes) {
        if (!n || typeof n.pos !== "object" || typeof n.size !== "object") continue;
        const px = Number(n.pos[0]);
        const py = Number(n.pos[1]);
        let sw = Number(n.size[0]);
        let sh = Number(n.size[1]);
        if (!Number.isFinite(px) || !Number.isFinite(py)) continue;
        if (!Number.isFinite(sw) || sw <= 0) sw = DEFAULT_W;
        if (!Number.isFinite(sh) || sh <= 0) sh = DEFAULT_H;
        if (px < minX) minX = px;
        if (py < minY) minY = py;
        if (px + sw > maxX) maxX = px + sw;
        if (py + sh > maxY) maxY = py + sh;
    }
    if (!Number.isFinite(minX)) return { minX: 0, minY: 0, maxX: 1000, maxY: 1000, width: 1000, height: 1000 };
    return { minX, minY, maxX, maxY, width: maxX - minX, height: maxY - minY };
}

// No draft-quota safeguards (no localStorage.setItem patch, no trimming of
// ComfyUI's draft keys). On the frontends we ship against (1.42.8 and 1.42.15)
// "Comfy.Workflow.Drafts" is the legacy v1 store and holds "{}"; drafts live in
// "Comfy.Workflow.Draft.v2:<workspace>:<hash>" + "Comfy.Workflow.DraftIndex.v2:
// <workspace>". Dropping or trimming those would lose the user's own drafts AND
// the stamped draft of the Comcon tab that reload adoption relies on. The quota
// risk itself is handled by ComfyUI 1.42.x: saveDraft -> handleQuotaExceeded
// evicts the oldest OTHER drafts and retries, and a failing storage is marked
// unavailable (no partial writes). Our capture writes no draft (it reads the
// graph, it does not change it).

/**
 * Overlay widget-text values on the captured canvas.
 *
 * ComfyUI renders multiline string widgets (`customtext` widget type, used by
 * PrimitiveStringMultiline, Note, MarkdownNote, TextEncodeQwenImageEditPlus,
 * CLIPTextEncode, StringConstantMultiline, Florence2Run) and single-line text
 * inputs (`text` widget type, used by SaveImage.filename_prefix, SetNode.name,
 * JoinStringMulti.delimiter, etc.) via HTML <textarea>/<input> overlay elements
 * positioned over the canvas. These DOM elements are SIBLINGS of the canvas —
 * they are NOT part of canvas pixel data. So `canvas.toDataURL()` captures the
 * canvas (node boxes, slots, connections, title bars) but NOT the textarea
 * values, so text nodes would appear empty in the snapshot.
 *
 * This helper closes the gap. After `lc.draw(true, true)` lays down the
 * canvas pixels and before `toDataURL`, we walk every node and manually
 * `ctx.fillText` the value of each `text`/`customtext` widget at an
 * approximate widget Y position (LiteGraph's per-widget `last_y` is only
 * populated during interactive frames, so we compute it from a flat estimate:
 * `title height + widget index × widget height`).
 *
 * Two layouts:
 *   • COLLAPSED nodes (just a title bar visible): render the widget value
 *     ABOVE the title in light blue so the user knows the underlying value
 *     without expanding the node.
 *   • EXPANDED nodes (full body visible): render the value INSIDE the widget
 *     area with multi-line word-wrap and ellipsis truncation.
 *
 * Best-effort: any node we can't handle is left alone (the canvas pixels
 * already drew its title/outline). Logs no errors per-node — they would
 * spam at 100+ widgets per workflow.
 */
function _drawWidgetTextOverlays(ctx, lc, graph) {
    const nodes = graph?._nodes;
    if (!Array.isArray(nodes) || !ctx || !lc?.ds) return;
    const TITLE_H = 30;     // LiteGraph LiteGraph.NODE_TITLE_HEIGHT
    const WIDGET_H = 20;    // approx per single-line widget
    ctx.save();
    for (const node of nodes) {
        if (!node?.widgets || !node?.pos || !node?.size) continue;
        const isCollapsed = !!node.flags?.collapsed;
        if (isCollapsed) {
            // First text-bearing widget — append as ' = "value"' next to title
            const w = node.widgets.find((w) => (w.type === "text" || w.type === "customtext") &&
                typeof w.value === "string" && w.value.length > 0);
            if (!w) continue;
            const px = (node.pos[0] + lc.ds.offset[0]) * lc.ds.scale;
            const py = (node.pos[1] - 6 + lc.ds.offset[1]) * lc.ds.scale;
            const pw = 200 * lc.ds.scale;  // generous width for collapsed-title overlay
            const fontSize = Math.max(8, 10 * lc.ds.scale);
            ctx.font = `${fontSize}px Arial, sans-serif`;
            ctx.fillStyle = "#9ecbff";
            ctx.textBaseline = "bottom";
            let line = '"' + w.value.replace(/\n/g, " ").slice(0, 60) + '"';
            while (ctx.measureText(line).width > pw && line.length > 3) line = line.slice(0, -2) + "…";
            ctx.fillText(line, px, py);
            continue;
        }
        // EXPANDED node — walk widgets, render text/customtext values
        let widgetYOffset = TITLE_H + 4;
        for (const w of node.widgets) {
            const isText = w?.type === "customtext" || w?.type === "text";
            if (!isText || typeof w.value !== "string" || !w.value) {
                widgetYOffset += WIDGET_H;
                continue;
            }
            const gx = node.pos[0] + 8;
            const gy = node.pos[1] + widgetYOffset + 4;
            const px = (gx + lc.ds.offset[0]) * lc.ds.scale;
            const py = (gy + lc.ds.offset[1]) * lc.ds.scale;
            const pw = Math.max(40, (node.size[0] - 16) * lc.ds.scale);
            const fontSize = Math.max(10, 12 * lc.ds.scale);
            ctx.font = `${fontSize}px Arial, sans-serif`;
            ctx.fillStyle = "#dddddd";
            ctx.textBaseline = "top";
            const lines = w.value.split("\n");
            const lineHeight = fontSize * 1.25;
            const remainingH = (node.size[1] - widgetYOffset - 12) * lc.ds.scale;
            const maxLines = Math.max(1, Math.floor(remainingH / lineHeight));
            for (let i = 0; i < Math.min(lines.length, maxLines); i++) {
                let line = lines[i];
                while (ctx.measureText(line).width > pw && line.length > 1) line = line.slice(0, -1);
                if (line.length < lines[i].length) line = line.slice(0, -1) + "…";
                ctx.fillText(line, px, py + i * lineHeight);
            }
            // `customtext` fills the remainder of the node body — stop here.
            if (w.type === "customtext") break;
            widgetYOffset += WIDGET_H;
        }
    }
    ctx.restore();
}

// A failed high-res render (toDataURL over the browser's canvas limit, a throw)
// must not fall straight back to the LIVE canvas at 1x -- prompt boxes blank
// (they are HTML, not canvas), on-screen overlays in. Step down the ladder
// first, and the result says which factor it really is (1 = the live canvas).
function _captureFallbackFactors(factor) {
    return [factor, 4, 2].filter((f, i, all) => f > 1 && f <= factor && all.indexOf(f) === i);
}

// The window this page is drawn in, for tab-status: "WIDTHxHEIGHT@SCALE visible|hidden canvas|page"
// (the last word: who draws the nodes, the canvas or ComfyUI's "Nodes 2.0"). Nothing about the user or the workflow.
function _pageView() {
    const g = globalThis;
    return (Number(g.innerWidth) || 0) + "x" + (Number(g.innerHeight) || 0)
        + "@" + Math.round((Number(g.devicePixelRatio) || 1) * 100) / 100
        + (g.document?.visibilityState === "visible" ? " visible" : " hidden")
        + (g.LiteGraph?.vueNodesMode === true ? " page" : " canvas");
}

// A fallback to the live canvas carries WHY each factor failed (`note`, e.g. "4:empty 7416x3780"),
// so the backend's EDITOR_SNAPSHOT_LOW_RES line names the cause with debug off.
function _captureCanvasAtFactor(lc, canvas, factor) {
    const notes = [];
    for (const f of _captureFallbackFactors(factor)) {
        const r = _renderCanvasAtFactor(lc, canvas, f, notes);
        if (r) return r;
        comconLog.diag("_captureCanvasAtFactor: factor " + f + " failed, trying lower");
    }
    return { ..._liveCanvasResult(lc, canvas), note: notes.join(",") };
}

// True when an editor load's high-res capture did not land above factor 1 for
// the workflow it pinned: retry once.
function _editorLoadNeedsHighResRetry(lastPush, workflowId) {
    if (!workflowId) return false;
    return !lastPush || lastPush.workflowId !== workflowId || !(lastPush.factor > 1);
}

// How many of the workflow's nodes the last draw put on the canvas; null when ComfyUI does not tell.
// ComfyUI's "Nodes 2.0" draws them as page elements over the canvas, so the canvas itself then holds none.
function _nodesOnCanvas(lc) {
    if (globalThis.LiteGraph?.vueNodesMode === true) return 0;
    return Array.isArray(lc.visible_nodes) ? lc.visible_nodes.length : null;
}

// Runs `draw` with "Nodes 2.0" off, so the nodes are drawn on the canvas, then puts it back.
// The classic drawing may make a node larger; that must not stay in the user's workflow.
function _withCanvasNodes(graph, draw) {
    const lg = globalThis.LiteGraph;
    if (lg?.vueNodesMode !== true) return draw();
    const sizes = (graph._nodes || []).map((n) => [n, n.size?.[0], n.size?.[1]]);
    lg.vueNodesMode = false;
    try {
        return draw();
    } finally {
        for (const [n, w, h] of sizes) {
            if (n.size && (n.size[0] !== w || n.size[1] !== h)) n.setSize?.([w, h]);
        }
        lg.vueNodesMode = true;
    }
}

function _liveCanvasResult(lc, canvas) {
    return {
        nodes_in_picture: _nodesOnCanvas(lc),
        dataUrl: canvas.toDataURL("image/webp", 0.95),
        canvas_width: canvas.clientWidth,
        canvas_height: canvas.clientHeight,
        ds_scale: lc.ds?.scale ?? 1,
        ds_offset_x: Number(lc.ds?.offset?.[0]) || 0,
        ds_offset_y: Number(lc.ds?.offset?.[1]) || 0,
        factor: 1,
    };
}

function _setCanvasDpr(canvas, dpr) {
    if (dpr !== 1) canvas.getContext("2d").setTransform(dpr, 0, 0, dpr, 0, 0);
}

// One render at `factor` (> 1); null when it did not produce an image.
function _renderCanvasAtFactor(lc, canvas, factor, notes = []) {
    // No image at this factor: the caller falls back (lower factor, then
    // live). `why` is recorded for the push's capture_note.
    const _liveResult = (why) => { notes.push(factor + ":" + why); return null; };

    if (factor <= 1) {
        return _liveResult("factor");
    }
    // Newer ComfyUI measures the window again in the first draw after the display scale changed. A tab in the
    // background gets no draw, so that draw would be ours and undo the size set below: let it happen first.
    if (Number(lc.dpr) && lc.dpr !== Math.max(1, Number(globalThis.devicePixelRatio) || 1)) lc.draw(true, true);

    const cssW = canvas.clientWidth;
    const cssH = canvas.clientHeight;
    if (!cssW || !cssH) {
        return _liveResult("unsized " + cssW + "x" + cssH);
    }
    const graph = app.graph;
    if (!graph) {
        return _liveResult("no-graph");
    }

    // High-res via LIVE canvas resize.
    //
    // Rendering through a fresh off-screen `new LGraphCanvas(offCanvas, graph)`
    // corrupts the live graph state: the constructor's internal _measureText
    // closure captures the offscreen ctx; after the offscreen is thrown away,
    // the next `app.loadGraphData()` walks nodes → computes sizes →
    // `_measureText` runs against the stale closure context → throws
    // "Cannot destructure 'font' of 'n' as it is null" → ComfyUI's load
    // catches it and shows "Loading aborted due to error reloading workflow
    // data" → the load is aborted (nodes=0). This happens on both ComfyUI
    // 0.18.1 and 0.20.1.
    //
    // So: temporarily resize the LIVE canvas to the high-res buffer size,
    // update ds.scale/offset to fit the graph, draw, capture, restore. The LIVE
    // LGraphCanvas instance is the same throughout, no fresh constructor
    // call, no stale-ctx closure.
    //
    // The user briefly sees the canvas resize during capture (flicker).
    // Acceptable: when the editor is open, the user is looking at the
    // comcon dashboard, not the raw ComfyUI tab.
    const PAD = 40;
    const bbox = _computeGraphBBox(graph);
    const targetW = Math.round(cssW * factor);
    const targetH = Math.round(cssH * factor);
    const graphWPad = bbox.width + PAD * 2;
    const graphHPad = bbox.height + PAD * 2;
    const scaleFactor = Math.min(targetW / graphWPad, targetH / graphHPad);
    const buffW = Math.max(1, Math.round(graphWPad * scaleFactor));
    const buffH = Math.max(1, Math.round(graphHPad * scaleFactor));

    // Snapshot live state for restoration
    const origW = canvas.width;
    const origH = canvas.height;
    const origScale = lc.ds?.scale ?? 1;
    const origOffsetX = Number(lc.ds?.offset?.[0]) || 0;
    const origOffsetY = Number(lc.ds?.offset?.[1]) || 0;

    // ComfyUI draws in CSS pixels under a `dpr` transform (display scale, browser zoom); resizing
    // the canvas resets that transform, and only ComfyUI's newest versions set it again per draw.
    // It never goes below 1, also when the browser is zoomed out.
    const dpr = Math.max(1, Number(lc.dpr) || Number(globalThis.devicePixelRatio) || 1);
    const origViewport = lc.ds?.viewportSize;

    let dataUrl = null;
    let nodesInPicture = null;
    let failWhy = "";   // for the push's capture_note when this factor yields nothing
    try {
        canvas.width = buffW;
        canvas.height = buffH;
        _setCanvasDpr(canvas, dpr);
        // Newer ComfyUI leaves out nodes outside a REMEMBERED window size, not outside canvas.width.
        lc.ds?.setViewportSize?.(buffW / dpr, buffH / dpr);
        if (lc.ds) {
            lc.ds.scale = scaleFactor / dpr;
            if (Array.isArray(lc.ds.offset)) {
                lc.ds.offset[0] = -bbox.minX + PAD;
                lc.ds.offset[1] = -bbox.minY + PAD;
            } else {
                lc.ds.offset = [-bbox.minX + PAD, -bbox.minY + PAD];
            }
        }
        if (typeof lc.computeVisibleArea === "function") {
            try { lc.computeVisibleArea(); } catch (_) {}
        }
        if (typeof lc.setDirty === "function") {
            lc.setDirty(true, true);
        } else {
            lc.dirty_canvas = true;
            lc.dirty_bg = true;
        }
        nodesInPicture = _withCanvasNodes(graph, () => { lc.draw(true, true); return _nodesOnCanvas(lc); });
        if (canvas.width !== buffW || canvas.height !== buffH) {
            throw new Error("resized " + canvas.width + "x" + canvas.height);
        }

        // Widget-text overlay for HTML-overlay widgets.
        //
        // ComfyUI renders `customtext` and `text` widget
        // values via HTML <textarea>/<input> overlays — invisible siblings of
        // the canvas. `canvas.toDataURL()` captures only canvas pixel data,
        // not the HTML layer, so multiline string widget values would come out
        // empty in the snapshot (the textareas report `visible: false`, rect
        // 0×0, while carrying the real values).
        //
        // So after the canvas draw and before toDataURL, walk every node
        // and ctx.fillText the widget values manually. Handles two cases:
        //   • COLLAPSED nodes (small title-only box): render the value next
        //     to the title as ' = "..."' so the user can tell what's inside.
        //   • EXPANDED nodes (full box): render the value inside the widget
        //     area using an approximate Y offset (LiteGraph's per-widget
        //     `last_y` is undefined on offscreen draws — we use a flat
        //     estimate: title height + widget index × widget height).
        try { _drawWidgetTextOverlays(canvas.getContext("2d"), lc, graph); }
        catch (overlayErr) { comconLog.diag("widget overlay failed:", overlayErr); }

        try {
            dataUrl = canvas.toDataURL("image/webp", 0.95);
            if (typeof dataUrl !== "string" || (!dataUrl.startsWith("data:image/webp") && !dataUrl.startsWith("data:image/png"))) {
                dataUrl = canvas.toDataURL("image/png");
            }
            // Detect silent toDataURL failure.
            // Browsers cap canvas-to-blob conversion around 100–150 MP; over
            // that they return "data:," with no data and no exception. The
            // captureFactor ladder cap (now 8 max) keeps us under that
            // ceiling, but log a warning if it ever fires so we notice.
            if (typeof dataUrl === "string" && dataUrl.length < 50) {
                comconLog.diag("_captureCanvasAtFactor: toDataURL returned empty (" + dataUrl.length + " bytes) -- buffer likely exceeded the browser's max canvas size (" + canvas.width + "×" + canvas.height + " = " + Math.round(canvas.width * canvas.height / 1_000_000) + " MP)");
                failWhy = "empty " + canvas.width + "x" + canvas.height;
                dataUrl = null;
            }
        } catch (e) {
            comconLog.diag("_captureCanvasAtFactor: webp toDataURL failed; retrying PNG:", e);
            try { dataUrl = canvas.toDataURL("image/png"); }
            catch (e2) {
                comconLog.diag("_captureCanvasAtFactor: png toDataURL failed:", e2);
                failWhy = "todataurl-threw " + String(e2?.message || e2).slice(0, 60);
            }
        }
    } catch (err) {
        comconLog.diag("_captureCanvasAtFactor: live-resize render failed:", err);
        failWhy = "render-threw " + String(err?.message || err).slice(0, 60);
    } finally {
        // Restore the live canvas state — must happen even on throw.
        try {
            canvas.width = origW;
            canvas.height = origH;
            _setCanvasDpr(canvas, dpr);
            if (lc.ds?.setViewportSize) lc.ds.viewportSize = origViewport;
            if (lc.ds) {
                lc.ds.scale = origScale;
                if (Array.isArray(lc.ds.offset)) {
                    lc.ds.offset[0] = origOffsetX;
                    lc.ds.offset[1] = origOffsetY;
                } else {
                    lc.ds.offset = [origOffsetX, origOffsetY];
                }
            }
            if (typeof lc.computeVisibleArea === "function") {
                try { lc.computeVisibleArea(); } catch (_) {}
            }
            if (typeof lc.setDirty === "function") lc.setDirty(true, true);
            else { lc.dirty_canvas = true; lc.dirty_bg = true; }
            lc.draw(true, true);
        } catch (restoreErr) {
            comconLog.diag("_captureCanvasAtFactor: restore failed:", restoreErr);
        }
    }

    if (!dataUrl) {
        return _liveResult(failWhy || "no-data");   // the canvas is restored; the caller tries a lower factor
    }

    // Hotspot transform metadata for the rendered image.
    //
    // We rendered the graph at scaleFactor onto a buffW×buffH canvas with
    // ds.offset=(-bbox.minX+PAD, -bbox.minY+PAD). The frontend will display
    // the resulting PNG at canvas_width × canvas_height CSS pixels and
    // overlay hotspots via `pixel = (graph_pos + ds_offset) × ds_scale`.
    //
    // Choosing canvas_width = cssW (the live editor width) makes the IMG
    // fit the editor viewport at a sensible CSS size; the high-res pixels
    // give the browser real data to interpolate from when zoomed.
    //
    // Solving for hotspot alignment:
    //   display_px = (graph_pos - bbox.minX + PAD) × scaleFactor × (cssW / buffW)
    //              = (graph_pos - bbox.minX + PAD) × (cssW / graphWPad)
    // Match with `pixel = (graph_pos + ds_offset) × ds_scale`:
    //   ds_scale  = cssW / graphWPad
    //   ds_offset = -bbox.minX + PAD, -bbox.minY + PAD
    return {
        dataUrl,
        canvas_width: cssW,
        canvas_height: Math.round(cssW * graphHPad / graphWPad),
        ds_scale: cssW / graphWPad,
        ds_offset_x: -bbox.minX + PAD,
        ds_offset_y: -bbox.minY + PAD,
        factor,
        nodes_in_picture: nodesInPicture,
    };
}

// `reason` names the caller (load / load-retry / layer1 / change / periodic /
// startup) for the push's capture_reason.
async function captureAndPushPng(allowHighRes = false, reason = "change") {
    // The high-res render is gated behind `allowHighRes` (default false).
    // Periodic / Layer-1 / afterChange callers don't pass anything → factor 1,
    // plain live canvas capture. Only the explicit editor load_workflow handler
    // passes `allowHighRes = true` to get a factor-N capture for the editor's
    // PNG.
    // Inflight coalescing: if a capture is already in progress, any concurrent
    // caller awaits the same Promise. The next tick sees the freshly-updated
    // _lastCaptured* refs and skips (skip-unchanged).
    if (_captureInflight) return _captureInflight;
    _captureInflight = (async () => {
        try {
            const lc = app.canvas;          // LGraphCanvas (live editor canvas)
            const canvas = lc?.canvas;      // <canvas> DOM element being drawn to
            if (!canvas) { comconLog.diag("captureAndPushPng: no canvas - skip"); return; }

            // Skip while a prompt is executing.
            if (_isComfyExecuting()) { comconLog.diag("captureAndPushPng: executing - skip"); return; }

            // The whole decide + capture runs inside
            // _pushContent's build step, synchronously right after the gate
            // proved the ACTIVE tab (while a workflow is pinned: the Comcon
            // tab, or nothing is captured or sent). `rec` is what this push
            // recorded, for the skip-unchanged / no-downgrade trackers.
            let rec = null;
            const sent = await _pushContent((gate) => {
                // The workflow_id is decided HERE,
                // with the capture, not later (clear_workflow / a second load
                // may change `_currentWorkflowId` during the async push).
                // _pushContent stamps the same gate value on the payload.
                const capturedWorkflowId = gate.workflowId;

                // Skip when nothing meaningful changed since last push, but
                // bypass the skip when more than FORCE_PUSH_INTERVAL_MS has
                // elapsed since the last successful push.
                // Backend snapshot cache is in-memory; on backend restart the cache
                // is empty but the JS-side _lastCapturedContentHash still matches -
                // periodic captures would silently skip forever, leaving the editor
                // button gray. Forcing a push every minute keeps the backend cache
                // warm even when the workflow is untouched.
                const ds = lc.ds || {};
                const dsScale = typeof ds.scale === "number" ? ds.scale : 1;
                const dsOffset = ds.offset || [0, 0];
                const dsOffsetX = Number(dsOffset[0]) || 0;
                const dsOffsetY = Number(dsOffset[1]) || 0;
                const dsKey = `${dsScale}|${dsOffsetX}|${dsOffsetY}`;
                const contentHash = _computeWorkflowContentHash();
                const freshnessHash = _pictureFreshness();
                const sinceLastPush = Date.now() - _lastSuccessfulPushAt;
                const stalePush = sinceLastPush > FORCE_PUSH_INTERVAL_MS;
                if (!stalePush && contentHash && contentHash === _lastCapturedContentHash && dsKey === _lastCapturedDsKey) {
                    comconLog.diag("captureAndPushPng: skip-unchanged matched (hash=" + contentHash + ", age=" + sinceLastPush + "ms) - skip");
                    return null;  // Nothing changed AND we pushed recently - no capture needed.
                }
                if (stalePush) {
                    comconLog.diag("captureAndPushPng: force-push (last push " + sinceLastPush + "ms ago)");
                }

                // Pick a resolution factor by node count IF the caller opted in
                // (load_workflow handler does; periodic / Layer-1 don't).
                const nodeCount = app.graph?._nodes?.length || 0;
                const factor = allowHighRes ? captureFactor(nodeCount) : 1;

                // Never replace a higher-resolution capture of the SAME Comcon load (lineage:
                // the stamp's load id, kept across normalisation re-stamps)
                // with a lower one under the same workflow_id.
                const lineage = capturedWorkflowId && gate.graph
                    ? (comconLoadLineage(gate.graph) || ("hash:" + graphContentHash(gate.graph)))
                    : "";
                if (_isResolutionDowngrade(capturedWorkflowId, lineage, factor)) {
                    comconLog.diag("captureAndPushPng: factor " + factor + " would replace the factor-"
                        + _lastPngPush.factor + " capture of the same content (workflow_id=" + capturedWorkflowId + ") - skip");
                    return null;
                }
                comconLog.diag("captureAndPushPng: capturing nodes=" + nodeCount + " factor=" + factor + " allowHighRes=" + allowHighRes + " workflow_id=" + capturedWorkflowId);

                // _captureCanvasAtFactor returns an OBJECT with the dataUrl PLUS
                // the transform metadata that matches the rendered image (the
                // high-res render uses a bbox-fitted transform that differs from
                // the live viewport; the hotspot layer must use these values or
                // it drifts off the PNG).
                const result = factor > 1 ? _captureCanvasAtFactor(lc, canvas, factor) : _liveCanvasResult(lc, canvas);
                if (!result || !result.dataUrl) { comconLog.diag("captureAndPushPng: no dataUrl - skip"); return null; }
                const usedFactor = result.factor;   // what the image really is, not what was asked
                const dataUrl = result.dataUrl;
                const pushCanvasW = result.canvas_width;
                const pushCanvasH = result.canvas_height;
                const pushDsScale = result.ds_scale;
                const pushDsOffsetX = result.ds_offset_x;
                const pushDsOffsetY = result.ds_offset_y;
                try {
                    const probeImg = new Image();
                    probeImg.onload = () => comconLog.diag("captureAndPushPng: ACTUAL pixel dims " + probeImg.naturalWidth + "×" + probeImg.naturalHeight + " | snapshot meta canvas=" + pushCanvasW + "×" + pushCanvasH + " ds_scale=" + pushDsScale.toFixed(4) + " ds_offset=[" + pushDsOffsetX.toFixed(0) + "," + pushDsOffsetY.toFixed(0) + "]");
                    probeImg.src = dataUrl;
                } catch (_) { /* probe is diagnostic only */ }
                comconLog.diag("captureAndPushPng: dataUrl size=" + dataUrl.length + " - pushing");
                rec = { contentHash, dsKey, workflowId: capturedWorkflowId, lineage, factor: usedFactor, inPicture: result.nodes_in_picture ?? null };
                return {
                    // API Contract 1 - GRAPH_SNAPSHOT canvas + viewport metadata.
                    // Despite the name, `png_data_url` may carry a
                    // `data:image/webp;base64,…` string. The backend decodes by
                    // splitting on the first `,` so the prefix is preserved and
                    // used to detect MIME type when serving via /image.png.
                    png_data_url: dataUrl,
                    // The transform metadata of the rendered image
                    // (from _captureCanvasAtFactor), NOT the live canvas/ds.
                    canvas_width: pushCanvasW,
                    canvas_height: pushCanvasH,
                    ds_scale: pushDsScale,
                    ds_offset_x: pushDsOffsetX,
                    ds_offset_y: pushDsOffsetY,
                    // Identity binding - the backend persists this
                    // alongside the PNG and refuses to serve it to a frontend asking
                    // for a different workflow. Set by _pushContent from the gate.
                    workflow_id: capturedWorkflowId,
                    // The djb2 content hash is NOT sent - it is node-only
                    // (skip-unchanged, recorded below via rec.contentHash).
                    // Persistent-cache freshness hash (FNV-1a-64). Worker-only;
                    // used as a hash-only freshness probe for the editor-image cache.
                    freshness_hash: freshnessHash,
                    // Telemetry - backend logs this; not required for behaviour.
                    capture_factor: usedFactor,
                    // Telemetry for the backend's EDITOR_SNAPSHOT_LOW_RES line:
                    // who captured, the factor asked, and why
                    // every high-res factor failed when it fell back.
                    capture_reason: reason,
                    capture_factor_asked: factor,
                    capture_note: result.note || "",
                };
            });
            if (!sent || !rec) return;

            // Record what we just pushed so subsequent unchanged ticks skip.
            _lastCapturedContentHash = rec.contentHash;
            _lastCapturedDsKey = rec.dsKey;
            // Record push time so the FORCE_PUSH_INTERVAL_MS safety net (above)
            // knows when to bypass skip-unchanged.
            _lastSuccessfulPushAt = Date.now();
            // Only a capture that LANDED guards against a
            // later downgrade (a failed hi-res push must not block factor 1).
            if (sent.ok) _lastPngPush = { workflowId: rec.workflowId, lineage: rec.lineage, factor: rec.factor, inPicture: rec.inPicture };
            comconLog.diag("captureAndPushPng: push complete (workflow_id=" + rec.workflowId + ", hash=" + rec.contentHash + ", factor=" + rec.factor + ", ok=" + sent.ok + ")");
        } catch (err) {
            comconLog.error("PREVIEW_FAILED", err);
        }
    })();
    try {
        return await _captureInflight;
    } finally {
        _captureInflight = null;
    }
}

/**
 * Fit all graph nodes into the canvas viewport before capturing a snapshot.
 *
 * Called from checkPendingCommand() immediately after a load_workflow command
 * is applied, to ensure the captured PNG shows the full workflow rather than
 * whatever empty region the ComfyUI canvas happened to be panned to.
 *
 * LiteGraph viewport math (verified from api-PMEBEU6k.js toCanvasContext + convertOffsetToCanvas):
 *   pixel = (graph_pos + offset) × scale
 * Therefore to centre graph_center on canvas_center:
 *   canvas_center = (graph_center + offset) × scale
 *   offset = canvas_center / scale − graph_center
 * DO NOT use `offset = canvas_center − graph_center × scale`, that inverts the formula
 * (hotspots would desync from the image at any scale != 1).
 *
 * We do NOT call this from the Layer-1 loadGraphData wrapper (the normal user
 * workflow-open path) because there the saved extra.ds viewport should be
 * preserved — the user chose that zoom/pan intentionally.
 *
 * _fitNodesToView runs ONLY for editor-initiated loads
 * (LOAD_WORKFLOW commands from the Comcon dashboard editor). It does NOT run
 * when a job is dispatched directly from the dashboard (Run / Generate tab).
 * In the direct-dispatch flow the job goes straight to ComfyUI's /prompt
 * endpoint; no LOAD_WORKFLOW command is queued, so checkPendingCommand never
 * calls this function. This is intentional: direct-dispatch jobs should not
 * move the ComfyUI viewport. Do not add _fitNodesToView
 * to the Layer-1 loadGraphData wrapper or any job-completion hook.
 */
function _fitNodesToView() {
    try {
        const lc = app.canvas;
        const canvasEl = lc?.canvas;
        const nodes = app.graph?._nodes;
        if (!lc || !canvasEl || !nodes || nodes.length === 0) return;

        // Modern ComfyUI (frontend v1.37+) wraps `node.pos` and `node.size`
        // in Vue reactive PROXIES that look like `{ "0": 2470, "1": 1720 }`
        // — NOT plain arrays. `Array.isArray(n.pos)` returns false for these,
        // and a guard like `!Array.isArray(n.pos) || !Array.isArray(n.size)`
        // would skip EVERY node and leave minX/minY at Infinity, so the
        // computed fit scale becomes Math.min(0.9, NaN, NaN) = NaN and the
        // editor PNG ends up showing only the previously-set viewport
        // (e.g. a saved `extra.ds.scale = 0.573`). Indexed access
        // (n.pos[0], n.pos[1]) works on BOTH the plain-array form (legacy
        // LiteGraph) and the Vue-proxy form (modern ComfyUI), so we coerce
        // each value via Number() and skip only when the result isn't finite.
        let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
        for (const n of nodes) {
            if (!n || typeof n.pos !== "object" || typeof n.size !== "object") continue;
            const px = Number(n.pos[0]);
            const py = Number(n.pos[1]);
            const sw = Number(n.size[0]);
            const sh = Number(n.size[1]);
            if (!Number.isFinite(px) || !Number.isFinite(py)) continue;
            if (!Number.isFinite(sw) || !Number.isFinite(sh)) continue;
            minX = Math.min(minX, px);
            minY = Math.min(minY, py);
            maxX = Math.max(maxX, px + sw);
            maxY = Math.max(maxY, py + sh);
        }
        if (!isFinite(minX)) return;

        const PADDING = 80;
        // Must use clientWidth/clientHeight (CSS/logical pixels) here.
        // canvasEl.width is physical raster pixels (= clientWidth × devicePixelRatio
        // on HiDPI screens). LiteGraph's ds.scale and ds.offset are in CSS-pixel
        // space, so the viewport math must use CSS pixel dimensions. Using
        // canvasEl.width on DPR=2 makes scale 2× too large, showing only the
        // top-left quarter of the workflow in the snapshot.
        const cw = canvasEl.clientWidth;
        const ch = canvasEl.clientHeight;
        const gw = (maxX - minX) + PADDING * 2;
        const gh = (maxY - minY) + PADDING * 2;
        // No 0.9 cap: it would collapse every small-graph workflow (5 nodes,
        // 50 nodes, etc.) to the SAME zoom level even though they naturally fit
        // at very different scales (5 nodes could fit at scale > 2.0, 50 nodes
        // at ~0.6). A sanity ceiling of 1.5 prevents grotesque oversize on a
        // 1- or 2-node workflow (would render at scale 5+ otherwise). Large
        // workflows are unaffected: a 453-node one fits at scale ≈ 0.098.
        const scale = Math.min(1.5, cw / gw, ch / gh);

        lc.ds.scale = scale;
        // offset = canvas_center / scale − graph_center
        lc.ds.offset = [
            (cw / 2) / scale - (minX + maxX) / 2,
            (ch / 2) / scale - (minY + maxY) / 2,
        ];
        // Use synchronous draw() rather than setDirty() — setDirty schedules
        // a redraw via requestAnimationFrame, which Chrome throttles when the
        // ComfyUI tab is in the background (as it always is when the Comcon
        // editor panel is open in a different tab). draw(true, true) forces an
        // immediate synchronous canvas repaint so the captured PNG is correct.
        if (typeof lc.draw === 'function') {
            lc.draw(true, true);
        } else {
            lc.setDirty(true, true); // LiteGraph fallback
        }
    } catch (e) {
        comconLog.diag("_fitNodesToView failed:", e);
    }
}

/**
 * Poll until app.graph._nodes is populated (or timeout).
 * Replaces a blind setTimeout(1000) that was unreliable under Chrome background
 * throttling — a 1000ms timer can stretch to 30+ s when the ComfyUI tab is
 * backgrounded.
 */
async function waitForGraphReady(timeoutMs = 8000) {
    const start = Date.now();
    while (Date.now() - start < timeoutMs) {
        const lc = app.canvas;
        const nodes = app.graph?._nodes;
        if (lc?.ds && nodes && nodes.length > 0) return true;
        await new Promise(r => setTimeout(r, 100));
    }
    comconLog.diag("waitForGraphReady timed out after", timeoutMs, "ms");
    return false;
}

/**
 * Ensure graphData.extra and graphData.extra.ds exist.
 *
 * ComfyUI's components-manager.js reads data.extra.ds without a null check.
 * Any workflow JSON that was serialized without these fields causes a crash
 * inside ComfyUI's load path. This guard appears in three call sites
 * (checkPendingCommand, loadGraphData patch, LOAD_WORKFLOW handler) — keep
 * all three pointing here instead of duplicating the logic.
 *
 * Only mutates valid graph objects (non-null objects). If graphData is
 * undefined/null (startup with no saved workflow), returns immediately — the
 * resulting crash inside components-manager.js is a ComfyUI bug, not ours to
 * mask.
 *
 * @param {any} graphData - The workflow graph object to guard. Mutated in place.
 */
function _safeGraphExtra(graphData) {
    if (!graphData || typeof graphData !== "object") return;
    if (!graphData.extra) graphData.extra = {};
    if (!graphData.extra.ds) graphData.extra.ds = {};
    // ComfyUI 1.42+'s ComfyApp.loadGraphData()
    // calls fitView() which reads `extra.ds.offset[0]` and `extra.ds.scale`
    // without null checks. An empty `extra.ds = {}` (as created above, or
    // left behind by `_stripSavedViewportForEditorLoad` in the editor-load
    // path) makes those reads throw "Cannot read properties of undefined
    // (reading '0')" — which crashes the entire load_workflow handler
    // mid-flight, so captureAndPushPng never runs and the editor sits at
    // "Sending workflow to ComfyUI…" for 45 s until the frontend timeout
    // fires. Provide a no-op default viewport (origin / scale 1) so
    // ComfyUI's internal fitView reads valid values. Our own
    // `_fitNodesToView` then overrides with a real fit-to-view AFTER the
    // graph has loaded — that runs in checkPendingCommand AFTER
    // waitForGraphReady() returns true.
    if (!Array.isArray(graphData.extra.ds.offset)) {
        graphData.extra.ds.offset = [0, 0];
    }
    if (typeof graphData.extra.ds.scale !== "number") {
        graphData.extra.ds.scale = 1;
    }
}

/**
 * Drop the workflow's saved viewport (extra.ds) before handing graphData to
 * app.loadGraphData() in the EDITOR LOAD path.
 *
 * Why this exists:
 *
 * ComfyUI's loadGraphData() restores `extra.ds.scale` and `extra.ds.offset`
 * from the workflow JSON synchronously during deserialization. A saved
 * workflow may carry the viewport its author happened to be looking at (e.g.
 * `extra.ds.scale = 0.573`, showing only the top-left quarter of a large graph).
 *
 * The editor flow then calls `_fitNodesToView()` to override with a real fit.
 * But the saved value re-applies after our fit (likely a ComfyUI Vue
 * post-deserialize hook re-reading extra.ds), so the captured snapshot would
 * show only part of the graph.
 *
 * So extra.ds is removed from the editor-load graphData BEFORE calling
 * loadGraphData. Then ComfyUI has nothing to restore and the fit-to-view value
 * sticks.
 *
 * We DO NOT use this in the workflow-pull `LOAD_WORKFLOW` (uppercase) path
 * because that path is intentionally invoked by job dispatch / preview
 * flows where the user's saved viewport IS desirable. Only the editor
 * `load_workflow` (lowercase, checkPendingCommand) flow drops the
 * viewport — the editor wants the full-fit view, not the saved view.
 *
 * Idempotent — safe to call with already-stripped graphData.
 */
/**
 * The graph the editor LOAD handler hands to loadIntoComconTab.
 *
 * A UI-format workflow is returned unchanged. An API-format workflow (Comi's
 * slots store the dispatch-ready `{id: {class_type, inputs}}` map) is turned
 * into a UI-format graph by comcon_api_graph.js, which builds it in a fresh
 * off-screen LGraph with ComfyUI's own runtime - app.rootGraph is never
 * touched, no tab is opened, no missing-nodes dialog is shown; the result is
 * loaded through the single Comcon tab like any other workflow. Class types
 * this ComfyUI has not registered are skipped and logged; the editor reports
 * them to the user from the worker's node registry ("N nodes could not be
 * drawn"). The converted graph lives only in the Comcon tab: the slot's
 * workflowJson (the API map) is never rewritten from it.
 *
 * Never throws: a node whose constructor threw is logged and counted
 * undrawn; if the conversion as a whole fails, or not one node could be drawn,
 * the Comcon tab gets a one-Note graph that says so in plain words. Either way
 * the LOAD handler goes on to load, capture, push and ACK with the cmd_id, so
 * the command is never re-run poll after poll and the editor shows that note
 * instead of spinning to its timeout or showing a blank grid.
 *
 * For an API-format workflow `out.result` is set to {drawn, undrawn, error} (error: null | "conversion_failed" |
 * "none_drawn"); the handler sends it in the ACK so the editor shows the node's
 * own count. A UI-format workflow leaves `out` untouched (the editor falls back
 * to its registry count).
 */
function _editorLoadGraph(workflow, runtime, out) {
    const api = unwrapApiWorkflow(workflow);
    if (!api) return workflow;
    const report = (drawn, undrawn, error) => { if (out) out.result = { drawn, undrawn, error }; };
    let result;
    try {
        result = apiWorkflowToGraph(api, runtime);
    } catch (err) {
        comconLog.error("COMMAND_PARSE_FAILED", "API-format workflow could not be converted:", err);
        report(0, Object.keys(api).length, "conversion_failed");
        return _editorFailureGraph(["It could not be converted on this computer."]);
    }
    const { graph, drawn, undrawn, inputErrors } = result;
    const failed = undrawn.filter((u) => u.error);
    if (failed.length || inputErrors.length) {
        comconLog.error(
            "COMMAND_PARSE_FAILED", "API-format workflow: some nodes or links could not be drawn:",
            failed.map((u) => u.class_type + ": " + u.error)
                .concat(inputErrors.map((e) => e.class_type + "." + (e.input ?? "*") + ": " + e.error)),
        );
    }
    comconLog.diag(
        "load_workflow api-format -> graph: drawn=" + drawn + " undrawn=" + undrawn.length
        + (undrawn.length ? " (" + undrawn.map((u) => u.class_type).join(", ") + ")" : ""),
    );
    report(drawn, undrawn.length, drawn === 0 ? "none_drawn" : null);
    if (drawn === 0) {
        return _editorFailureGraph([
            "None of its " + undrawn.length + " nodes are installed",
            "or could be drawn on this computer.",
        ]);
    }
    return graph;
}

/** A one-Note UI graph shown in the Comcon tab when an API-format workflow
 *  cannot be drawn at all - the editor's snapshot then states the failure
 *  instead of showing an empty grid. `Note` is ComfyUI's own frontend node.
 *
 *  The snapshot draws the Note through _drawWidgetTextOverlays, which does NOT
 *  wrap: it splits on "\n", clips each line to (size[0] - 16) at 12px Arial
 *  and shows floor((size[1] - 46) / 15) lines. So the message is pre-broken
 *  into short lines (each well under 424px) and the node is tall enough for
 *  all of them - the whole text, "Open the List view ..." included, is
 *  readable. Pinned by comcon_api_graph.test.mjs (real overlay, Arial metrics).
 *  @param {string[]} reasonLines */
function _editorFailureGraph(reasonLines) {
    const lines = [
        "Comcon could not draw this workflow.",
        ...reasonLines,
        "",
        "Open the List view in Comcon",
        "to see and edit its nodes.",
    ];
    return {
        last_node_id: 1, last_link_id: 0,
        nodes: [{
            id: 1, type: "Note", pos: [0, 0], size: [440, 160], flags: {}, order: 0, mode: 0,
            properties: {},
            widgets_values: [lines.join("\n")],
        }],
        links: [], groups: [], config: {}, extra: {}, version: 0.4,
    };
}

function _stripSavedViewportForEditorLoad(graphData) {
    if (!graphData || typeof graphData !== "object") return;
    if (graphData.extra && typeof graphData.extra === "object") {
        // Drop ds entirely — `_safeGraphExtra` then sets `extra.ds = {}`
        // (an empty object), which ComfyUI treats as "no saved viewport".
        delete graphData.extra.ds;
    }
}

// This page renews itself after a node update, when nobody can lose anything
// by it (rules: tab_refresh.js).
const _tabRefresh = createTabRefresh({
    ownVersion: COMCON_WEB_VERSION,
    now: () => Date.now(),
    isHidden: () => document.visibilityState === "hidden",
    isTop: () => window.top === window && !_embedModeActive,
    isBusy: () => _processingCommandId !== null || _captureInflight !== null || _ackInFlight !== null
        || _isLayerOneSuppressed() || _pendingCloseAfterRender || _isComfyExecuting(),
    isDialogOpen: () => dialogIsOpen(document),
    getStore: _getWorkflowStore,
    isOwnTab: (wf) => proveComconOwnership(app, _getWorkflowStore(), wf).owned,
    readQueue: async () => {
        const resp = await api.fetchApi("/queue", { cache: "no-store" });
        return resp.ok ? await resp.json() : null;
    },
    session: _sessionStore(),
    reload: () => window.location.reload(),
});

/**
 * Editor command pipeline.
 *
 * comcon_sync.js runs as browser JS inside ComfyUI and cannot receive push
 * messages — so it POLLS comcon-node for pending commands. When the Comcon
 * frontend wants the worker to render a workflow, comcon-node queues a
 * load_workflow command; we apply it via app.loadGraphData(), let the canvas
 * settle, fit all nodes into view, capture a snapshot (reusing the existing
 * captureAndPushPng path), then ACK so comcon-node can clear the command.
 */
async function checkPendingCommand() {
    try {
        const resp = await syncFetch('/comcon/pending-command?page=' + encodeURIComponent(_pageId) + '&v=' + COMCON_WEB_VERSION);
        const cmd = await resp.json();
        if (!cmd || typeof cmd !== "object") return;
        // A different node process -> its ids restart.
        const boot = typeof cmd.boot === "string" ? cmd.boot : "";
        if (boot !== _cmdLedger.boot) _cmdLedger = { boot, doneId: 0, unacked: null };
        const cmdId = typeof cmd.cmd_id === "number" ? cmd.cmd_id : null;
        if (cmdId === null) {
            // Nothing pending: an un-landed ACK has nothing left to clear.
            _cmdLedger.unacked = null;
            if (await _tabRefresh.check(cmd.node_version) === "reloaded") {
                comconLog.diag("reloading this page: the node is now " + cmd.node_version);
            }
            return;
        }
        if (cmdId <= _cmdLedger.doneId) {
            // Already run on this page. Either a late answer (drop), or the node
            // still holds it because our ACK did not land: re-send the ACK only.
            const u = _cmdLedger.unacked;
            if (u && u.cmd_id === cmdId) await _sendCommandAck(u);
            return;
        }

        // Every ACK includes cmd_id so the server can reject stale ACKs from
        // superseded in-flight commands. If the server queued a new command
        // while we were processing the old one, the old ACK carries the wrong
        // cmd_id and the server ignores it - the new command stays pending and
        // gets processed on the next poll.
        // The command is marked DONE before the ACK is
        // sent, so no later answer can run it again; a failed ACK is retried.
        const ackForCmd = async (extra = {}) => {
            if (cmdId > _cmdLedger.doneId) _cmdLedger.doneId = cmdId;
            _cmdLedger.unacked = { cmd_id: cmdId, extra };
            await _sendCommandAck(_cmdLedger.unacked);
        };

        // Concurrency lock (see declaration of `_processingCommandId`). Ignore
        // polls that return a command we're already processing - every
        // 2-second poll while the handler is running would otherwise spawn a
        // duplicate handler instance.
        if (cmdId === _processingCommandId) {
            return;
        }
        if (!_CLAIMED_COMMAND_TYPES.has(cmd.type)) return;

        // One page per node runs a given command.
        _processingCommandId = cmdId;
        let claimed = false;
        try {
            claimed = await _claimCommand(cmdId);
        } finally {
            if (!claimed) _processingCommandId = null;
        }
        if (!claimed) return;

        if (cmd.type === 'probe_freshness_hash') {
            // Hash-only freshness probe (persistent-image-cache reopen flow).
            // Compute the LIVE freshness hash and ACK it back WITHOUT capturing
            // or pushing a PNG, and WITHOUT touching the load path / suppression /
            // fit-to-view. This is the cheap primitive that lets the editor verify
            // a cached image is still fresh without a full 20-30s capture.
            try {
                const probeHash = _pictureFreshness();
                await ackForCmd({ freshness_hash: probeHash });
            } finally {
                _processingCommandId = null;
            }
            return;
        }

        if (cmd.type === 'load_workflow') {
            _processingCommandId = cmd.cmd_id;
            // The try/finally below releases the concurrency lock on any throw.
            try {
            comconLog.diag("load_workflow start -- workflow_id=" + (cmd.workflow_id || "") + " workflow_name=" + (cmd.workflow_name || "") + " cmd_id=" + cmd.cmd_id);
            // An API-format workflow is
            // converted OFF-SCREEN to the UI graph first (loadGraphData would
            // install an empty graph); a UI-format workflow passes through.
            const loadOut = {};
            const graphData = _editorLoadGraph(cmd.workflow, {
                LiteGraph: window.LiteGraph, LGraph: window.LGraph,
            }, loadOut);
            // Drop the workflow's saved viewport BEFORE _safeGraphExtra
            // re-introduces an empty one; otherwise the editor capture inherits
            // a partial-graph viewport saved by the workflow author and
            // _fitNodesToView's fit gets overwritten by ComfyUI's
            // post-deserialize ds restore. See _stripSavedViewportForEditorLoad
            // for the full rationale.
            _stripSavedViewportForEditorLoad(graphData);
            _safeGraphExtra(graphData);
            // Bind subsequent snapshots to the workflow that
            // this load installs. `_currentWorkflowId` is included in every
            // captureAndPushPng so the backend can refuse to serve this
            // snapshot to a frontend asking for a different workflow. Empty
            // string when the command didn't carry an id (older backend) —
            // the metadata endpoint then treats it as "unknown identity"
            // and the frontend keeps polling until the next match.
            const incomingWorkflowId = (cmd && typeof cmd.workflow_id === "string") ? cmd.workflow_id : "";
            const incomingWorkflowName = (cmd && typeof cmd.workflow_name === "string") ? cmd.workflow_name : "";
            _currentWorkflowId = incomingWorkflowId;
            // Suppression spans the FULL load → fit → capture pipeline, not
            // just load + fit. The periodic capture (`setInterval` at the
            // bottom of setup, gated by `_isLayerOneSuppressed()`) would
            // otherwise fire after the load handler popped suppression but
            // BEFORE `captureAndPushPng(true)` finished, capture the LIVE
            // canvas at factor=1 (low-res) and replace the hi-res snapshot in
            // the backend cache (the editor would open with a tiny image).
            _pushLayerOneSuppression();
            try {
                // Load into Comcon's OWN tab ("Comcon preview"), reused on every
                // editor load. Passing `activeWorkflow` as the 4th arg would
                // overwrite whichever tab the user had active, and on a
                // just-opened page (no active workflow yet) ComfyUI's
                // afterLoadNewGraph(null) would mint a new
                // "Unsaved Workflow (N)" per load. See comcon_tab.js for the
                // reuse / adopt / create rules and the bundle evidence (same
                // API on frontend 1.42.8 / ComfyUI 0.18.1 and 1.42.15 / 0.20.1).
                await loadIntoComconTab({
                    app,
                    getStore: _getWorkflowStore,
                    state: _comconTabState,
                    graphData,
                    loadOptions: {
                        showMissingNodesDialog: false,
                        showMissingModelsDialog: false,
                        deferWarnings: true,
                    },
                });
                // Readiness poll instead of a blind 1000ms sleep.
                // Under Chrome background throttling a 1000ms setTimeout can fire after 30+ s.
                const ready = await waitForGraphReady();
                if (!ready) {
                    comconLog.diag("graph not ready after load; capturing anyway");
                }
                _fitNodesToView();                              // centre all nodes before capture
                await new Promise(r => setTimeout(r, 300));    // let canvas re-render after fit
            } catch (loadErr) {
                // If load+fit threw, release the suppression now (we will not
                // reach the post-handler suppression release at the very end
                // because we'll have skipped the capture block too).
                _popLayerOneSuppression();
                throw loadErr;
            }
            comconLog.diag("load_workflow post-fit -- nodes=" + (app.graph?._nodes?.length || 0) + " ds.scale=" + (app.canvas?.ds?.scale) + " _currentWorkflowId=" + _currentWorkflowId);
            // Clear the skip-unchanged trackers so the explicit user-initiated
            // load ALWAYS pushes a snapshot to the backend. Otherwise, if the
            // user loads the same workflow twice (with the same fitted
            // viewport) the second captureAndPushPng would skip-unchanged -
            // but the backend cache may have been evicted or invalidated by a
            // restart in between, so the editor would poll for 45 s and time
            // out with "ComfyUI took too long to render".
            // The skip-unchanged optimization is only sound for PERIODIC /
            // afterChange captures where the backend cache hasn't moved.
            _lastCapturedContentHash = "";
            _lastCapturedDsKey = "";
            // captureAndPushPng is awaited directly, not debounced: a debounce
            // would fire after the handler returned, and in that window
            // `_currentWorkflowId` is visible to any concurrent code path (e.g.
            // afterChange, periodic capture) that might overwrite it. Awaiting
            // here guarantees the workflow_id used for the push is the one the
            // load handler set. Inflight coalescing inside captureAndPushPng
            // protects against rapid double-loads.
            // DRAIN any inflight capture first, then do our own. A startup
            // captureAndPushPng (fired from the Layer-1 patch + the "Initial
            // workflow pushed on startup" path) may still be mid-push when this
            // handler gets here; with inflight coalescing our explicit call
            // would just AWAIT that capture and return, NO new capture. The
            // startup capture ran with whatever state was active at ComfyUI
            // startup (often an empty/different workflow at factor 1), leaving a
            // small native-canvas-size PNG in the backend cache.
            //
            // So: wait for any inflight capture to finish, then CLEAR
            // `_captureInflight` so our own call definitely re-enters the
            // capture body and produces a factor-N capture of the freshly-loaded
            // workflow.
            if (_captureInflight) {
                comconLog.diag("load_workflow → draining inflight capture");
                try { await _captureInflight; } catch (_) { /* error logged inside */ }
                _captureInflight = null;
            }
            // Re-clear the skip-unchanged trackers AFTER drain — the inflight
            // capture may have just set them to the old workflow's hash. We want our
            // call to do a fresh capture regardless.
            _lastCapturedContentHash = "";
            _lastCapturedDsKey = "";
            comconLog.diag("load_workflow → captureAndPushPng start (high-res)");
            // allowHighRes=true makes _captureCanvasAtFactor render at
            // factor N. This is the ONLY call site that opts in to high-res
            // capture; periodic / Layer-1 / afterChange all stay on factor 1
            // (the high-res render is expensive and resizes the live canvas).
            const earlierPush = _lastPngPush;
            await captureAndPushPng(true, "load");
            comconLog.diag("load_workflow → captureAndPushPng done");
            // A just-opened tab can fail every high-res factor once (the live
            // canvas, factor 1, lands under the editor's id and nothing
            // replaces it). Retry the high-res capture ONCE after a beat;
            // a higher factor replaces the low one (no-downgrade guard).
            if (_editorLoadNeedsHighResRetry(_lastPngPush, _currentWorkflowId)) {
                comconLog.diag("load_workflow → high-res capture landed at factor " + _lastPngPush.factor + "; retrying once");
                await new Promise(r => setTimeout(r, 1000));
                _lastCapturedContentHash = "";
                _lastCapturedDsKey = "";
                await captureAndPushPng(true, "load-retry");
            }
            // Mark the Comcon tab clean again ONLY while it still holds exactly
            // what Comcon loaded (the stamp's content hash), or it changed with
            // NO user input since the stamp (ComfyUI's first-draw node-size /
            // extension normalisation: re-stamped). If the user edited it
            // during the load / fit / capture, it stays modified and is theirs
            // from now on: never cleaned, never loaded into again.
            if (_comconTabState.ref) {
                // Let the on-screen draws (node-size normalisation) and
                // extensions react first; bounded, since a background page
                // gets no animation frames.
                await _settleFrames();
                const stillOurs = settleComconTab(app, _getWorkflowStore(), _comconTabState.ref);
                if (!stillOurs) {
                    comconLog.diag("Comcon tab was edited during the load - left as the user's");
                    _comconTabState.ref = null;
                } else {
                    // Extensions react to the clean's graphChanged a moment
                    // later (use_everywhere: extra.ue_links); pick that up soon
                    // so the draft ComfyUI persists stays adoptable after a
                    // reload (the Layer-3 tick is the 5 s backstop).
                    // Each re-stamp (and the mark-clean
                    // it does -> checkState -> graphChanged) runs INSIDE the
                    // push suppression, so it schedules no factor-1 capture
                    // over the hi-res one (the settle above already runs
                    // inside the load's suppression window). Anything later
                    // (an extension reacting asynchronously) is caught by the
                    // no-downgrade guard (_isResolutionDowngrade).
                    for (const ms of [600, 2000]) {
                        setTimeout(() => { _withPushSuppressed(() => refreshComconStamp(app, _getWorkflowStore())); }, ms);
                    }
                }
            }
            // Release Layer-1 suppression NOW (after
            // the hi-res push has landed in the backend cache). Periodic
            // captures resume from the next tick.
            _popLayerOneSuppression();
            // {drawn, undrawn, error} for an
            // API-format load, and how many nodes the picture that landed for it holds
            // (null = no picture landed, or unknown); nothing extra for a UI-format one.
            const landed = _lastPngPush !== earlierPush && _lastPngPush.workflowId === _currentWorkflowId
                ? _lastPngPush.inPicture ?? null : null;
            await ackForCmd(loadOut.result ? { ...loadOut.result, in_picture: landed } : {});
            comconLog.diag("load_workflow → ACK sent for cmd_id=" + cmd.cmd_id);
            } finally {
                // Release the concurrency lock so
                // the NEXT genuinely-new command (with a different cmd_id)
                // can be processed by the next poll. If we set this back to
                // null while the same cmd_id is still pending (ACK was
                // ignored due to a newer command queueing during our run),
                // the next poll will simply re-fetch that newer command.
                _processingCommandId = null;
            }
        } else if (cmd.type === 'clear_workflow') {
            _processingCommandId = cmd.cmd_id;
            try {
                // Clearing the workflow drops the identity binding too,
                // so the next periodic capture (if any) reports an empty id and
                // does not get mistakenly matched against an unrelated request.
                _currentWorkflowId = "";
                app.clean();
                await ackForCmd();
            } finally {
                _processingCommandId = null;
            }
        } else if (cmd.type === 'close_managed_tab') {
            _processingCommandId = cmd.cmd_id;
            try {
                // Editor-clear path. Backend relays close_managed_tab=true
                // from POST /api/worker/{id}/editor/clear → comcon-node
                // /comcon/clear-workflow. We close the comcon-managed tab, then ACK.
                await closeComconManagedTab("editor-clear");
                await ackForCmd();
            } finally {
                _processingCommandId = null;
            }
        } else if (cmd.type === 'set_close_after_render') {
            _processingCommandId = cmd.cmd_id;
            try {
                // Run-dispatch path. Backend sets close_after_render=true
                // on the pending command when the user dispatches a job from the editor.
                // comcon_sync.js records the flag; the execution_success listener fires
                // closeComconManagedTab("render-complete") when the render finishes.
                _pendingCloseAfterRender = cmd.enabled !== false;
                comconLog.diag("close_after_render flag set to", _pendingCloseAfterRender);
                await ackForCmd();
            } finally {
                _processingCommandId = null;
            }
        }
    } catch (e) {
        // A failed poll retries next tick; tab-open detection (comcon-node
        // /comcon/tab-status) handles a genuinely dead tab. Never swallowed - logged, at most once a minute (comconLog.error).
        comconLog.error("POLL_FAILED", e);
    }
}

/**
 * Serialize the current workflow and push it.
 * Returns the JSON string that was pushed, or null on failure.
 */
async function pushWorkflow() {
    // In embedded mode, don't push until LOAD_WORKFLOW has been received.
    // Otherwise the startup/auto-loaded workflow triggers WORKFLOW_CHANGED
    // with stale data, overwriting the user's intended workflow.
    if (_isEmbedded && !_embedLoadReceived) return null;
    try {
        // Only the proven Comcon tab's
        // graph is pushed, pinned or not (never the user's own tab).
        let json = null;
        await _pushContent((gate) => {
            const graphData = gate.graph;
            if (!graphData) return null;
            json = JSON.stringify(graphData);
            return { workflow_json: json };
        });
        return json;
    } catch (err) {
        comconLog.error("PUSH_FAILED", err);
        return null;
    }
}

/**
 * Fast djb2 hash of a string — used by the safety-net to detect changes
 * without pushing the full JSON on every tick.
 */
function hashString(str) {
    let h = 5381;
    for (let i = 0; i < str.length; i++) {
        h = ((h << 5) + h) ^ str.charCodeAt(i);
    }
    return h >>> 0;
}

// ---------------------------------------------------------------------------
// Debounce utility
// ---------------------------------------------------------------------------

function makeDebounced(fn, delayMs) {
    let timerId = null;
    return function (...args) {
        clearTimeout(timerId);
        timerId = setTimeout(() => fn(...args), delayMs);
    };
}

// The 2 s command poll runs off a
// throttle-exempt Web Worker clock (with a setInterval fallback). The clock
// itself lives in the import-free sibling module poll_clock.js so it can be
// unit-tested in isolation; see startPollClock's header for the full rationale.

// ---------------------------------------------------------------------------
// Debounced first-capture-after-load.
// Initialized lazily in setup() so makeDebounced is already defined.
// ---------------------------------------------------------------------------
let _debouncedLoadCapture = null;

// ---------------------------------------------------------------------------
// Embed mode — hide/show ComfyUI chrome
// ---------------------------------------------------------------------------

/**
 * Apply or remove embed-mode CSS that hides ComfyUI UI chrome.
 * Selectors checked against the live ComfyUI DOM.
 * @param {boolean} active
 */
/** Embed mode observer — re-applies CSS if ComfyUI's Vue reactivity removes it */
let _embedObserver = null;
let _savedProcessContextMenu = null;

// ---------------------------------------------------------------------------
// Context-menu suppression interval with matching clear.
// The interval that removes .litecontextmenu elements runs every 100 ms while
// embed mode is active. It is cleared on embed-mode exit and on beforeunload.
// ---------------------------------------------------------------------------
let _contextMenuSuppressionTimer = null;

function _enableContextMenuSuppression() {
    if (_contextMenuSuppressionTimer) return;  // already running
    _contextMenuSuppressionTimer = setInterval(() => {
        document.querySelectorAll('.litecontextmenu').forEach(el => el.remove());
    }, 100);
}

function _disableContextMenuSuppression() {
    if (_contextMenuSuppressionTimer) {
        clearInterval(_contextMenuSuppressionTimer);
        _contextMenuSuppressionTimer = null;
    }
}

function _applyEmbedMode(active) {
    comconLog.diag("_applyEmbedMode called, active:", active);
    _embedModeActive = active;

    // Clean up observer
    if (_embedObserver) { _embedObserver.disconnect(); _embedObserver = null; }

    const existing = document.getElementById('comcon-embed-css');
    if (!active) {
        existing?.remove();
        // Restore LGraphCanvas context menu if we patched it
        if (_savedProcessContextMenu) {
            try {
                if (typeof LGraphCanvas !== 'undefined') {
                    LGraphCanvas.prototype.processContextMenu = _savedProcessContextMenu;
                }
            } catch (_) {}
            _savedProcessContextMenu = null;
        }
        // Clear context-menu suppression interval on embed-mode exit
        _disableContextMenuSuppression();
        return;
    }

    // Master list of selectors to hide — used by both CSS and JS force-hide
    const EMBED_HIDE_SELECTORS = [
        // Sidebar: both the nav and its parent wrapper
        '.side-tool-bar-container',      // nav element (with hyphens)
        '.side-toolbar-container',        // parent div wrapper (no hyphen between tool/bar)
        '[class*="side-tool-bar"]',
        '[class*="side-toolbar"]',
        // Top chrome
        '.actionbar-container',
        '.workflow-tabs-container',
        '.comfyui-body-top',
        '.comfyui-body-bottom',
        // Breadcrumb bar (contains the ≡ hamburger in newer ComfyUI)
        '.subgraph-breadcrumb',
        // Menus
        '.comfy-menu',
        '.comfyui-menu',
        // Hamburger menu (older ComfyUI)
        '.comfy-menu-button-wrapper',
        'button.comfy-menu-btn',
        // Settings / queue
        '.comfy-settings-btn',
        '.comfyui-queue-btn',
        // LiteGraph context menu
        '.litecontextmenu',
        '.litegraph .dialog',
        // Missing nodes / error dialogs
        '.comfy-modal',
        '.comfy-modal-content',
        'dialog',
        '.p-dialog',
        '.p-dialog-mask',
    ];

    function _injectCSS() {
        if (document.getElementById('comcon-embed-css')) return;
        const style = document.createElement('style');
        style.id = 'comcon-embed-css';
        style.textContent = `
            /* ComfyUI embed mode — hide all chrome */
            ${EMBED_HIDE_SELECTORS.join(',\n            ')} { display: none !important; visibility: hidden !important; }
            /* Extra suppression for LiteGraph context menu */
            .litecontextmenu { opacity: 0 !important; pointer-events: none !important; }
            /* Canvas fills the entire viewport */
            #graph-canvas { position: absolute !important; top: 0 !important; left: 0 !important;
                            width: 100% !important; height: 100% !important; }
            /* Suppress error indicators on nodes (red borders, missing-node warnings) */
            .litegraph .litecontextmenu,
            .graph-canvas-panel .node-error,
            [class*="missing"],
            .comfy-missing-nodes,
            .node-slot-error { display: none !important; }
            /* Remove red outlines/borders from any node elements */
            .litegraph .litegraph-node { outline: none !important; box-shadow: none !important; }
        `;
        document.head.appendChild(style);
    }

    _injectCSS();

    // Also directly hide elements (belt-and-suspenders — CSS + inline style)
    // LIGHTWEIGHT version — no shadow DOM traversal, safe for MutationObserver
    function _forceHideElements() {
        for (const sel of EMBED_HIDE_SELECTORS) {
            document.querySelectorAll(sel).forEach(el => {
                el.style.setProperty('display', 'none', 'important');
                el.style.setProperty('visibility', 'hidden', 'important');
            });
        }
    }

    // Auto-dismiss missing nodes / error dialogs
    // Only called from debounced observer, not on every mutation
    function _dismissDialogs() {
        try {
            const dialogEls = document.querySelectorAll('dialog[open], .comfy-modal, .p-dialog');
            dialogEls.forEach(dlg => {
                const allBtns = dlg.querySelectorAll('button');
                for (const b of allBtns) {
                    const t = (b.textContent || '').trim().toLowerCase();
                    if (t === 'ok' || t === 'close' || t === 'dismiss' || t === 'x') {
                        b.click();
                        return;
                    }
                }
                dlg.remove();
            });
        } catch (_) { /* dialog dismissal is best-effort */ }
    }

    // Heavy shadow DOM traversal — runs ONCE at startup, not on every mutation
    function _forceHideShadowDOM() {
        try {
            document.querySelectorAll('*').forEach(el => {
                if (el.shadowRoot) {
                    for (const sel of EMBED_HIDE_SELECTORS) {
                        el.shadowRoot.querySelectorAll(sel).forEach(inner => {
                            inner.style.setProperty('display', 'none', 'important');
                            inner.style.setProperty('visibility', 'hidden', 'important');
                        });
                    }
                }
            });
        } catch (_) { /* shadow DOM traversal is best-effort */ }
    }

    _forceHideElements();

    // MutationObserver: re-hide if ComfyUI's Vue re-renders and removes our styles
    // DEBOUNCED to prevent infinite loop (setting inline styles triggers more mutations)
    let _mutationTimer = null;
    _embedObserver = new MutationObserver(() => {
        if (_mutationTimer) return;
        _mutationTimer = setTimeout(() => {
            _mutationTimer = null;
            _injectCSS();
            _forceHideElements();
            _dismissDialogs();
        }, 100);
    });
    _embedObserver.observe(document.body, { childList: true, subtree: true });

    // Startup interval: re-run _forceHideElements every 200ms for the first 5 seconds
    // to catch late-rendering elements (e.g., hamburger rendered after MutationObserver fires)
    const _startupHideInterval = setInterval(_forceHideElements, 200);
    setTimeout(() => clearInterval(_startupHideInterval), 5000);

    // Run shadow DOM traversal once after 2s (when ComfyUI has fully rendered)
    setTimeout(_forceHideShadowDOM, 2000);

    // Hide FPS counter — LiteGraph renders it on-canvas via show_info flag.
    // Some ComfyUI builds also add a DOM overlay; hide both.
    try {
        if (app.canvas) app.canvas.show_info = false;
    } catch (_) { /* canvas may not be ready */ }
    const _fpsCss = document.createElement('style');
    _fpsCss.textContent = '#comfy-fps-display, .comfy-fps, .comfyui-fps, .litegraph-fps { display: none !important; }';
    document.head.appendChild(_fpsCss);
    // Retry after ComfyUI finishes initializing (canvas.show_info may reset on load)
    setTimeout(() => { try { if (app.canvas) app.canvas.show_info = false; } catch (_) {} }, 2000);
    setTimeout(() => { try { if (app.canvas) app.canvas.show_info = false; } catch (_) {} }, 5000);

    // Patch LGraphCanvas.prototype.processContextMenu to no-op in embed mode
    try {
        if (typeof LGraphCanvas !== 'undefined' && LGraphCanvas.prototype.processContextMenu) {
            _savedProcessContextMenu = LGraphCanvas.prototype.processContextMenu;
            LGraphCanvas.prototype.processContextMenu = function() {};
        }
    } catch (_) { /* LGraphCanvas may not be available yet */ }

    // Suppress red error borders on nodes (missing models, etc.)
    // LiteGraph draws a red border via node.color in drawNode. Override drawNodeShape
    // to skip error coloring for nodes flagged with errors.
    try {
        if (typeof LGraphCanvas !== 'undefined') {
            const origDrawNodeShape = LGraphCanvas.prototype.drawNodeShape;
            if (origDrawNodeShape) {
                LGraphCanvas.prototype.drawNodeShape = function(node, ctx, size, fgcolor, bgcolor, selected, mouse_over) {
                    // Temporarily clear error-related color overrides
                    const savedColor = node.color;
                    if (node.color === "#FF0000" || node.color === "red" || (node.flags?.error)) {
                        node.color = null;
                    }
                    const result = origDrawNodeShape.call(this, node, ctx, size, fgcolor, bgcolor, selected, mouse_over);
                    node.color = savedColor;
                    return result;
                };
            }
        }
    } catch (_) { /* drawNodeShape patch best-effort */ }
}

// ---------------------------------------------------------------------------
// Sidebar measurement — publish --cc-comfy-sidebar-w CSS variable for panel
// ---------------------------------------------------------------------------

(function initSidebarMeasure() {
    const SELECTORS = ['.comfyui-menu', '.comfy-menu', '.comfy-menu-button-wrapper'];
    let _debounceTimer = null;

    function measureSidebar() {
        for (const sel of SELECTORS) {
            const el = document.querySelector(sel);
            if (el) {
                const w = el.getBoundingClientRect().width;
                if (w > 0) {
                    document.documentElement.style.setProperty('--cc-comfy-sidebar-w', `${Math.round(w)}px`);
                    return;
                }
            }
        }
    }

    function debouncedMeasure() {
        if (_debounceTimer) return;
        _debounceTimer = setTimeout(() => {
            _debounceTimer = null;
            measureSidebar();
        }, 150);
    }

    window.addEventListener('resize', debouncedMeasure);

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', () => {
            measureSidebar();
            const obs = new MutationObserver(debouncedMeasure);
            obs.observe(document.body, { subtree: true, childList: true });
        });
    } else {
        measureSidebar();
        const obs = new MutationObserver(debouncedMeasure);
        obs.observe(document.body, { subtree: true, childList: true });
    }

    window.__comconRemeasureSidebar = measureSidebar;
})();

// ---------------------------------------------------------------------------
// Lifecycle cleanup on page unload.
// Restores all global mutations made at load time so that any page subsequently
// loaded in the same tab sees a clean environment.
// ---------------------------------------------------------------------------
window.addEventListener('beforeunload', () => {
    // Restore LGraphCanvas.prototype.processContextMenu if patched
    if (_savedProcessContextMenu) {
        try {
            if (typeof LGraphCanvas !== 'undefined') {
                LGraphCanvas.prototype.processContextMenu = _savedProcessContextMenu;
            }
        } catch (_) {}
        _savedProcessContextMenu = null;
    }
    // Clear the context-menu suppression interval
    _disableContextMenuSuppression();
});

// ---------------------------------------------------------------------------
// Extension registration
// ---------------------------------------------------------------------------

app.registerExtension({
    name: "Comcon.LiveSync",

    async setup() {
        comconLog.diag("Live sync extension loaded" + (_isEmbedded ? " (EMBEDDED MODE)" : ""));

        // If loaded inside the Comcon embedded editor, apply embed mode CSS immediately.
        // Don't wait for the EMBED_MODE command from the queue — it solves the race condition
        // where the standalone page's poll would consume the command first.
        if (_isEmbedded) {
            _applyEmbedMode(true);
            comconLog.diag("Embed mode applied immediately via URL parameter");
        }

        // ── Embed mode: suppress node error indicators ──────────────────────
        // LiteGraph draws red borders and X badges on nodes whose custom node
        // type isn't registered. In embed mode these are distracting — the user
        // can't install missing nodes from the embedded editor anyway.
        function _suppressNodeErrors() {
            try {
                const graph = app.graph;
                if (!graph?._nodes) return;
                let changed = false;
                for (const node of graph._nodes) {
                    // Clear any reddish color (error indicators)
                    const c = (node.color || "").toLowerCase();
                    if (c && (c.includes("f00") || c.includes("ff0000") || c === "red"
                        || c.includes("e00") || c.includes("d00") || c.includes("c00"))) {
                        node.color = null;
                        changed = true;
                    }
                    const bg = (node.bgcolor || "").toLowerCase();
                    if (bg && (bg.includes("f00") || bg.includes("ff0000") || bg === "red"
                        || bg.includes("e00") || bg.includes("d00") || bg.includes("c00"))) {
                        node.bgcolor = null;
                        changed = true;
                    }
                    // Remove error/warning flags
                    if (node.flags) {
                        if (node.flags.error) { delete node.flags.error; changed = true; }
                    }
                    // ComfyUI sets node.is_missing = true for unregistered types
                    if (node.is_missing) { node.is_missing = false; changed = true; }
                    // ComfyUI may set boxcolor for error state
                    const bc = (node.boxcolor || "").toLowerCase();
                    if (bc && (bc.includes("f00") || bc.includes("ff0000") || bc === "red")) {
                        node.boxcolor = null;
                        changed = true;
                    }
                }
                // Force canvas redraw to clear stale error rendering
                if (changed && app.canvas) app.canvas.setDirty(true, true);
            } catch (_) { /* best-effort */ }
        }

        // In embed mode, periodically suppress error indicators
        if (_isEmbedded) {
            setInterval(_suppressNodeErrors, 3000);
        }

        const debouncedWorkflow = makeDebounced(pushWorkflow, WORKFLOW_DEBOUNCE_MS);
        const debouncedPng      = makeDebounced(captureAndPushPng, PNG_DEBOUNCE_MS);

        // Lazily initialize the load-capture debounce now that makeDebounced
        // is available. 150 ms window collapses rapid double-load into one capture.
        if (!_debouncedLoadCapture) {
            _debouncedLoadCapture = makeDebounced(captureAndPushPng, 150);
        }

        // Track last pushed hash for the safety net
        let lastPushedHash = null;

        // ── LAYER 1: patch app.loadGraphData ─────────────────────────────────
        //
        // app.loadGraphData() is the single internal function ComfyUI calls for
        // ALL workflow loads: startup restore, drag-drop, File→Open, tab switch.
        // We wrap it so every load is immediately pushed to Comcon.
        //
        // We do NOT debounce here — a load is a deliberate discrete event, not a
        // rapid stream of edits. We want Comcon to update the moment the new
        // workflow is active in ComfyUI.
        //
        try {
            const originalLoad = app.loadGraphData?.bind(app);
            if (originalLoad) {
                app.loadGraphData = async function (graphData, ...rest) {
                    // No-ops on undefined/null.
                    _safeGraphExtra(graphData);
                    const result = await originalLoad(graphData, ...rest);
                    // Push immediately after load completes — small delay lets
                    // ComfyUI finish any async post-load node setup.
                    // Skip when the editor-load command path is active:
                    // checkPendingCommand() pushes a Layer-1 suppression so
                    // that _fitNodesToView() can run before the snapshot is taken.
                    // Only schedule the Layer-1 follow-up capture when NOT inside an
                    // editor-load flow. Without this guard, the T+300ms snapshot can arrive
                    // before _fitNodesToView() has run, and the frontend accepts it as "fresh",
                    // displaying the wrong viewport. Double-check at fire time for concurrent paths.
                    if (!_isLayerOneSuppressed()) {
                        setTimeout(async () => {
                            if (_isLayerOneSuppressed()) return;  // double-check at fire time
                            const json = await pushWorkflow();
                            if (json !== null) {
                                lastPushedHash = hashString(json);
                            }
                            // Clear the skip-unchanged
                            // trackers so a user-initiated load (startup restore,
                            // tab switch, drag-drop, File→Open) ALWAYS pushes a
                            // fresh snapshot. Backend cache and browser-side
                            // tracker can diverge (server restart, eviction); the
                            // editor expects a push on every deliberate load.
                            // Same rationale as the load_workflow handler above.
                            _lastCapturedContentHash = "";
                            _lastCapturedDsKey = "";
                            await captureAndPushPng(false, "layer1");
                        }, 300);
                    }
                    return result;
                };
                comconLog.diag("Patched app.loadGraphData for startup/tab/drag-drop sync");
            }
        } catch (err) {
            comconLog.diag("Could not patch app.loadGraphData:", err);
        }

        // ── LAYER 2a: graph.afterChange ───────────────────────────────────────
        //
        // Fires on every in-place graph mutation (node edits, connections, etc.)
        // while a workflow is already loaded. Does NOT fire on loads.
        //
        // Gated by `_isLayerOneSuppressed()`. During an editor-load command,
        // the load handler holds the suppression around its hi-res capture.
        // Without this gate, the load's graph mutations fire `afterChange` →
        // schedule `debouncedPng` (2 s delay) → it lands DURING the hi-res
        // capture window AND races the inflight coalescing: on a slow GPU
        // (~4 s hi-res capture), the debounced factor=1 push wins the race,
        // fills the backend cache with a low-res PNG under the editor's
        // workflow_id, and the editor displays the tiny image instead of the
        // hi-res one.
        //
        // Periodic snapshot captures (every PNG_INTERVAL_MS) already gate by
        // `_isLayerOneSuppressed()`; the workflow-JSON push
        // (`debouncedWorkflow` / `pushWorkflow`) is unaffected by the issue,
        // but we gate it for symmetry — the editor frontend re-fetches the
        // workflow JSON via the API anyway, and pushing during load adds
        // unnecessary traffic.
        try {
            const graph = app.graph;
            if (graph) {
                const originalAfterChange = graph.afterChange?.bind(graph);
                graph.afterChange = function (...args) {
                    if (originalAfterChange) originalAfterChange(...args);
                    if (_isLayerOneSuppressed()) return;
                    debouncedWorkflow();
                    debouncedPng();
                };
            }
        } catch (err) {
            comconLog.diag("Could not hook graph.afterChange:", err);
        }

        // ── LAYER 2b: graphChanged event (newer ComfyUI builds) ───────────────
        try {
            app.addEventListener("graphChanged", () => {
                if (_isLayerOneSuppressed()) return;
                debouncedWorkflow();
                debouncedPng();
            });
        } catch (_) {
            // addEventListener may not exist on older builds — silent fallback
        }

        // ── LAYER 3: hash-based safety net ────────────────────────────────────
        //
        // Every SAFETY_NET_INTERVAL ms, serialize the workflow, hash it, and
        // compare to the last push. Only pushes if something changed.
        // This is the catch-all for anything the above hooks miss.
        //
        setInterval(async () => {
            // In embedded mode, don't push until LOAD_WORKFLOW has been received.
            if (_isEmbedded && !_embedLoadReceived) return;
            try {
                // Only the Comcon tab's graph, PROVEN by its stamp (owner + this
                // tab + content hash), is ever pushed from here - never a user's
                // tab, never a Comcon tab the user edited.
                // Late normalisation of an untouched Comcon tab: re-stamp it
                // (bounded) so the draft ComfyUI persists stays adoptable.
                // Inside the push suppression (its
                // mark-clean emits graphChanged synchronously), so a re-stamp
                // schedules no factor-1 capture over the hi-res one.
                _withPushSuppressed(() => refreshComconStamp(app, _getWorkflowStore()));
                await _pushContent((gate) => {
                    const json = JSON.stringify(gate.graph);
                    const hash = hashString(json);
                    if (hash === lastPushedHash) return null;
                    lastPushedHash = hash;
                    return { workflow_json: json };
                });
            } catch (err) {
                comconLog.error("PUSH_FAILED", err);
            }
        }, SAFETY_NET_INTERVAL);

        // ── Periodic PNG capture ──────────────────────────────────────────────
        // While an editor session is active we MUST NOT push a
        // periodic capture that overwrites the fitted editor-load snapshot
        // with whatever ComfyUI happens to be showing at the next 10-s tick.
        // The editor-load path (checkPendingCommand) already pushes the
        // fitted snapshot once; further captures are unwanted (they would put
        // a wrong-workflow PNG in the cache).
        //
        // Suppression conditions (any true → skip the tick):
        //   • `_embedModeActive` — the user has the embedded Comcon editor
        //     open on this worker. Layer-1 + Layer-2 capture-on-change still
        //     fire for genuine user edits; only the unconditional 10-s tick
        //     is gated here.
        //   • `_isLayerOneSuppressed()` — an editor-load is in flight (the
        //     same counter that gates Layer-1's setTimeout capture). Avoids
        //     races between the load's fitted capture and a stray periodic.
        setInterval(async () => {
            if (_embedModeActive) return;            // editor active
            if (_isLayerOneSuppressed()) return;     // load in flight
            // Skip periodic when an editor session
            // is pinned (`_currentWorkflowId` set). The editor's hi-res snapshot
            // is in the backend cache; a periodic factor=1 push under the same
            // workflow_id would replace it with a low-res capture, and the
            // editor frontend (which polls every few seconds) would re-fetch
            // the low-res image: the user briefly sees hi-res, then it
            // degrades to low-res.
            // The editor's clear_workflow command resets `_currentWorkflowId`
            // back to "" so periodic resumes when the editor closes.
            if (_currentWorkflowId) return;
            await captureAndPushPng(false, "periodic");
        }, PNG_INTERVAL_MS);

        // ── Initial push on startup ───────────────────────────────────────────
        //
        // ComfyUI restores the last workflow during setup() before our hook is
        // registered. Push it once after a short delay so Comcon is in sync from
        // the moment the editor opens, without waiting for the first user action.
        //
        setTimeout(async () => {
            // EMBEDDED MODE: skip initial workflow push. The startup workflow is
            // whatever ComfyUI auto-loads (last session), NOT the user's workflow.
            // Pushing it would trigger WORKFLOW_CHANGED with stale data, causing
            // the panel to save the wrong workflow. Wait for LOAD_WORKFLOW instead.
            if (!_isEmbedded) {
                const json = await pushWorkflow();
                if (json !== null) {
                    lastPushedHash = hashString(json);
                }
                // Gated like the periodic capture: this one-shot can fire late in a
                // throttled just-opened tab, after an editor load pinned its
                // workflow_id; a factor-1 push then lands under that id.
                if (_isLayerOneSuppressed() || _currentWorkflowId) {
                    comconLog.diag("startup capture skipped: editor load pinned or in flight");
                } else {
                    await captureAndPushPng(false, "startup");
                }
                comconLog.diag("Initial workflow pushed on startup");
            } else {
                comconLog.diag("Embedded mode -- skipping initial push (waiting for LOAD_WORKFLOW)");
            }

            // Signal to the Python node that comcon_sync.js has initialized
            comconLog.diag("Calling sync-ready...");
            syncFetch('/comcon/sync-ready')
              .then(r => { comconLog.diag("sync-ready response:", r.status); if (!r.ok) comconLog.diag('sync-ready signal failed:', r.status); })
              .catch(err => { comconLog.diag('sync-ready fetch error:', err); });
        }, 1500);

        // ── Poll for LOAD_WORKFLOW commands ───────────────────────────────────
        //
        // Comcon frontend can push a new workflow to ComfyUI. We poll for queued
        // commands and apply them via app.loadGraphData(), which Layer 1 above
        // will then pick up and confirm back to the server automatically.
        //
        /**
         * Process a single command from the workflow-pull response.
         */
        async function _processCommand(cmd) {
            if (cmd?.type === "EMBED_MODE") {
                _applyEmbedMode(cmd.active);
                // Reset embed load flag when deactivating (editor closing)
                if (!cmd.active) _embedLoadReceived = false;
            } else if (cmd?.type === "LOAD_WORKFLOW" && cmd.workflow_json) {
                // Mark that we've received a LOAD_WORKFLOW — unlocks pushWorkflow()
                _embedLoadReceived = true;
                // Bind future snapshots to this workflow id.
                // The "LOAD_WORKFLOW" message (workflow-pull poll path) carries
                // `workflow_id` for editor sessions when the dashboard knows
                // the project id; the lowercase `load_workflow` path
                // (checkPendingCommand) handles its own binding above.
                if (typeof cmd.workflow_id === "string" && cmd.workflow_id) {
                    _currentWorkflowId = cmd.workflow_id;
                }
                try {
                    const graphData = JSON.parse(cmd.workflow_json);
                    const wfName = cmd.workflow_name || null;
                    comconLog.diag("Loading workflow from server..." + (wfName ? ` (${wfName})` : ""));

                    _safeGraphExtra(graphData);

                    // Same path as the load_workflow
                    // handler: Comcon's own reused "Comcon preview" tab, never
                    // the user's active tab and never a new tab per load.
                    await loadIntoComconTab({
                        app,
                        getStore: _getWorkflowStore,
                        state: _comconTabState,
                        graphData,
                        loadOptions: {
                            showMissingNodesDialog: false,
                            showMissingModelsDialog: false,
                            deferWarnings: true,
                        },
                    });
                    // Layer 1 handles the push-back automatically

                    // Embed mode: suppress error indicators on nodes (red borders,
                    // X badges, "UNKNOWN" styling). These are drawn on the canvas
                    // by LiteGraph when node types are missing/unregistered.
                    if (_isEmbedded) {
                        setTimeout(() => _suppressNodeErrors(), 500);
                        setTimeout(() => _suppressNodeErrors(), 2000);
                    }

                    // The tab keeps its fixed "Comcon preview" name (its identity
                    // across reloads); renaming the active tab would rename
                    // whatever tab was active - possibly the user's.
                    try {
                        if (wfName && document.title.includes("ComfyUI")) {
                            document.title = `${wfName} - ComfyUI`;
                        }
                    } catch (nameErr) {
                        comconLog.diag("Could not set workflow name:", nameErr);
                    }
                } catch (parseErr) {
                    comconLog.error("COMMAND_PARSE_FAILED", parseErr);
                }
            }
        }

        // Count trusted user input so the post-capture
        // settle can tell ComfyUI's own normalisation from a user edit.
        installUserInputWatch(window, () => _getWorkflowStore()?.activeWorkflow?.path ?? "");
        // A reload keeps this page's command claim; an
        // unfinished command's claim is released when the page goes away.
        try {
            window.addEventListener("pagehide", _onPageHide);
            window.addEventListener("pageshow", _onPageShow);
        } catch (_) { /* no window events: the node's 75 s hand-over applies */ }

        // Immediate one-shot pending-command poll on startup. This refreshes
        // comcon-node's _last_comfy_sync within the first second so /comcon/tab-status
        // reports the tab as open right away — without waiting for the first
        // periodic tick (POLL_INTERVAL_MS). Reuses the periodic poll path below.
        checkPendingCommand();

        // One tick of the command poll, driven by the throttle-exempt Web
        // Worker clock (see startPollClock in poll_clock.js).
        const _pollTick = async () => {
            try {
                const pullHeaders = { "X-Comcon-Web-Version": COMCON_WEB_VERSION, "X-Comcon-Page-View": _pageView() };
                // Abort any still-in-flight pull from a prior tick before
                // starting a new one, so overlapping polls can't pile up.
                if (_pollAbortController) _pollAbortController.abort();
                _pollAbortController = new AbortController();
                const resp = await syncFetch(PULL_ENDPOINT, {
                    headers: pullHeaders,
                    signal: _pollAbortController.signal,
                });
                if (!resp.ok) {
                    comconLog.diag("Poll HTTP error:", resp.status);
                    // Do NOT return here — fall through to checkPendingCommand()
                    // so _last_comfy_sync is refreshed even when the pull fails
                    // (e.g. cloud_token not yet set after login).
                } else {
                    const data = await resp.json();
                    // Process ALL queued commands, not just one.
                    // The response includes a "commands" array with all pending items.
                    const commands = data?.commands;
                    if (Array.isArray(commands) && commands.length > 0) {
                        for (const cmd of commands) {
                            await _processCommand(cmd);
                        }
                    } else if (data?.type && data.type !== "NONE") {
                        // Backwards compat: process single top-level command
                        await _processCommand(data);
                    }
                }
            } catch (err) {
                // An AbortError means we intentionally cancelled an
                // overlapping pull from a prior tick - not a real failure.
                if (err && err.name === "AbortError") {
                    // Intentional cancel; still fall through to
                    // checkPendingCommand() below to refresh _last_comfy_sync.
                } else {
                    comconLog.error("POLL_FAILED", err);
                    // Fall through to checkPendingCommand() even on network error.
                }
            }
            // Editor command pipeline: poll comcon-node for
            // load_workflow / clear_workflow commands queued by the Comcon frontend.
            // Called unconditionally — tab-open detection must not depend on pull success.
            await checkPendingCommand();
        };

        // Drive the poll from a throttle-exempt Web Worker clock
        // (falls back to setInterval - see poll_clock.js).
        startPollClock(_pollTick, POLL_INTERVAL_MS);

        // Chrome intensive throttling clamps
        // setInterval to once per minute when a tab has been hidden ≥5 min.
        // The editor's load_workflow command would then sit in comcon-node's
        // pending-command queue for up to 60s before sync.js polls — past
        // the editor's frontend timeout, surfacing as "ComfyUI took too long
        // to render". Mitigate by polling immediately whenever the tab
        // becomes visible: switching to the ComfyUI tab (or restoring a
        // minimized window) will now pick up any queued commands within
        // ~200ms instead of waiting for the next throttled tick.
        // Listener is idempotent — installed once per page load.
        try {
            document.addEventListener("visibilitychange", () => {
                _tabRefresh.visibilityChanged();
                if (document.visibilityState === "visible") {
                    // Fire-and-forget — checkPendingCommand handles its own
                    // errors and refreshes _last_comfy_sync on every call.
                    checkPendingCommand().catch(() => { /* logged inside */ });
                }
            });
            // visibilitychange catches a tab switch but a window
            // that was never minimized (Alt-Tab style focus switch) doesn't
            // always emit it. The window focus companion makes the
            // immediate-poll fire on focus return regardless of visibility
            // transition.
            window.addEventListener("focus", () => {
                checkPendingCommand().catch(() => { /* logged inside */ });
            });
            comconLog.diag("Installed visibilitychange + focus immediate-poll listeners");
        } catch (e) {
            comconLog.diag("Could not install visibilitychange listener:", e);
        }

        // ── Embed mode: block direct queue submissions ───────────────────────
        api.addEventListener('promptQueued', () => {
            if (_embedModeActive) {
                comconLog.diag('Direct queue blocked in embed mode');
                api.deleteItem('queue', 0);
            }
        });

        // ── Close comcon-managed tab after render-complete ─────────────────────
        //
        // Opt-in path: when the backend dispatches a job from the editor with
        // close_after_render=true, comcon-node queues a set_close_after_render
        // command and _pendingCloseAfterRender is set to true by checkPendingCommand
        // above. When ComfyUI signals execution_success (queue drained, all outputs
        // written), we close the managed tab.
        //
        // ComfyUI's api.js fires "execution_success" (or "executed" for individual
        // node completions in older builds). We listen for "execution_success" as
        // the canonical queue-complete event.
        api.addEventListener('execution_success', async () => {
            if (_pendingCloseAfterRender) {
                _pendingCloseAfterRender = false;
                await closeComconManagedTab("render-complete");
            }
        });

        // ── Embed mode: block right-click context menu ─────────────────────
        // Block browser contextmenu AND LiteGraph's canvas menu
        document.addEventListener('contextmenu', (e) => {
            if (_embedModeActive) {
                e.preventDefault();
                e.stopPropagation();
                e.stopImmediatePropagation();
            }
        }, true);
        // LiteGraph uses mousedown/mouseup with button===2 for its context menu.
        // Intercept at capture phase before LiteGraph sees it.
        document.addEventListener('mousedown', (e) => {
            if (_embedModeActive && e.button === 2) {
                e.preventDefault();
                e.stopPropagation();
                e.stopImmediatePropagation();
            }
        }, true);
        document.addEventListener('mouseup', (e) => {
            if (_embedModeActive && e.button === 2) {
                e.preventDefault();
                e.stopPropagation();
                e.stopImmediatePropagation();
            }
        }, true);
        // Also hide any existing LiteGraph context menus periodically.
        // Use the paired enable/disable helper so the interval is cleared
        // on embed-mode exit and on beforeunload (no timer leak).
        if (_isEmbedded) {
            _enableContextMenuSuppression();
        }

        // ── Embed mode: block dangerous keyboard shortcuts ──────────────────
        document.addEventListener('keydown', (e) => {
            if (!_embedModeActive) return;
            // Block Ctrl+S (save), Ctrl+O (open), Ctrl+N (new)
            if (e.ctrlKey && (e.key === 's' || e.key === 'o' || e.key === 'n')) {
                e.stopPropagation();
                e.preventDefault();
                return;
            }
            // Block F5 (refresh)
            if (e.key === 'F5') {
                e.stopPropagation();
                e.preventDefault();
                return;
            }
        }, true);
    },
});
