# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""Long-polling fallback transport.

When the WebSocket transport is unavailable (websocket-client missing) or
forced off via config (`transport: poll`), we fall back to polling
GET /api/worker/job every 3 seconds. The websocket loop calls poll_loop()
directly when WS_BACKEND != "websocket-client" and transport == "auto".

NODE-1 sub-commit 3 of 5: extracted from transport.py (lines ~505–541).
"""

from __future__ import annotations

import time

from ..core.state import diag
from ..core.config import load_config
from ..core import state
from ..jobs.pipeline import execute_job
from ..jobs.fetch import poll_fetch_job


__all__ = [
    "poll_loop",
]


def _should_keep_polling(forced: bool) -> bool:
    """Loop predicate for poll_loop.

    Auto-fallback polling yields as soon as the control WS reconnects
    (state.connected flips True). But forced poll-only mode has no WS to yield
    to, so it must keep polling regardless of state.connected: a stale
    connected=True left over from an earlier WS session must not silently stop
    the only working transport. Extracted so the predicate is unit-testable.
    """
    return forced or not state.connected


def poll_loop(forced: bool = False) -> None:
    """
    Long-polling fallback transport.
    Polls GET /api/worker/job every 3 seconds and processes any returned job.

    In auto-fallback mode (forced=False) the loop stops when state.connected
    becomes True (WS reconnected). In forced poll-only mode (transport: poll, or
    no websocket-client installed) there is no control WS, so forced=True keeps
    polling regardless of a possibly-stale state.connected.
    """
    state.poll_active = True
    diag.info("[Comcon-Poll] Polling fallback transport activated.")

    cfg = load_config()
    server_url = cfg.get("server_url", "")
    worker_token = cfg.get("worker_token", "")
    poll_cycles = 0
    registry_sync_started = False

    try:
        while _should_keep_polling(forced):
            if poll_cycles % 10 == 0:
                cfg = load_config()
                server_url = cfg.get("server_url", "")
                worker_token = cfg.get("worker_token", "")

            if not server_url or not worker_token:
                time.sleep(5)
                poll_cycles += 1
                continue
            if forced:
                state.set_connection_detail("polling")   # a sign-in resets it to "connecting"

            if not registry_sync_started:
                # the same registry sync the WS
                # path starts on connect, once, when the config is first usable.
                from .websocket import start_poll_registry_sync
                start_poll_registry_sync(worker_token, server_url)
                registry_sync_started = True

            job = poll_fetch_job(server_url, worker_token)
            if job:
                job_id = job.get("job_id") or job.get("id", "")
                diag.info("[Comcon-Poll] Got job %s via polling.", job_id)
                execute_job(job, server_url, worker_token)

            time.sleep(3)
            poll_cycles += 1
    finally:
        state.poll_active = False
        diag.info("[Comcon-Poll] Polling fallback deactivated (WS reconnected).")
