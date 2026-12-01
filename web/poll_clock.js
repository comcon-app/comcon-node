/**
 * poll_clock.js - throttle-proof timer for comcon_sync.js's command poll.
 *
 * A plain main-thread `setInterval` is not enough for the 2 s pending-command
 * poll: Chrome's "intensive throttling" clamps main-thread timers to <=1/min
 * once a tab has been hidden > 5 min, so an editor LOAD_WORKFLOW command could
 * sit unacked for up to a minute, past the frontend editor timeout. The
 * visibilitychange / focus companions only help when the user
 * returns to the tab; they do nothing while the ComfyUI tab is a hidden
 * background render worker.
 *
 * Web Worker timers run on their own thread and are EXEMPT from intensive
 * throttling, so this drives the clock from a tiny Blob worker that only posts
 * "tick" messages. The actual fetch + command handler still runs on the main
 * thread (where `app` / `api` live).
 *
 * No silent failure: if a Worker cannot be created (CSP blocks
 * `blob:` workers, or a non-browser env), we LOG and fall back to the caller-
 * supplied `setInterval` - throttled, but never dead.
 *
 * Kept free of ComfyUI imports (no `app`/`api`; only ./comcon_log.js) so it is unit-testable in isolation
 * (poll_clock.test.mjs) and safe for ComfyUI to auto-load from WEB_DIRECTORY.
 * Dependencies (Worker/Blob/URL/timers/log) are injected via `env` so the
 * test can drive them deterministically; production defaults to globals.
 */

import { comconLog } from "./comcon_log.js";

/** Run one tick without ever awaiting it (a slow tick must not stall the next;
 *  overlap is bounded by the caller's own AbortController + processing lock). */
export function runPollTick(tick, log_ = comconLog) {
  try {
    Promise.resolve(tick()).catch((e) => log_.error("POLL_FAILED", e));
  } catch (e) {
    log_.error("POLL_FAILED", e);
  }
}

/**
 * Start the command poll clock. Prefers a throttle-exempt Web Worker timer;
 * falls back to `setInterval` on any failure.
 *
 * @param {() => (void|Promise<void>)} tick  the per-tick handler
 * @param {number} intervalMs                poll interval in ms
 * @param {object} [env]                      injectable deps (defaults: globals)
 * @returns {{kind: "worker"|"interval", worker?: any, blobUrl?: string, id?: any}}
 */
export function startPollClock(tick, intervalMs, env = {}) {
  const Worker_ = env.Worker !== undefined ? env.Worker : (typeof Worker !== "undefined" ? Worker : undefined);
  const Blob_ = env.Blob !== undefined ? env.Blob : (typeof Blob !== "undefined" ? Blob : undefined);
  const URL_ = env.URL !== undefined ? env.URL : (typeof URL !== "undefined" ? URL : undefined);
  const setInterval_ = env.setInterval || setInterval;
  const log_ = env.log || comconLog;

  try {
    if (Worker_ && Blob_ && URL_ && URL_.createObjectURL) {
      const src =
        "let id=null;" +
        "onmessage=function(e){" +
        "  var d=e.data||{};" +
        "  if(d.cmd==='start'){ if(id!==null)clearInterval(id);" +
        "    id=setInterval(function(){postMessage('tick');}, d.ms); }" +
        "  else if(d.cmd==='stop'){ if(id!==null){clearInterval(id);id=null;} }" +
        "};";
      const blob = new Blob_([src], { type: "application/javascript" });
      const blobUrl = URL_.createObjectURL(blob);
      const worker = new Worker_(blobUrl);
      worker.onmessage = () => runPollTick(tick, log_);
      worker.onerror = (e) => {
        // Don't swallow: log and fall back so the clock never dies.
        log_.diag("poll-clock worker error - falling back to setInterval:",
          e && e.message);
        try { worker.terminate(); } catch (_) { /* ignore */ }
        try { URL_.revokeObjectURL(blobUrl); } catch (_) { /* ignore */ }
        setInterval_(() => runPollTick(tick, log_), intervalMs);
      };
      worker.postMessage({ cmd: "start", ms: intervalMs });
      log_.diag("poll clock: Web Worker timer (throttle-exempt), interval="
        + intervalMs + "ms");
      return { kind: "worker", worker, blobUrl };
    }
  } catch (e) {
    log_.diag("poll-clock Web Worker unavailable - using setInterval fallback:",
      e && e.message);
  }
  const id = setInterval_(() => runPollTick(tick, log_), intervalMs);
  log_.diag("poll clock: setInterval fallback, interval=" + intervalMs + "ms");
  return { kind: "interval", id };
}
