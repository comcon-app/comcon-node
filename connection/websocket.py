# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""WebSocket loop + reconnect state machine.

Responsibilities:
- ws_loop: persistent connection loop with DISABLED / ACTIVE / DORMANT states
- _is_config_valid: gate for entering ACTIVE state

Module-level coordination state (used by _on_open inside ws_loop):
- _active_threads / _threads_lock — track helper threads (sync-oi, hello)
- _OS_LABEL — short OS label, computed once at import
- _spawn_tracked_thread — spawn + track helper threads, autoclean on completion

These coordination items live here (not in connection/__init__.py) because
they are consumed exclusively by the WebSocket _on_open callback. Keeping
them next to the only writer/reader avoids cross-module mutation gymnastics.

Frame dispatch (HTTP_REQUEST, LOAD_WORKFLOW, EMBED_MODE, HELLO_ACK, PING,
JOB_AVAILABLE, GET_WORKFLOW, FORCE_LOGOUT)
lives in connection.messages — `_handle_message` is imported below and
re-exported for backward compatibility.

NODE-FINAL: relocated from transport_pkg/. Frame handlers split into
connection/messages.py.
"""

from __future__ import annotations

import json
import logging as _logging
import random
import threading
import time

from ..core.state import (
    diag,
    ConnectionState,
    ws_lock,
    ws_send,
)
from ..core.config import load_config, CONFIG_PATH, get_data_dir, is_placeholder_token, server_url_is_secure
from ..core.backends import WS_BACKEND, get_websocket_client_module
from ..core import state
from ..core import console as _console
from . import protocol as _protocol
from . import tls_lock as _tls_lock
from ..storage import log_local
from .handshake import build_and_send_hello, sync_object_info, learn_worker_id_from_ack, resolve_worker_hostname
from .messages import _handle_message
from .polling import poll_loop


__all__ = [
    "ws_loop",
    "run_ws_loop_forever",
]


# ---------------------------------------------------------------------------
# Suppress websocket-client's raw handshake-error dumps
# ---------------------------------------------------------------------------
# When the WS handshake fails (e.g. Cloudflare returns 502 during a backend
# restart), the websocket-client library logs the FULL HTTP response — status
# line + every Cloudflare header (NEL, server-timing, cf-ray, etc.) + body —
# via `_logging.error(f"{e} - goodbye")` in `_app.py:546`. The exception's
# `__str__` joins the parts with the literal separator ` -+-+- `:
#
#     Handshake status 502 Bad Gateway -+-+- {...all CDN headers...} -+-+- b'error code: 502'
#
# That's noise — our `_classify_ws_error → _on_error` callback already prints
# a clean `[Comcon] Backend briefly unavailable (HTTP 502 …)` line and the
# reconnect succeeds 1-2 retries later. Users don't need the raw dump.
#
# `setLevel(ERROR)` on the "websocket" logger would NOT help: it means "emit at
# ERROR or above", and `_app.py:546` calls `_logging.error(...)` which IS at
# ERROR, so the messages would still propagate to the root logger's stderr
# handler. Instead the noise is dropped via a Logging Filter. It matches the ` -+-+- `
# separator unique to `WebSocketBadStatusException.__str__` (see websocket-
# client `_handshake.py:159`). Genuine future ERROR/CRITICAL events from the
# library that don't contain that marker still pass through.
class _WebsocketHandshakeNoiseFilter(_logging.Filter):
    def filter(self, record: _logging.LogRecord) -> bool:  # True = keep
        return " -+-+- " not in record.getMessage()


_ws_logger = _logging.getLogger("websocket")
_ws_logger.addFilter(_WebsocketHandshakeNoiseFilter())
# Also stop propagation to root to be safe — the lib already attaches a
# NullHandler so nothing useful is lost. Belt-and-suspenders against future
# noise from new error sites in the library.
_ws_logger.propagate = False


# ---------------------------------------------------------------------------
# Thread tracking — coordination state for _on_open
# ---------------------------------------------------------------------------

_active_threads: set = set()
_threads_lock = threading.Lock()


# ---------------------------------------------------------------------------
# WS error classification + streak deduplication
# ---------------------------------------------------------------------------

# Tracks the most recently logged WS error category so we can suppress
# back-to-back duplicates (e.g. 5× "Handshake 502" during a single deploy
# restart window). Reset implicitly when category changes or, in practice,
# when the next successful _on_open fires (the connect message resets the
# user's mental "streak").
_ws_error_streak: dict = {"category": None, "count": 0}
# Guard the read-modify-write of _ws_error_streak. Today _on_open and
# _on_error both run on the single websocket-client reader thread, so there is
# no live race, but this is module-global mutable state and the lock makes the
# invariant explicit and cheap, so a future off-thread caller cannot corrupt the
# count. Held only around the tiny dict updates.
_ws_error_streak_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Registry resync daemon constants
# ---------------------------------------------------------------------------

_REGISTRY_SYNC_BASE_S = 720        # 12-minute base interval
_REGISTRY_SYNC_JITTER_S = 120      # +-2 minutes of jitter
# Force-push every 6 h regardless of hash comparison so backend cache
# eviction (restart) cannot cause a silent permanent skip.
_REGISTRY_FORCE_PUSH_INTERVAL_S = 21600
# Capped exponential backoff sequence on consecutive failures (seconds).
_REGISTRY_BACKOFF = [30, 60, 120, 240, 480]
# A model file added or removed (a new LoRA, a checkpoint) is synced within about a minute
# instead of at the next 12-minute turn: every _MODEL_FILES_CHECK_S the loop compares the file
# lists of the folders comcon.run reads, and syncs at once when they changed.
# unet_gguf: ComfyUI lists diffusion_models / unet WITHOUT .gguf files; the ComfyUI-GGUF pack registers
# this key for them. A key ComfyUI does not have (no such pack, an older ComfyUI) is skipped.
_MODEL_FILES_CHECK_S = 60.0
_MODEL_FOLDERS = ("checkpoints", "loras", "vae", "controlnet", "diffusion_models", "unet", "unet_gguf")


def _model_files_fingerprint():
    """A digest of the model file names ComfyUI lists in _MODEL_FOLDERS (its own cached,
    mtime-checked folder_paths lists, so this is cheap), or None when they cannot be read."""
    import hashlib
    try:
        import folder_paths  # ComfyUI's own module; absent outside ComfyUI
    except ImportError:
        return None
    parts = []
    for folder in _MODEL_FOLDERS:
        try:
            names = folder_paths.get_filename_list(folder)
        except Exception as exc:
            diag.debug("[Comcon] Model file list %s unreadable: %s", folder, exc)
            continue
        parts.append(folder + ":" + "\x00".join(sorted(str(n) for n in names)))
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _registry_resync_loop(worker_token: str, server_url: str, generation=None,  # noqa: ARG001
                          alive=None, notify: bool = True) -> None:
    """Periodic registry re-sync daemon (Task 2a / WFA-012).

    Runs as a tracked daemon thread beside the telemetry flush thread.
    Exits when state.connected goes False so the thread lifecycle matches
    the WS connection lifetime. The poll transport
    runs the SAME loop with ``alive`` = its own lifetime and ``notify=False``:
    REGISTRY_SYNC_READY / FAILED are control-WS frames and there is no WS then.

    Forces a POST every 6 h regardless of hash comparison; the
    node-side skip-unchanged guard in sync_object_info prevents redundant
    uploads on unchanged registries, but backend cache eviction (server
    restart) is invisible here -- the heartbeat ensures the backend never
    goes more than 6 h without a fresh sync.
    """
    _last_force_at = 0.0
    _backoff_idx = 0
    _files_seen = _model_files_fingerprint()

    def _alive() -> bool:
        if alive is not None:
            return bool(alive())
        # Bound to its connection generation (see
        # _ws_keepalive_loop) so a fresh connection always gets a fresh daemon.
        return state.connected and (generation is None or generation == state.ws_generation)

    while _alive():
        # Interruptible sleep: wake up every 5 s to check state.connected
        # so the thread does not outlive its WS connection by up to 12 min.
        _interval = _REGISTRY_SYNC_BASE_S + random.uniform(
            -_REGISTRY_SYNC_JITTER_S, _REGISTRY_SYNC_JITTER_S,
        )
        _slept = 0.0
        _since_check = 0.0
        _files_changed = False
        while _slept < _interval and _alive():
            _chunk = min(5.0, _interval - _slept)
            time.sleep(_chunk)
            _slept += _chunk
            _since_check += _chunk
            if _since_check >= _MODEL_FILES_CHECK_S:
                _since_check = 0.0
                _now_files = _model_files_fingerprint()
                if _now_files is not None and _now_files != _files_seen:
                    diag.info("[Comcon] Model files changed; syncing the node registry now")
                    _files_changed = True
                    break

        if not _alive():
            break

        _now = time.time()
        # Force-push if the heartbeat interval has elapsed. A model file change forces too:
        # sync_object_info skips a non-forced sync within 5 min of the last one.
        _heartbeat = (_now - _last_force_at) >= _REGISTRY_FORCE_PUSH_INTERVAL_S
        _force = _files_changed or _heartbeat
        # Read before the sync, so a file added while it runs is seen at the next check.
        _files_now = _model_files_fingerprint()

        try:
            _hash, _ok = sync_object_info(worker_token, server_url, force=_force)
        except Exception as exc:
            diag.warning("[Comcon] Registry resync: unexpected error: %s", exc)
            _ok = False
            _hash = None

        if _ok:
            _backoff_idx = 0
            _files_seen = _files_now
            if _heartbeat:
                _last_force_at = _now
            if notify:
                ws_send({"type": "REGISTRY_SYNC_READY"})
        else:
            _backoff_s = _REGISTRY_BACKOFF[
                min(_backoff_idx, len(_REGISTRY_BACKOFF) - 1)
            ]
            _backoff_idx += 1
            diag.warning(
                "[Comcon] Registry resync failed; retrying in %ds (attempt %d)",
                _backoff_s, _backoff_idx,
            )
            if notify:
                ws_send({"type": "REGISTRY_SYNC_FAILED", "error": "sync failed", "ts": int(_now)})
            # Interruptible backoff sleep before the next full cycle.
            _slept = 0.0
            while _slept < _backoff_s and _alive():
                _chunk = min(5.0, _backoff_s - _slept)
                time.sleep(_chunk)
                _slept += _chunk


def _spawn_sync_once(worker_token: str, server_url: str) -> None:
    """The one-shot registry sync (comcon-sync-oi), at most one alive at a time."""
    with _threads_lock:
        _sync_alive = any(
            t.name == "comcon-sync-oi" and t.is_alive()
            for t in _active_threads
        )
    if not _sync_alive:
        _spawn_tracked_thread(
            sync_object_info, "comcon-sync-oi",
            worker_token=worker_token,
            server_url=server_url,
        )
    else:
        diag.debug("[Comcon] Skipping sync-registry thread spawn -- one already alive")


def start_poll_registry_sync(worker_token: str, server_url: str) -> None:
    """A poll-transport worker (transport: poll, or no
    websocket-client) syncs its node registry like a WS one -- the SAME one-shot
    sync_object_info and the SAME _registry_resync_loop, bound to the poll loop's
    life (state.poll_active). Without it the backend never gets a node_registries
    row and every check of that worker stays "Unvalidated". Runs in its own thread:
    the worker identity comes first (2.3.82), and resolving it waits for ComfyUI."""
    _spawn_tracked_thread(
        _poll_identity_then_sync, "comcon-poll-identity",
        worker_token=worker_token, server_url=server_url,
    )


def _poll_identity_then_sync(worker_token: str, server_url: str) -> None:
    """The WS hello sets state.worker_hostname; poll mode has no hello, so it resolves the same identity
    first (the claim in poll_fetch_job and the sync both need it), then starts the one-shot sync and runs
    the resync loop for the poll loop's life."""
    def _poll_alive() -> bool:
        return state.poll_active

    if not state.worker_hostname:
        resolve_worker_hostname(_OS_LABEL, should_abort=lambda: not _poll_alive())
    if not _poll_alive():
        return
    _spawn_sync_once(worker_token, server_url)
    _registry_resync_loop(worker_token, server_url, alive=_poll_alive, notify=False)


# The reason of a 4008 close that means "sign in again" (backend/core/worker_auth.py REAUTH_WS_CLOSE_REASON). Every
# other 4008 (bad signature, clock skew) says nothing about the sign-in.
REAUTH_CLOSE_REASON = "reauth_required"
# The reason of a 4009 close when another COMPUTER holds this one's identity (a copied disk). Every other 4009 is a
# second ComfyUI on this machine.
COPIED_IDENTITY_CLOSE_REASON = "copied_identity"


# RFC 6455 close-code → human label. Only the codes we expect from a
# legitimate server during normal operation are listed; codes 4xxx
# (application close codes like 4008 auth-fail, 4009 duplicate, 4011
# unregistered) are handled in _on_close where the full close frame is
# available, not here.
_GRACEFUL_CLOSE_CODES = {
    1001: "going away",       # backend graceful shutdown
    1011: "internal error",   # backend hit an unexpected exception
    1012: "service restart",  # backend deploy / systemctl restart
    1013: "try again later",  # backend asked us to back off
}


def _parse_clock_skew_reason(close_msg: object, now: object = None):
    """Return integer skew seconds (local_now - server_time) when a 4008 close
    reason carries the backend's CLOCK_SKEW marker, else None.

    The backend sends ``CLOCK_SKEW server_time=<epoch>`` as the close reason when
    a signed WORKER_HELLO falls outside the +/-60s freshness window. A
    positive result means the local clock is ahead of the server; negative means
    behind. ``now`` is injectable for testing.
    """
    text = str(close_msg or "")
    if "CLOCK_SKEW" not in text:
        return None
    import re as _re
    m = _re.search(r"server_time=(\d+)", text)
    if not m:
        return None
    server_time = int(m.group(1))
    now_i = int(time.time()) if now is None else int(now)
    return now_i - server_time


def _close_msg(reason: str) -> str:
    """Close-line text that tells the truth about what happens NEXT.

    "reconnecting..." is false after a FORCE_LOGOUT: the handler has already
    set connection_state to DISABLED, so the loop's DISABLED gate blocks on
    wake_event and STOPS.

    Consults the SAME state the loop gates on, so the message cannot drift from
    the behaviour.
    """
    if state.connection_state == ConnectionState.DISABLED:
        return (
            reason + " -- this worker was removed from the account. "
            "ComfyUI keeps running; re-add it from the dashboard to reconnect."
        )
    return reason + ", reconnecting..."


def _classify_ws_error(error: object) -> tuple[str, str]:
    """Return ``(category, human_message)`` for a websocket-client error.

    Categories used by callers for streak deduplication:
      - ``graceful_close``        — server-initiated close 1001/1011/1012/1013
      - ``cloudflare_unavailable`` — handshake 502/503/504 from CDN
      - ``connection_refused``    — backend unreachable (down, firewall)
      - ``timeout``               — handshake or read timed out
      - ``other``                 — anything we don't recognise
    """
    msg = str(error or "")
    err_type = type(error).__name__

    # 1. Graceful close frames re-raised as exceptions by websocket-client.
    #    Pattern: "fin=1 opcode=8 data=b'\\x03\\xXX'" where \\xXX is the
    #    close code in big-endian (e.g. \\xf4 = 244 = 0x03f4 = 1012).
    if "opcode=8" in msg and "data=b'" in msg:
        for code, label in _GRACEFUL_CLOSE_CODES.items():
            # 1012 -> 0x03F4 -> b'\x03\xf4'
            be_hex = f"\\x{(code >> 8) & 0xFF:02x}\\x{code & 0xFF:02x}"
            if be_hex in msg:
                return ("graceful_close",
                        _close_msg(f"Backend signalled {label} ({code})"))
        return ("graceful_close", _close_msg("Backend closed the connection"))

    # 2. Cloudflare CDN responding with a transient gateway error during the
    #    backend's restart window. Format produced by websocket-client's
    #    WebSocketBadStatusException is messy — extract just the status code.
    if "Handshake status" in msg:
        for cf_code, cf_label in (
            ("502", "502 Bad Gateway"),
            ("503", "503 Service Unavailable"),
            ("504", "504 Gateway Timeout"),
            ("521", "521 Web Server Down"),
            ("522", "522 Connection Timed Out"),
        ):
            if f"Handshake status {cf_code}" in msg:
                return ("cloudflare_unavailable",
                        f"Backend briefly unavailable (HTTP {cf_label} from CDN), "
                        "retrying...")
        # Other handshake codes — log just the status line, not the headers
        first_line = msg.split(" -+-+- ", 1)[0]
        return ("handshake_error", f"WebSocket handshake failed: {first_line}")

    # 3. Connection-level failures: backend reachable but refused, DNS, etc.
    msg_lower = msg.lower()
    if "connection refused" in msg_lower or "errno 111" in msg_lower:
        return ("connection_refused",
                "Cannot reach backend (connection refused), retrying...")
    if "name or service not known" in msg_lower or "getaddrinfo" in msg_lower:
        return ("dns_error",
                "Cannot resolve backend hostname, retrying...")
    if "timed out" in msg_lower or err_type in ("TimeoutError",):
        return ("timeout",
                "Backend connection timed out, retrying...")

    # 4. Fallback — show only the first 200 chars of the message (no dict dumps)
    short = msg if len(msg) <= 200 else msg[:200] + "...[truncated]"
    return ("other", f"WebSocket error ({err_type}): {short}")


def _spawn_tracked_thread(target, name, **kwargs):
    """Spawn a daemon thread and track it in _active_threads."""
    def _wrapper():
        try:
            target(**kwargs)
        except Exception:
            # A helper thread (keepalive, registry refresh, hello, sync) dying
            # would otherwise reach only the default threading excepthook --
            # invisible in the node log. Say so.
            diag.exception("[Comcon] Background thread %s died", name)
        finally:
            with _threads_lock:
                _active_threads.discard(threading.current_thread())
    t = threading.Thread(target=_wrapper, daemon=True, name=name)
    with _threads_lock:
        _active_threads.difference_update({t for t in _active_threads if not t.is_alive()})
        _active_threads.add(t)
    t.start()
    return t


# ---------------------------------------------------------------------------
# Application-level keepalive
# ---------------------------------------------------------------------------
# `ws.run_forever(ping_interval=30, ping_timeout=10)` already emits WS protocol
# control pings every 30s, but Cloudflare's idle-timeout for proxied WebSockets
# (~100s) has been observed in production to drop connections that only ever
# sent control frames between HELLO_ACK and the next job, logs
# repeatedly showed `HELLO_ACK → WebSocketConnectionClosedException` with no
# job activity in between. Sending an application-level PING data frame every
# 30s reliably resets the CDN idle timer; the backend echoes PONG via the
# existing PING handler so this is a no-op handshake.
# The interval and timeout are SSOT facts -- read from the
# protocol catalog (connection/protocol.py), which the backend mirrors and
# checks against its probe timing (keepalive < probe-after-silence).
_KEEPALIVE_INTERVAL_S = _protocol.KEEPALIVE_INTERVAL_S
# How long a PONG may be missing before we declare the peer
# half-open. Set to just over one interval so a single jittered/slow PONG is
# tolerated, but a second consecutive miss forces a reconnect. run_forever's own
# ping_timeout only trips when a TCP *write* fails; a half-open peer (vanished
# with no FIN) keeps ACKing our writes into a kernel buffer, so control PINGs
# appear to "succeed" while no PONG ever comes back — only the app-level PONG
# clock can catch that.
_KEEPALIVE_TIMEOUT_S = _protocol.KEEPALIVE_TIMEOUT_S
_KEEPALIVE_DEADLINE_S = _KEEPALIVE_INTERVAL_S + _KEEPALIVE_TIMEOUT_S


def _keepalive_is_stale(now: float, last_frame_at: float, deadline: float) -> bool:
    # CLOCK CONTRACT: both args come from time.monotonic(). All three sites
    # (the two writers of state.last_backend_frame_at and this comparison) must
    # use the same clock -- a MIXED clock here is catastrophic, because a
    # monotonic `now` against a wall-clock `last_frame_at` yields a ~1.7e9
    # second delta and instantly force-closes a HEALTHY socket mid-generation.
    # The function itself is a pure delta and clock-agnostic; the discipline is at the
    # call sites.
    """Return True if the peer has gone quiet long enough to be half-open.

    `last_frame_at` is the timestamp of the last inbound
    frame of ANY kind from the backend (PONG, command, tunnel HTTP_REQUEST, ...),
    not just a PONG. Any inbound frame proves the socket is genuinely two-way, so
    a backend that is busy pushing us tunnel frames for the browser's media fetches
    is never mis-declared half-open merely because our own PING/PONG got queued
    behind a large outbound frame.

    A last_frame_at of 0 (never set, or just reset in _on_open) is never treated
    as stale -- that guards a brand-new connection from being torn down before its
    first frame arrives. Isolated as a pure function so the verdict can be
    unit-tested without driving the sleeping keepalive loop.
    """
    if not last_frame_at:
        return False
    return (now - last_frame_at) > deadline


def _note_inbound_frame():
    """Stamp the frame-liveness clock -- called on EVERY inbound backend frame.

    Any inbound frame proves the control WS is genuinely
    two-way, so the half-open detector (which reads state.last_backend_frame_at)
    never false-fires while the backend is actively sending us frames even if our
    own PING/PONG is queued behind a large outbound tunnel frame. Isolated as a
    module-level seam so this load-bearing stamp is unit-testable (RED-when-cut)
    rather than buried in the _on_message closure.
    """
    state.last_backend_frame_at = time.monotonic()  # MONOTONIC: see _keepalive_is_stale


def _force_close_stale_ws():
    """Close the active WebSocketApp so run_forever returns and reconnects.

    Reuses the existing run_forever/backoff plumbing: closing the socket unblocks
    run_forever, whose finally-block clears ws_instance + connected and the outer
    connect loop retries with its normal backoff. Does NOT fork a second
    reconnect path.
    """
    with ws_lock:
        ws = state.ws_instance
    if ws is None:
        return
    try:
        state.close_ws(ws)
    except Exception as exc:
        diag.debug("[Comcon] Error closing stale WS during half-open teardown: %s", exc)


def _ws_keepalive_loop(generation=None):
    """Send `{"type": "PING"}` every 30s and detect a half-open peer.

    Exits cleanly when state.connected flips False, when a stale PONG clock
    reveals a half-open peer (after force-closing to trigger reconnect), or when
    ws_send returns False (e.g. ws_instance was reset to None mid-cycle). The
    next _on_open spawns a fresh keepalive thread for the new connection.

    Bound to the connection `generation` it was spawned
    for. It exits as soon as a newer connection exists, and every _on_open
    spawns its own -- so a connection can never be left without a half-open
    detector because the PREVIOUS connection's thread exited a moment after the
    new connection's spawn guard saw it alive.
    """
    while True:
        time.sleep(_KEEPALIVE_INTERVAL_S)
        if generation is not None and generation != state.ws_generation:
            return
        if not state.connected:
            return
        # Declare the peer half-open ONLY when we have received
        # NO inbound frame of ANY kind for the deadline.
        # Using last_backend_frame_at (any frame) instead of last_pong_at means a
        # backend that is actively sending us frames (tunnel HTTP_REQUESTs for the
        # browser's media fetches, commands) is never mis-declared dead just because
        # our own PING/PONG got queued behind a large outbound tunnel frame -- the
        # false reconnect mid-generation.
        # SURRENDERED CASE (accepted tradeoff): if
        # OUR send path black-holes (writes ACKed by a middlebox but never delivered)
        # while the backend's send path still reaches us, unsolicited backend frames
        # keep this clock fresh and we won't reconnect. That one-way-blackhole case
        # is far rarer than the PONG-starvation false-drop this fixes, and the
        # obvious belt (a secondary PONG deadline) would re-introduce the original
        # bug for multi-minute large-video tunnel writes on slow uplinks.
        if _keepalive_is_stale(time.monotonic(), state.last_backend_frame_at, _KEEPALIVE_DEADLINE_S):
            diag.warning(
                "[Comcon] No inbound frame for %ss - peer half-open - closing WS to force reconnect",
                _KEEPALIVE_DEADLINE_S,
            )
            _force_close_stale_ws()
            return
        if not ws_send({"type": "PING"}):
            return


# ---------------------------------------------------------------------------
# OS label — computed once at import time
# ---------------------------------------------------------------------------


def _get_os_label() -> str:
    """Return a short OS label like 'Win11', 'Mac', 'Ubuntu', 'Linux'."""
    import platform as _platform
    _system = _platform.system()
    if _system == "Windows":
        try:
            _build = int(_platform.version().split(".")[-1])
            return "Win11" if _build >= 22000 else "Win10"
        except (ValueError, IndexError) as exc:
            diag.debug("[Comcon] Could not parse Windows build number for OS label: %s", exc)
            return "Win"
    elif _system == "Darwin":
        return "Mac"
    elif _system == "Linux":
        try:
            with open("/etc/os-release") as _f:
                for _line in _f:
                    if _line.startswith("NAME="):
                        return _line.split("=", 1)[1].strip().strip('"').split()[0]
            return "Linux"
        except Exception as exc:
            diag.debug("[Comcon] Could not read /etc/os-release for OS label: %s", exc)
            return "Linux"
    else:
        return _system or "Unknown"


_OS_LABEL = _get_os_label()

# ---------------------------------------------------------------------------
# Config validity gate
# ---------------------------------------------------------------------------


#: Set at import when ANOTHER live ComfyUI on a different port
#: already owns this machine's Comcon connection; this instance then never
#: connects (one worker token, one connection).
SECONDARY_INSTANCE = False


_insecure_logged = False


def _not_connected_detail(cfg: dict) -> str:
    """Why a config does not connect: "secondary_instance" when another ComfyUI on
    this machine holds the connection, "insecure_server" when the user is signed in
    but server_url is not https (refused since 2.3.68), else "not_configured".
    The insecure case is logged once with the reason."""
    global _insecure_logged
    if SECONDARY_INSTANCE:
        return "secondary_instance"
    url = str(cfg.get("server_url") or "").strip()
    if url and not is_placeholder_token(cfg.get("worker_token")) and not server_url_is_secure(url):
        if not _insecure_logged:
            _insecure_logged = True
            diag.warning("[Comcon] Not connecting: server_url %s is not https (%s)", url,
                         "set COMCON_ALLOW_INSECURE_SERVER=1 only for a development server")
        return "insecure_server"
    return "not_configured"


def _is_config_valid(cfg: dict) -> bool:
    """Return True if config has a usable server_url and worker_token."""
    if SECONDARY_INSTANCE:
        return False
    server_url = cfg.get("server_url", "")
    worker_token = cfg.get("worker_token", "")
    if not server_url or not worker_token:
        return False
    placeholder_urls = {"https://your-comcon-server.com"}
    if server_url in placeholder_urls:
        return False
    if not server_url_is_secure(server_url):
        return False
    if is_placeholder_token(worker_token):
        return False
    return True


# ---------------------------------------------------------------------------
# Persistent WebSocket loop with smart reconnect state machine
# ---------------------------------------------------------------------------


def _jittered_delay(delay: float) -> float:
    """Add equal jitter to a reconnect backoff delay.

    When the backend cycles (e.g. a deploy drops every control WS at the
    same instant) the whole worker fleet would otherwise reconnect in lockstep
    and hammer the server in a thundering herd. Equal jitter keeps a floor of
    delay/2 (so we never busy-spin) while spreading the rest of the window
    randomly across [delay/2, delay].
    """
    half = delay / 2.0
    return half + random.random() * half


def _interruptible_backoff(seconds: float) -> bool:
    """Wait up to `seconds`, returning early if wake_event is set.

    A wake (reconnect endpoint or config change sets state.wake_event) that
    arrives mid-backoff ends the wait at once, like the DISABLED and DORMANT
    states. Clears the event afterward so a stale wake cannot collapse every following
    backoff into a busy-spin. Returns True if woken early, False on timeout.
    """
    woken = state.wake_event.wait(timeout=seconds)
    state.wake_event.clear()
    return woken


# websocket-client connects with the process default
# socket timeout, which is None -- so a TCP/TLS/HTTP-upgrade handshake that a
# peer (captive portal, half-dead NAT after resume, a stalled CDN edge) accepts
# but never answers blocks run_forever FOREVER. The keepalive thread only starts
# in _on_open, so nothing else could ever notice: ComfyUI keeps running, the
# control link never comes back. A finite per-socket-operation timeout turns
# that into an ordinary failed attempt that the reconnect loop retries. It is a
# PER-OPERATION bound, not a connection lifetime: idle reads are select()-gated
# by the dispatcher (never time out), and a large tunnel frame only fails if not
# one byte moves for the whole window -- i.e. the link is genuinely dead.
_WS_SOCKET_TIMEOUT_S = 60.0

# Why a ws_loop body returned, for run_ws_loop_forever.
_NO_TRANSPORT = "no_transport"      # websocket-client missing and polling disabled


def _ensure_socket_timeout(ws_module) -> None:
    """Install _WS_SOCKET_TIMEOUT_S as websocket-client's default timeout unless
    something already set one. Tolerates fake/absent modules (tests)."""
    getter = getattr(ws_module, "getdefaulttimeout", None)
    setter = getattr(ws_module, "setdefaulttimeout", None)
    if getter is None or setter is None:
        return
    try:
        if getter() is None:
            setter(_WS_SOCKET_TIMEOUT_S)
    except Exception:
        diag.exception("[Comcon] Could not set the control-connection socket timeout")


def _dormant_probe_interval(reason: str) -> float:
    """Jittered probe cadence for DORMANT. AUTH-class closes cannot be fixed by
    retrying, so they probe slowly; everything else is a transport outage and
    recovers within about a minute of the backend coming back."""
    base = (state.DORMANT_PROBE_INTERVAL if reason == "auth"
            else _protocol.TRANSPORT_RETRY_INTERVAL_S)
    return _jittered_delay(base)


def ws_loop() -> None:
    """
    Persistent WebSocket loop with smart reconnect state machine.

    States:
      DISABLED — no valid config; waits indefinitely for wake_event (sidebar open / config change).
      ACTIVE   — normal operation with exponential backoff; transitions to DORMANT after
                 DORMANT_THRESHOLD consecutive failures.
      DORMANT  — quiet mode; probes every DORMANT_PROBE_INTERVAL seconds or wakes on
                 wake_event (sidebar / reconnect endpoint). Never logs on failed probes.

    Runs as a daemon thread so it does not block ComfyUI shutdown.
    """
    from ..core import telemetry

    _websocket_client = get_websocket_client_module()
    _ensure_socket_timeout(_websocket_client)

    # The schedule is a protocol-catalog
    # fact (the backend's day-0 monitor derives its post-deploy grace from it).
    backoff_sequence = _protocol.RECONNECT_BACKOFF_S
    consecutive_failures = 0
    # Track whether we already logged the DORMANT entry message to avoid repeats
    _dormant_logged = False
    # "transport" (retrying can fix it) or "auth" (4008/4009/4011: it cannot)
    _dormant_reason = "transport"

    cfg = load_config()
    transport = cfg.get("transport", state.transport_mode).lower()

    if transport == "poll":
        diag.info("[Comcon] Transport: forced poll-only mode.")
        state.connection_state = ConnectionState.ACTIVE
        state.set_connection_detail("polling")
        poll_loop(forced=True)
        return "poll_exited"

    if WS_BACKEND != "websocket-client":
        diag.error(
            "[Comcon] websocket-client library is not installed. "
            "Run scripts\\install.bat or scripts/install.sh to enable live sync."
        )
        # The ONE user line for the missing package (once per process).
        _console.user("MISSING_DEPENDENCY", once=True, package="websocket-client")
        if transport == "auto":
            diag.info("[Comcon] Falling back to polling transport.")
            state.connection_state = ConnectionState.ACTIVE
            state.set_connection_detail("polling")
            # No websocket-client installed, so the control WS can never come up
            # to yield to: keep polling regardless of a stale state.connected.
            poll_loop(forced=True)
            return "poll_exited"
        state.set_connection_detail("not_configured")
        return _NO_TRANSPORT

    # Initial state: check if config is valid
    cfg = load_config()
    if _is_config_valid(cfg):
        state.connection_state = ConnectionState.ACTIVE
    elif SECONDARY_INSTANCE:
        # Signed in, but another ComfyUI on this machine holds the
        # connection -- not a sign-in problem, so no NOT_SIGNED_IN box.
        state.connection_state = ConnectionState.DISABLED
        state.set_connection_detail("secondary_instance")
    else:
        state.connection_state = ConnectionState.DISABLED
        _detail = _not_connected_detail(cfg)
        state.set_connection_detail(_detail)
        diag.debug(
            "[Comcon] No valid server_url/worker_token in config. "
            "Waiting for login or config update. Config: %s",
            CONFIG_PATH,
        )
        if _detail == "not_configured":
            _console.user("NOT_SIGNED_IN", once=True)

    while True:
        # ----- DISABLED state: wait indefinitely for wake -----
        if state.connection_state == ConnectionState.DISABLED:
            state.wake_event.clear()
            state.wake_event.wait()  # blocks until set by reconnect endpoint or config change
            state.wake_event.clear()
            # Re-check config after wake
            cfg = load_config()
            if _is_config_valid(cfg):
                state.connection_state = ConnectionState.ACTIVE
                consecutive_failures = 0
                _dormant_logged = False
                state.set_connection_detail("connecting")
                diag.debug("[Comcon] Config now valid. Transitioning to ACTIVE.")
            else:
                state.set_connection_detail(_not_connected_detail(cfg))
            continue

        # ----- DORMANT state: quiet probes every 5 min or wake -----
        if state.connection_state == ConnectionState.DORMANT:
            if not _dormant_logged:
                if _dormant_reason == "auth":
                    diag.debug(
                        "[Comcon] Connection refused by the server (see above). "
                        "Will retry when you open the sidebar or every ~%d minutes.",
                        state.DORMANT_PROBE_INTERVAL // 60,
                    )
                else:
                    diag.debug(
                        "[Comcon] Server unreachable after %d attempts. Retrying "
                        "quietly about every %d seconds until it is back.",
                        consecutive_failures,
                        _protocol.TRANSPORT_RETRY_INTERVAL_S,
                    )
                    _console.user("UNREACHABLE", once_key="link")
                _dormant_logged = True
            state.wake_event.clear()
            woken = state.wake_event.wait(timeout=_dormant_probe_interval(_dormant_reason))
            state.wake_event.clear()
            if woken:
                # Explicit wake from reconnect endpoint or sidebar
                state.connection_state = ConnectionState.ACTIVE
                consecutive_failures = 0
                _dormant_logged = False
                _dormant_reason = "transport"
                diag.info("[Comcon] Wake signal received. Transitioning to ACTIVE.")
                continue
            # Timeout expired — do a quiet probe (fall through to connection attempt below).
            # On failure, stay DORMANT silently. On success, _on_open transitions to ACTIVE.

        # ----- ACTIVE / DORMANT probe: attempt one connection -----
        cfg = load_config()
        server_url = cfg.get("server_url", "")
        worker_token = cfg.get("worker_token", "")

        if not _is_config_valid(cfg):
            state.connection_state = ConnectionState.DISABLED
            state.set_connection_detail(_not_connected_detail(cfg))
            continue

        # The control-WS URL is per-worker. Use the
        # persisted server-assigned worker_id when known; on a cold start fall
        # back to machine_id so the connection still carries a stable routing
        # key for the sticky proxy. The server treats an unknown id as a
        # bootstrap and replies with the canonical workers.id in HELLO_ACK,
        # which learn_worker_id_from_ack() persists for the next reconnect.
        _routing_id = cfg.get("worker_id", "")
        if not _routing_id:
            try:
                if state.local_db is not None:
                    _routing_id = state.local_db.get_machine_id() or ""
            except Exception as exc:
                diag.debug("[Comcon] Could not read machine_id for control-WS URL: %s", exc)
        if not _routing_id:
            _routing_id = "bootstrap"

        ws_url = (
            server_url
            .replace("https://", "wss://")
            .replace("http://", "ws://")
            + "/api/worker/live/" + _routing_id
        )

        is_dormant_probe = (state.connection_state == ConnectionState.DORMANT)

        if not is_dormant_probe:
            if consecutive_failures == 0:
                diag.debug("[Comcon] Connecting to %s...", ws_url)
            else:
                diag.debug("[Comcon] Connecting to %s (attempt %d)...", ws_url, consecutive_failures + 1)

        # Track whether this connection attempt succeeded
        connection_succeeded = [False]
        # Track special close codes that should enter DORMANT immediately
        force_dormant = [False]

        def _on_open(ws):
            # Before anything sends on this socket.
            _tls_lock.protect(ws)
            # New connection generation FIRST, so the
            # previous connection's helper threads see it and retire.
            state.ws_generation += 1
            _gen = state.ws_generation
            state.connected = True
            state.set_connection_detail("connected")
            # Seed both liveness clocks so the keepalive loop
            # has a fresh baseline for this connection and never tears down a
            # brand-new socket before the first frame arrives.
            state.last_pong_at = time.time()
            state.last_backend_frame_at = time.monotonic()
            connection_succeeded[0] = True
            state.connection_state = ConnectionState.ACTIVE
            state.ws_consecutive_failures = 0

            # If we suppressed a streak of identical errors during the last
            # outage (e.g. 5× "Backend briefly unavailable" while the deploy
            # was in flight), surface a one-line summary so the user knows
            # how long the disconnect lasted.
            with _ws_error_streak_lock:
                prior_count = _ws_error_streak.get("count", 0)
                prior_cat = _ws_error_streak.get("category")
                _ws_error_streak["category"] = None
                _ws_error_streak["count"] = 0
            if prior_cat is not None and prior_count > 1:
                diag.debug(
                    "[Comcon] Reconnected after %d retry attempt(s) (%s).",
                    prior_count, prior_cat,
                )
            # RECONNECTED pairs with UNREACHABLE only --
            # a brief blip (deploy restart) never reached the console, so it
            # never reports a recovery either. A successful open also re-arms
            # the close-code lines (each said once per outage).
            if _console.was_emitted("UNREACHABLE", "link"):
                _console.reset_once("UNREACHABLE", "link")
                _console.user("RECONNECTED")
            for _cid in ("AUTH_INVALID", "DUPLICATE_CONNECTION", "COPIED_IDENTITY", "CLOCK_SKEW",
                         "NOT_SIGNED_IN"):
                _console.reset_once(_cid, "close")

            diag.debug("[Comcon] Connected to Comcon server.")

            # WS-SEND-STORM: re-send HTTP_RESPONSE tunnel payloads that could not
            # be written while the socket was down. The backend's tunnel_http
            # future survives a worker disconnect and the reconnect is sticky to
            # the same backend process (worker_id hash), so a payload re-sent
            # inside the future's window still resolves the browser's image fetch.
            # Stale payloads (older than the tunnel window) are dropped, not
            # resent onto a request_id whose future already timed out.
            _fresh, _stale = state.drain_pending_http_responses(state.TUNNEL_REQUEUE_TTL_S)
            if _fresh:
                _resent = sum(1 for _p in _fresh if ws_send(_p))
                diag.info(
                    "[Comcon] Re-sent %d tunnel image response(s) queued during the last disconnect.",
                    _resent,
                )
            if _stale:
                diag.info(
                    "[Comcon] Dropped %d stale tunnel response(s) (older than the %.0fs tunnel window).",
                    _stale, state.TUNNEL_REQUEUE_TTL_S,
                )

            # The ONE port master (bound port, else ComfyUI's configured
            # --port) -- PromptServer.instance.port does not exist until
            # ComfyUI binds, so reading it directly would fall back to 8188 on
            # a slow start even for a Desktop (port 8000) install.
            from ..core.utils import get_comfyui_port as _port_ssot
            comfyui_url = f"http://127.0.0.1:{_port_ssot()}"

            # Dispatch hello + registry sync via tracked threads
            _spawn_tracked_thread(
                build_and_send_hello, "comcon-hello",
                worker_token=worker_token, comfyui_url=comfyui_url, os_label=_OS_LABEL,
            )
            cfg_for_sync = load_config()
            _spawn_sync_once(worker_token, cfg_for_sync.get("server_url", ""))

            # Start telemetry flush thread (once)
            try:
                if telemetry.flush_thread is None or not telemetry.flush_thread.is_alive():
                    telemetry.flush_thread = threading.Thread(
                        target=telemetry.flush_loop, daemon=True, name="comcon-telemetry"
                    )
                    telemetry.flush_thread.start()
            except Exception as exc:
                diag.debug("[Comcon] Failed to start telemetry flush thread: %s", exc)

            # Start application-level keepalive -- exactly one per connection.
            # Guarding on "is a keepalive thread alive?" would race: the
            # previous connection's thread could pass that check and then exit
            # on its next wake, leaving THIS connection with no half-open
            # detector. So each connection spawns its own, bound to its
            # generation; the previous one retires when it sees the change.
            _spawn_tracked_thread(_ws_keepalive_loop, "comcon-keepalive", generation=_gen)

            # Start periodic registry re-sync daemon (Task 2a / WFA-012) -- one
            # per connection, generation-bound for the same reason.
            _cfg_for_resync = load_config()
            _spawn_tracked_thread(
                _registry_resync_loop, "comcon-registry-refresh",
                worker_token=worker_token,
                server_url=_cfg_for_resync.get("server_url", ""),
                generation=_gen,
            )

        def _on_message(ws, message):
            # ANY inbound frame proves the backend is
            # alive. Stamp the frame clock via the module-level seam (runs on every
            # frame) so the half-open detector never false-fires while the backend
            # is actively sending us frames (e.g. tunnel HTTP_REQUESTs for the
            # browser's media fetches) even if our own PING/PONG is delayed behind
            # a large outbound tunnel frame.
            _note_inbound_frame()
            # Capture the server-assigned worker_id from
            # HELLO_ACK before delegating, so reconnects address the sticky URL.
            # Parse the frame once here and hand the decoded dict to both
            # consumers instead of json.loads-ing the same frame twice.
            try:
                parsed = (json.loads(message)
                          if isinstance(message, (str, bytes, bytearray))
                          else message)
            except (ValueError, TypeError):
                parsed = None
            learn_worker_id_from_ack(parsed if parsed is not None else message)
            _handle_message(ws, message,
                            parsed=parsed if isinstance(parsed, dict) else None)

        def _on_error(ws, error):
            """Format WS errors as concise, professional log lines.

            The websocket-client library's default str(error) for handshake
            failures includes the entire HTTP response — every Cloudflare
            header, NEL report, server-timing data — producing 30+ lines per
            error. Equally noisy for graceful close frames that the lib
            re-raises as exceptions (e.g. 1012 'Service Restart' during a
            backend deploy).

            We classify the error and log a single readable line:

              - Graceful WS close codes (1001/1011/1012/1013) → INFO,
                phrased as "backend restarted, reconnecting..." since these
                are normal during a deploy or a server-initiated rotation.
              - Cloudflare 502/503 handshake failures → INFO, phrased as
                "backend briefly unavailable, retrying..." (transient, e.g.
                during deploy.sh's restart window).
              - Connection refused / DNS / timeout → WARNING, brief network
                message.
              - Anything else → WARNING with the original message truncated
                to 200 chars so we don't dump JSON dicts.

            Streak suppression: identical error categories fire many times
            during a single restart. We log the FIRST one of a streak and
            count subsequent ones, dumping the count when the next category
            change or successful connect happens.
            """
            if is_dormant_probe:
                return

            category, msg = _classify_ws_error(error)

            # Streak deduplication: same category in a row → silent until change
            with _ws_error_streak_lock:
                last = _ws_error_streak.get("category")
                if last == category:
                    _ws_error_streak["count"] = _ws_error_streak.get("count", 1) + 1
                    return
                # Category change: capture the prior count, then reset the streak
                prior_count = _ws_error_streak.get("count", 0)
                _ws_error_streak["category"] = category
                _ws_error_streak["count"] = 1
            # Flush the prior streak count (logged outside the lock)
            if last is not None and prior_count > 1:
                diag.debug(
                    "[Comcon] WS error category '%s' suppressed %d additional time(s).",
                    last, prior_count - 1,
                )

            # Per-attempt errors are diagnostics; the
            # console says UNREACHABLE once, when the loop goes quiet (DORMANT).
            diag.debug("[Comcon] %s (%s)", msg, category)

        def _on_close(ws, close_status_code, close_msg):
            state.connected = False

            # Handle special close codes — enter DORMANT immediately
            if close_status_code == 4008:
                _skew = _parse_clock_skew_reason(close_msg)
                if _skew is not None:
                    # Real cause is a wrong system clock, not a bad token.
                    # "re-register" cannot fix a clock, so say what actually helps.
                    diag.debug("[Comcon] 4008 clock skew %+ds (signed requests must be within 60s)", _skew)
                    _console.user("CLOCK_SKEW", once_key="close", seconds=abs(_skew))
                    log_local("CRITICAL", "Worker auth failed (4008): clock skew ~%ds" % _skew)
                    state.set_connection_detail("clock_skew")
                else:
                    diag.debug("[Comcon] Authentication failed (code=4008): token/signature invalid or expired")
                    _console.user("AUTH_INVALID", once_key="close")
                    log_local("CRITICAL", "Worker auth failed (4008): token or signature invalid")
                    state.set_connection_detail("auth_rejected")
                    if str(close_msg or "").strip() == REAUTH_CLOSE_REASON:
                        from ..api.routes import require_relogin
                        require_relogin()
                force_dormant[0] = True
            elif close_status_code == 4009:
                diag.debug("[Comcon] Duplicate connection detected (code=4009)")
                if str(close_msg or "").strip() == COPIED_IDENTITY_CLOSE_REASON:
                    _console.user("COPIED_IDENTITY", once_key="close", folder=get_data_dir())
                    log_local("CRITICAL", "Another computer uses this computer's identity (4009)")
                else:
                    _console.user("DUPLICATE_CONNECTION", once_key="close")
                    log_local("CRITICAL", "Duplicate connection detected (4009)")
                state.set_connection_detail("duplicate_connection")
                force_dormant[0] = True
            elif close_status_code == 4011:
                diag.debug("[Comcon] Worker not registered to any user account (code=4011)")
                _console.user("NOT_SIGNED_IN", once_key="close")
                log_local("CRITICAL", "Worker not registered (4011): no user account associated")
                state.set_connection_detail("not_registered")
                force_dormant[0] = True

            if not is_dormant_probe:
                diag.debug(
                    "[Comcon] Disconnected (code=%s, msg=%s).",
                    close_status_code, close_msg,
                )

        ws = _websocket_client.WebSocketApp(
            ws_url,
            header={"X-Worker-Token": worker_token},
            on_open=_on_open,
            on_message=_on_message,
            on_error=_on_error,
            on_close=_on_close,
        )

        with ws_lock:
            state.ws_instance = ws

        try:
            ws.run_forever(ping_interval=30, ping_timeout=10)
        except Exception as exc:
            if not is_dormant_probe:
                diag.warning("[Comcon] ws.run_forever error: %s", exc)
        finally:
            with ws_lock:
                state.ws_instance = None
            state.connected = False

        # ----- Post-connection state transitions -----

        # force_dormant MUST be checked before connection_succeeded. Backend
        # sends the special close codes (4008 auth / 4009 duplicate / 4011
        # unregistered) AFTER websocket.accept(), so _on_open has already fired
        # and connection_succeeded is True by the time _on_close sets
        # force_dormant. Checking connection_succeeded first would make this
        # branch dead code and reconnect-hammer every 2s forever.
        if force_dormant[0]:
            # Special close code - enter DORMANT immediately
            state.connection_state = ConnectionState.DORMANT
            _dormant_logged = False
            _dormant_reason = "auth"
            consecutive_failures = state.DORMANT_THRESHOLD  # for the log message
            continue

        if connection_succeeded[0]:
            # Connection was established then lost — reset failures, stay ACTIVE
            if state.connection_state == ConnectionState.DISABLED:
                # FORCE_LOGOUT/kick: the loop's DISABLED gate takes over.
                state.set_connection_detail("not_configured" if state.signed_out_here else "removed_from_account")
                continue
            state.set_connection_detail("connecting")
            consecutive_failures = 0
            state.ws_consecutive_failures = 0
            _dormant_logged = False
            # Brief delay before reconnecting after a working connection drops
            _interruptible_backoff(_jittered_delay(backoff_sequence[0]))
            continue

        # Connection failed
        consecutive_failures += 1
        state.ws_consecutive_failures = consecutive_failures
        state.set_connection_detail("backend_unreachable")

        if is_dormant_probe:
            # Dormant probe failed — stay DORMANT silently, no log
            continue

        # ACTIVE state: apply backoff, check if we should go DORMANT
        if consecutive_failures >= state.DORMANT_THRESHOLD:
            state.connection_state = ConnectionState.DORMANT
            _dormant_logged = False
            _dormant_reason = "transport"
            continue

        # Exponential backoff within ACTIVE state
        delay_idx = min(consecutive_failures - 1, len(backoff_sequence) - 1)
        delay = backoff_sequence[delay_idx]
        _interruptible_backoff(_jittered_delay(delay))


# ---------------------------------------------------------------------------
# The control-connection thread must never die
# ---------------------------------------------------------------------------
# An exception escaping the ws_loop() body OUTSIDE run_forever's own try
# (load_config, WebSocketApp construction, the finally's tunnel teardown, a
# backoff helper...) would end the thread -- a daemon thread, so ComfyUI would
# carry on with NO control link for the rest of the process's life (tunnel
# 503s, worker shown offline, nothing reconnecting). This runner restarts the loop forever
# with a bounded jittered backoff and says so loudly. Only an explicit
# "no transport can ever work" return, or interpreter shutdown
# (SystemExit/KeyboardInterrupt are BaseException, never caught), ends it.
_LOOP_RESTART_BACKOFF_S = (1, 2, 5, 10, 30)
_LOOP_HEALTHY_RESET_S = 300.0


def _mark_link_down_after_loop_exit() -> None:
    """Make the global state tell the truth after the loop body died."""
    state.connected = False
    state.set_connection_detail("loop_restarting")
    with ws_lock:
        stale = state.ws_instance
        state.ws_instance = None
    # Defence in depth: if the body died with a socket still
    # referenced, close it -- dropping the reference alone could leave a live
    # connection the backend still counts as this worker's (4009 duplicate on
    # the restarted loop's reconnect). Closed outside ws_lock.
    if stale is not None:
        try:
            stale.close()
        except Exception:
            diag.exception("[Comcon] Closing the stale control socket after loop exit failed")


def run_ws_loop_forever(_body=None, _sleep=None) -> None:
    """Thread entry point for `comcon-ws`: supervise ws_loop, never give up."""
    body = _body or ws_loop
    sleep = _sleep or time.sleep
    restarts = 0
    while True:
        started = time.monotonic()
        try:
            result = body()
        except Exception:
            diag.critical(
                "[Comcon] Control connection loop crashed -- restarting it. "
                "ComfyUI is unaffected; the worker reconnects automatically.",
                exc_info=True,
            )
        else:
            if result == _NO_TRANSPORT:
                return
            diag.critical(
                "[Comcon] Control connection loop exited unexpectedly (%s) -- restarting it.",
                result,
            )
        _mark_link_down_after_loop_exit()
        if time.monotonic() - started >= _LOOP_HEALTHY_RESET_S:
            restarts = 0
        delay = _LOOP_RESTART_BACKOFF_S[min(restarts, len(_LOOP_RESTART_BACKOFF_S) - 1)]
        restarts += 1
        sleep(_jittered_delay(delay))
