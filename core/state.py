# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""Comcon runtime state — global mutables, locks, constants, foundational accessors.

All modules that need to share state import from here. State written via
`shared.X = value` from existing call-sites currently lands in the backward-
compat shim (shared.py) namespace; callers will be migrated to write
`state.X = value` directly in NODE-1 sub-commit 4.
"""

import collections
import enum
import json
import logging
import os
import queue
import re
import socket
import struct
import threading
import time
from typing import Optional


__all__ = [
    # Identity / logging
    "COMCON_VERSION",
    "diag",
    # Deferred-init local DB module reference (populated by __init__.py)
    "local_db",
    # Core WebSocket state
    "ws_instance",
    "ws_lock",
    "ws_send_lock",
    "connected",
    # Pending-command queues (drained by api_routes via /comcon/poll)
    "pending_load_queue",
    "pending_embed_queue",
    "sync_ready",
    "current_workflow_cache",
    "_workflow_cache_lock",
    "comfyui_port",
    # Connection state machine (Smart Reconnect)
    "ConnectionState",
    "connection_state",
    "wake_event",
    "DORMANT_THRESHOLD",
    "DORMANT_PROBE_INTERVAL",
    "connection_detail",
    "connection_detail_since",
    "set_connection_detail",
    "ws_generation",
    "accepted_generation",
    "signed_out_here",
    "is_accepted",
    # Update / version state (set by HELLO_ACK)
    "update_available",
    "latest_version",
    # Tunnel and transport
    "transport_mode",
    "ws_consecutive_failures",
    "WS_FAILURE_THRESHOLD",
    "poll_active",
    "worker_hostname",
    # Path allowlist / blocklist
    "NODE_TUNNEL_COMMAND_PATHS",
    "ALLOWED_PATH_RE",
    "BLOCKED_PATH_RE",
    "TUNNEL_DENY_RE",
    "tunnel_path_denied",
    # Workflow node detection
    # HTTP-tunnel requeue buffer (WS-SEND-STORM)
    "pending_http_responses",
    "pending_http_responses_lock",
    "enqueue_pending_http_response",
    "drain_pending_http_responses",
    "TUNNEL_REQUEUE_MAXLEN",
    "TUNNEL_REQUEUE_TTL_S",
    # Foundational accessors
    "ws_send",
    "close_ws",
    "is_connected",
    "note_uncaught_exception",
]


# ---------------------------------------------------------------------------
# Version + logger
# ---------------------------------------------------------------------------

COMCON_VERSION = "2.3.121"

diag = logging.getLogger("comcon_node")

# The bootstrap's supervisor spawn decision, recorded ONCE where it is made
# (__init__._supervisor_spawn_decision) so a failed remote Stop can say WHY.
# Not a mirror: nothing else holds it.
SUPERVISOR_SPAWN_DECISION: dict = {"spawn": None, "reason": ""}


# ---------------------------------------------------------------------------
# Supervisor intent-file state
# ---------------------------------------------------------------------------
# launch_id: this ComfyUI instance's launch identity (uuid4 hex), set by the
#   __init__.py supervisor bootstrap. Intent writers stamp it into the JSON so
#   the supervisor can bind an intent to the exact launch that exited.
# fatal_exception_seen: set True by the chained sys.excepthook when an uncaught
#   Python exception unwinds the main thread. The atexit intent writer
#   skips writing when this is True, so a Python-level crash is NOT misclassified
#   as a graceful stop and the supervisor still auto-restarts.
launch_id: str = ""

# True when COMCON_VERSION and pyproject.toml
# disagree (an interrupted update); set once at bootstrap by
# core.install_health.run_startup_checks, sent in WORKER_HELLO only when True.
partial_update: bool = False
fatal_exception_seen: bool = False


def read_autostarted_at(environ=None):
    """When THIS ComfyUI process was started by
    Comcon's boot recovery, as an ISO-8601 UTC string; else None.

    The ONE writer is supervisor._boot_recover_launch, which sets
    COMCON_AUTOSTARTED_AT (epoch seconds) for that single launch only -- a crash
    relaunch or a manual start does not carry it. Display-only (panel +
    dashboard "Auto-started after reboot at HH:MM"); nothing decides on it."""
    import datetime as _dt
    raw = (os.environ if environ is None else environ).get("COMCON_AUTOSTARTED_AT")
    try:
        ts = float(raw)
    except (TypeError, ValueError):
        return None
    if not (ts > 0) or ts != ts:
        return None
    try:
        return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


autostarted_at = read_autostarted_at()


# ---------------------------------------------------------------------------
# Local DB module reference — populated by __init__.py after all modules load
# (deferred to avoid circular import: shared -> db -> shared)
# ---------------------------------------------------------------------------

local_db = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Core WebSocket state
# ---------------------------------------------------------------------------

ws_instance = None          # websocket.WebSocketApp instance
ws_lock = threading.Lock()
# Serializes the actual socket write in ws_send. websocket-client's
# WebSocket.send() is NOT safe for concurrent calls: two threads writing frame
# bytes to the one TCP stream can interleave fragments and corrupt WS frame
# boundaries, which the backend sees as a malformed frame and drops the control
# connection. ws_send fires from many threads (the HTTP-tunnel pool, PONG
# keepalives), so the write must be single-writer.
ws_send_lock = threading.Lock()
_config_lock = threading.RLock()  # Dedicated lock for config file reads/writes
connected = False

# WS-SEND-STORM: when the control WS drops mid-completion, in-flight HTTP_RESPONSE
# tunnel payloads (the image bytes the browser is waiting for) cannot be written.
# Rather than drop them (browser fetch times out, gallery shows nothing) they are
# buffered here and re-sent on the fresh socket after reconnect, inside the
# backend tunnel future's pending window. TTL is kept BELOW the backend's 30s
# tunnel_http future timeout so a payload whose future has already expired is
# dropped, not resent onto a dead request_id.
TUNNEL_REQUEUE_MAXLEN = 64
TUNNEL_REQUEUE_TTL_S = 25.0
pending_http_responses: "collections.deque" = collections.deque(maxlen=TUNNEL_REQUEUE_MAXLEN)
pending_http_responses_lock = threading.Lock()
# HALF-OPEN-HEARTBEAT: wall-clock time of the last app-level PONG received from
# the backend in reply to our keepalive PING. Reset in _on_open and updated by
# the "PONG" message handler. Kept for observability + the deliberate PING/PONG
# round-trip; the staleness verdict now uses last_backend_frame_at (below).
# A float write is atomic in CPython, so no lock is needed for these scalar reads/writes.
# OBSERVABILITY ONLY -- NOT a liveness signal. Written on every inbound PONG
# and reseeded per connection, but NOTHING reads it to decide staleness: the
# half-open verdict reads last_backend_frame_at (below), because a large
# outbound tunnel frame can hold ws_send_lock past the 45s PONG deadline and a
# pong-only check force-closed HEALTHY sockets mid-generation (W1a).
# DELIBERATELY KEPT, not deleted: test_ws_halfopen_heartbeat.py sets it ancient
# on purpose to prove the verdict IGNORES it, so this field is the regression
# guard against reintroducing a pong-only staleness check. If you are tempted
# to use it for liveness -- that is the bug. Use last_backend_frame_at.
last_pong_at: float = 0.0
# Wall-clock time of the LAST inbound frame
# of ANY type received from the backend (PONG, HELLO_ACK, a command, a tunnel
# HTTP_REQUEST, etc.). This is the true liveness signal: if we are receiving
# frames the backend is demonstrably alive, even when a big outbound tunnel frame
# (a video the browser is fetching over the control WS) delays our PING/PONG past
# the deadline. The half-open detector uses THIS, not last_pong_at, so heavy
# tunnel traffic can never false-detect a live worker as dead and reconnect
# mid-generation. Reset in _on_open, updated in _on_message.
last_backend_frame_at: float = 0.0
pending_load_queue: queue.Queue = queue.Queue()
pending_embed_queue: queue.Queue = queue.Queue()  # EMBED_MODE + LOAD_WORKFLOW for embedded iframe only
sync_ready = False  # Set to True by comcon_sync.js via /comcon/sync-ready
current_workflow_cache: str = ""
# Lock for current_workflow_cache (the last graph the workflow-push handler
# received). The backend receives the same JSON via WORKFLOW_CHANGED.
# A threading.Lock (not asyncio.Lock): the accesses are synchronous attribute
# reads/writes, not awaitable ops.
_workflow_cache_lock: threading.Lock = threading.Lock()
comfyui_port: Optional[int] = None


# ---------------------------------------------------------------------------
# Connection state machine (Smart Reconnect)
# ---------------------------------------------------------------------------

class ConnectionState(enum.Enum):
    DISABLED = "disabled"   # No valid config — wait indefinitely for wake
    ACTIVE = "active"       # Normal operation — backoff reconnect on failure
    DORMANT = "dormant"     # Server unreachable — quiet 5-min probes


connection_state: ConnectionState = ConnectionState.DISABLED
wake_event: threading.Event = threading.Event()
DORMANT_THRESHOLD: int = 5          # consecutive failures before entering DORMANT
DORMANT_PROBE_INTERVAL: int = 300   # seconds between quiet probes (5 min)
# Transport-class dormancy (backend restart, network blip, suspend/resume,
# Cloudflare 5xx) probes on a jittered 60s cadence: quiet (no log per probe) and
# bounded (never a fast hammer). Only the AUTH-class closes (4008/4009/4011),
# which a retry cannot fix, use the slow DORMANT_PROBE_INTERVAL. The transport
# cadence itself is protocol.TRANSPORT_RETRY_INTERVAL_S.

# The ONE authority for "is this node's control link
# up, and if not, why". `connected` (above) stays the boolean every gate reads;
# these describe it for humans (the panel + /comcon/status). Written ONLY by the
# control-WS loop (connection/websocket.py) -- never derive a second opinion
# elsewhere.
#   "connecting" | "connected" | "backend_unreachable" | "auth_rejected" |
#   "clock_skew" | "duplicate_connection" | "not_registered" |
#   "removed_from_account" | "not_configured" | "insecure_server" | "loop_restarting"
connection_detail: str = "connecting"
connection_detail_since: float = 0.0     # time.time() of the last change
# Monotonic per-connection counter bumped in _on_open. Per-connection helper
# threads (keepalive, registry refresh) capture it and exit when it changes, so
# a new connection ALWAYS gets its own fresh helpers (closes the spawn-guard
# race where the previous connection's keepalive exited a moment after the new
# connection's guard saw it alive, leaving the new socket unwatched).
ws_generation: int = 0
# 2.3.115: the ws_generation whose hello the server answered (HELLO_ACK); -1 = none.
accepted_generation: int = -1
# 2.3.115: this computer's own Sign out closed the link (not a removal from the account).
signed_out_here: bool = False


def set_connection_detail(detail: str) -> None:
    """Record why the control link is (not) up. Single writer: the WS loop."""
    global connection_detail, connection_detail_since
    if detail != connection_detail:
        connection_detail = detail
        connection_detail_since = time.time()


# ---------------------------------------------------------------------------
# Relay chunking: the server's offer to take a
# large tunnelled response in HTTP_RESPONSE_CHUNK parts, from HELLO_ACK
# `tunnel_chunks` {part_bytes, max_parts}. None = an older server: one frame.
tunnel_chunks = None

# Update availability (set by HELLO_ACK from server)
# ---------------------------------------------------------------------------

update_available: bool = False
latest_version: str = ""

# Cache the tier from the last successful auth/status server response.
# get_tier() reads this cached value so tier is not lost on WebSocket disconnect.
# None = never connected (cold start) → fall through to config-based heuristic.
_cached_tier: Optional[str] = None
_cached_tier_lock = threading.Lock()


# ---------------------------------------------------------------------------
# WebSocket tunnel + transport state
# ---------------------------------------------------------------------------

transport_mode: str = "auto"
ws_consecutive_failures: int = 0
WS_FAILURE_THRESHOLD: int = 3
poll_active: bool = False

# Worker hostname for multi-worker identity resolution.
# Set by transport.py after detecting OS + GPU; sent as X-Worker-Hostname header
# in poll requests so the backend can resolve the correct worker_id.
worker_hostname: str = ""


# ---------------------------------------------------------------------------
# Path allowlist (mirrors server-side ALLOWED_TUNNEL_PATHS)
# ---------------------------------------------------------------------------

# `_TUNNEL_PATH_CORE` is the shared ComfyUI-proxy allowlist and is the
# DEFENSE-IN-DEPTH mirror of the backend SECURITY MASTER
# (backend/api/routes/worker_live.py:ALLOWED_TUNNEL_PATHS). It MUST stay
# byte-identical to that file's `_TUNNEL_PATH_CORE`; the build
# fails if the two literals drift.
# The two copies are duplicated ON PURPOSE (comcon-node ships to worker boxes
# without the backend package, so neither can import the other).
#
# 2.3.89 (Comfy registry review; ONE exact list): every ComfyUI request the backend or the dashboard
# sends through the tunnel, read from live code on 2026-12-03 -- the gallery / editor / reference reads (GET + the
# presence HEAD of /view), the editor + chain image upload, the generation-time history read. Nothing else crosses:
# the old prefixes (/, /?, extensions/, ws, comfyui/, upload/, the rest of api/) were allowed and never sent.
# TUNNEL_EXACT is the ONE list (methods + path); _TUNNEL_PATH_CORE is its path half, the literal the backend master
# mirrors byte for byte (a repo check compares them), pinned equal to the list by tests/test_security_2389_tunnel.py.
# Every row ends with \Z, never $: $ also matches before a trailing newline (2.3.91).
TUNNEL_EXACT = (
    (("GET", "HEAD"), r'view(\?|\Z)'),
    (("POST",), r'api/upload/image\Z'),
    (("GET",), r'api/history\?max_items=\d{1,3}\Z'),
    # 2.3.91: comcon.run asks whether a job this worker claimed is in ComfyUI's queue before it hands the job out
    # again (refused in 2.3.89 and 2.3.90, so a claimed job that never started was never handed out again). GET of
    # the bare path only (a POST to it clears or deletes the queue).
    (("GET",), r'api/queue\Z'),
)
_TUNNEL_PATH_CORE = r'view(\?|\Z)|api/upload/image\Z|api/history\?max_items=\d{1,3}\Z|api/queue\Z'

# The node's OWN /comcon/* routes that the backend relays over the control
# WebSocket (tunnel_http). This tuple is the node-side MIRROR of the backend
# master backend/core/node_tunnel_commands.py:NODE_TUNNEL_COMMANDS (the node
# ships to worker boxes without the backend package, so it cannot import it).
# The allowlist alternation below is DERIVED from this tuple, never hand-typed.
# The build fails
# build if this tuple, the master, a backend call site, or a routes.py
# registration disagree.
NODE_TUNNEL_COMMAND_PATHS = (
    "/comcon/tab-status",
    "/comcon/load-workflow",
    "/comcon/clear-workflow",
    "/comcon/set-close-after-render",
    "/comcon/probe-freshness",
    "/comcon/probe-result",
    # Open ComfyUI in the worker's own browser.
    "/comcon/open-comfy-tab",
    # RUN-LATENCY G: the newest sampler preview of a running job (2.3.80).
    "/comcon/job-preview",
    # a small picture of a clip, for the app's video tiles (2.3.118)
    "/comcon/still",
)

# Tunnel-origin proof. Relayed /comcon/* commands
# reach the node's routes over local HTTP (connection/tunnel.py), and those
# routes are otherwise unauthenticated -- the ComfyUI port may listen on the
# LAN. A command with a visible side effect (opening a browser window) must come
# ONLY from the node's own tunnel dispatcher, i.e. from a frame on the control
# WS the backend authenticated for this worker's owner. make_http_request sets
# this header (value: a per-process random secret, never persisted, never sent
# anywhere else) on /comcon/* requests and strips any incoming copy.
import secrets as _secrets

TUNNEL_ORIGIN_HEADER = "X-Comcon-Tunnel-Origin"
TUNNEL_ORIGIN_SECRET = _secrets.token_urlsafe(32)

# These are NEVER proxied to ComfyUI (the node answers them itself), so they
# are deliberately absent from the backend ComfyUI-proxy master and are
# appended here as a separate alternation.
_NODE_CONTROL_PATHS = (
    r'comcon/('
    + '|'.join(re.escape(p[len('/comcon/'):]) for p in NODE_TUNNEL_COMMAND_PATHS)
    + r')($|\?)'
)

ALLOWED_PATH_RE = re.compile(
    r'^/(' + _TUNNEL_PATH_CORE + r'|' + _NODE_CONTROL_PATHS + r')',
    re.IGNORECASE,
)

# Includes %252e (double-encoded %2e) and %25c0%25ae (overlong-UTF-8 dot
# variants) so a double-decoder upstream cannot smuggle .. through the blocklist.
BLOCKED_PATH_RE = re.compile(
    r'(\.\.|%2e%2e|%252e%252e|%c0%ae|%25c0%25ae|/etc/|/proc/|/sys/|/root/|%00|%2500)',
    re.IGNORECASE,
)

# ComfyUI-Manager routes never go through the tunnel. Under the
# allowed `api/` prefix they would let the service install custom nodes, which
# this node refuses (POWERTOOL_INSTALL). Defense-in-depth MIRROR of the backend
# master backend/api/routes/worker_live.py:TUNNEL_DENY_PATTERNS; the literal line
# must be byte-identical.
TUNNEL_DENY_RE = re.compile(
    r'^/(api/)?(v2/)?((manager|customnode|externalmodel|snapshot|comfyui_manager)(/|$)|userdata/(.*/)?(comfyui-manager|__manager)(/|$))',
    re.IGNORECASE,
)


def tunnel_path_denied(path) -> bool:
    """True for a ComfyUI-Manager route, checked on the percent-decoded path.

    ComfyUI routes a percent-encoded path to the decoded route (aiohttp), so
    "/api/%6danager" must count as "/api/manager"; "." / ".." segments are
    resolved and repeated slashes collapse, as the HTTP client does. Also denied:
    any user-data file under a ComfyUI-Manager folder (Manager runs commands from
    its startup-scripts there at the next start), also when named with "\\",
    a trailing "." or " ", an 8.3 short name, an NTFS stream or a listing query. Twin of the other side's function; parity pinned by
    backend/tests/test_tunnel_deny_ssot.py.
    """
    import urllib.parse
    p, _, query = str(path or "").partition("?")
    for _ in range(3):
        q = urllib.parse.unquote(p)
        if q == p:
            break
        p = q
    # Windows treats "\" as a folder separator.
    p = p.replace("\\", "/")
    # Resolve "." and ".." segments the way an HTTP client does before sending
    # (httpx turns /api/./manager into /api/manager).
    out = []
    for seg in p.split("/"):
        # Windows drops a trailing "." or " " from a path segment.
        seg = seg.rstrip(". ") if seg not in (".", "..") else seg
        if seg in ("", "."):
            continue
        if seg == "..":
            if out:
                out.pop()
            continue
        out.append(seg)
    i = 1 if out[:1] == ["api"] else 0
    i += 1 if out[i:i + 1] == ["v2"] else 0
    if out[i:i + 1] == ["userdata"]:
        # A Windows 8.3 short name (COMFYU~1) can name any folder; ":" opens an
        # NTFS stream; a ?dir= / ?path= listing can name Manager's folder.
        if any(re.search(r"~\d", s) or ":" in s for s in out[i + 1:]):
            return True
        listing = query
        for _ in range(3):
            listing = urllib.parse.unquote_plus(listing)
        if re.search(r"(comfyui-manager|__manager)", listing, re.IGNORECASE):
            return True
    p = "/" + "/".join(out)
    return bool(TUNNEL_DENY_RE.match(p))


# ---------------------------------------------------------------------------
# Foundational accessors — kept here because they tightly couple to the state
# above (ws_send dereferences ws_instance; is_connected dereferences connected).
# Putting them in another module would require live cross-module attribute
# access for every call.
# ---------------------------------------------------------------------------


def ws_send(payload: dict) -> bool:
    """Send a JSON message over the active WebSocket. Returns True on success."""
    with ws_lock:
        ws = ws_instance
    if ws is None:
        diag.debug("[Comcon] ws_send called but ws_instance is None (type=%s)",
                     payload.get("type", "?"))
        return False
    # WS-SEND-STORM: never write to a socket that is not OPEN. websocket-client
    # keeps the live socket on WebSocketApp.sock and flips sock.connected False
    # once it is closing/closed; a send() on it raises
    # WebSocketConnectionClosedException. A completion image-burst can fire many
    # HTTP_RESPONSE sends at once onto a socket the backend just dropped, which
    # would otherwise log one warning PER call (the observed 19x storm). Short-
    # circuit here so the caller (the HTTP-tunnel proxy) can requeue instead.
    sock = getattr(ws, "sock", None)
    if sock is None or not getattr(sock, "connected", False):
        return False
    data = json.dumps(payload)
    try:
        # Hold ws_send_lock ACROSS the write so frame bytes from
        # concurrent senders never interleave on the wire. Head-of-line
        # tradeoff: a large HTTP-tunnel frame briefly delays a following PONG.
        # That is acceptable; stream corruption drops the whole control
        # connection, a keepalive delay does not.
        with ws_send_lock:
            ws.send(data)
        return True
    except Exception as exc:
        diag.warning("[Comcon] ws_send error (type=%s): %s",
                       payload.get("type", "?"), exc)
        # A send that failed may have left half a frame on the wire: the next one would
        # land inside it. Drop the socket; the loop connects again.
        _drop_socket(ws)
        return False


def _drop_socket(ws) -> None:
    raw = getattr(getattr(ws, "sock", None), "sock", None)
    if raw is None:
        return
    try:
        raw.shutdown(socket.SHUT_RDWR)
    except OSError as exc:
        diag.debug("[Comcon] socket already gone: %s", exc)


# How long close_ws may wait for a sender that is in the middle of a frame, and for its own close frame.
_CLOSE_WAIT_S = 1.0


def close_ws(ws) -> None:
    """End the control connection from a thread that is not its reader.

    ``ws.close()`` reads the socket and closes its descriptor here, while the reader sleeps
    on that descriptor. The reader is then not woken and sleeps out its 10 s, and the next
    connection waits for it. So: say goodbye (close code 1000), shut the socket down, which wakes the
    reader, and leave the closing to the reader. Sends and the shutdown take the socket's own
    lock (connection/tls_lock.py); nothing is read here.
    """
    core = getattr(ws, "sock", None)
    raw = getattr(core, "sock", None)
    if raw is None or not getattr(core, "connected", False):
        ws.close()  # still connecting, or already gone: this only marks it closed
        return
    ws.keep_running = False
    try:
        # A sender stuck on a dead peer holds the frame lock: do not wait behind it for good.
        if core.lock.acquire(timeout=_CLOSE_WAIT_S):
            core.lock.release()
            raw.settimeout(_CLOSE_WAIT_S)
            core.send(struct.pack("!H", 1000), opcode=0x8)
    except Exception as exc:
        diag.debug("[Comcon] close frame not sent: %s", exc)
    finally:
        _drop_socket(ws)


def enqueue_pending_http_response(payload: dict) -> None:
    """Buffer an HTTP_RESPONSE tunnel payload that could not be sent because the
    control WS was down, so it can be re-sent after reconnect (WS-SEND-STORM).

    Each entry is stamped with a monotonic timestamp so drain can drop payloads
    whose backend tunnel future has already timed out. The deque is bounded
    (maxlen) so a long outage cannot grow the buffer without limit."""
    with pending_http_responses_lock:
        pending_http_responses.append((time.monotonic(), payload))


def drain_pending_http_responses(max_age_s: float):
    """Atomically remove and return the buffered HTTP_RESPONSE payloads.

    Returns (fresh, stale_count): `fresh` is the list of payloads younger than
    max_age_s (still inside the backend tunnel future's window, worth resending),
    `stale_count` is how many were dropped as too old. The caller re-sends the
    fresh ones on the reconnected socket."""
    now = time.monotonic()
    with pending_http_responses_lock:
        items = list(pending_http_responses)
        pending_http_responses.clear()
    fresh = [payload for (ts, payload) in items if (now - ts) <= max_age_s]
    stale = len(items) - len(fresh)
    return fresh, stale


def is_connected() -> bool:
    return connected


def is_accepted() -> bool:
    """The server took this computer on the open socket. An open socket alone is not acceptance."""
    return connected and accepted_generation == ws_generation


def note_uncaught_exception(exc_type) -> bool:
    """Classify an uncaught top-of-stack exception for the GAP 4 crash gate.

    Called by the chained sys.excepthook in __init__.py. Sets
    fatal_exception_seen so the atexit intent writer skips (a genuine crash must
    NOT be misread as a graceful stop), EXCEPT for KeyboardInterrupt: Ctrl+C is
    an intentional stop and reaches sys.excepthook, so marking it fatal would
    make the supervisor relaunch after a deliberate interrupt. SystemExit never reaches sys.excepthook, so
    sys.exit stays intentional without needing a carve-out here.

    Returns True when the exception was marked fatal, False when it was treated
    as intentional. Extracted to module scope so it is unit-testable.
    """
    global fatal_exception_seen
    if exc_type is not None and issubclass(exc_type, KeyboardInterrupt):
        return False
    fatal_exception_seen = True
    return True
