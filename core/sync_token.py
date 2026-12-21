"""The tab-sync proof (2.3.103): a per-process secret the ComfyUI page must show on the editor sync calls.

comcon_sync.js (the node's own script in the ComfyUI tab) calls workflow-push / workflow-pull / pending-command /
command-claim / command-ack / sync-ready with NO sign-in session (a session gate cut the dashboard editor off in 2.3.89;
pinned by tests/test_security_2389.py). Those routes used to rest on the page checks alone (same-origin proof, this
machine's peer, no forwarding headers), so any non-browser client that could fake the headers and sat on this machine
-- or behind a header-less proxy -- could push a workflow, read the queued one, or claim a command.

Now the page first asks GET /comcon/sync-token (page checks, no session, no user step) and sends the value as
`X-Comcon-Sync` (the unload beacon, which cannot set headers, sends it as `?st=`). A request without it (or with an old
one after a node restart) is refused 403 `sync_token_required`, its handler never runs, and the tab clock is not
refreshed -- so a tab still running an old script reads as "no tab" and the editor opens a fresh one that loads the
new script. The value is random per node process, lives only in memory, and is never logged.
"""
from __future__ import annotations

import hmac
import secrets
from typing import Any

HEADER = "X-Comcon-Sync"
QUERY = "st"
REFUSED = "sync_token_required"

# The routes that carry or change the tab-sync state (the only users of this proof).
SYNC_PATHS = frozenset({
    "/comcon/workflow-push", "/comcon/workflow-pull", "/comcon/pending-command",
    "/comcon/command-claim", "/comcon/command-ack", "/comcon/sync-ready",
})

_TOKEN = secrets.token_urlsafe(32)


def token() -> str:
    return _TOKEN


def _given(request: Any) -> str:
    headers = getattr(request, "headers", None) or {}
    for k, v in headers.items():
        if isinstance(k, str) and k.lower() == HEADER.lower() and isinstance(v, str):
            return v
    q = getattr(getattr(request, "rel_url", None), "query", None)
    v = q.get(QUERY) if q is not None else None
    return v if isinstance(v, str) else ""


def valid(request: Any) -> bool:
    """True when `request` carries this process's token. Constant-time; never raises."""
    try:
        got = _given(request)
        return bool(got) and hmac.compare_digest(got.encode("utf-8", "surrogateescape"), _TOKEN.encode("ascii"))
    except Exception:
        return False
