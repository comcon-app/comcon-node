/**
 * tab_refresh.js - a ComfyUI tab renews itself after a node update.
 *
 * A tab that stays open over a node update keeps running the old scripts, so
 * the editor gets pictures made by old code. The node names its version in
 * every pending-command answer; when it is not this page's version, the page
 * reloads itself, but only while nobody can lose anything: hidden for a minute,
 * nothing running or queued, no Comcon command in progress, no window open in
 * ComfyUI and no open workflow with a change that is not saved. In every other case it does nothing
 * and asks again on a later poll (the editor in Comcon then names the old tab).
 *
 * One reload per version and browser tab, noted BEFORE the reload: a page that
 * still comes back old (a cache in between) must not reload for ever.
 *
 * No ComfyUI imports, so the rules are unit-tested alone (tab_refresh.test.mjs).
 */

export const HIDDEN_BEFORE_REFRESH_MS = 60_000;
export const REFRESHED_KEY = "comcon.tabRefreshedFor";
const VERSION_RE = /^[0-9A-Za-z.-]{1,32}$/;

/** Why the open workflows forbid a reload ("" = they do not). Unknown = forbid.
 *  isModified is what ComfyUI itself asks about before it lets a page go;
 *  undoQueue / changeCount also catch an edit made since the tab was opened.
 *  Comcon's own preview tab always has an undo step (the load itself), so for a
 *  tab that `isOwn` proves untouched the undo history does not count. */
export function openWorkflowsBlock(store, isOwn = () => false) {
  let open;
  try { open = Array.from(store.openWorkflows); } catch (_) { return "no-workflow-store"; }
  for (const wf of open) {
    if (!wf || wf.isModified !== false) return "unsaved-work";
    const ct = wf.changeTracker;
    if (!ct) continue;
    if (Number(ct.changeCount) > 0) return "unsaved-work";
    if (ct.undoQueue && ct.undoQueue.length > 0 && wf.isTemporary !== false && !isOwn(wf)) return "unsaved-work";
  }
  return "";
}

const DIALOGS = '[role="dialog"], [role="alertdialog"], [aria-modal="true"], dialog[open], .p-dialog, .comfy-modal';

/** True when a window is open in ComfyUI. What is typed or painted there is in
 *  this page only: the mask editor's drawing, while the workflow reads as not
 *  modified. Closed windows stay in the page without taking up room. A page
 *  that can't be asked counts as open. */
export function dialogIsOpen(doc) {
  try { return Array.from(doc.querySelectorAll(DIALOGS)).some((el) => el.getClientRects().length > 0); }
  catch (_) { return true; }
}

/** True when ComfyUI's own /queue answer shows nothing running and nothing waiting. */
export function queueIsEmpty(q) {
  return !!q && Array.isArray(q.queue_running) && Array.isArray(q.queue_pending)
    && q.queue_running.length === 0 && q.queue_pending.length === 0;
}

/**
 * @param {object} env
 *   ownVersion, isHidden(), isTop(), isBusy() (a Comcon command, capture or
 *   ComfyUI run in progress), isDialogOpen(), getStore(), isOwnTab(workflow) (Comcon's
 *   untouched preview tab), readQueue() (async, ComfyUI's /queue),
 *   session (sessionStorage or null), reload(), now()
 * @returns {{visibilityChanged: () => void, check: (nodeVersion: unknown) => Promise<string>}}
 *   check answers "reloaded" or the reason it did not.
 */
export function createTabRefresh(env) {
  let hiddenSince = env.isHidden() ? env.now() : null;
  let asking = false;

  const visibilityChanged = () => {
    if (!env.isHidden()) hiddenSince = null;
    else if (hiddenSince === null) hiddenSince = env.now();
  };

  /** Everything that can be read at once; asked again after the queue read. */
  const blockedBy = (nodeVersion) => {
    if (typeof nodeVersion !== "string" || !VERSION_RE.test(nodeVersion)) return "node-version-unknown";
    if (nodeVersion === env.ownVersion) return "same-version";
    if (!env.isTop()) return "embedded";
    visibilityChanged();
    if (hiddenSince === null || env.now() - hiddenSince < HIDDEN_BEFORE_REFRESH_MS) return "not-hidden-long-enough";
    if (env.isBusy()) return "busy";
    if (env.isDialogOpen()) return "dialog-open";
    try {
      if (!env.session) return "no-session-store";
      if (env.session.getItem(REFRESHED_KEY) === nodeVersion) return "already-reloaded";
    } catch (_) { return "no-session-store"; }
    return openWorkflowsBlock(env.getStore(), env.isOwnTab);
  };

  const check = async (nodeVersion) => {
    if (asking) return "asking";
    const first = blockedBy(nodeVersion);
    if (first) return first;
    asking = true;
    try {
      let queue = null;
      try { queue = await env.readQueue(); } catch (_) { return "queue-unknown"; }
      if (!queueIsEmpty(queue)) return "queue-not-empty";
      const second = blockedBy(nodeVersion);
      if (second) return second;
      try {
        env.session.setItem(REFRESHED_KEY, nodeVersion);
        if (env.session.getItem(REFRESHED_KEY) !== nodeVersion) return "no-session-store";
      } catch (_) { return "no-session-store"; }
      env.reload();
      return "reloaded";
    } finally {
      asking = false;
    }
  };

  return { visibilityChanged, check };
}
