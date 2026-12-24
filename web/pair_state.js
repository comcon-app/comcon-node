/**
 * pair_state.js - the panel's reading of GET /comcon/pair/state, and the OAuth sign-in wait built on it.
 *
 * 2.3.91 (OAuth connect): the panel used to wait for the OAuth POPUP to close (popup.closed polled every 500 ms,
 * up to 2 minutes) and only then asked the node whether the sign-in landed. The popup's own page closes itself
 * 1.5 s after the callback, but when it does not (it was moved, the window manager kept it, or on Linux it opened
 * behind ComfyUI and nobody saw it), the panel said "Connecting with Google..." for the full 2 minutes although the
 * sign-in was already done. Now the panel reads the node's state itself while it waits: the moment this browser's
 * sign-in step shows (the code, or the Link click), it moves on and closes the popup. The popup closing is only the
 * "gave up" signal, read AFTER one more state read so a sign-in that lands as the popup closes is never missed.
 *
 * Free of ComfyUI imports (no app/api; only ./comcon_log.js) so it is unit-testable in isolation
 * (tests/pair_state.test.mjs). Timers and the clock are injected via `env`; production uses the globals.
 */

import { comconLog } from "./comcon_log.js";

export const SIGN_IN_POLL_MS = 1000;
export const SIGN_IN_TIMEOUT_MS = 120000;

/**
 * THE reading of this browser's own sign-in step in a /comcon/pair/state answer (core/pairing.public_state):
 * "pair" (the node asks for the code -- the browser is on another computer), "link" (a confirmed sign-in waits for
 * the Link click), or null (no sign-in has landed for this browser). `linked` alone is the WORKER's state, not this
 * browser's sign-in, so it never counts here.
 */
export function signInStep(ps) {
  if (!ps || typeof ps !== "object") return null;
  if (ps.code === true) return "pair";
  if (ps.link === true) return "link";
  return null;
}

/**
 * The open panel shows "This ComfyUI is linked." (`home`: this browser is signed in here, `linked`: it is not), but
 * the server has asked this worker to sign in again (the password was changed): the sign-in card takes its place.
 * Only the server's own word (`reloginRequired`) counts, never a failed read, and no other card is ever replaced.
 */
export function mustSignInAgain(shownState, reloginRequired) {
  return reloginRequired === true && (shownState === "home" || shownState === "linked");
}

/**
 * Wait for an OAuth sign-in by reading the node's state, not the popup.
 *
 * @param {object} o
 * @param {{closed: boolean, close: () => void}} o.popup  the OAuth window
 * @param {() => Promise<object>} o.readState              one GET /comcon/pair/state (throws on a failed read)
 * @param {() => boolean} [o.stillWaiting]                 false once the panel left this form (stop, quietly)
 * @param {object} [env]  {setTimeout, now, log, pollMs, timeoutMs}
 * @returns {Promise<{outcome: "signed_in"|"closed"|"timeout"|"gone", state?: object}>}
 */
export function waitForSignIn({ popup, readState, stillWaiting = () => true }, env = {}) {
  const setTimeout_ = env.setTimeout || setTimeout;
  const now = env.now || (() => Date.now());
  const log_ = env.log || comconLog;
  const pollMs = env.pollMs || SIGN_IN_POLL_MS;
  const timeoutMs = env.timeoutMs || SIGN_IN_TIMEOUT_MS;
  const started = now();

  const closePopup = () => {
    try { if (popup && !popup.closed) popup.close(); } catch (e) { log_.diag("[Comcon] could not close the sign-in window", e); }
  };

  return new Promise((resolve) => {
    const tick = async () => {
      if (!stillWaiting()) { resolve({ outcome: "gone" }); return; }
      // Read closed BEFORE the state: a sign-in that lands while the popup closes is seen by this tick's read.
      const wasClosed = !popup || popup.closed === true;
      let ps = null;
      try {
        ps = await readState();
      } catch (e) {
        log_.diag("[Comcon] sign-in state read failed (retrying)", e);
      }
      if (!stillWaiting()) { resolve({ outcome: "gone" }); return; }
      if (signInStep(ps) !== null) { closePopup(); resolve({ outcome: "signed_in", state: ps }); return; }
      if (wasClosed) { resolve({ outcome: "closed", state: ps }); return; }
      if (now() - started >= timeoutMs) { closePopup(); resolve({ outcome: "timeout", state: ps }); return; }
      setTimeout_(tick, pollMs);
    };
    setTimeout_(tick, pollMs);
  });
}
