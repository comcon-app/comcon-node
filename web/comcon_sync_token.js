// The tab-sync proof (2.3.103; core/sync_token.py). The editor sync calls (workflow-push / workflow-pull /
// pending-command / command-claim / command-ack / sync-ready) carry a per-node-process secret that this page gets
// from GET /comcon/sync-token (no sign-in, no user step). After a node restart the old value is refused 403
// `sync_token_required`: the next call fetches the new one and retries once, so an open tab keeps syncing.
let _tok = null;
let _inflight = null;

async function _load(force) {
    if (_tok && !force) return _tok;
    if (!_inflight) {
        _inflight = fetch("/comcon/sync-token", { cache: "no-store" })
            .then((r) => (r.ok ? r.json() : null))
            .then((j) => { _tok = j && typeof j.token === "string" ? j.token : null; return _tok; })
            .catch(() => null)
            .finally(() => { _inflight = null; });
    }
    return _inflight;
}

/** fetch() with the proof header; one refresh-and-retry when the node says the proof is stale. */
export async function syncFetch(url, init = {}) {
    const send = async (force) => {
        const t = await _load(force);
        const h = new Headers(init.headers || {});
        if (t) h.set("X-Comcon-Sync", t);
        return fetch(url, { ...init, headers: h });
    };
    let r = await send(false);
    if (r.status === 403) {
        let stale = false;
        try { const b = await r.clone().json(); stale = !!b && b.error === "sync_token_required"; } catch (_) { /* not ours */ }
        if (stale) r = await send(true);
    }
    return r;
}

/** `url` with the proof as ?st= (sendBeacon cannot set a header). Unchanged when no proof was fetched yet. */
export function syncBeaconUrl(url) {
    return _tok ? url + (url.includes("?") ? "&" : "?") + "st=" + encodeURIComponent(_tok) : url;
}
