# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""
Local-ComfyUI readiness -- the ONE answer to "is ComfyUI's HTTP server up yet?"

WHY THIS EXISTS
---------------
comcon-node is imported by ComfyUI while ComfyUI is still loading its custom
nodes, and its WebSocket thread connects to the backend immediately. The work
that follows the connect (GPU detection, ComfyUI version detection, the node-
registry /object_info sync) all needs ComfyUI's OWN HTTP server -- which is only
bound AFTER every custom node has finished importing ("Starting server").

Fixed per-call timers cannot cover a cold start of a large install, where the
server may bind minutes after comcon-node connected: GPU detection fails, the
version reads "unknown" (and would be cached), and a registry sync fails just
before the server comes up.

The fix is not bigger timers -- it is one readiness gate every consumer waits
on. Once the server has answered once, it is up for the life of this process
(it is THIS process's server), so the positive answer is latched and every later
call is free.
"""

from __future__ import annotations

import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

from .comfy_http import comfy_url
from .state import diag
from .utils import get_comfyui_port

__all__ = [
    "is_serving",
    "has_served",
    "wait_until_serving",
    "reset_for_tests",
    "STARTUP_READY_WAIT_S",
    "JOB_READY_WAIT_S",
]

# How long background startup work (hello enrichment, registry sync) waits for
# ComfyUI to bind. A cold boot of a large install on an old machine measured
# ~4.3 min from process start to "Starting server"; 15 min is a
# generous ceiling for a background thread that costs nothing while it waits.
# A plain literal (15 min) because supervisor.py --
# stdlib-only, it cannot import this package -- derives its not-serving watchdog
# stages from THIS value by reading it with ast.literal_eval (one master).
STARTUP_READY_WAIT_S = 900.0

# How long a claimed job waits for ComfyUI before it is failed as unreachable.
# A job can only be claimed after the WS is up, which on a cold start is before
# the HTTP server binds; waiting briefly beats failing a job that would run.
JOB_READY_WAIT_S = 180.0

_latched_ports: set = set()
_latch_lock = threading.Lock()


def _probe(port: int, timeout: float) -> bool:
    """One GET /system_stats. True only on HTTP 200. Never raises."""
    try:
        req = urllib.request.Request(comfy_url("/system_stats", port), method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except urllib.error.HTTPError as exc:
        # The server answered -- it is bound -- even if this route misbehaves.
        diag.debug("[Comcon-Ready] /system_stats HTTP %s on port %s", exc.code, port)
        return True
    except Exception as exc:  # connection refused while ComfyUI is still loading
        diag.debug("[Comcon-Ready] port %s not serving yet: %s", port, exc)
        return False


def has_served(port: Optional[int] = None) -> bool:
    """Latched answer ONLY -- never probes. For cheap callers (telemetry, cached
    version reads) that must not hit the network while ComfyUI is loading."""
    port = int(port if port is not None else get_comfyui_port())
    with _latch_lock:
        return port in _latched_ports


def is_serving(port: Optional[int] = None, timeout: float = 3.0,
               probe: Optional[Callable[[int, float], bool]] = None) -> bool:
    """True once ComfyUI's HTTP server on ``port`` has answered. Latched."""
    port = int(port if port is not None else get_comfyui_port())
    with _latch_lock:
        if port in _latched_ports:
            return True
    ok = (probe or _probe)(port, timeout)
    if ok:
        with _latch_lock:
            _latched_ports.add(port)
    return ok


def wait_until_serving(
    timeout_s: float,
    port: Optional[int] = None,
    poll_s: float = 1.0,
    *,
    probe: Optional[Callable[[int, float], bool]] = None,
    sleeper: Optional[Callable[[float], None]] = None,
    clock: Optional[Callable[[], float]] = None,
    should_abort: Optional[Callable[[], bool]] = None,
) -> bool:
    """Block until ComfyUI answers or ``timeout_s`` elapses. Returns the answer.

    ``should_abort`` is checked every round; when it returns True the wait ends
    early and returns False (a cancelled job, a superseded connection).
    Pass ``port=None`` (the default) so the port is re-derived each round from
    the SSOT -- never pin a port read before ComfyUI has bound.

    Call only from a background thread -- never from import or the WS read loop.
    """
    # Resolved per call (not as defaults) so the process clock is always the
    # one in effect -- and tests can drive the real entry points deterministically.
    sleeper = sleeper or time.sleep
    clock = clock or time.monotonic
    deadline = clock() + max(0.0, float(timeout_s))
    started = clock()
    first = True
    while True:
        # Re-read the port each round: before PromptServer exists the helper
        # falls back to 8188, and the real --port becomes visible later.
        p = int(port if port is not None else get_comfyui_port())
        if is_serving(p, probe=probe):
            if not first:
                diag.debug("[Comcon-Ready] ComfyUI answered on port %s after %.1fs",
                             p, clock() - started)
            return True
        first = False
        if should_abort is not None and should_abort():
            return False
        if clock() >= deadline:
            # An expired wait is
            # the normal cold-start path (custom nodes still importing), not a
            # fault -- callers complete their work once ComfyUI answers.
            diag.info(
                "[Comcon] ComfyUI is still starting (port %s, waited %.0fs); "
                "Comcon will connect when it's ready",
                p, float(timeout_s),
            )
            return False
        sleeper(poll_s)


def reset_for_tests() -> None:
    with _latch_lock:
        _latched_ports.clear()
