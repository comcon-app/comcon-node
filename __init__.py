# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""
Comcon Custom Node for ComfyUI
================================
Installs as a ComfyUI custom node. Establishes a persistent WebSocket connection
to the Comcon server, enabling live bidirectional workflow sync and HTTP tunneling.

The HTTP tunnel allows the Comcon web UI to display the real ComfyUI interface
(with all custom nodes, rgthree, etc.) through a secure reverse proxy.

Security:
  - All traffic over WSS (TLS) to the Comcon server
  - HMAC-SHA256 message signing using the account token
  - Path allowlist enforced BOTH on server and client side
  - Reconnects automatically with exponential backoff

Package layout:
  core/           - state, config, backends, stats, utils
  storage/        - projects, jobs, identity, log_local
  connection/     - websocket, messages, polling, handshake
  jobs/           - metadata, fetch, pipeline
  api/            - routes
  tunnel.py       - HTTP/WS tunnel for ComfyUI
  telemetry.py    - Telemetry collection and transmission
  result_sync.py  - Background retry queue for un-delivered job results
  shared.py / db.py / transport.py / executor.py / api_routes.py
                  - re-export shims (backward compat)

Map of this file (numbered section banners, in order):
  1. Imports, early logging setup, and the WebSocket "go" gate
  2. Local-DB singleton on core.state
  3. Local HTTP routes on ComfyUI's aiohttp app
  4. Background threads: supervisor spawn and decision helpers, duplicate and
     secondary-instance checks, take-over with the ownership lease, the
     one-bootstrap-per-process guard, WebSocket and result-sync threads,
     console handling, startup progress display
  5. The ComfyUI node class
  6. ComfyUI registration (NODE_CLASS_MAPPINGS)
"""

# ---------------------------------------------------------------------------
# 1. Imports — direct paths into the new package layout
# ---------------------------------------------------------------------------

import time as _load_time

# Measure our own import so a slow ComfyUI start can be attributed honestly
# (see _log_load_timing at the end).
_COMCON_LOAD_T0 = _load_time.perf_counter()

import threading

# FIRST, before any module logs. Puts every
# comcon logger (incl. this package's real __name__, which ComfyUI derives from
# the custom_nodes path) behind propagate=False + <data_dir>/logs/comcon-node.log;
# only core.console.user() reaches ComfyUI's console.
from .core import console as _console
_console.configure_logging(__name__)

from .core import state as _state
from .core.state import COMCON_VERSION, diag, is_connected
from .core.config import CONFIG_PATH, is_placeholder_token, load_config as _load_config
from .core.backends import WS_BACKEND
from .connection.tunnel import is_path_allowed as _is_path_allowed  # noqa: F401  (re-export)
from .connection import tunnel       # noqa: F401  (re-export for callers of comcon_node.tunnel)
from .core import telemetry    # noqa: F401  (re-export for callers of comcon_node.telemetry)
from .api import register_routes as _register_routes
from .connection import run_ws_loop_forever as _ws_loop

# No connection until the take-over + duplicate verdict. A launch that will be
# refused or fail would otherwise register as the worker for its whole wait,
# requeue the job rendering on the owner and supersede the owner's connection.
_COMCON_WS_GO = threading.Event()
_WS_VERDICT_WAIT_S = 150.0  # above the take-over's own bounds: 30 s refusal + 30 s stop


def _ws_loop_after_verdict():
    if not _COMCON_WS_GO.wait(_WS_VERDICT_WAIT_S):
        diag.warning("[Comcon] No take-over verdict after %ds; connecting anyway", _WS_VERDICT_WAIT_S)
    _ws_loop()

# Watch this process's log for Windows Application
# Control blocks of custom-node DLLs (reported on WORKER_HELLO). Cheap regex on
# WARNING+ records only; never breaks startup.
try:
    from .core import app_control_report as _app_control_report
    _app_control_report.install_log_hook()
except Exception as _acr_exc:  # pragma: no cover - defensive
    diag.warning("[Comcon] app-control log hook not installed: %s", _acr_exc)

# A SAC-blocked DLL loaded by a custom node AFTER us
# (or by a ComfyUI-Manager restart, which inherits this process's error mode)
# fails its import instead of parking ComfyUI in a modal "Bad Image" dialog.
# The ONE implementation is app_control.suppress_hard_error_dialogs; no-op off
# Windows.
try:
    from .runtime import app_control as _app_control_mod
    _app_control_mod.suppress_hard_error_dialogs()
except Exception as _sem_exc:  # pragma: no cover - defensive
    diag.warning("[Comcon] hard-error mode not set: %s", _sem_exc)

# Install self-checks (version parity, long data dir) -> diag log only;
# a torn update is also flagged in WORKER_HELLO (partial_update).
try:
    from .core import install_health as _install_health
    _install_health.run_startup_checks(_state)
except Exception as _ih_exc:  # pragma: no cover - defensive
    diag.warning("[Comcon] install self-check skipped: %s", _ih_exc)

# Backwards-compat aliases that older tests / external callers may still touch.
_CONFIG_PATH = CONFIG_PATH

# ---------------------------------------------------------------------------
# 2. Bootstrap the local-DB singleton on core.state
# ---------------------------------------------------------------------------
# state.local_db is the unified facade for SQLite-backed local storage.
# Consumers (api/routes.py, connection/handshake.py, core/telemetry.py)
# read it as `state.local_db` rather than importing storage directly,
# so the assignment must happen exactly once here at package load.

try:
    from . import storage as _db_module
    _state.local_db = _db_module
    local_db = _db_module
except ImportError:
    local_db = None

# ---------------------------------------------------------------------------
# 3. Register local HTTP endpoints on ComfyUI's aiohttp app
# ---------------------------------------------------------------------------

try:
    _register_routes()
except Exception as _route_exc:
    diag.warning("[Comcon] Could not register aiohttp routes: %s", _route_exc)

# No duplicate ComfyUI on a port: that is held by the ownership lease
# (ownership.py), not by a port re-check before server.start().

# ---------------------------------------------------------------------------
# 4. Start background threads (WebSocket, result-sync) + initialise local DB
# ---------------------------------------------------------------------------

# Double-load guard: ComfyUI loads every directory in custom_nodes/
# that has an __init__.py (unless it ends in .disabled). A stale backup such as
# comcon-node.bak.YYYYMMDD would therefore run this file a second time — two WS
# threads, two DB inits, two sync queues.  See _claim_bootstrap() below for how
# the guard tells that apart from a ComfyUI-Manager restart.
import os as _os
import sys as _sys_mod_own   # _ownership_module(): the one lease instance per process


def _supervisor_spawn_decision(sv_pid_path: str, launch_context, env) -> "tuple[bool, str]":
    """Should this node start the auto-restart supervisor? (spawn, reason).

    First: DO NOT MANAGE what something else manages -- "do not spawn", not
    "spawn it inert": a process that exists can be triggered by a future code
    path or a stale IPC message; one that was never started cannot.
    COMCON_NO_SUPERVISOR is the DETERMINISTIC opt-out (detection of a managed
    launch is best-effort by construction).

    Then the supervisor's OWN ownership verdict (supervisor.supervisor_running:
    lock + start-time identity + pre-boot staleness). A bare pid-alive check is
    not enough: _supervisor_pid_alive treats ERROR_ACCESS_DENIED as alive, and
    after a power cut a stale file's pid can belong to an unrelated SYSTEM
    process, so no supervisor would ever be spawned again (remote Stop would
    fail). If the verdict cannot be computed we SPAWN: the
    supervisor's _acquire_pid_file is the exclusion authority, so a duplicate
    exits on its own, while a missing supervisor stays missing.
    """
    flag = str((env or {}).get("COMCON_NO_SUPERVISOR", "")).strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return False, "env_opt_out: COMCON_NO_SUPERVISOR set, ComfyUI process management left to you"
    try:
        from .core.launch_env import is_managed_context as _is_managed_ctx
        if _is_managed_ctx(launch_context):
            return False, (
                "managed_context: launch_context=%s, ComfyUI is managed by another "
                "process manager; jobs/tunnel/gallery stay on, crash auto-restart "
                "and remote Stop are deferred to that manager" % launch_context)
    except Exception:
        diag.exception("[Comcon] managed-context check failed; continuing")
    try:
        from .runtime import supervisor as _sv_mod
        running, why = _sv_mod.supervisor_running(sv_pid_path)
    except Exception:
        diag.exception("[Comcon] supervisor ownership verdict failed; spawning "
                         "(the supervisor arbitrates duplicates itself)")
        return True, "verdict_unavailable"
    if running:
        return False, "supervisor_running: " + why
    return True, "no_live_supervisor: " + why


def _supervisor_pid_alive(pid: int) -> bool:
    """Cross-platform liveness probe for the supervisor PID file.

    On Windows, os.kill(pid, 0) is NOT a liveness check: signal 0 ==
    CTRL_C_EVENT, so it calls GenerateConsoleCtrlEvent instead of probing.
    We therefore never use os.kill on nt -- we use ctypes OpenProcess +
    GetExitCodeProcess (alive iff STILL_ACTIVE == 259). On POSIX we use
    os.kill(pid, 0) with ESRCH=dead / EPERM=alive semantics.

    Mirrors the supervisor's own probe. An OpenProcess NULL return does NOT prove death. ERROR_INVALID_PARAMETER (87)
    is the only code that means the pid is gone; ERROR_ACCESS_DENIED (5) proves it
    EXISTS (kernel found it, refused us a handle) -> ALIVE; any other errno is
    inconclusive and fails SAFE to ALIVE. A failing GetExitCodeProcess on a valid
    handle likewise fails safe to ALIVE -- never reap a process we
    merely failed to inspect.
    """
    if _os.name == "nt":
        import ctypes
        from ctypes import wintypes
        _STILL_ACTIVE = 259
        _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        _ERROR_ACCESS_DENIED = 5       # exists but not openable by us -> ALIVE
        _ERROR_INVALID_PARAMETER = 87  # no such pid -> genuinely gone
        # use_last_error=True so GetLastError() reflects OpenProcess, letting us
        # disambiguate the NULL handle instead of treating every NULL as dead.
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (
            wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
        )
        handle = kernel32.OpenProcess(
            _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
        )
        if not handle:
            err = ctypes.get_last_error()
            if err == _ERROR_INVALID_PARAMETER:
                return False  # no such pid -> genuinely gone
            return True       # ACCESS_DENIED (exists) or unknown -> fail-safe ALIVE
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return True   # inconclusive on a valid handle -> fail-safe ALIVE
            return exit_code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        _os.kill(int(pid), 0)
    except ProcessLookupError:
        return False  # ESRCH: no such process
    except PermissionError:
        return True   # EPERM: exists, owned by another user
    except OSError:
        return False
    return True


def _comcon_comfy_port() -> int:
    """The ComfyUI listen port for THIS process (parse --port from argv, default
    8188). Mirrors supervisor._parse_port; duplicated (not imported) because
    supervisor.py is a standalone stdlib-only script. Never raises.

    Imports sys ITSELF: the module-level `_sys` exists only after the supervisor
    block runs, so a call before it (the secondary-instance check before the WS
    thread starts) would hit a NameError, fall into the except and answer the
    default 8188 -- a second ComfyUI on 8189 would then look like the primary's
    port and connect anyway."""
    import sys as _argv_sys
    try:
        argv = list(_argv_sys.argv or [])
        for i, tok in enumerate(argv):
            if tok == "--port" and i + 1 < len(argv):
                try:
                    return int(argv[i + 1])
                except (TypeError, ValueError):
                    return 8188
            if isinstance(tok, str) and tok.startswith("--port="):
                try:
                    return int(tok.split("=", 1)[1])
                except (TypeError, ValueError):
                    return 8188
    except Exception:
        pass
    return 8188


def _comcon_port_bound(port: int) -> bool:
    """True iff something is already LISTENING on 127.0.0.1:<port> (a real, live
    ComfyUI server). connect_ex==0 means a listener accepted -- the definitive
    proof of a duplicate, stronger than a pid-liveness check alone. Fails SAFE to
    False (do not treat as a duplicate) on any error, so this can never wrongly
    kill a legitimate sole instance."""
    import socket as _socket
    try:
        s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        s.settimeout(1.0)
        try:
            return s.connect_ex(("127.0.0.1", int(port))) == 0
        finally:
            s.close()
    except Exception:
        return False


def _record_is_other_port(existing_sv, my_port) -> bool:
    """True iff the supervisor record names a ComfyUI on a
    DIFFERENT port than this process (a second GPU on --port 8189 is a separate
    ComfyUI, not a duplicate launch). A legacy record with no ``comfy_port``
    returns False (the time/port guard decides)."""
    if not isinstance(existing_sv, dict):
        return False
    rec = existing_sv.get("comfy_port")
    if not isinstance(rec, int) or isinstance(rec, bool):
        return False
    try:
        return int(my_port) != rec
    except (TypeError, ValueError):
        return False


def _ws_mod_ref():
    from .connection import websocket as _w
    return _w


def _secondary_instance_now(data_dir, my_pid, my_port) -> bool:
    """Decided BEFORE the WS thread starts. Another live ComfyUI on
    a different port already owns this machine's Comcon connection, so this one
    runs WITHOUT connecting (two connections with one worker token would fight
    over the worker). Fails safe to False on any error (= not secondary)."""
    try:
        from .core.supervisor_link import read_supervisor_json as _read_sv
        rec = _read_sv(data_dir)
        if not isinstance(rec, dict) or not _record_is_other_port(rec, my_port):
            return False
        pid = rec.get("comfyui_pid")
        return bool(pid) and pid != my_pid and _supervisor_pid_alive(pid)
    except Exception as exc:
        diag.debug("[Comcon] secondary-instance check skipped: %s", exc)
        return False


def _comcon_has_terminal(sink):
    if sink == "inherited":
        return True
    try:
        import sys as _tty_sys
        return bool(_tty_sys.stdin and _tty_sys.stdin.isatty())
    except Exception:
        return False


def _ownership_module():
    """THE owner of "a ComfyUI is starting or running here" (comcon-node/runtime/ownership.py,
    the lease): the instance prestartup_script.py loaded (it holds this
    process's lease), else loaded now under the same key. None if it cannot load."""
    try:
        _p = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "runtime", "ownership.py")
        _m = _sys_mod_own.modules.get("_comcon_ownership")
        if _m is None:
            import importlib.util as _ilu_own
            _spec = _ilu_own.spec_from_file_location("_comcon_ownership", _p)
            _m = _ilu_own.module_from_spec(_spec)
            _sys_mod_own.modules["_comcon_ownership"] = _m
            try:
                _spec.loader.exec_module(_m)
            except Exception:
                _sys_mod_own.modules.pop("_comcon_ownership", None)
                raise
        return _m
    except Exception:
        diag.exception("[Comcon] ownership module unavailable")
        return None


def _repeat_takeover_line_when_serving(owner_pid, port, state, deadline_s=900.0):
    """The take-over line prints at import and the rest of the boot scrolls it
    away: say it again, same words, when this ComfyUI starts serving."""
    def _go():
        end = _time.monotonic() + deadline_s
        while _time.monotonic() < end:
            if _comcon_port_bound(port):
                _console.user("LAUNCHER_TAKEOVER_START", pid=owner_pid, state=state)
                return
            _time.sleep(1.0)
    threading.Thread(target=_go, daemon=True, name="comcon-takeover-line").start()


# ---------------------------------------------------------------------------
# Progress display: the supervisor writes staged status lines to
# comcon_supervisor_progress.json each poll cycle while it waits for a
# relaunched ComfyUI to come back up (supervisor.py:_write_progress_status),
# so the operator is not left in silence for minutes.
#
# The helpers below surface each NEW message to the operator's log stream. Kept
# module-level (pure + testable): the daemon thread in the bootstrap block just
# wraps `_run_progress_display_loop` with default injections.
#
# This consumes the existing writer (supervisor.py:_write_progress_status)
# and the existing reader (core.supervisor_link.read_supervisor_progress); it
# introduces no new master.
# ---------------------------------------------------------------------------


def _emit_startup_progress_if_new(data_dir, last_seen, reader=None):
    """Read the supervisor progress file; log a NEW message; return current msg.

    Returns the newly-observed message (or last_seen unchanged when nothing new
    or the file is absent/malformed). Pure enough to unit-test without threads.

    reader is injected for tests (default: core.supervisor_link.read_supervisor_progress).
    A read failure is logged at debug (never silent) and last_seen is
    preserved so the operator log is not spammed by transient FS errors.
    """
    if reader is None:
        try:
            from .core.supervisor_link import read_supervisor_progress as _r
        except Exception as _imp_exc:
            diag.debug("[Comcon] progress-display reader import failed: %s", _imp_exc)
            return last_seen
        reader = _r
    try:
        rec = reader(data_dir)
    except Exception as _read_exc:
        diag.debug("[Comcon] progress-display read failed: %s", _read_exc)
        return last_seen
    if not rec:
        return last_seen
    msg = rec.get("message") if isinstance(rec, dict) else None
    if isinstance(msg, str) and msg and msg != last_seen:
        diag.info("[Comcon] Startup: %s", msg)
        return msg
    return last_seen


def _run_progress_display_loop(data_dir, timeout_s=300.0, poll_s=5.0,
                               stop_event=None, reader=None, sleeper=None):
    """Poll the supervisor-progress file for ~5 min after bootstrap.

    Terminates on: (a) elapsed wall-time reaches timeout_s, OR (b) stop_event
    is set (test hook). Runs as a daemon thread so process exit reaps it.

    timeout_s bounds the cost: the post-crash restart window is ~2-3 min per
    supervisor.py:_build_staged_status_message, so 5 min covers the worst case
    with margin; after that the supervisor's own log stream is the surface.

    sleeper is injected for tests (default time.sleep) so a test can iterate
    the loop deterministically without wall-clock waiting.
    """
    import time as _time
    if sleeper is None:
        sleeper = _time.sleep
    deadline = _time.time() + float(timeout_s)
    last_seen = None
    while _time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            return
        last_seen = _emit_startup_progress_if_new(data_dir, last_seen, reader=reader)
        sleeper(poll_s)


# The duplicate-load guard lives in THIS interpreter's sys.modules, never in
# os.environ: ComfyUI-Manager's Restart (GET /manager/reboot, and
# its prestartup dependency-install restart) is os.execv(sys.executable, argv):
# a FRESH interpreter that inherits the old process's environment (same pid on
# POSIX; on Windows the CRT's _execv spawns the replacement with the same
# environment). An env-var flag would make the restarted ComfyUI see the flag
# its own previous life had set, log "Duplicate custom-node load detected" and
# never start the WS thread: the worker would stay offline until ComfyUI was
# closed and started again. sys.modules is shared by every custom node loaded into one interpreter
# (so a second comcon-node directory still sees the first one's claim) and is
# gone after an exec (so a restart starts clean). No env var, no pid file.
_COMCON_BOOTSTRAP_SENTINEL = "_comcon_node_bootstrap_owner"
_LEGACY_ENV_GUARD = "_COMCON_WS_STARTED"

def _claim_bootstrap(owner_dir, modules=None):
    """Claim this interpreter's one comcon-node bootstrap for owner_dir.

    Returns (claimed, owner_dir_of_the_claim). claimed is False when another
    comcon-node directory already claimed it in this interpreter (a real
    duplicate load). dict.setdefault keeps check-and-set a single step.
    """
    import sys as _s
    import types as _types
    import importlib.machinery as _im
    modules = _s.modules if modules is None else modules
    mine = _types.ModuleType(_COMCON_BOOTSTRAP_SENTINEL, "comcon-node bootstrap claim")
    # A real-looking module: sys.modules walkers (inspect, pkgutil, debuggers,
    # other custom nodes' "find my file" scans) read __file__ / __spec__.
    mine.__file__ = _os.path.join(owner_dir, "__init__.py")
    mine.__spec__ = _im.ModuleSpec(_COMCON_BOOTSTRAP_SENTINEL, None, origin=mine.__file__)
    mine.owner_dir = owner_dir
    current = modules.setdefault(_COMCON_BOOTSTRAP_SENTINEL, mine)
    return current is mine, getattr(current, "owner_dir", None)


def _install_exec_handoff_hook(record, os_module=None):
    """Windows: mark an in-place exec restart as a HAND-OFF.

    On Windows os.execv is the CRT's _execv: it SPAWNS the replacement ComfyUI
    and the old pid exits with no atexit, no signal and no stop intent -- to the
    supervisor that is indistinguishable from a crash, so it would relaunch a
    second ComfyUI while the exec'd one is still starting. Wrapping os.execv /
    os.execve lets this process record a "handoff" intent (pid-bound, TTL'd,
    written by record()) the instant before it hands over; the supervisor then
    waits for the successor instead of relaunching. Idempotent; record() errors
    never block the exec. Installed on Windows only (on POSIX the pid survives
    the exec, so the supervisor never sees an exit and a pid-bound hand-off
    intent could later excuse a real crash of the same pid).
    """
    os_module = _os if os_module is None else os_module
    for _name in ("execv", "execve"):
        _orig = getattr(os_module, _name, None)
        if _orig is None or getattr(_orig, "_comcon_handoff", False):
            continue

        def _wrapped(*args, _orig=_orig, **kwargs):
            try:
                record()
            except Exception:
                pass
            return _orig(*args, **kwargs)

        _wrapped._comcon_handoff = True
        _wrapped.__wrapped__ = _orig
        setattr(os_module, _name, _wrapped)


# Drop the legacy env-var guard if an older node left it in this environment, so
# it never reaches a child process. It is not read anywhere.
_os.environ.pop(_LEGACY_ENV_GUARD, None)
_bootstrap_claimed, _bootstrap_owner = _claim_bootstrap(_os.path.dirname(_os.path.realpath(__file__)))
# The node starts (ownership claim, supervisor
# record + spawn, log copy, WS connect) ONLY inside a real ComfyUI; a bare import by
# pytest or any other process starts nothing (core/comfy_host.py).
try:
    from .core import comfy_host as _comfy_host
    from .core.config import get_data_dir as _host_data_dir
    _in_comfyui = _comfy_host.is_comfyui_host(_host_data_dir())
except Exception:
    _in_comfyui = False
if not _in_comfyui:
    # a real ComfyUI must never land here silently
    (diag.warning if "server" in _sys_mod_own.modules else diag.debug)(
        "[Comcon] not inside a ComfyUI server process: the node starts nothing")
elif not _bootstrap_claimed:
    diag.warning(
        "[Comcon] Duplicate custom-node load detected (comcon-node already loaded "
        "from %s) -- skipping background thread startup. Ensure only one "
        "comcon-node directory exists in ComfyUI's custom_nodes/ (rename any "
        "backup to *.disabled).", _bootstrap_owner,
    )
else:

    # The WS thread always starts — the state machine inside ws_loop() handles the
    # DISABLED case (no valid config) by waiting on wake_event, so it consumes no
    # resources until config becomes valid or /comcon/reconnect is called.
    # Supervised -- the loop is restarted if it ever dies.
    # A second ComfyUI on another port (another live instance owns
    # the Comcon connection) stays DISABLED, so two connections never fight.
    from .core.config import get_data_dir as _a5_data_dir
    if _secondary_instance_now(_a5_data_dir(), _os.getpid(), _comcon_comfy_port()):
        from .connection import websocket as _ws_mod
        _ws_mod.SECONDARY_INSTANCE = True
        diag.warning(
            "[Comcon] Another ComfyUI on this machine is already connected to Comcon "
            "(port %s is a second instance): this one runs without a Comcon connection.",
            _comcon_comfy_port(),
        )
    _ws_thread = threading.Thread(target=_ws_loop_after_verdict, daemon=True, name="comcon-ws")
    _ws_thread.start()

    _cfg_check = _load_config()
    _has_valid_config = bool(
        _cfg_check.get("server_url", "")
        and _cfg_check.get("server_url") not in ("https://your-comcon-server.com",)
        and _cfg_check.get("worker_token", "")
        and not is_placeholder_token(_cfg_check.get("worker_token"))
    )
    # A SECONDARY instance never connects (it stays DISABLED), so it
    # must not log "ACTIVE mode" just because the config is valid.
    _is_secondary = getattr(_ws_mod_ref(), "SECONDARY_INSTANCE", False)
    if _has_valid_config and not _is_secondary:
        diag.debug("[Comcon] WebSocket thread started in ACTIVE mode (backend: %s).", WS_BACKEND)
    elif _is_secondary:
        diag.debug("[Comcon] WebSocket thread started as a SECONDARY instance (no Comcon connection).")
    else:
        diag.debug("[Comcon] WebSocket thread started in DISABLED mode (no valid config).")
        _console.user("NOT_SIGNED_IN", once=True)

    # Initialise local project database (projects + local_jobs tables)
    if local_db is not None:
        try:
            local_db.init_db()
            diag.debug("[Comcon] Local project database initialised.")
            # Clean up old synced job records (> 7 days)
            try:
                cleaned = local_db.cleanup_old_jobs(days=7)
                if cleaned:
                    diag.debug("[Comcon] Cleaned up %d old synced job records.", cleaned)
            except Exception as exc:
                diag.debug("[Comcon] Startup cleanup of old synced job records failed: %s", exc)
            # Report un-synced jobs from previous sessions
            try:
                unsynced = local_db.get_unsynced_jobs(limit=100)
                if unsynced:
                    diag.debug("[Comcon] Found %d un-synced job(s) from previous session -- sync queue will retry.", len(unsynced))
            except Exception as exc:
                diag.debug("[Comcon] Startup unsynced jobs check failed: %s", exc)
        except Exception as _db_exc:
            diag.error("[Comcon] Failed to initialise local DB: %s", _db_exc)
    else:
        diag.warning("[Comcon] Local DB module not available; project storage disabled.")

    # Start result sync queue — retries un-delivered job results in background
    try:
        cfg = _load_config()
        _worker_token = cfg.get("worker_token", "")
        if not is_placeholder_token(_worker_token):
            from .jobs.sync import start_sync_queue
            start_sync_queue(_worker_token)
            diag.debug("[Comcon] Result sync queue started.")
        else:
            diag.debug("[Comcon] No worker token configured -- result sync queue not started.")
    except Exception as _sync_exc:
        diag.warning("[Comcon] Failed to start result sync queue: %s", _sync_exc)

    # ---------------------------------------------------------------------------
    # Supervisor bootstrap.
    # Must NEVER break ComfyUI startup - entire block wrapped in try/except.
    # Order: (1) write JSON, (2) register sentinel hooks, (3) spawn.
    # ---------------------------------------------------------------------------
    try:
        import atexit as _atexit
        import signal as _signal
        import subprocess as _subprocess
        import sys as _sys
        import time as _time
        import uuid as _uuid

        from .core.config import get_data_dir as _get_data_dir
        from .core.supervisor_link import (
            write_supervisor_json as _write_supervisor_json,
            get_supervisor_json_path as _get_supervisor_json_path,
            read_supervisor_json as _read_supervisor_json,
            write_intent as _write_intent,
            read_and_clear_halted as _read_and_clear_halted,
            write_desired_state as _write_desired_state,
            console_event_is_user_stop as _console_event_is_user_stop,
        )

        _data_dir_sv = _get_data_dir()
        _sv_json_path = _get_supervisor_json_path(_data_dir_sv)
        _sv_pid_path = _os.path.join(_data_dir_sv, "comcon_supervisor.pid")
        _sv_script = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "runtime", "supervisor.py")

        # Surface a prior supervisor halt: if the last supervisor gave up
        # after repeated failed relaunches it wrote comcon_supervisor_halted.json
        # and exited silently. This fresh manual start is the moment to tell the
        # operator WHY auto-restart had stopped, then clear the record so the new
        # supervisor spawned below starts from a clean slate.
        try:
            _halted = _read_and_clear_halted(_data_dir_sv)
            if _halted:
                diag.warning(
                    "[Comcon] Auto-restart had HALTED: %s (attempts=%s, at %s). "
                    "Starting fresh; the halt record has been cleared.",
                    _halted.get("reason", "unknown"),
                    _halted.get("attempts", "?"),
                    _halted.get("timestamp", "?"),
                )
        except Exception as _halted_exc:
            diag.debug("[Comcon] halted-state surface skipped: %s", _halted_exc)

        # Detect WHO manages this ComfyUI process. The verdict is computed by
        # the pure, table-tested core.launch_env.detect_launch_context; ONE
        # launch_context value is the single fact both this module and
        # supervisor.py read.
        # The parent's name is read in-process (Toolhelp32 on Windows, /proc on
        # Linux), never by a subprocess such as `wmic`: that would be slow inside
        # ComfyUI's custom-node import while WMI is still starting after a reboot,
        # and wmic is absent on current Windows 11.
        _ppid_exe = ""
        try:
            from .core.proc_info import parent_process_name as _ppname
            _ppid_exe = _ppname()
        except Exception:
            # Probe failure is NOT evidence of anything -- fall through with an
            # empty parent name and let the other signals decide (Rule 6: it is
            # logged, never silently swallowed as a verdict).
            diag.debug("[Comcon] parent-process probe unavailable", exc_info=True)
        try:
            from .core.launch_env import (
                detect_launch_context as _detect_ctx,
            )
            _launch_context = _detect_ctx(
                _sys.argv, _sys.executable, _ppid_exe, _os.getcwd(), _sys.platform,
            )
        except Exception:
            # Detection must never break startup. Falling back to "bare_python"
            # is the neutral default.
            diag.debug("[Comcon] launch-context detection failed", exc_info=True)
            _launch_context = "bare_python"

        # Build env_snapshot - full os.environ minus secrets
        _secret_keys = set()
        _secret_substrings = ("token", "secret", "password", "api_key", "auth")
        for _k in _os.environ:
            _kl = _k.lower()
            # COMCON_ALLOW_INSECURE_SERVER (a dev opt-in) must survive a relaunch.
            if (_kl.startswith("comcon_") and _kl != "comcon_allow_insecure_server") \
                    or any(s in _kl for s in _secret_substrings):
                _secret_keys.add(_k)
        _env_snapshot = {k: v for k, v in _os.environ.items() if k not in _secret_keys}
        # never persist ComfyUI's own allocator
        # entry (it re-adds one on every start; persisting it grew the value
        # by one copy per supervisor relaunch).
        from .runtime import launch_env as _launch_env
        _launch_env.strip_comfy_alloc_entry(_env_snapshot)

        # Load auto_restart_on_crash from config (default True)
        _sv_cfg = _load_config()
        _auto_restart = bool(_sv_cfg.get("auto_restart_on_crash", True))

        # (1) Write comcon_supervisor.json BEFORE spawning (bootstrap race).
        # Stamp a per-launch identity so the supervisor can bind an intent to
        # the exact launch that exited and can validate adoption (a genuine
        # child's start time precedes launched_at).
        # The cmdline sanitizer is imported defensively: a failure here must
        # degrade to "capture the cmdline unchanged", never to a startup crash.
        try:
            from .core.launch_env import sanitize_relaunch_cmdline as _sanitize_relaunch_cmdline
        except Exception:  # pragma: no cover - defensive
            def _sanitize_relaunch_cmdline(_c):  # type: ignore[misc]
                return _c

        # ── InheritedOutputSink: capture (core/output_sink.py) ──────────────
        # Decide ONCE, here, whether a real output surface exists. The
        # supervisor's BIRTH flags below follow from this, and so does what the
        # relaunch renders into; deciding them independently would let a detached
        # supervisor manufacture a new console window per crash.
        #
        # Windows keys on GetConsoleWindow() != NULL, the one signal that proves
        # a console WINDOW exists (a pythonw process can hold a plausible handle
        # and show nothing). POSIX keys on isatty. Any probe failure degrades to
        # HEADLESS -- the floor, never a false "we have a surface".
        try:
            from .core.output_sink import (
                SINK_HEADLESS as _SINK_HEADLESS,
                birth_plan as _sink_birth_plan,
                detect_surface as _sink_detect_surface,
            )
            _has_console_window = False
            if _os.name == "nt":
                try:
                    import ctypes as _ctypes_sink
                    _has_console_window = bool(
                        _ctypes_sink.windll.kernel32.GetConsoleWindow()
                    )
                except Exception:
                    _has_console_window = False
            _output_sink = _sink_detect_surface(
                _os.name,
                _has_console_window,
                bool(getattr(_sys.stdout, "isatty", lambda: False)()),
                bool(getattr(_sys.stderr, "isatty", lambda: False)()),
            )
        except Exception as _sink_exc:  # pragma: no cover - defensive
            # Never silent. A sink-probe failure must not break startup,
            # and must not silently claim a surface we cannot prove exists.
            diag.warning(
                "[Comcon] output-sink probe failed (%s) - falling back to headless",
                _sink_exc,
            )
            _SINK_HEADLESS = "headless"
            _output_sink = _SINK_HEADLESS
            _sink_birth_plan = None

        try:
            from .core.proc_info import (linux_boot_id as _pi_boot_id,
                                         linux_start_ticks as _pi_start_ticks)
        except Exception:  # pragma: no cover - defensive
            _pi_boot_id = lambda: None  # noqa: E731
            _pi_start_ticks = lambda _p: None  # noqa: E731
        _launch_id = _uuid.uuid4().hex
        _state.launch_id = _launch_id
        _sv_data = {
            "comfyui_pid": _os.getpid(),
            "python_exe": _sys.executable,
            # Auto-launch is suppressed HERE, at capture, so the durable record
            # every consumer reads (supervisor + boot-recovery guard) already
            # carries it. supervisor.py re-applies it on read for records written
            # by an OLDER node (two sites on purpose).
            "cmdline": _sanitize_relaunch_cmdline([_sys.executable] + _sys.argv),
            # `-s` never appears in sys.argv (it is an INTERPRETER
            # flag), so the supervisor cannot recover it from the cmdline. Both
            # the Windows portable launcher and the successor Desktop launch
            # spec pass it. Capture it here or it is lost on every relaunch.
            "interpreter_flags": (["-s"] if _sys.flags.no_user_site else []),
            "cwd": _os.getcwd(),
            "env_snapshot": _env_snapshot,
            "auto_restart_on_crash": _auto_restart,
            "launch_context": _launch_context,
            # InheritedOutputSink: the supervisor reads this to decide what the
            # RELAUNCH renders into. Recorded durably because the supervisor is a
            # separate process that cannot re-probe ComfyUI's surface once
            # ComfyUI has exited -- which is precisely when it needs to know.
            "output_sink": _output_sink,
            "launch_id": _launch_id,
            # A person can see this launch (a pipe through tee still has a
            # terminal on stdin). False = nobody can: the new supervisor opens the viewer.
            "launch_has_terminal": _comcon_has_terminal(_output_sink),
            "launched_at": _time.time(),
            # The port tells a second ComfyUI (another GPU) from a duplicate
            # launch of this one.
            "comfy_port": _comcon_comfy_port(),
            # Linux: exact, clock-step-proof identity for pid-reuse checks
            # (proc_info.record_pid_identity); None elsewhere.
            "boot_id": _pi_boot_id(),
            "start_ticks": _pi_start_ticks(_os.getpid()),
            "version": 1,
        }
        # THE owner decision, ownership.py (the lease). prestartup_script.py
        # normally won it already, before torch: ensure() is then a no-op.
        # Otherwise the same claim() decides now (take-over / duplicate exit
        # happen inside it; os._exit is patched under test). The lease holder IS
        # the owner.
        _own = _ownership_module()
        _own_verdict = "unavailable"
        if _own is not None:
            try:
                _own_verdict = _own.ensure(port=_comcon_comfy_port(), context=_launch_context,
                                           data_dir=_data_dir_sv)
            except Exception:
                diag.exception("[Comcon] ownership decision failed; booting on")
        diag.debug("[Comcon] ComfyUI ownership: %s (port %s)", _own_verdict, _comcon_comfy_port())
        _took = _own.own_takeover(_data_dir_sv, _comcon_comfy_port()) if _own is not None else None
        if _took:
            # the same words the take-over printed (its real state), once more when
            # this ComfyUI serves: the boot scrolls the first one away
            _repeat_takeover_line_when_serving(
                _took.get("pid"), _comcon_comfy_port(), _took.get("state") or "still starting")
        _existing_sv = _read_supervisor_json(_data_dir_sv)
        # The record is ONE slot per machine: the lease holder writes it, except a
        # ComfyUI on ANOTHER port while the recorded one lives (a second GPU).
        if not (_record_is_other_port(_existing_sv, _comcon_comfy_port())
                and _supervisor_pid_alive(int(_existing_sv.get("comfyui_pid") or 0))):
            # A launch nobody can see copies its
            # own output into comfyui.log, which the supervisor's viewer shows from
            # this offset (core/log_feed.py; the same predicate as _born_invisible).
            if _sv_data.get("output_sink") == "headless" and _sv_data.get("launch_has_terminal") is False:
                try:
                    from .core import log_feed as _log_feed
                    _feed_off = _log_feed.install(_data_dir_sv)
                    if _feed_off is not None:
                        _sv_data["log_feed_offset"] = _feed_off
                except Exception:
                    diag.exception("[Comcon] comfyui.log copy not started")
            _sv_written = _write_supervisor_json(_sv_data, _data_dir_sv)
            diag.debug("[Comcon] Supervisor JSON written=%s: pid=%d launch_context=%s",
                         _sv_written, _os.getpid(), _launch_context)
            # ComfyUI is starting, so the user's desired run-state is now
            # "running". A clean stop later flips this to "stopped" (via
            # write_intent), and an at-boot recovery guard consults it so ONLY a
            # crash/unclean-shutdown box comes back on the next reboot. Best-effort:
            # never break startup.
            # The marker may say "running" ONLY while this
            # process can record its own stop -- the SAME predicate the recorder
            # uses -- so a user stop can never be silently unrecordable.
            try:
                from .core.supervisor_link import stop_recording_enabled as _sre
                if _sre(_data_dir_sv):
                    _write_desired_state("running", "bootstrap", _data_dir_sv)
                else:
                    diag.warning(
                        "[Comcon] Not marking ComfyUI 'running' for boot recovery: the "
                        "supervisor record names another live ComfyUI, so this one "
                        "could not record a stop")
            except Exception as _ds_exc:
                diag.debug("[Comcon] desired-state 'running' write skipped: %s", _ds_exc)
        else:
            # A second GPU's ComfyUI never takes the primary's record (a duplicate on the SAME port
            # cannot get here: it lost the lease inside ownership.claim and exited).
            diag.debug("[Comcon] supervisor record names a live ComfyUI on another port "
                       "(this pid %d); not writing it (PRE-BETA A5)", _os.getpid())

        _COMCON_WS_GO.set()

        # (2) Register graceful-stop intent hooks.
        # SIGTERM is handled by the SINGLE combined handler in
        # connection/__init__.py (two SIGTERM handlers would clobber each
        # other), so this file registers none. Here we register only: the atexit
        # fallback intent writer, a chained excepthook, and -- on Windows, where SIGTERM is a no-op -- Ctrl+Break
        # (SIGBREAK) and console-close (SetConsoleCtrlHandler) writers.
        def _atexit_write_intent():
            # Belt and braces: a USER stop recorded in this
            # process must leave the marker "stopped" even with no supervisor to
            # reconcile it at exit -- asserted first, crash or not.
            try:
                from .core import supervisor_link as _sl_as
                _sl_as.assert_recorded_stop(_data_dir_sv)
            except Exception as _as_exc:
                diag.debug("[Comcon] exit marker assert skipped: %s", _as_exc)
            # Skip on an uncaught Python exception so a crash is NOT
            # misclassified as a graceful stop. SystemExit does not set the flag,
            # so sys.exit(n) stays intentional.
            if getattr(_state, "fatal_exception_seen", False):
                return
            # atexit fires on BOTH a user quit AND an OS shutdown/reboot
            # while running, and cannot tell them apart. So it writes only the
            # intent ("don't relaunch now") and deliberately does NOT record a
            # desired-state user stop (record_user_stop defaults False) -- an
            # OS-reboot-while-running path must leave the marker "running" so the
            # boot guard resumes. Genuine user stops are recorded at the explicit
            # console-close / API seams instead.
            # For the MARKER only (this supersedes the paragraph above): an exit
            # nothing else classified (no signal, no console event, no panel Stop)
            # is ambiguous, and the rule for ambiguity is "never autostart" -- so
            # it is recorded as a user stop UNLESS the OS/session is demonstrably ending. Already
            # classified exits (SIGTERM/SIGINT/console/panel/restart) are left
            # exactly as recorded.
            try:
                from .core import supervisor_link as _sl_ax
                _sl_ax.record_termination("atexit", _data_dir_sv)
            except Exception as _ax_exc:
                diag.debug("[Comcon] atexit intent write skipped: %s", _ax_exc)

        _atexit.register(_atexit_write_intent)

        # Windows: a ComfyUI-Manager Restart (os.execv) starts a
        # successor under a NEW pid; record a "handoff" intent first so the
        # supervisor waits for it instead of relaunching a duplicate.
        if _os.name == "nt":
            _install_exec_handoff_hook(
                lambda: _write_intent("handoff", source="exec_restart",
                                      data_dir=_data_dir_sv)
                # a secondary instance never writes the shared intent
                if not getattr(_ws_mod_ref(), "SECONDARY_INSTANCE", False) else None)

        # Chained excepthook sets the fatal flag so the atexit writer skips.
        _orig_excepthook = _sys.excepthook

        def _comcon_excepthook(_exc_type, _exc_value, _exc_tb):
            # Delegate classification to core.state.note_uncaught_exception so the
            # KeyboardInterrupt carve-out is unit-testable. Ctrl+C reaches
            # sys.excepthook but is an intentional stop: marking it fatal would
            # make atexit skip the graceful-stop intent write, so the supervisor
            # would relaunch after a deliberate interrupt. A genuine crash still sets the flag.
            try:
                _state.note_uncaught_exception(_exc_type)
            except Exception:
                pass
            _orig_excepthook(_exc_type, _exc_value, _exc_tb)

        _sys.excepthook = _comcon_excepthook

        # Windows console-close = intentional stop (no headless resurrection).
        # Isolated so it is a one-line flip to disable. This handler fires for
        # the user's hand-started instance and for a supervisor-relaunched one
        # alike: closing the window is an intentional stop and the supervisor
        # exits without relaunching (supervisor.py _monitor_loop "graceful_stop"
        # exit). A window close is CTRL_CLOSE_EVENT=2 (user stop); an OS-shutdown
        # reboot is CTRL_SHUTDOWN_EVENT=6 and deliberately leaves desired-state
        # "running" so the boot guard resumes next boot.
        if _os.name == "nt":
            # Records the user stop AND exits like Ctrl-C -- see connection.make_ctrl_break_handler.
            from .connection import make_ctrl_break_handler as _mk_break
            _win_break_handler = _mk_break(_data_dir_sv)
            try:
                _signal.signal(_signal.SIGBREAK, _win_break_handler)
            except (OSError, ValueError, AttributeError):
                pass  # SIGBREAK unavailable off the main thread
            try:
                import ctypes as _ctypes
                from ctypes import wintypes as _wintypes
                _HANDLER_ROUTINE = _ctypes.WINFUNCTYPE(_wintypes.BOOL, _wintypes.DWORD)

                def _console_ctrl_handler(_ctrl_type):
                    # CTRL_CLOSE_EVENT=2 (user closes the console) is a genuine
                    # user stop -> record desired-state "stopped".
                    # CTRL_SHUTDOWN_EVENT=6 fires on EVERY clean OS shutdown/reboot
                    # (incl. an automatic Windows-Update reboot) and is NOT a user
                    # stop: still write the intent so the supervisor won't relaunch
                    # during shutdown, but LEAVE desired-state "running" so the boot
                    # guard resumes ComfyUI next boot (only a crash or unclean
                    # shutdown comes back).
                    # 5 = CTRL_LOGOFF_EVENT: a logout is not a user stop either
                    # -- same handling as 6.
                    # A SECONDARY ComfyUI (another
                    # port; the primary owns the supervisor record) must never
                    # write the shared stop intent / desired-state marker.
                    if _ctrl_type in (2, 5, 6) and getattr(_ws_mod_ref(), "SECONDARY_INSTANCE", False):
                        return False
                    if _ctrl_type in (2, 5, 6):
                        _user_stop = _console_event_is_user_stop(_ctrl_type)
                        try:
                            _write_intent(
                                "stop",
                                "console_close" if _user_stop else (
                                    "logout" if _ctrl_type == 5 else "os_shutdown"),
                                _data_dir_sv,
                                record_user_stop=_user_stop,
                            )
                        except Exception as _cc_exc2:
                            diag.debug("[Comcon] console-ctrl intent write skipped: %s", _cc_exc2)
                    return False  # let default processing proceed

                _console_ctrl_ref = _HANDLER_ROUTINE(_console_ctrl_handler)
                # Keep the callback referenced module-globally: ctypes callbacks
                # are garbage-collected otherwise, a classic silent failure.
                globals()["_COMCON_CONSOLE_CTRL_REF"] = _console_ctrl_ref
                _ctypes.windll.kernel32.SetConsoleCtrlHandler(_console_ctrl_ref, True)
            except Exception as _cc_exc:
                diag.debug("[Comcon] SetConsoleCtrlHandler not installed: %s", _cc_exc)

        # (3) Spawn supervisor if not already running (duplicate prevention).
        # One decision function, one log line naming the reason (env opt-out / managed context / the
        # supervisor's own ownership verdict).
        _should_spawn, _spawn_reason = _supervisor_spawn_decision(
            _sv_pid_path, _launch_context, _os.environ)
        diag.debug("[Comcon] supervisor spawn decision: %s (%s)",
                    "spawn" if _should_spawn else "no spawn", _spawn_reason)
        try:
            from .core import state as _st_dec
            _st_dec.SUPERVISOR_SPAWN_DECISION.update(
                {"spawn": _should_spawn, "reason": _spawn_reason})
        except Exception:
            diag.exception("[Comcon] could not record the supervisor spawn decision")

        if _should_spawn and _os.path.isfile(_sv_script):
            # ── InheritedOutputSink: BIRTH ──────────────────────────────────
            # A supervisor born detached with DEVNULL stdio owns no output
            # surface, and a relaunch with nothing to render into is FORCED to
            # manufacture one (CREATE_NEW_CONSOLE = a new window per crash). Born
            # ATTACHED, it holds ComfyUI's surface and the relaunch reuses it.
            #
            # stdin is DEVNULL in BOTH plans: the supervisor must never compete
            # with ComfyUI for console input, and on Windows the `.bat`'s trailing
            # `pause` is the intended reader.
            #
            # The supervisor never writes to stdout/stderr itself (it logs to file --
            # there is not one `print(` or `sys.stdout` in supervisor.py); its ONE
            # console line, the take-over SUPERVISOR_MOVED_OLD_WINDOW, is a
            # catalog line printed by ownership.py. That is why the
            # inherited plan can leave stdout/stderr unredirected: redirecting
            # them to DEVNULL would make the supervisor's own handles NUL, and a
            # relaunched child inheriting THOSE would be a visible-but-blank
            # window -- worse than the bug being fixed.
            _spawn_kw: dict = dict(stdin=_subprocess.DEVNULL)
            _plan = (
                _sink_birth_plan(_output_sink, _os.name)
                if _sink_birth_plan is not None
                else None
            )
            if _plan is None:  # defensive: probe failed -> detached plan
                _plan = {
                    "detach": _os.name == "nt", "new_process_group": _os.name == "nt",
                    "no_window": _os.name == "nt", "inherit_stdio": False,
                    "new_session": _os.name != "nt",
                }
            if not _plan["inherit_stdio"]:
                _spawn_kw["stdout"] = _subprocess.DEVNULL
                _spawn_kw["stderr"] = _subprocess.DEVNULL
            if _os.name == "nt":
                # The inherited plan adds NO window at all (it joins the one
                # already on screen), and the headless plan keeps
                # CREATE_NO_WINDOW, so a pythonw/service start never flashes one.
                _flags = 0
                if _plan["detach"]:
                    _flags |= _subprocess.DETACHED_PROCESS
                if _plan["new_process_group"]:
                    _flags |= _subprocess.CREATE_NEW_PROCESS_GROUP
                if _plan["no_window"]:
                    _flags |= _subprocess.CREATE_NO_WINDOW
                if _flags:
                    _spawn_kw["creationflags"] = _flags
            if _plan["new_session"]:
                _spawn_kw["start_new_session"] = True
            # close_fds stays True in BOTH plans. fds 0/1/2 are never touched by
            # the close sweep, so the supervisor inherits the terminal purely by
            # our NOT redirecting stdout/stderr above -- close_fds=False would add
            # nothing except leaking every other descriptor ComfyUI holds.
            _spawn_kw["close_fds"] = True
            _subprocess.Popen(
                [_sys.executable, _sv_script, "--data-dir", _data_dir_sv],
                **_spawn_kw,
            )
            diag.debug(
                "[Comcon] Supervisor spawned (data_dir=%s sink=%s)",
                _data_dir_sv, _output_sink,
            )
        elif not _os.path.isfile(_sv_script):
            diag.warning("[Comcon] supervisor.py not found at %s - auto-restart disabled", _sv_script)

        # Progress display: surface the supervisor's staged post-crash-restart
        # status lines to the operator log (the writer is in supervisor.py;
        # without this consumer the messages stay on disk). Bounded (~5 min) so it never outlives the startup window;
        # daemon=True so process exit reaps it regardless.
        try:
            threading.Thread(
                target=_run_progress_display_loop,
                args=(_data_dir_sv,),
                daemon=True,
                name="comcon-progress-display",
            ).start()
        except Exception as _pd_exc:
            # WARN, not DEBUG: a silent failure to start the progress-display
            # loop is invisible; the operator then loses the slow-boot messages
            # with no trace of why.
            diag.warning("[Comcon] progress-display thread not started: %s", _pd_exc)

        # Reconcile the per-user login hook
        # (installed-but-inert: it starts ComfyUI after a reboot ONLY if the
        # desired-run-state marker says it was running) and record the session
        # baseline the SIGTERM classifier uses to recognise a logout. Off the
        # startup path; failures are logged, never fatal.
        def _comcon_boot_hook_reconcile():
            try:
                from .runtime import os_lifecycle as _osl
                _osl.capture_session_baseline()
            except Exception as _bl_exc:
                diag.debug("[Comcon] session baseline not captured: %s", _bl_exc)
            try:
                from .core import boot_autostart as _ba
                _ba.ensure(_load_config(), _launch_context, _sys.executable,
                           _sv_script, _data_dir_sv)
                # A HELLO sent before this ran carried a stale login-entry fact:
                # report the real one (a later HELLO already has it).
                if is_connected():
                    from .core.state import ws_send as _ws_send
                    _ws_send({"type": "WORKER_SETTINGS_RESULT",
                              "boot_autostart": _ba.hello_fact(_load_config())})
            except Exception:
                diag.exception("[Comcon] boot-recovery hook reconcile failed")
            # INVARIANT: while this ComfyUI runs, the marker must say
            # "running" unless a stop is in progress -- checked now and every
            # minute, so no path (a swallowed signal, an undelivered stop, a
            # lost write) can leave "running process + stopped marker".
            from .core import supervisor_link as _sl_rc
            while True:
                _sl_rc.reconcile_running_marker(_data_dir_sv)
                _time.sleep(_sl_rc.RECONCILE_INTERVAL_S)

        try:
            threading.Thread(target=_comcon_boot_hook_reconcile, daemon=True,
                             name="comcon-boot-hook").start()
        except Exception as _bh_exc:
            diag.warning("[Comcon] boot-hook thread not started: %s", _bh_exc)

    except Exception as _sv_exc:
        diag.warning("[Comcon] Supervisor bootstrap failed (non-fatal): %s", _sv_exc)
        _COMCON_WS_GO.set()


def _log_load_timing() -> None:
    """One INFO line: how long OUR import took vs how long ComfyUI had already
    been starting. A slow cold start (minutes in torch/CUDA init and other
    custom nodes) is then visibly not comcon-node's."""
    try:
        from .core.proc_info import process_age_s as _age
        took = _load_time.perf_counter() - _COMCON_LOAD_T0
        age = _age()
        if age is None:
            diag.debug("[Comcon] comcon-node %s loaded in %.2fs", COMCON_VERSION, took)
        else:
            diag.debug(
                "[Comcon] comcon-node %s loaded in %.2fs (ComfyUI had been starting "
                "for %.0fs before comcon-node was imported)",
                COMCON_VERSION, took, max(0.0, age - took),
            )
    except Exception as _lt_exc:
        diag.debug("[Comcon] load-timing log skipped: %s", _lt_exc)


_log_load_timing()


# ---------------------------------------------------------------------------
# 5. ComfyUI node class
# ---------------------------------------------------------------------------

class ComconSyncNode:
    """Optional node that shows whether this ComfyUI is connected to Comcon.

    The connection does not need it: comcon-node connects when ComfyUI starts.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "optional": {
                "enabled": ("BOOLEAN", {"default": True}),
            }
        }

    RETURN_TYPES = ()
    OUTPUT_NODE = True
    FUNCTION = "sync"
    CATEGORY = "Comcon"

    def sync(self, enabled=True):
        status = "connected" if is_connected() else "disconnected"
        return {"ui": {"text": [f"Comcon: {status}"]}}


# ---------------------------------------------------------------------------
# 6. ComfyUI registration
# ---------------------------------------------------------------------------

NODE_CLASS_MAPPINGS = {"ComconSync": ComconSyncNode}
NODE_DISPLAY_NAME_MAPPINGS = {"ComconSync": "Comcon"}

# Tell ComfyUI to serve the web/ subdirectory as extension JS
WEB_DIRECTORY = "./web"

__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS", "WEB_DIRECTORY"]
