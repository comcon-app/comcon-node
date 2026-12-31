# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""Comcon connection package — WebSocket loop, polling fallback, handshake.

Sub-modules:
- connection.websocket  — ws_loop + reconnect state machine
- connection.messages   — _handle_message dispatcher (server → worker frames)
- connection.polling    — poll_loop long-polling fallback
- connection.handshake  — WORKER_HELLO + GPU detection + registry sync

NODE-FINAL: renamed from transport_pkg/ to connection/ for canonical naming.
The top-level transport.py remains as a backward-compat re-export shim.

Cross-cutting state (thread tracking, OS label, privacy-notice flag)
lives in connection.websocket — it is consumed exclusively by the
WebSocket _on_open callback, which is the only writer. Submodules
that only need to read public APIs do not import these names.

Top-level side effect: registers `_graceful_shutdown` with atexit and
SIGTERM so the worker sends WORKER_OFFLINE on normal ComfyUI exit.
"""

from __future__ import annotations

import atexit
import logging as _logging
import os as _os
import signal as _signal
import time as _time

from ..core.state import diag, ws_lock, ws_send
from ..core import state

# Public API re-exports from submodules
from .handshake import detect_gpu, build_and_send_hello, sync_object_info
from .polling import poll_loop
from .websocket import ws_loop, run_ws_loop_forever, _is_config_valid
from .messages import _handle_message


__all__ = [
    "detect_gpu",
    "build_and_send_hello",
    "sync_object_info",
    "poll_loop",
    "ws_loop",
    "run_ws_loop_forever",
]

# ---------------------------------------------------------------------------
# Third-party library log suppression
# ---------------------------------------------------------------------------
# httpx logs every request at INFO level: "HTTP Request: GET http://127.0.0.1:8188/..."
# This floods the ComfyUI console (tunneled requests run every 2 s).
# Raise to WARNING — errors/timeouts still surface, routine requests are silent.
# Same approach as _WebsocketHandshakeNoiseFilter for websocket-client noise.
_logging.getLogger("httpx").setLevel(_logging.WARNING)
_logging.getLogger("httpcore").setLevel(_logging.WARNING)


# ---------------------------------------------------------------------------
# Graceful shutdown — send WORKER_OFFLINE before closing WS
# Registered once when this package is imported (via transport.py shim or
# directly). Same behavior as the pre-NODE-1 atexit registration in
# transport.py.
# ---------------------------------------------------------------------------


def _graceful_shutdown(*args):
    """Called on normal ComfyUI exit. Sends WORKER_OFFLINE then closes WS."""
    # Python's logging framework catches write failures internally and prints
    # '--- Logging error ---' to stderr via handleError() — it does NOT re-raise.
    # Setting raiseExceptions=False suppresses that stderr noise.
    # This is a legitimate interpreter-shutdown silent swallow: the process is
    # exiting and we do not want CI output polluted by closed-stream errors.
    _logging.raiseExceptions = False
    try:
        diag.info("[Comcon] ComfyUI shutting down -- disconnecting worker cleanly")
        try:
            ws_send({"type": "WORKER_OFFLINE", "reason": "shutdown"})
            _time.sleep(1)  # Give backend 1s to process
        except Exception as exc:
            diag.warning("[Comcon] Error during graceful shutdown: %s", exc)
    finally:
        with ws_lock:
            ws = state.ws_instance
        if ws:
            try:
                state.close_ws(ws)
            except Exception as exc:
                diag.debug("[Comcon] Error closing WS during graceful shutdown: %s", exc)


# ---------------------------------------------------------------------------
# This is the SINGLE SIGTERM registration site in the whole node package (two
# handlers would clobber each other and WORKER_OFFLINE would not be sent).
# The combined handler:
#   (1) writes the durable stop intent (source=sigterm),
#   (2) runs the graceful WS shutdown (WORKER_OFFLINE),
#   (3) chains the previous handler if callable, else restores SIG_DFL and
#       re-raises so the process ACTUALLY terminates (a handler that returned
#       normally would leave the process holding port 8188 + the comfyui.db lock).
# ---------------------------------------------------------------------------

_prev_sigterm = None  # captured before install; read by _on_sigterm at runtime


def _on_sigterm(signum, frame):
    # Classified -- a SIGTERM during OS
    # shutdown / logout keeps the boot-autostart marker "running"; any other
    # SIGTERM (kill, a launcher quitting) is a user stop. A fresh sanctioned
    # intent (supervisor restart_child / panel Stop) is preserved, never
    # overwritten.
    try:
        from ..core import supervisor_link as _sl
        _sl.record_termination("sigterm")
    except Exception as exc:
        diag.debug("[Comcon] SIGTERM intent write failed: %s", exc)
    _graceful_shutdown(signum, frame)
    if callable(_prev_sigterm) and _prev_sigterm is not _on_sigterm:
        _prev_sigterm(signum, frame)
    else:
        _signal.signal(signum, _signal.SIG_DFL)
        _os.kill(_os.getpid(), signum)


atexit.register(_graceful_shutdown)
try:
    _prev_sigterm = _signal.getsignal(_signal.SIGTERM)  # capture BEFORE install
    _signal.signal(_signal.SIGTERM, _on_sigterm)
except (OSError, ValueError):
    pass  # SIGTERM not available on all platforms (Windows main thread only)


# Ctrl-C is an explicit user stop on every
# OS. ComfyUI installs no SIGINT handler and relies on KeyboardInterrupt, so we
# record the stop and then hand over to the previous handler (normally
# signal.default_int_handler, which raises KeyboardInterrupt) -- ComfyUI's
# "Stopped server" path is byte-for-byte unchanged. SIG_IGN is respected.
_prev_sigint = None


def _on_sigint(signum, frame):
    try:
        from ..core import supervisor_link as _sl
        _sl.record_termination("sigint")
    except Exception as exc:
        diag.debug("[Comcon] SIGINT intent write failed: %s", exc)
    if callable(_prev_sigint) and _prev_sigint is not _on_sigint:
        return _prev_sigint(signum, frame)
    raise KeyboardInterrupt


def make_ctrl_break_handler(data_dir=None):
    """Windows Ctrl+Break (SIGBREAK) handler.

    Records the stop, then leaves exactly like Ctrl-C (KeyboardInterrupt into
    ComfyUI's own "Stopped server" path). It must not just return: that would
    replace Windows' default terminate, leaving ComfyUI running while the
    marker says "stopped". The supervisor stops children with
    TerminateProcess, never Ctrl+Break."""
    def _win_break_handler(*_a):
        try:
            from ..core import supervisor_link as _sl
            _sl.record_termination("ctrl_break", data_dir)
        except Exception as exc:
            diag.debug("[Comcon] SIGBREAK intent write skipped: %s", exc)
        raise KeyboardInterrupt
    return _win_break_handler


try:
    _prev_sigint = _signal.getsignal(_signal.SIGINT)
    if _prev_sigint is not _signal.SIG_IGN:
        _signal.signal(_signal.SIGINT, _on_sigint)
except (OSError, ValueError):
    pass  # not on the main thread
