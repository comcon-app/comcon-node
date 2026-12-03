#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Comcon worker auto-restart supervisor  -  stdlib only, no comcon_node imports.

Usage:  python supervisor.py --data-dir <path>

Map of this file, in order:
  - constants, file names, LOCKSTEP twins of core/ modules
  - utilities: data dir, desired-state marker, size-capped log
  - process liveness probes (Windows ctypes, POSIX) and the PID file with its
    OS lock and ownership verdict
  - launch helpers: command-line sanitising, output-sink twin, console Ctrl
    handler, pause-prompt dismissal, managed-context check
  - small JSON/intent file helpers and process start/boot-time probes
  - the ComfyUI launch (_launch_child), termination and exec hand-off wait
  - the crash/restart loop (_process_crash, _monitor_loop)
  - the local IPC listener (stop/restart commands from the node)
  - status reports to the server and the not-serving watch
  - boot recovery (precheck, network and drive waits, launch) and the
    auto-start window
  - send_planned_stop() and main()
"""
import argparse
import json
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

BACKOFF = [5, 10, 30, 60, 60]
MAX_ATTEMPTS = len(BACKOFF)          # 5 attempts before halt
ALIVE_THRESHOLD_SECONDS = 600        # 10 min alive → reset counter

INTENT_TTL_SECONDS = 600             # honor an intent only if younger than this
PORT_FREE_TIMEOUT_SECONDS = 30       # bounded pre-launch wait for the listen port
ADOPTION_START_SLACK_SECONDS = 5     # pid-reuse guard slack vs JSON launched_at
HANDOFF_WAIT_SECONDS = 300           # max wait for an exec successor

_LOG_FILE = "comcon_supervisor.log"
_PID_FILE = "comcon_supervisor.pid"
_JSON_FILE = "comcon_supervisor.json"
# This file lives in <node>/runtime/; core/ and connection/ are beside runtime/.
_NODE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SENTINEL_FILE = "comcon_graceful_stop"
_HALTED_FILE = "comcon_supervisor_halted.json"
# Adopt-wait staged-progress surface. The supervisor writes this file
# each poll cycle while it waits for a relaunched ComfyUI to come back up so the
# console can tell the operator WHY the wait is long (custom-node prestartup) and
# not kill it. LOCKSTEP with core.supervisor_link._PROGRESS_FILE (that reader
# module MUST NOT import this stdlib-only script); change both files together.
_PROGRESS_FILE = "comcon_supervisor_progress.json"
_IPC_HOST = "127.0.0.1"
_IPC_PORT = 17188
#: 2.3.89: ONE deadline per IPC connection (it was 2 s per read, so a slow local client could hold the
#: single-threaded listener -- and with it Stop / Restart -- for as long as it trickled bytes)
_IPC_CONN_DEADLINE_S = 2.0
_IPC_MAX_LINE = 64 * 1024


def _ipc_recv_until_deadline(conn, deadline_s: float = _IPC_CONN_DEADLINE_S, max_bytes: int = _IPC_MAX_LINE,
                             clock=time.monotonic) -> bytes:
    """Read one line from an IPC connection: stop at the newline, at max_bytes or when the connection's ONE
    deadline is reached, whichever comes first."""
    end = clock() + deadline_s
    buf = b""
    while b"\n" not in buf and len(buf) < max_bytes:
        left = end - clock()
        if left <= 0:
            break
        conn.settimeout(left)
        try:
            chunk = conn.recv(512)
        except socket.timeout:
            break
        if not chunk:
            break
        buf += chunk
    return buf

# ── external-manager recurrence detection ─────────────────────────────────
# A COUNTER alongside the adopt-wait path, NOT a new code path.
# The first reappearance stays on adopt-wait (keep managing) because that is the
# correct handling of a one-time MANUAL restart -- a common, benign human action
# (double-clicking the .bat during our backoff, restarting after a remote Stop).
# Only the recurrence signature of a FIGHTING MANAGER escalates.
EXTERNAL_RESTART_WINDOW_S = 20        # a manager restarts in ~1s; a human cannot
EXTERNAL_RESTART_RECURRENCE_N = 3     # one is a person; three in an hour is a loop
EXTERNAL_RESTART_ACCRUAL_S = 3600     # occurrences must cluster to accumulate
MANAGED_EXTERNALLY_TTL_S = 7 * 24 * 3600   # the verdict expires; it never latches
_EXTERNAL_FILE = "comcon_external_manager.json"

# ── self-heal when ComfyUI REJECTS --disable-auto-launch ───────────────────
# argparse exits SystemExit(2) on an unknown argument, which we would read as a
# crash and relaunch with the same flag -- a hard-down worker in a tight loop.
# Two consecutive FAST non-zero exits disarm the flag instead. Two, not one, so
# a genuine fast crash (bad model, OOM at import) does not disarm a correct flag;
# 10s because argparse rejection is immediate while real ComfyUI failure is not.
FLAG_PROBE_WINDOW_S = 10
FLAG_PROBE_STRIKES = 2

# pid -> Popen handle for children WE spawned.
# proc.poll() reaps a dead child (returns exit code) and is immune to PID
# reuse, so it is the PRIMARY liveness+reap mechanism. For pids we did NOT
# spawn (externally-started first ComfyUI, or a child inherited from a prior
# supervisor) there is no handle here and we fall back to the OS probe.
_PROC_MAP: "dict[int, subprocess.Popen]" = {}

# pid -> real exit code, stashed by _pid_alive
# the instant a MAP-OWNED child is reaped (proc.poll() clears the handle, so the
# returncode would otherwise be lost before _process_crash runs). A nonzero code
# proves the child CRASHED (sys.exit(1) on CUDA-init / port conflict) even when a
# graceful-stop intent was written during the unwind. Presence of a key here also
# means "we owned this child"; an ADOPTED child (unknowable exit code) has no key.
_EXIT_CODES: "dict[int, int]" = {}

# Reap race: pids WE terminated on behalf of a sanctioned IPC stop/restart,
# stamped BEFORE the signal. Our own
# terminate makes the child exit NONZERO (-15 / 1), and whether _pid_alive's
# proc.poll() (-> _EXIT_CODES) or _terminate_child's proc.wait() reaps it first
# is a thread race -- so "nonzero exit => crash" relaunched a user's Stop about
# half the time. An exit we caused is not a crash, whoever reaped it; the fresh,
# pid-matched intent (checked in _process_crash) stays the authority.
_TERMINATED_BY_US: "dict[int, float]" = {}

# When WE last terminated/released the ComfyUI child. This is the CAUSAL half
# of the external-manager signature -- a reappearance only counts if it
# followed our own action. Set by _terminate_child (the IPC stop/restart
# path); read by the adopt-wait branch of _process_crash.
_LAST_RELEASE_AT = 0.0


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def _data_dir() -> str:
    """Fallback data-dir: mirrors core/config.py platform logic (no import)."""
    s = platform.system()
    if s == "Windows":
        base = os.environ.get("APPDATA", os.path.expanduser("~/AppData/Roaming"))
        return os.path.join(base, "Comcon")
    if s == "Darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "Comcon")
    base = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    return os.path.join(base, "Comcon")


# ---------------------------------------------------------------------------
# Desired-state marker, written HERE.
#
# LOCKSTEP TWIN of core/supervisor_link.py's DESIRED_STATE_FILE /
# DESIRED_STATE_VERSION / write_desired_state payload, and of the same constants
# twinned in boot_recovery_guard.py. Three copies exist and that is
# deliberate: supervisor.py is stdlib-only BY DESIGN so a half-updated package
# cannot break supervision, and supervisor_link.py imports `.state` / `.config`,
# so it can never be imported from here. `_desired_state_path` reuses the
# `_data_dir()` twin directly above, which already mirrors config.get_data_dir().
# Divergence is caught by test_ctrlclose_desired_state.py, which compares this
# twin against the master for BOTH the path and the payload schema.
#
# WHY THE SUPERVISOR NEEDS ITS OWN WRITER AT ALL: _install_console_ctrl_handler's
# docstring says CTRL_CLOSE is handled because "__init__.py's handler in the
# ComfyUI process writes the user-stop intent". That delegation is correct while
# ComfyUI is alive -- and it is exactly what fails in the crash gap. When ComfyUI
# has crashed and the supervisor is waiting to relaunch, that process does not
# exist, so closing the console records NOTHING: desired-state stays "running"
# and boot_recovery_guard.should_recover_on_boot() brings ComfyUI back at the
# next boot, reversing the intent the user expressed by closing the window.
_DESIRED_STATE_FILE = "comcon_desired_state.json"
_DESIRED_STATE_VERSION = 2  # LOCKSTEP: boot autostart trusts only v2


def _desired_state_path(data_dir=None) -> str:
    """LOCKSTEP with supervisor_link.get_desired_state_path."""
    if data_dir is None:
        data_dir = _data_dir()
    return os.path.join(data_dir, _DESIRED_STATE_FILE)


# LOCKSTEP with core/supervisor_link.USER_STOP_SOURCES.
_USER_STOP_SOURCES = ("api", "ipc", "ctrl_c", "ctrl_break", "console_close",
                      "sigterm", "atexit")


def _reconcile_stopped_marker(data_dir, log_path) -> bool:
    try:
        with open(_desired_state_path(data_dir), "r", encoding="utf-8") as f:
            rec = json.load(f)
    except (OSError, ValueError):
        rec = {}
    if isinstance(rec, dict) and rec.get("state") == "stopped":
        return False
    _write_desired_state("stopped", "reconcile", data_dir)
    _log(log_path, "Run-state marker said %r after a user stop  -  reconciled to 'stopped'"
         % (rec.get("state") if isinstance(rec, dict) else None))
    return True


def _write_desired_state(state: str, source: str = "supervisor",
                         data_dir=None, log_path=None) -> None:
    """Atomically write the desired-run-state marker. NEVER raises.

    LOCKSTEP with supervisor_link.write_desired_state: same path, same payload
    keys, same durable tmp+os.replace. A divergence here does not fail loudly --
    it silently changes whether ComfyUI comes back after a crash -- so the
    detector test is the thing that keeps this honest.
    """
    path = _desired_state_path(data_dir)
    payload = {
        "version": _DESIRED_STATE_VERSION,
        "state": state,
        "source": source,
        "updated_at": time.time(),
    }
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp, path)
    except OSError as exc:
        if log_path:
            _log(log_path, "could not write desired-state: %s" % exc)


# The supervisor log is size-capped, keeping SUPERVISOR_LOG_BACKUPS rotated files
# (.1 newest). Rotation is best-effort: a failure (Windows: a reader holds the
# file) just keeps appending and is retried on the next line.
SUPERVISOR_LOG_MAX_BYTES = 1_000_000
SUPERVISOR_LOG_BACKUPS = 2


def _rotate_log(log_path: str, max_bytes: int = SUPERVISOR_LOG_MAX_BYTES,
                backups: int = SUPERVISOR_LOG_BACKUPS) -> bool:
    try:
        if os.path.getsize(log_path) < max_bytes:
            return False
        for i in range(backups - 1, 0, -1):
            src = "%s.%d" % (log_path, i)
            if os.path.exists(src):
                os.replace(src, "%s.%d" % (log_path, i + 1))
        os.replace(log_path, log_path + ".1")
        return True
    except OSError:
        return False


def _log(log_path: str, msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} [supervisor] {msg}\n"
    _rotate_log(log_path)
    try:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


# STILL_ACTIVE from the Win32 API: GetExitCodeProcess returns this while a
# process is running.
_WIN_STILL_ACTIVE = 259
_WIN_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN_PROCESS_TERMINATE = 0x0001
# GetLastError codes used to disambiguate an OpenProcess NULL return.
_WIN_ERROR_ACCESS_DENIED = 5       # process EXISTS but not openable by us
_WIN_ERROR_INVALID_PARAMETER = 87  # no such pid -> genuinely gone
# STATUS_CONTROL_C_EXIT. When the user CLOSES a ComfyUI console window, our
# SetConsoleCtrlHandler returns False and Windows' DEFAULT CTRL_CLOSE handler
# terminates the process with EXACTLY this code. It is nonzero, so the plain
# "nonzero exit = crash" rule would misread an intentional window-close of a
# supervisor-RELAUNCHED (map-owned) child as a crash and relaunch it. A genuine
# crash never exits with this precise value, so it is the reliable signature of
# "the OS killed this on console-close" -- but the carve-out in _process_crash
# additionally requires a fresh, pid-matched, console_close-sourced stop intent,
# so the nonzero-exit rule stays intact for every real crash. Windows may surface it as the
# unsigned DWORD (3221225786) or its signed 32-bit twin (-1073741510) depending
# on the reap path, so the comparison masks to 32 bits.
_STATUS_CONTROL_C_EXIT = 0xC000013A  # 3221225786 unsigned / -1073741510 signed


def _win_openprocess_null_verdict(err: int, log_path: "str | None" = None) -> bool:
    """Liveness verdict when OpenProcess returned NULL, given GetLastError().

    A NULL handle conflates two
    very different states. ERROR_INVALID_PARAMETER (87) is the only code that
    proves the pid is gone. ERROR_ACCESS_DENIED (5) proves the process EXISTS
    (the kernel found it; it just refused us a handle) -- it is ALIVE. Any other
    errno is inconclusive, so we fail SAFE and call it ALIVE: never reap and
    relaunch a process we merely failed to inspect.
    """
    if err == _WIN_ERROR_INVALID_PARAMETER:
        return False
    if err == _WIN_ERROR_ACCESS_DENIED:
        return True
    if log_path is not None:
        _log(
            log_path,
            "win liveness probe - OpenProcess NULL - unexpected errno "
            f"{err} - treating as ALIVE (fail-safe)",
        )
    return True


def _win_probe_openprocess(pid: int) -> "tuple[int, int]":
    """Call OpenProcess and return (handle, last_error).

    Isolated as its own module-level function so unit tests can inject a NULL
    handle with a chosen GetLastError value without a real Win32 kernel32
    (there is none on the Linux CI host). last_error is 0 on success.
    """
    import ctypes  # local import: only reachable on os.name == "nt"
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    handle = kernel32.OpenProcess(
        _WIN_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
    )
    err = 0 if handle else ctypes.get_last_error()
    return handle, err


def _win_pid_alive(pid: int, log_path: "str | None" = None) -> bool:
    """Windows liveness probe via ctypes (NOT os.kill, which on Windows maps
    signal 0 == CTRL_C_EVENT to GenerateConsoleCtrlEvent).

    Alive iff OpenProcess succeeds AND GetExitCodeProcess reports STILL_ACTIVE.

    An OpenProcess NULL return is NOT proof of death. Only ERROR_INVALID_PARAMETER (87) means gone;
    ERROR_ACCESS_DENIED (5) means alive-but-not-openable; anything else fails
    safe to ALIVE. The verdict is delegated to _win_openprocess_null_verdict so
    it can be unit-tested per errno without a real kernel32.
    """
    import ctypes  # local import: only reachable on os.name == "nt"
    from ctypes import wintypes

    handle, err = _win_probe_openprocess(pid)
    if not handle:
        return _win_openprocess_null_verdict(err, log_path)
    kernel32 = ctypes.windll.kernel32
    try:
        exit_code = wintypes.DWORD()
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        if not ok:
            # A failed GetExitCodeProcess on a VALID handle is inconclusive, not proof of death. Fail SAFE to ALIVE
            # (symmetric with _win_openprocess_null_verdict) so a transient probe
            # error never reaps + relaunches a live adopted child into a duplicate.
            if log_path is not None:
                _log(log_path,
                     "win liveness probe - GetExitCodeProcess failed on a valid "
                     "handle - treating as ALIVE (fail-safe)")
            return True
        return exit_code.value == _WIN_STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _posix_pid_alive(pid: int) -> bool:
    """POSIX liveness probe. os.kill(pid, 0): ESRCH (ProcessLookupError) => dead,
    EPERM (PermissionError) => alive-but-not-ours.

    A dead child WE spawned would linger as a zombie (os.kill still succeeds),
    but such pids are handled by the _PROC_MAP/poll() path before we get here.
    If we reach here for a pid that is actually our reaped-or-unwaited child,
    os.waitpid(WNOHANG) collects it: ECHILD means it is not our child (or was
    already reaped by init) -- required for (i) the externally-started first
    ComfyUI and (ii) a child inherited from a prior supervisor.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False  # ESRCH: no such process
    except PermissionError:
        return True   # EPERM: exists but owned by another user
    except OSError:
        return False
    # os.kill succeeded. Guard against the zombie case for a child of THIS
    # process that is not tracked in _PROC_MAP: reap it non-blockingly.
    try:
        waited_pid, _status = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        # ECHILD: not our child (or already reaped) -- os.kill said it exists,
        # so it is a live foreign/inherited process.
        return True
    except OSError:
        return True
    if waited_pid == 0:
        return True   # child running, not yet exited
    return False      # child had exited and we just reaped its zombie


def _pid_alive(pid: int, log_path: "str | None" = None) -> bool:
    """Cross-platform liveness probe.

    Order of preference:
      1. If WE own a Popen handle for this pid, proc.poll() is authoritative
         and also REAPS a dead child (immune to PID reuse). None => alive.
      2. POSIX: os.kill(pid, 0) with ECHILD-aware waitpid handling.
      3. Windows: ctypes OpenProcess + GetExitCodeProcess (NEVER os.kill).

    log_path, when supplied, lets the Windows probe record an unexpected
    OpenProcess errno.
    """
    proc = _PROC_MAP.get(pid)
    if proc is not None:
        alive = proc.poll() is None
        if not alive:
            # Capture the real exit code BEFORE dropping the handle so
            # _process_crash can tell a genuine failure exit (returncode != 0)
            # from a graceful stop, even when a stop intent is on disk.
            rc = proc.returncode
            if rc is not None:
                _EXIT_CODES[pid] = rc
            # Child reaped; drop the handle so the map does not grow unbounded.
            _PROC_MAP.pop(pid, None)
        return alive
    if os.name == "nt":
        return _win_pid_alive(pid, log_path)
    return _posix_pid_alive(pid)


def _read_fields(pid_path: str) -> "list[str]":
    """The whitespace-separated tokens of a PID file (the file holds a pid and a few numbers)."""
    with open(pid_path, encoding="utf-8", errors="replace") as fh:
        return fh.read().split()


def _read_pid_file(pid_path: str) -> "tuple[int | None, float | None]":
    """Parse (pid, start_time) from the PID file.

    Line 1 is the pid; optional line 2 is the recorded process start time
    (epoch seconds). A legacy bare-pid file returns start_time None.
    """
    fields = _read_fields(pid_path)
    pid = int(fields[0])
    start = float(fields[1]) if len(fields) > 1 else None
    return pid, start


def _read_pid_tokens(pid_path: str) -> dict:
    """Optional key=value tokens after line 2: boot (Linux boot_id),
    up (seconds since boot incl. sleep, refreshed by a heartbeat), ticks (Linux
    raw process start, clock-tick units). Unknown/garbled tokens are ignored.
    Readers that split() and use only fields 0-1 are unaffected."""
    out: dict = {}
    try:
        fields = _read_fields(pid_path)
    except OSError:
        return out
    for f in fields[2:]:
        k, sep, v = f.partition("=")
        if not sep or not v:
            continue
        if k == "boot":
            out["boot"] = v
        elif k in ("up", "ticks"):
            try:
                out[k] = float(v)
            except ValueError:
                pass
    return out


# os.replace retry budget on Windows (a concurrent reader's
# handle without FILE_SHARE_DELETE blocks the replace). ~3.2 s total backoff.
PID_REPLACE_ATTEMPTS = 8


def _write_pid_file(pid_path: str, log_path: "str | None" = None) -> bool:
    """Write our pid, our process start time and clock-immune boot
    identity tokens. Atomic ONLY (temp + os.replace): a reader must never see a
    truncated file, because an unparseable file is TAKEN -- a second supervisor.

    There is NO non-atomic fallback. os.replace is
    retried with exponential backoff; if it still fails this write is SKIPPED
    (logged) -- the previous file stays intact and the next heartbeat retries.
    Returns True iff the file now holds this body."""
    pid = os.getpid()
    start = _pid_start_time(pid)
    if start is None:
        body = "%d\n" % pid   # no start time -> pid-only shape
    else:
        body = "%d\n%r\n" % (pid, start)
        boot, up, ticks = _os_boot_id(), _os_uptime(), _linux_pid_start_ticks(pid)
        if boot:
            body += "boot=%s\n" % boot
        if up is not None:
            body += "up=%r\n" % up
        if ticks is not None:
            body += "ticks=%r\n" % ticks
    tmp = "%s.%d.tmp" % (pid_path, pid)
    last_exc: "Exception | None" = None
    try:
        Path(tmp).write_text(body)
        for attempt in range(PID_REPLACE_ATTEMPTS):
            try:
                os.replace(tmp, pid_path)
                return True
            except OSError as exc:
                # Windows: a concurrent reader's open handle (no
                # FILE_SHARE_DELETE) blocks the replace for a moment.
                last_exc = exc
                if attempt + 1 < PID_REPLACE_ATTEMPTS:
                    time.sleep(min(0.025 * (2 ** attempt), 1.0))
    except OSError as exc:
        last_exc = exc
    try:
        os.remove(tmp)
    except OSError:
        pass
    if log_path:
        _log(log_path, "PID file write skipped (atomic replace failed after %d "
             "attempts; previous file left intact): %s"
             % (PID_REPLACE_ATTEMPTS, last_exc))
    return False


def _cleanup_stray_pid_tmp(pid_path: str, log_path: "str | None" = None) -> None:
    """Remove `<pid file>.<pid>.tmp` leftovers of an interrupted write (power
    loss between write_text and os.replace). Called only while we hold the
    supervisor lock, so no other writer is mid-write."""
    d = os.path.dirname(pid_path) or "."
    prefix = os.path.basename(pid_path) + "."
    mine = "%s%d.tmp" % (prefix, os.getpid())
    try:
        names = os.listdir(d)
    except OSError:
        return
    for n in names:
        if n.startswith(prefix) and n.endswith(".tmp") and n != mine:
            try:
                os.remove(os.path.join(d, n))
                if log_path:
                    _log(log_path, "Removed stray PID temp file %s" % n)
            except OSError:
                pass


def _pid_file_predates_boot(pid_path: str, recorded_start: "float | None",
                            tokens: "dict | None" = None) -> bool:
    """True iff the PID file was written before the current OS boot.

    Only consulted when the owner's identity cannot be proven either way (pid
    alive but its start time unreadable -- e.g. a reused pid that is now a
    SYSTEM process).

    A rule that compared WALL-clock times against a WALL-derived boot time
    (Linux btime / Windows now-GetTickCount64) would be wrong: a forward
    clock step after the file was written (NTP/W32Time sync on a bad-RTC box)
    moves the computed boot time forward too, so a LIVE supervisor's file could
    read as "pre-boot" -> taken -> two supervisors. The PID file
    carries clock-immune tokens and are judged ONLY by them, never by the wall:
      boot: Linux boot_id; differs <=> different boot. Survives suspend and
            hibernate (the kernel is resumed, not rebooted).
      up:   seconds since boot including sleep/hibernate (CLOCK_BOOTTIME /
            GetTickCount64), refreshed by the monitor-loop heartbeat. Within one
            boot it never decreases, so now < recorded proves a new boot; resume
            from hibernate continues the count (same boot, never stale).
    Where no boot_id exists (Windows), the file is stale if EITHER the uptime
    test OR the wall-clock-vs-boot-time test says it predates this boot. Uptime
    alone misses a power loss shortly after the last heartbeat once the new boot
    has run longer than the recorded uptime. This is only ever
    consulted when the owner's identity is UNPROVABLE (a proven-live owner is
    returned before we get here, so a clock step cannot steal it), and a live
    owner additionally holds the OS supervisor lock, which no PID-file
    verdict can override. A Linux boot_id stays authoritative on its own.
    Unknown -> False.
    """
    tokens = tokens or {}
    rec_boot = tokens.get("boot")
    if rec_boot:
        cur_boot = _os_boot_id()
        if cur_boot:
            return rec_boot != cur_boot
    rec_up = tokens.get("up")
    if rec_up is not None:
        cur_up = _os_uptime()
        if cur_up is not None and cur_up < rec_up - ADOPTION_START_SLACK_SECONDS:
            return True
    return _pid_file_wall_predates_boot(pid_path, recorded_start)


def _pid_file_wall_predates_boot(pid_path: str, recorded_start) -> bool:
    """Wall-clock test: recorded start (or mtime) before the wall-derived boot
    time. Clock-step prone, so it is one vote among several, never identity."""
    boot = _os_boot_time()
    if boot is None:
        return False
    when = recorded_start
    if when is None:
        try:
            when = os.path.getmtime(pid_path)
        except OSError:
            return False
    return when < boot - ADOPTION_START_SLACK_SECONDS


def _pid_file_owner_verdict(pid: int, recorded_start, tokens: dict):
    """Is the live process at `pid` the supervisor that wrote the file?
    True / False (proven), or None (cannot tell)."""
    rec_boot = tokens.get("boot")
    cur_boot = _os_boot_id() if rec_boot else None
    if rec_boot and cur_boot and rec_boot != cur_boot:
        return False  # different boot: cannot be the writer
    rec_ticks = tokens.get("ticks")
    if rec_ticks is not None and rec_boot and cur_boot == rec_boot:
        # Linux, same boot: compare the raw start in clock ticks -- immune to a
        # wall-clock step, which shifts btime and therefore every wall-derived
        # start time (a stepped clock made a LIVE owner look "recycled").
        cur_ticks = _linux_pid_start_ticks(pid)
        if cur_ticks is not None:
            return cur_ticks == rec_ticks
    cur_start = _pid_start_time(pid)
    if recorded_start is None or cur_start is None:
        return None
    return abs(cur_start - recorded_start) <= ADOPTION_START_SLACK_SECONDS


# Exclusive supervisor lock. The PID file alone is
# check-then-write, so two supervisors started at the same instant (login hook
# + panel, or two login hooks) could BOTH read "no owner" and both write -> two
# supervisors. An OS lock on a sibling lock file is exclusive by construction,
# held for the supervisor's whole lifetime, and released by the OS when the
# process dies (crash, kill, power loss) -- it never goes stale. Linux/macOS:
# fcntl.flock(LOCK_EX|LOCK_NB). Windows: msvcrt.locking(LK_NBLCK) on byte 0.
# The fd is non-inheritable (PEP 446) so a ComfyUI child never keeps it alive.
# The lock file is NEVER deleted (deleting a flock'd path lets a newcomer lock a
# fresh inode). The PID file stays for identity/diagnostics.
_SUPERVISOR_LOCK: dict = {"fd": None, "path": None}


def _lock_path_for(pid_path: str) -> str:
    return pid_path + ".lock"


def _try_lock_supervisor(pid_path: str, log_path: "str | None" = None) -> bool:
    """Take the exclusive supervisor lock (non-blocking). True = we hold it."""
    if _SUPERVISOR_LOCK.get("fd") is not None:
        if _SUPERVISOR_LOCK.get("path") == _lock_path_for(pid_path):
            return True
        _unlock_supervisor()  # a different data dir (tests only): drop the old
    lp = _lock_path_for(pid_path)
    try:
        fd = os.open(lp, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as exc:
        if log_path:
            _log(log_path, "Supervisor lock file %s unopenable: %s" % (lp, exc))
        return False
    try:
        if os.name == "nt":
            import msvcrt  # local import: only reachable on os.name == "nt"
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False  # held by another live supervisor
    _SUPERVISOR_LOCK["fd"] = fd
    _SUPERVISOR_LOCK["path"] = lp
    return True


def _unlock_supervisor() -> None:
    fd = _SUPERVISOR_LOCK.get("fd")
    _SUPERVISOR_LOCK["fd"] = None
    _SUPERVISOR_LOCK["path"] = None
    if fd is None:
        return
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def _pid_file_owner_alive(pid_path: str, lock_free: bool = False) -> "tuple[bool, str]":
    """THE pid-file ownership verdict.

    Is the supervisor that wrote `pid_path` still alive? Returns (alive, reason).
    Shared by _acquire_pid_file (run while holding the lock) and by
    supervisor_running (the node's spawn check), so both read one verdict.

      no file / unparseable / pid dead     -> not alive
      positive identity FIRST. A proven-matching owner is never taken,
      whatever a (clock-step-prone) boot comparison says.
      verdict False: pid recycled          -> not alive
      verdict None + written before this boot (power loss): the owner cannot
      be alive, whatever process now holds that pid number  -> not alive
      verdict None, this boot, `lock_free` and the file carries tokens
      (boot/up/ticks): its writer was a LOCK-TAKING supervisor, and a live one
      holds the lock for its whole lifetime, so a free lock proves it is gone
      (Windows reuses pids within a boot; an unopenable reuser must not keep
      the worker supervisor-less until reboot)            -> not alive
      verdict None, this boot: cannot prove reuse -> honor the live pid.

    `lock_free` must mean "the EXISTING lock file was free" (same inode a live
    holder would have locked), never "no lock file": a deleted lock path says
    nothing about a live holder.
    """
    if not os.path.isfile(pid_path):
        return False, "no_pid_file"
    try:
        existing_pid, existing_start = _read_pid_file(pid_path)
    except (OSError, ValueError):
        return False, "pid_file_unreadable"
    tokens = _read_pid_tokens(pid_path)
    if not _pid_alive(existing_pid):
        return False, "pid_%d_dead" % existing_pid
    verdict = _pid_file_owner_verdict(existing_pid, existing_start, tokens)
    if verdict is True:
        return True, "pid_%d_owner_proven" % existing_pid
    if verdict is False:
        return False, "pid_%d_reused" % existing_pid
    if _pid_file_predates_boot(pid_path, existing_start, tokens):
        return False, "pid_%d_file_predates_boot" % existing_pid
    if lock_free and tokens:
        return False, "pid_%d_locking_writer_gone_lock_free" % existing_pid
    return True, "pid_%d_unprovable_this_boot_honored" % existing_pid


def _supervisor_lock_held_elsewhere(pid_path: str) -> "bool | None":
    """Probe the supervisor lock WITHOUT keeping it (node side).

    True = another process holds it (a live supervisor). False = free
    (or no lock file: no supervisor ever ran here). None = cannot tell.
    Uses its own fd and never touches _SUPERVISOR_LOCK. The lock is released
    immediately, before any spawn, so the supervisor we then start can take it.
    """
    lp = _lock_path_for(pid_path)
    if not os.path.isfile(lp):
        return False
    try:
        fd = os.open(lp, os.O_RDWR)
    except OSError:
        return None
    try:
        try:
            if os.name == "nt":
                import msvcrt  # local import: only reachable on os.name == "nt"
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def supervisor_running(pid_path: str) -> "tuple[bool, str]":
    """Is a Comcon supervisor alive for this data dir? (running, reason).

    The node's spawn check calls THIS instead of a bare pid-liveness probe,
    which would read a reused, unopenable pid (ERROR_ACCESS_DENIED -> "alive")
    as a live supervisor forever. Same verdict the supervisor applies to
    itself: the OS lock first (authoritative), then _pid_file_owner_alive.
    """
    held = _supervisor_lock_held_elsewhere(pid_path)
    if held is True:
        return True, "supervisor_lock_held"
    lock_free = held is False and os.path.isfile(_lock_path_for(pid_path))
    alive, why = _pid_file_owner_alive(pid_path, lock_free=lock_free)
    return alive, ("lock_free+" if held is False else "lock_unknown+") + why


def _acquire_pid_file(pid_path: str, log_path: "str | None" = None) -> bool:
    """Return True if we now own the PID file; False if a live supervisor holds it.

    The OS supervisor lock is taken FIRST and is the exclusion authority
    between supervisors (see _SUPERVISOR_LOCK). The PID-file checks below are
    the second line.

    A bare-pid liveness check is fooled by PID reuse. After an unclean
    supervisor exit the file lingers with a dead pid; the OS can hand that pid
    to an unrelated process, and _pid_alive then reads it as "alive" so a new
    supervisor refuses to start and the worker never gets a supervisor again.
    We record the process start time alongside the pid (as the
    child-adoption guard does) and only honor an existing file when the pid is alive
    AND its current start time matches the recorded one within slack. A
    mismatch means the pid was recycled, so the entry is stale and we take it.
    When no start time is available on either side (Darwin / probe failure) we
    degrade to liveness-only.
    """
    # Did the lock file exist before we took it? Only then is "we got the lock"
    # proof that no locking writer of the PID file is still alive.
    lock_existed = os.path.isfile(_lock_path_for(pid_path))
    if not _try_lock_supervisor(pid_path, log_path):
        return False  # another supervisor is alive and holds the lock
    if _owns_pid_file_already(pid_path):
        return True
    # The ONE pid-file verdict, shared
    # with the node's spawn check (supervisor_running) so they cannot drift.
    owner_alive, _why = _pid_file_owner_alive(pid_path, lock_free=lock_existed)
    if owner_alive:
        _unlock_supervisor()
        return False  # a live (or unprovably-reused, this-boot) owner holds it
    _cleanup_stray_pid_tmp(pid_path, log_path)
    # We hold the lock: even if this write is skipped we are the owner;
    # the heartbeat rewrites the file on its next tick.
    _write_pid_file(pid_path, log_path)
    _OWNED_PID_FILE["path"] = pid_path
    _OWNED_PID_FILE["last"] = time.monotonic()
    return True


def _owns_pid_file_already(pid_path: str) -> bool:
    if _OWNED_PID_FILE.get("path") != pid_path:
        return False
    try:
        return _read_pid_file(pid_path)[0] == os.getpid()
    except (OSError, ValueError):
        return False


# Refresh the file's `up` token while we live, so after a power loss
# the recorded uptime is close to the moment of death (not the moment we
# started) -- that is what lets the clock-immune "up" test detect a stale file.
PID_HEARTBEAT_S = 60.0
_OWNED_PID_FILE: dict = {"path": None, "last": 0.0}


def _heartbeat_pid_file(log_path: "str | None" = None) -> bool:
    """Refresh our PID file. Returns False iff we LOST it: the file now names
    another pid -- the caller must exit. True otherwise."""
    path = _OWNED_PID_FILE.get("path")
    if not path:
        return True
    now = time.monotonic()
    if now - _OWNED_PID_FILE.get("last", 0.0) < PID_HEARTBEAT_S:
        return True
    _OWNED_PID_FILE["last"] = now
    try:
        pid, _ = _read_pid_file(path)
    except FileNotFoundError:
        # Removed under us; we still hold the lock, so we are still the owner.
        _write_pid_file(path, log_path)
        return True
    except (OSError, ValueError) as exc:
        if log_path:
            _log(log_path, "PID file heartbeat skipped: %s" % exc)
        return True
    if pid != os.getpid():
        if log_path:
            _log(log_path, "PID file now names PID %d (not us, %d): another "
                 "supervisor won  -  this supervisor is exiting" % (pid, os.getpid()))
        _OWNED_PID_FILE["path"] = None
        return False
    _write_pid_file(path, log_path)
    return True


def _release_pid_file(pid_path: str) -> None:
    """Delete the PID file on a clean exit, but only if it still records OUR pid.

    Leaving a stale file behind is exactly what enables the pid-reuse
    false positive on the next start, so remove ours when the supervisor loop
    returns or dies via a handled exception.
    """
    try:
        existing_pid, _ = _read_pid_file(pid_path)
    except (OSError, ValueError):
        existing_pid = None
    if existing_pid == os.getpid():
        try:
            os.remove(pid_path)
        except OSError:
            pass
    _OWNED_PID_FILE["path"] = None
    _unlock_supervisor()


# ── LOCKSTEP TWINS of comcon-node/core/launch_env.py ───────────────────────
# This script is stdlib-only and CANNOT import the package (see the module
# docstring), so these two pure functions are duplicated here by necessity --
# the same pattern as _PROGRESS_FILE and _write_intent_file elsewhere in this
# file. comcon-node/tests/test_launch_env_lockstep.py runs BOTH implementations
# over one table and asserts identical output, so a drift is a red test, not a
# silent divergence. Change one, change the other.

DISABLE_AUTO_LAUNCH = "--disable-auto-launch"


def sanitize_relaunch_cmdline(cmdline, suppress_auto_launch=True):
    """LOCKSTEP twin of core.launch_env.sanitize_relaunch_cmdline."""
    out = [a for a in (cmdline or [])]
    if not suppress_auto_launch:
        return [a for a in out if a != DISABLE_AUTO_LAUNCH]
    if DISABLE_AUTO_LAUNCH not in out:
        out.append(DISABLE_AUTO_LAUNCH)
    return out


def apply_interpreter_flags(python_exe, script_args, interpreter_flags):
    """LOCKSTEP twin of core.launch_env.apply_interpreter_flags.

    Only `-s`, and it goes BEFORE the script path: after it, it would be an
    argument to ComfyUI and argparse would reject it.
    """
    allowed = [f for f in (interpreter_flags or []) if f == "-s"]
    return [python_exe] + allowed + list(script_args)


# ── InheritedOutputSink (LOCKSTEP twin of core/output_sink.py) ──────────────
SINK_INHERITED = "inherited"
SINK_HEADLESS = "headless"

#: Held copies of the surface we were BORN attached to (POSIX). Populated once
#: at startup by _capture_inherited_sink(); (None, None) means headless or a
#: failed capture, which renders to the log.
_HELD_FDS = (None, None)

#: One-shot latch for the Windows launcher-`pause` dismissal, so a relaunch
#: storm cannot spam synthetic keystrokes into the shared console.
_PAUSE_DISMISSED = False


def render_plan(sink_kind, os_name, inherited_fds_valid):
    """LOCKSTEP twin of core.output_sink.render_plan.

    `new_console` is False for EVERY input -- an invariant, not a branch. The
    relaunch renders into the surface we already hold, or degrades to the log.
    It never manufactures a new one; manufacturing one IS the reported bug.
    """
    use_inherited = sink_kind == SINK_INHERITED and bool(inherited_fds_valid)
    return {
        "new_console": False,
        "use_inherited": use_inherited,
        "use_log": not use_inherited,
        "new_session": os_name != "nt",
    }


def _capture_inherited_sink(log_path=None):
    """Hold stable copies of the surface we were born attached to (POSIX).

    We dup() fds 1/2 rather than using them directly so the sink survives
    anything that later reassigns the supervisor's own stdout/stderr. On Windows
    there is nothing to dup: console ATTACHMENT is a process property, so a child
    spawned with default flags inherits the console automatically and the
    "capture" is simply the fact that we were not detached.

    Best-effort by design: a failure degrades to the log floor, never to a
    manufactured window.
    """
    global _HELD_FDS
    if os.name == "nt":
        return
    try:
        _HELD_FDS = (os.dup(1), os.dup(2))
    except OSError as exc:
        _HELD_FDS = (None, None)
        if log_path:
            _log(log_path, "sink capture failed (%s) - using log floor" % exc)


def _inherited_fds_valid():
    """Is the held sink still writable?

    POSIX: fstat the held fds. A closed terminal leaves a dup'd fd that fstat
    still answers for, so the caller ALSO treats a write failure as degradation
    (see _launch_child). This is the cheap pre-check, not the only one.

    Windows: validity is console attachment, which GetConsoleWindow answers.
    """
    if os.name == "nt":
        try:
            import ctypes
            return bool(ctypes.windll.kernel32.GetConsoleWindow())
        except Exception:
            return False
    fd_out, fd_err = _HELD_FDS
    if fd_out is None or fd_err is None:
        return False
    try:
        os.fstat(fd_out)
        os.fstat(fd_err)
        return True
    except OSError:
        return False


def _open_console_sink(log_path=None):
    """Windows: open the ATTACHED console's screen buffer directly (CONOUT$).

    Why not just inherit our own handles? Because the supervisor is born
    attached-but-SILENT: its stdout/stderr are NUL so a stray print() can never
    clutter the user's one window (its one deliberate line, the take-over
    SUPERVISOR_MOVED_OLD_WINDOW, is written here too: _say_moved_old_window). A child spawned with ``stdout=None`` inherits
    the PARENT's handles -- which would be that NUL -- giving a window that is
    visible and permanently blank. Worse than the bug we are fixing.

    ``CONOUT$`` is the Win32 idiom for exactly this: it resolves to the active
    screen buffer of the console a process is ATTACHED to, regardless of what
    that process's own stdout points at. So the supervisor stays silent and the
    child still renders into the shared window.

    Returns an open file object (caller closes) or None. None degrades to the LOG
    floor -- never to a manufactured window.
    """
    if os.name != "nt":
        return None
    try:
        return open("CONOUT$", "w")
    except OSError as exc:
        if log_path:
            _log(log_path, "CONOUT$ unavailable (%s) - falling back to log" % exc)
        return None


def _ignore_sigpipe(log_path=None):
    """POSIX: a vanished terminal must not kill the supervisor.

    Born attached, our held fds can become a broken pipe when the user closes
    their terminal. Default SIGPIPE would TERMINATE the supervisor -- turning
    "the user closed a tab" into "the worker stopped", which is exactly the
    conflation core.output_sink.posix_terminal_closed_is_stop() rejects. Ignore
    it; the write then fails with EPIPE and degrades the sink to the log while
    supervision continues untouched.
    """
    if os.name == "nt":
        return
    try:
        import signal as _sig
        _sig.signal(_sig.SIGPIPE, _sig.SIG_IGN)
    except (OSError, ValueError, AttributeError) as exc:
        if log_path:
            _log(log_path, "SIGPIPE guard not installed: %s" % exc)


def _install_console_ctrl_handler(log_path=None):
    """Windows: distinguish the three console events now that we SHARE a console.

    Born attached, we deliberately dropped CREATE_NEW_PROCESS_GROUP -- which was
    what previously shielded the supervisor from the console's Ctrl+C. Without a
    replacement, Ctrl+C in ComfyUI's window would kill the supervisor outright.
    This handler is that replacement:

      CTRL_C_EVENT (0)     -> return True (HANDLED, ignored). Ctrl+C is aimed at
                              ComfyUI; ComfyUI's own handling is unchanged, and
                              if it dies we treat that as a crash and relaunch,
                              exactly as before. We must not die with it.
      CTRL_BREAK_EVENT (1) -> same: defer, keep supervising.
      CTRL_CLOSE_EVENT (2) -> the window is OURS and closing it is an intentional
                              stop. Return False so default processing ends us;
                              __init__.py's handler in the ComfyUI process writes
                              the user-stop intent, and _monitor_loop honours it
                              rather than relaunching.
      CTRL_SHUTDOWN (6) / LOGOFF (5) -> OS shutdown, NOT a user stop. Return
                              False; desired-state stays "running" so the boot
                              guard resumes next boot.

    Returning True for 0/1 is the only thing this handler changes. Everything
    else defers to the default semantics rather than re-implementing them here.
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        routine = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        def _handler(ctrl_type):
            if ctrl_type in (0, 1):
                return True   # handled: do NOT stop the supervisor
            # Record the user's stop
            # OURSELVES rather than relying on __init__.py's handler in the
            # ComfyUI process -- in a crash gap that process is dead and nothing
            # records it, so the boot guard resurrects ComfyUI next boot.
            #
            # ONLY event 2. CTRL_SHUTDOWN (6) and CTRL_LOGOFF (5) fire on EVERY
            # clean OS shutdown, including an automatic Windows-Update reboot;
            # treating those as a user stop would leave desired-state "stopped"
            # and DEFEAT crash-only boot recovery -- the user would silently
            # lose auto-resume after a real crash+reboot.
            if ctrl_type == 2:
                try:
                    _write_desired_state("stopped", "console_close",
                                         log_path=log_path)
                except Exception:
                    pass  # never block the close on a bookkeeping write
            return False      # close/shutdown/logoff: default processing

        ref = routine(_handler)
        globals()["_COMCON_SUPERVISOR_CTRL_REF"] = ref  # ctypes GC guard
        ctypes.windll.kernel32.SetConsoleCtrlHandler(ref, True)
        return ref
    except Exception as exc:
        if log_path:
            _log(log_path, "console ctrl handler not installed: %s" % exc)
        return None


def _dismiss_pause_prompt(log_path=None):
    """Windows: nudge a `.bat`'s trailing `pause` so its window stops idling.

    The official portable launcher and ComfyUI-Easy-Install both end in `pause`,
    so when ComfyUI exits the launcher window sits on "Press any key to
    continue". Since we now relaunch INTO that same console, the stale prompt is
    the only thing left between the user and one clean window.

    We push a synthetic newline into the console input buffer. This is gentle and
    safe precisely because ComfyUI never reads console input -- `pause` is the
    only reader, so the keystroke can only be consumed by the thing we mean to
    dismiss. Killing cmd.exe is NOT done here; that is a fallback for a human to
    choose, not a default, because it would also take down a launcher the user
    may still be using.

    Entirely best-effort: any failure leaves the prompt, which is cosmetic.
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        class _CHAR(ctypes.Union):
            _fields_ = [("UnicodeChar", wintypes.WCHAR), ("AsciiChar", ctypes.c_char)]

        class _KEY(ctypes.Structure):
            _fields_ = [
                ("bKeyDown", wintypes.BOOL),
                ("wRepeatCount", wintypes.WORD),
                ("wVirtualKeyCode", wintypes.WORD),
                ("wVirtualScanCode", wintypes.WORD),
                ("uChar", _CHAR),
                ("dwControlKeyState", wintypes.DWORD),
            ]

        class _EVENT(ctypes.Structure):
            _fields_ = [("EventType", wintypes.WORD), ("Event", _KEY)]

        k32 = ctypes.windll.kernel32
        handle = k32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        if not handle or handle == wintypes.HANDLE(-1).value:
            return False
        written = wintypes.DWORD(0)
        events = (_EVENT * 2)()
        for i, down in enumerate((True, False)):
            events[i].EventType = 1  # KEY_EVENT
            events[i].Event.bKeyDown = down
            events[i].Event.wRepeatCount = 1
            events[i].Event.wVirtualKeyCode = 0x0D  # VK_RETURN
            events[i].Event.uChar.UnicodeChar = "\r"
        ok = k32.WriteConsoleInputW(handle, events, 2, ctypes.byref(written))
        return bool(ok)
    except Exception as exc:
        if log_path:
            _log(log_path, "pause-dismiss skipped: %s" % exc)
        return False


def _is_managed_context(context):
    """LOCKSTEP with core.launch_env.MANAGED_CONTEXTS.

    `macos_desktop_electron` is kept: records written by older nodes carry it.
    """
    return (context or "bare_python") in (
        "macos_desktop_electron", "desktop_electron", "external_manager",
    )


# ---------------------------------------------------------------------------
# Never relaunch ComfyUI into a dying OS
# ---------------------------------------------------------------------------
# If the session teardown kills ComfyUI and the supervisor reads that exit as
# a crash, it would launch a fresh ComfyUI while the OS is going down: an
# instance whose custom nodes fail to import, that connects to the server and
# is then killed -- a spurious "worker online" blip for zero benefit.
#
# An OS shutdown is not a crash and not a user stop: do NOT relaunch, and do NOT
# touch the desired-run-state marker (so boot recovery still resumes a worker
# that was running when the box went down -- the CTRL_SHUTDOWN contract).
# Best-effort and fail-OPEN (an unreadable signal means "not shutting down"):
# a probe failure must never suppress genuine crash recovery.
def _load_sibling(name):
    """Import a stdlib-only sibling module (os_lifecycle, boot_recovery_guard)
    from THIS file's directory, or a "core/..." module from the node root.
    supervisor.py cannot import the comcon_node package; the siblings are
    standalone by design. Returns None if missing."""
    try:
        import importlib.util as _ilu
        base = _NODE_ROOT if "/" in name else os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(base, name + ".py")
        spec = _ilu.spec_from_file_location("_comcon_sibling_" + name, path)
        if spec is None or spec.loader is None:
            return None
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


def _os_shutting_down():
    """Is the OS shutting down or the user's session logging out? Returns
    "os_shutdown" / "logout" (truthy) or False.

    Delegates to os_lifecycle.teardown_in_progress (the ONE authority; it
    covers OS shutdown and logout). A missing
    or broken sibling means "not shutting down": never suppress crash recovery
    on a guess."""
    mod = _load_sibling("os_lifecycle")
    if mod is None:
        return False
    try:
        return mod.teardown_in_progress() or False
    except Exception:
        return False


def _teardown_result(reason) -> str:
    """_process_crash result for a teardown verdict. A logout
    is NOT terminal for the supervisor (the session may continue -- a cancelled
    logout, or a lingering session), so it gets its own result: "logout"."""
    return "logout" if reason == "logout" else "os_shutdown"


# While a logout teardown persists, re-check this often.
LOGOUT_RECHECK_S = 5.0


def _pause_through_logout(log_path: str, _sleep=time.sleep) -> str:
    """Hold relaunching while the logout teardown persists. Returns "resume"
    (the session continues -> the caller re-evaluates the exit), "os_shutdown"
    (the OS is now going down -> exit) or "lost" (another supervisor took the
    PID file -> exit)."""
    _log(log_path, "Logout in progress  -  relaunch paused; re-checking every "
         "%ds (resumes if the session continues)" % int(LOGOUT_RECHECK_S))
    while True:
        if not _heartbeat_pid_file(log_path):
            return "lost"
        _sleep(LOGOUT_RECHECK_S)
        verdict = _os_shutting_down()
        if verdict == "logout":
            continue
        if verdict:
            _log(log_path, "Logout became an OS shutdown  -  not relaunching")
            return "os_shutdown"
        _log(log_path, "Logout teardown cleared; the session continues  -  "
             "resuming crash recovery")
        return "resume"


def _teardown_label(reason) -> str:
    return ("the user session is logging out" if reason == "logout"
            else "the OS is shutting down")


_COMFY_LOG_FILE = "comfyui.log"
_COMFY_LOG_MAX_BYTES = 10 * 1024 * 1024


def _open_comfy_log(data_dir, log_path):
    """Append-mode handle for the relaunched ComfyUI's stdout/stderr.

    Size-capped with one-generation rotation so a long-running worker cannot
    fill a disk. Returns None on ANY failure -- the caller then falls back to
    DEVNULL, so a logging problem can never
    prevent ComfyUI from starting.
    """
    try:
        path = os.path.join(data_dir, _COMFY_LOG_FILE)
        try:
            if os.path.getsize(path) > _COMFY_LOG_MAX_BYTES:
                os.replace(path, path + ".1")
        except OSError:
            pass
        fh = open(path, "a", buffering=1)
        _log(log_path, "ComfyUI output -> %s" % path)
        return fh
    except OSError as exc:
        _log(log_path, "Could not open ComfyUI log (%s) - falling back to DEVNULL" % exc)
        return None


def _external_state_path(data_dir):
    return os.path.join(data_dir, _EXTERNAL_FILE)


def _install_fingerprint(cfg):
    """Identity of THIS install, so a verdict cannot outlive the setup it was
    about (the verdict resets when the fingerprint changes)."""
    return "%s|%s" % (cfg.get("python_exe", ""), " ".join(cfg.get("cmdline", []) or []))


def _read_external_state(data_dir, cfg, now):
    """Load the external-manager tally + marker, applying BOTH expiry rules on read.

    The marker RE-EVALUATES rather than latching forever: sticky-until-user is
    only defensible while the evidence holds. On expiry we re-arm optimistically;
    if the other manager is still there the signature re-accrues within minutes
    and we defer again -- self-correcting, and it can never strand a user on a
    wrong verdict.
    """
    st = _read_json(_external_state_path(data_dir))
    fp = _install_fingerprint(cfg)
    if st.get("fingerprint") and st.get("fingerprint") != fp:
        # Reinstall / reconfigure / moved off the manager: the evidence was
        # about a DIFFERENT setup.
        return {"fingerprint": fp, "occurrences": [], "managed_externally_at": None}
    if st.get("managed_externally_at"):
        try:
            if now - float(st["managed_externally_at"]) > MANAGED_EXTERNALLY_TTL_S:
                st["managed_externally_at"] = None
                st["occurrences"] = []
        except (TypeError, ValueError):
            st["managed_externally_at"] = None
    st.setdefault("occurrences", [])
    st.setdefault("managed_externally_at", None)
    st["fingerprint"] = fp
    return st


def _external_manager_active(st):
    return bool(st.get("managed_externally_at"))


def _note_external_restart(data_dir, cfg, now, log_path):
    """Record ONE qualifying reappearance and escalate at N.

    Caller has already established the two other conditions: the reappearance is
    causally linked to OUR action and fell inside EXTERNAL_RESTART_WINDOW_S.
    """
    st = _read_external_state(data_dir, cfg, now)
    if _external_manager_active(st):
        return st
    occ = [t for t in st.get("occurrences", [])
           if isinstance(t, (int, float)) and now - t <= EXTERNAL_RESTART_ACCRUAL_S]
    occ.append(now)
    st["occurrences"] = occ
    if len(occ) >= EXTERNAL_RESTART_RECURRENCE_N:
        st["managed_externally_at"] = now
        _log(log_path,
             "EXTERNAL MANAGER DETECTED: ComfyUI came back within %ss of our own "
             "stop/release %d times inside %ss. Something else is managing this "
             "process -- auto-restart is now DEFERRED to it (re-evaluated in %d days)."
             % (EXTERNAL_RESTART_WINDOW_S, len(occ), EXTERNAL_RESTART_ACCRUAL_S,
                MANAGED_EXTERNALLY_TTL_S // 86400))
    else:
        _log(log_path,
             "External-restart signature %d/%d (ComfyUI returned within %ss of our "
             "release). Below the threshold -- still managing normally."
             % (len(occ), EXTERNAL_RESTART_RECURRENCE_N, EXTERNAL_RESTART_WINDOW_S))
    _write_json(_external_state_path(data_dir), st)
    return st


def _clear_external_tally(data_dir, cfg, now, log_path):
    """A healthy run that was OURS is positive evidence nobody is fighting us."""
    st = _read_external_state(data_dir, cfg, now)
    if st.get("occurrences") and not _external_manager_active(st):
        st["occurrences"] = []
        _write_json(_external_state_path(data_dir), st)
        _log(log_path, "Healthy owned run -- external-restart tally reset to 0")


def _read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


# A worker_token that means "not signed in". Twin of core/config.PLACEHOLDER_TOKENS
# (this file runs stand-alone); tests/test_nodepub_placeholder_token.py keeps them equal.
_PLACEHOLDER_TOKENS = frozenset({"", "paste-your-token-here", "your-token-here", "placeholder"})


def _server_url_is_secure(url) -> bool:
    """https, or http to this machine (COMCON_ALLOW_INSECURE_SERVER=1 also allows a
    LAN dev server). Twin of core/config.server_url_is_secure (this file runs
    stand-alone); tests/test_nodepub_secure_server.py keeps them equal."""
    import urllib.parse
    parts = urllib.parse.urlsplit(str(url or "").strip())
    if parts.scheme in ("https", "wss") and parts.hostname:
        return True
    if parts.scheme in ("http", "ws") and parts.hostname:
        if parts.hostname in ("localhost", "127.0.0.1", "::1"):
            return True
        return os.environ.get("COMCON_ALLOW_INSECURE_SERVER", "").strip() == "1"
    return False


def _write_json(path: str, data: dict) -> None:
    """Atomic JSON write, readable only by this user (0600 from the first byte:
    comcon_supervisor.json holds an environment snapshot). Twin of
    core/config.open_private; this file runs stand-alone."""
    tmp = path + ".tmp"
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Graceful-stop intent file
#
# LOCKSTEP: the intent JSON schema is DUPLICATED in core/supervisor_link.py.
# The supervisor MUST stay stdlib-only and cannot import that module, so both
# copies must change together. Schema:
#   {"version":1,"action":"stop"|"restart"|"handoff","pid":int|None,
#    "launch_id":str,"written_at":float,"source":str[,"reason":str]}
# "reason" (optional) names WHY a planned IPC stop happened (e.g.
# "fleet_sync"); readers that do not know it ignore it.
# The FILENAME is the legacy sentinel name (comcon_graceful_stop).
# ---------------------------------------------------------------------------

def _read_intent(sentinel_path: str) -> "tuple[str, dict]":
    """Classify the intent file at sentinel_path.

    Returns ("none", {})   -- file absent
            ("legacy", {})  -- file present but empty or not a JSON object
            ("json", data)  -- parsed JSON object
    """
    if not os.path.isfile(sentinel_path):
        return ("none", {})
    try:
        with open(sentinel_path, "r", encoding="utf-8") as f:
            raw = f.read()
    except OSError:
        return ("none", {})
    if not raw.strip():
        return ("legacy", {})
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return ("legacy", {})
    if not isinstance(data, dict):
        return ("legacy", {})
    return ("json", data)


def _clear_intent_file(sentinel_path: str) -> None:
    try:
        os.unlink(sentinel_path)
    except OSError:
        pass


def _write_intent_file(sentinel_path: str, action: str, pid, launch_id: str,
                       source: str, reason: "str | None" = None) -> None:
    """Atomically write the intent file. LOCKSTEP with supervisor_link.write_intent."""
    payload = {
        "version": 1,
        "action": action,
        "pid": pid,
        "launch_id": launch_id or "",
        "written_at": time.time(),
        "source": source,
    }
    if reason:
        payload["reason"] = reason
    try:
        _write_json(sentinel_path, payload)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Process start-time probe (pid-reuse guard for validated adoption)
# ---------------------------------------------------------------------------

def _linux_btime() -> "float | None":
    try:
        with open("/proc/stat", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("btime "):
                    return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def _linux_pid_start_time(pid: int) -> "float | None":
    try:
        with open("/proc/%d/stat" % int(pid), "r", encoding="utf-8") as f:
            content = f.read()
    except OSError:
        return None
    try:
        # comm (field 2) is parenthesised and may contain spaces/parens; split
        # after the FINAL ')' so field indexing is stable. rest[0] is field 3
        # (state); starttime is field 22, i.e. rest[19].
        rest = content.rsplit(")", 1)[1].split()
        starttime_ticks = float(rest[19])
    except (IndexError, ValueError):
        return None
    btime = _linux_btime()
    if btime is None:
        return None
    try:
        clk_tck = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError, AttributeError):
        return None
    if not clk_tck:
        return None
    return btime + starttime_ticks / clk_tck


def _win_pid_start_time(pid: int) -> "float | None":
    import ctypes  # local import: only reachable on os.name == "nt"
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    handle = kernel32.OpenProcess(
        _WIN_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
    )
    if not handle:
        return None
    try:
        creation = wintypes.FILETIME()
        exit_ft = wintypes.FILETIME()
        kernel_ft = wintypes.FILETIME()
        user_ft = wintypes.FILETIME()
        ok = kernel32.GetProcessTimes(
            handle, ctypes.byref(creation), ctypes.byref(exit_ft),
            ctypes.byref(kernel_ft), ctypes.byref(user_ft),
        )
        if not ok:
            return None
        ft = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
        # FILETIME is 100ns ticks since 1601-01-01; 116444736000000000 ticks to
        # the Unix epoch (1970-01-01), then / 1e7 for seconds.
        return (ft - 116444736000000000) / 1e7
    finally:
        kernel32.CloseHandle(handle)


def _win_boot_time() -> "float | None":
    import ctypes  # local import: only reachable on os.name == "nt"

    kernel32 = ctypes.windll.kernel32
    kernel32.GetTickCount64.restype = ctypes.c_ulonglong
    return time.time() - kernel32.GetTickCount64() / 1000.0


def _os_boot_id() -> "str | None":
    """Linux boot_id (random per boot, constant across suspend/hibernate), else
    None. No Windows equivalent is used: the candidates (registry BootId) have
    unverified hibernate/Fast-Startup semantics, and a token that changed on
    resume would make a LIVE supervisor look stale -> two supervisors."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        with open("/proc/sys/kernel/random/boot_id", "r", encoding="utf-8") as f:
            v = f.read().strip()
        return v or None
    except OSError:
        return None


def _os_uptime() -> "float | None":
    """Seconds since this boot INCLUDING sleep/hibernate, immune to wall-clock
    steps. Linux CLOCK_BOOTTIME; Windows GetTickCount64 (64-bit ms: no wrap for
    ~584M years; counts sleep and hibernation, and resume continues it)."""
    try:
        if os.name == "nt":
            import ctypes  # local import: only reachable on os.name == "nt"
            k32 = ctypes.windll.kernel32
            k32.GetTickCount64.restype = ctypes.c_ulonglong
            return k32.GetTickCount64() / 1000.0
        if sys.platform.startswith("linux") and hasattr(time, "CLOCK_BOOTTIME"):
            return time.clock_gettime(time.CLOCK_BOOTTIME)
    except Exception:
        return None
    return None


def _linux_pid_start_ticks(pid: int) -> "float | None":
    """Raw /proc/<pid>/stat starttime (clock ticks since boot) -- no wall clock."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        with open("/proc/%d/stat" % int(pid), "r", encoding="utf-8") as f:
            content = f.read()
        return float(content.rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def _os_boot_time() -> "float | None":
    """When this OS boot began (epoch seconds), or None if unavailable.

    Nothing recorded before this instant
    can still be a live process, so a supervisor PID file older than the boot
    is stale by construction -- no per-process probe needed. That matters on
    Windows, where a recycled pid often belongs to a SYSTEM service (svchost)
    that a medium-integrity login hook cannot open, so its start time is
    unreadable and the start-time guard below cannot fire.
    """
    try:
        if os.name == "nt":
            return _win_boot_time()
        if sys.platform.startswith("linux"):
            return _linux_btime()
    except Exception:
        return None
    return None


def _pid_start_time(pid: int) -> "float | None":
    """Process creation time as epoch seconds, or None if unavailable.

    A genuine ComfyUI child wrote the supervisor JSON itself, so its start time
    necessarily precedes the JSON's launched_at. A recycled pid (started later)
    is thereby rejected. Darwin and any failure return None (adoption degrades
    to liveness-only).
    """
    try:
        if os.name == "nt":
            return _win_pid_start_time(pid)
        if sys.platform.startswith("linux"):
            return _linux_pid_start_time(pid)
    except Exception:
        return None
    return None


def _validate_adoption(candidate_pid: int, cfg: dict, log_path: str) -> bool:
    """Return True if candidate_pid may be adopted as the new ComfyUI.

    Requires liveness; then, when both the JSON launched_at and the pid's start
    time are available, rejects a pid that started AFTER the JSON was written
    (pid reuse). If either is unavailable, accepts on liveness and logs degraded.
    """
    if not _pid_alive(candidate_pid, log_path):
        return False
    launched_at = cfg.get("launched_at")
    start_time = _pid_start_time(candidate_pid)
    if launched_at is None or start_time is None:
        _log(log_path, "adoption degraded: no start-time check (pid=%s)" % candidate_pid)
        return True
    if start_time > float(launched_at) + ADOPTION_START_SLACK_SECONDS:
        _log(log_path,
             "Rejecting recycled pid %s (start=%.0f > launched_at=%.0f + slack)"
             % (candidate_pid, start_time, float(launched_at)))
        return False
    return True


# ---------------------------------------------------------------------------
# Child launch (extracted from _process_crash) + pre-launch port-free wait
# ---------------------------------------------------------------------------

def _parse_port(cmdline: list) -> "int | None":
    """Parse --port from a cmdline list. Default 8188 for a bare ComfyUI start;
    None only when there is no cmdline at all (nothing to launch)."""
    if not cmdline:
        return None
    for i, tok in enumerate(cmdline):
        if tok == "--port" and i + 1 < len(cmdline):
            try:
                return int(cmdline[i + 1])
            except (ValueError, TypeError):
                return 8188
        if isinstance(tok, str) and tok.startswith("--port="):
            try:
                return int(tok.split("=", 1)[1])
            except (ValueError, TypeError):
                return 8188
    return 8188


def _port_in_use(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", int(port))) == 0
    except OSError:
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


def _wait_port_free(cfg: dict, log_path: str) -> bool:
    """Bounded pre-launch wait until nobody is listening on the ComfyUI port.

    Returns True when the port is free to bind (already free, freed within the
    timeout, or there is no port to wait on) and False when a LIVE listener STILL
    owns it at timeout.

    On timeout with the port still owned we do NOT "launch anyway" into an
    owned port -- that would manufacture a doomed duplicate. Returning False
    lets the caller skip the duplicate launch (the port-already-owned
    discriminant). A genuine crash leaves the port free (connect_ex refused), so
    this returns True quickly and normal relaunch proceeds.
    """
    port = _parse_port(cfg.get("cmdline", []))
    if port is None:
        return True
    waited = 0.0
    interval = 0.5
    while waited < PORT_FREE_TIMEOUT_SECONDS:
        if not _port_in_use(port):
            return True
        time.sleep(interval)
        waited += interval
    _log(log_path,
         "Port %s still owned by a live listener after %ds  -  NOT launching a "
         "duplicate (009/015)" % (port, PORT_FREE_TIMEOUT_SECONDS))
    return False


# LOCKSTEP with app_control.HARD_ERROR_MODE /
# CREATE_DEFAULT_ERROR_MODE (pinned equal by tests/test_sac_hang.py). Inline, not
# _load_sibling: the relaunch path must not exec another file per launch.
_HARD_ERROR_MODE = 0x0001 | 0x0002 | 0x8000   # FAILCRITICAL | NOGPFAULTERRORBOX | NOOPENFILEERRORBOX
_CREATE_DEFAULT_ERROR_MODE = 0x04000000
_ERROR_MODE_LOGGED = False


def _set_child_error_mode(log_path: str, kernel32=None) -> "int | None":
    """OR the hard-error bits into THIS process's error mode, which every child
    inherits, so a SAC-blocked DLL fails its import instead of opening a modal
    "Bad Image" dialog. Windows only (or an injected kernel32); never raises;
    logged once per supervisor."""
    global _ERROR_MODE_LOGGED
    if kernel32 is None and os.name != "nt":
        return None
    mode = None
    try:
        if kernel32 is None:
            import ctypes  # local import: only reachable on os.name == "nt"
            kernel32 = ctypes.windll.kernel32
        prev = int(kernel32.SetErrorMode(_HARD_ERROR_MODE))
        mode = prev | _HARD_ERROR_MODE
        kernel32.SetErrorMode(mode)
    except Exception as exc:
        _log(log_path, "Child error mode not set (%s)" % type(exc).__name__)
        return None
    if not _ERROR_MODE_LOGGED:
        _ERROR_MODE_LOGGED = True
        _log(log_path, "Child error mode 0x%04x (no hard-error dialogs)" % mode)
    return mode


OWNER_FREE_WAIT_S = 35.0    # the old child lets go of the lease as it exits


def _launch_child(cfg: dict, json_path: str, log_path: str, state: dict,
                  wait_for_port: bool = True, extra_env: "dict | None" = None,
                  origin: str = "relaunch") -> str:
    """Launch a fresh ComfyUI from the JSON cmdline. Returns 'restarted',
    'port_owned' (port still owned by a live listener -- skipped, no
    duplicate spawned), 'no_cmdline', or 'error'. Waits for the listen port to
    free first when wait_for_port is True (the relaunch settle-guard).

    wait_for_port defaults to True on EVERY relaunch path, including plain
    crash-backoff, so a relaunched child cannot race the crashed child's
    not-yet-released listener on 8188. Only tests pass
    wait_for_port=False, to stay decoupled from whatever else is bound to 8188
    on the test host."""
    if wait_for_port:
        # If the port is STILL owned by a live listener after the bounded
        # wait, DO NOT launch a duplicate into it. Skip and let the monitor's
        # adopt-wait pick up the instance that already owns 8188.
        if not _wait_port_free(cfg, log_path):
            _log(log_path, "Skipping relaunch: ComfyUI port already owned (015)")
            return "port_owned"
    # The ONE spawn site asks the ONE owner first. A ComfyUI that holds the
    # lease (the user started it, or our old child has not let go yet) means:
    # do not start another. Same discriminant as the port check above.
    _port_l = _parse_port(cfg.get("cmdline", [])) or 8188
    _data_l = os.path.dirname(os.path.abspath(json_path))
    _deadline_l = time.time() + OWNER_FREE_WAIT_S
    _child_l = cfg.get("comfyui_pid")
    _owner_l = _comfy_owner(_data_l, _port_l, log_path, own_child=_child_l)
    while _owner_l is not None and _owner_l.get("lease") and time.time() < _deadline_l:
        time.sleep(0.5)
        _owner_l = _comfy_owner(_data_l, _port_l, log_path, own_child=_child_l)
    if _owner_l is not None:
        _log(log_path, "Not starting ComfyUI: it is already starting or running here (pid %s, %s)"
             % (_owner_l.get("pid"), _owner_l.get("origin")))
        return "port_owned"

    python_exe = cfg.get("python_exe", sys.executable)
    cmdline = cfg.get("cmdline", [])
    cwd = cfg.get("cwd", os.getcwd())
    env_snapshot = cfg.get("env_snapshot", {})

    if not cmdline:
        _log(log_path, "No cmdline in JSON  -  cannot restart")
        return "no_cmdline"

    env = os.environ.copy()
    env.update(env_snapshot)
    # ComfyUI adds its own allocator entry on start;
    # one inherited from this process's environ (spawned from inside ComfyUI) or
    # from a JSON an older node wrote would make it grow per relaunch.
    _le = _load_sibling("launch_env")
    if _le is not None:
        _le.strip_comfy_alloc_entry(env)
    else:
        _log(log_path, "WARNING: runtime/launch_env.py did not load -- "
                       "PYTORCH_CUDA_ALLOC_CONF is passed on unstripped")
    # _COMCON_WS_STARTED is a retired double-load guard (the guard is now a
    # per-interpreter sys.modules claim); a supervisor that inherited it from
    # an older node's process must not hand it on to a relaunched child.
    env.pop("_COMCON_WS_STARTED", None)
    # Per-LAUNCH facts (the boot-recover launch sets
    # COMCON_AUTOSTARTED_AT). Deliberately not persisted to the JSON, so a later
    # crash relaunch is not labelled "auto-started after reboot".
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})
    # who started this child (ownership.claim reads it in prestartup): a supervisor
    # child that loses the lease yields instead of becoming a second ComfyUI
    env["COMCON_ORIGIN"] = origin

    # Re-apply the auto-launch suppression here, NOT only at capture. This is
    # deliberately not redundant: a comcon_supervisor.json written by an OLDER
    # node carries no suppression, and this supervisor reads that record.
    # Without this site those installs would keep opening a browser tab on
    # every relaunch. Idempotent, so applying it twice is a no-op.
    #
    # Self-heal: when ComfyUI has proven it REJECTS the flag, relaunch
    # WITHOUT it. A browser tab per relaunch is mildly annoying and fully
    # working; a crash-looping worker is neither.
    _suppress = not bool(cfg.get("disable_auto_launch_unsupported"))
    _script_args = sanitize_relaunch_cmdline(cmdline[1:], suppress_auto_launch=_suppress)

    # Restore `-s` BEFORE the script path. sys.argv cannot carry it, so the
    # node captured it into the JSON.
    args = apply_interpreter_flags(python_exe, _script_args, cfg.get("interpreter_flags"))
    state["launched_with_disable_auto_launch"] = _suppress
    kw: dict = dict(cwd=cwd, env=env)

    # ── InheritedOutputSink: RENDER ─────────────────────────────────────────
    # ONE policy, two thin adapters. The child renders into the surface this
    # supervisor was BORN holding; it never manufactures a new one. `new_console`
    # is False for every input by construction, and the divergence detector
    # (tests/test_one_window_sink.py) fails if any branch introduces
    # CREATE_NEW_CONSOLE. Born attached, the visible closable window is the one
    # already on screen, and its CTRL_CLOSE_EVENT -> stop-intent path fires on it.
    _sink_kind = cfg.get("output_sink") or SINK_HEADLESS
    _plan = render_plan(_sink_kind, os.name, _inherited_fds_valid())
    assert not _plan["new_console"], "relaunch must never create a new surface"
    kw["stdin"] = subprocess.DEVNULL

    # Resolved as a single flag rather than nested branches, because the Windows
    # CONOUT$ open can FAIL and must then fall through to the log floor (setting
    # it inside the `if` would never reach the `else`: a silent no-output
    # relaunch).
    _console_fh = None
    _rendered_into_sink = False
    _log_fh = None
    _comfy_log_offset = None

    if _plan["use_inherited"]:
        if os.name == "nt":
            # We are ATTACHED to the console (born detach=False) but our own
            # handles are NUL (born silent). Hand the child the console's screen
            # buffer EXPLICITLY via CONOUT$ rather than letting it inherit our
            # NUL -- inheritance here would give a visible, permanently BLANK
            # window. No creationflags: the child joins the console we hold.
            _console_fh = _open_console_sink(log_path)
            if _console_fh is not None:
                kw["stdout"] = _console_fh
                kw["stderr"] = _console_fh
                kw["close_fds"] = True
                _rendered_into_sink = True
        else:
            fd_out, fd_err = _HELD_FDS
            if fd_out is not None and fd_err is not None:
                kw["stdout"] = fd_out
                kw["stderr"] = fd_err
                # close_fds STAYS True. Python dup2s an explicitly-passed fd onto
                # the child's 1/2 and exempts it from the close sweep, so the held
                # sink survives exec without leaking every other descriptor we
                # hold. close_fds=False would
                # hand ComfyUI our log handle, the IPC socket and anything else.
                kw["close_fds"] = True
                _rendered_into_sink = True

    if not _rendered_into_sink:
        # LOG FLOOR, and also the DEGRADED path -- reached when
        # the sink was headless OR was inherited but could not be opened. We do
        # NOT spawn a terminal: that would make the emulator the supervisor's
        # child and ComfyUI a grandchild, so proc.poll() would stop describing
        # ComfyUI -- breaking crash detection (false crashes -> relaunch storms)
        # and the remote stop (_terminate_child would kill the terminal).
        # Visibility must not be bought with process-tracking. And never, on any
        # path, a new console.
        _log_fh = _open_comfy_log(os.path.dirname(log_path), log_path)
        if _log_fh is not None:
            kw["stdout"] = _log_fh
            kw["stderr"] = subprocess.STDOUT
            # Where THIS launch's output starts, so an early
            # exit scans only its own lines (persisted in the JSON below).
            try:
                _comfy_log_offset = os.path.getsize(
                    os.path.join(os.path.dirname(log_path), _COMFY_LOG_FILE))
            except OSError:
                _comfy_log_offset = None
        else:
            kw["stdout"] = subprocess.DEVNULL
            kw["stderr"] = subprocess.DEVNULL
        kw["close_fds"] = True
        if os.name == "nt":
            # A supervisor with no console of its own (pythonw boot hook, or a headless birth) that
            # spawns python.exe WITHOUT flags makes Windows allocate a brand-new
            # console for ComfyUI -- a visible window its output never reaches,
            # i.e. permanently BLANK. On the log floor ComfyUI's output is in the
            # log by definition, so it runs with a HIDDEN console instead
            # (CREATE_NO_WINDOW; its own git/pip children inherit it rather than
            # each flashing a window). Still no new surface.
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    if _plan["new_session"]:
        # POSIX detachment is orthogonal to the sink: it is what survives the
        # launching shell exiting.
        kw["start_new_session"] = True
    # The child inherits OUR error mode, so a SAC-blocked DLL fails its import
    # ([WinError 4551]) instead of parking ComfyUI's main thread in a modal
    # "Bad Image" dialog.
    # CREATE_DEFAULT_ERROR_MODE would drop that inheritance: never pass it.
    _set_child_error_mode(log_path)
    assert not (int(kw.get("creationflags", 0)) & _CREATE_DEFAULT_ERROR_MODE), \
        "the child must inherit the hard-error mode"
    try:
        proc = subprocess.Popen(args, **kw)
        # Retain the handle so _pid_alive can
        # poll()/reap this child instead of relying on os.kill (which stays
        # true for a zombie and deadlocks the monitor loop on the 2nd crash).
        _PROC_MAP[proc.pid] = proc
        state["attempt_start_time"] = time.time()
        _log(log_path, f"Launched ComfyUI PID {proc.pid}")
        cfg["comfyui_pid"] = proc.pid
        cfg["launch_id"] = uuid.uuid4().hex
        cfg["launched_at"] = time.time()
        # The copied dict still carries the PREVIOUS child's exact identity;
        # paired with the new pid it would read as pid reuse. Drop it (the new
        # child rewrites its own record at import; wall-clock covers the gap).
        cfg.pop("boot_id", None)
        cfg.pop("start_ticks", None)
        # None when output is not captured (console sink) --
        # then there is nothing of this launch to scan. The node rewrites this
        # JSON at import, dropping the key: an exit AFTER the node loaded is not
        # an import-time block, so it is correctly not scanned.
        if _comfy_log_offset is not None:
            cfg["comfy_log_offset"] = _comfy_log_offset
        else:
            cfg.pop("comfy_log_offset", None)
        _write_json(json_path, cfg)
        # The log floor is never the user-visible end state. Boot recovery opens its own, with its banner.
        if not _rendered_into_sink and "COMCON_AUTOSTARTED_AT" not in (extra_env or {}):
            _open_viewer_once(os.path.dirname(log_path), log_path, _comfy_log_offset or 0,
                              proc.pid, reason="relaunch")
        # Windows: dismiss the launcher `.bat`'s trailing `pause` ONCE, after the
        # first relaunch that actually started. Gated to once per supervisor so a
        # relaunch storm cannot spam synthetic keystrokes into the console.
        # Cosmetic and best-effort: it only tidies a stale "Press any key"
        # prompt, so failure is logged and ignored rather than affecting the
        # relaunch verdict.
        global _PAUSE_DISMISSED
        if (
            os.name == "nt"
            and not _PAUSE_DISMISSED
            and _rendered_into_sink   # only meaningful in a SHARED console
        ):
            _PAUSE_DISMISSED = True
            if _dismiss_pause_prompt(log_path):
                _log(log_path, "Dismissed launcher pause prompt in the shared console")
        return "restarted"
    except Exception as exc:
        _log(log_path, f"Relaunch failed: {exc}")
        return "error"
    finally:
        # Close OUR copies of the handles we handed the child. Popen has already
        # duplicated them into the child, so closing here does not affect it --
        # but not closing would leak one console handle (and one log handle) per
        # relaunch, and this loop can run for the life of the machine.
        for _fh in (_console_fh, _log_fh):
            if _fh is not None:
                try:
                    _fh.close()
                except OSError:
                    pass


def _terminate_child(pid: int, log_path: str) -> None:
    """Terminate a ComfyUI child on behalf of an IPC stop/restart.

    Handle-owned child: proc.terminate() + wait(10s), escalate proc.kill().
    Non-map POSIX: SIGTERM then SIGKILL after 10s. Non-map Windows: ctypes
    OpenProcess(PROCESS_TERMINATE) + TerminateProcess (NEVER os.kill on nt)."""
    # Stamp OUR release. Only a reappearance that follows this, and
    # follows it fast, is evidence of a competing manager.
    global _LAST_RELEASE_AT
    _LAST_RELEASE_AT = time.time()
    # Reap race: record OUR termination before sending anything, so the exit
    # it causes is never read as a crash, whichever thread reaps the code.
    try:
        _TERMINATED_BY_US[int(pid)] = time.time()
    except (TypeError, ValueError):
        pass
    proc = _PROC_MAP.get(pid)
    if proc is not None:
        try:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except Exception:
                proc.kill()
            _log(log_path, f"Terminated child PID {pid} (handle)")
        except Exception as exc:
            _log(log_path, f"Error terminating child PID {pid}: {exc}")
        _PROC_MAP.pop(pid, None)
        return
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = (
                wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
            )
            handle = kernel32.OpenProcess(_WIN_PROCESS_TERMINATE, False, int(pid))
            if not handle:
                _log(log_path, f"Could not open PID {pid} for terminate")
                return
            try:
                kernel32.TerminateProcess(handle, 1)
                _log(log_path, f"TerminateProcess sent to PID {pid}")
            finally:
                kernel32.CloseHandle(handle)
        except Exception as exc:
            _log(log_path, f"Error terminating PID {pid}: {exc}")
        return
    # POSIX, not a handle-owned child.
    import signal as _sig
    try:
        os.kill(pid, _sig.SIGTERM)
    except OSError as exc:
        _log(log_path, f"SIGTERM to PID {pid} failed: {exc}")
        return
    waited = 0.0
    while waited < 10.0:
        if not _pid_alive(pid, log_path):
            _log(log_path, f"PID {pid} exited after SIGTERM")
            return
        time.sleep(0.5)
        waited += 0.5
    try:
        os.kill(pid, _sig.SIGKILL)
        _log(log_path, f"Escalated to SIGKILL for PID {pid}")
    except OSError:
        pass


def _await_handoff_successor(json_path: str, old_pid, log_path: str,
                             _sleep=time.sleep, _now=time.time) -> bool:
    """Windows: old_pid handed over to its successor via os.execv.

    True as soon as the successor is visible -- the JSON records a DIFFERENT,
    validated live pid (its bootstrap ran), or a live listener already serves the
    ComfyUI port. False after HANDOFF_WAIT_SECONDS with neither: the successor
    died during startup, so the caller falls back to normal crash recovery.
    """
    deadline = _now() + HANDOFF_WAIT_SECONDS
    while True:
        cfg = _read_json(json_path)
        new_pid = cfg.get("comfyui_pid")
        if new_pid and new_pid != old_pid and _validate_adoption(new_pid, cfg, log_path):
            _log(log_path, "Exec hand-off: successor ComfyUI pid %s is up" % new_pid)
            return True
        port = _parse_port(cfg.get("cmdline", []))
        if port is not None and _port_in_use(port):
            _log(log_path, "Exec hand-off: port %s already served by the successor" % port)
            return True
        if _now() >= deadline:
            return False
        _sleep(2)


# ---------------------------------------------------------------------------
# Core crash-handling decision (exported for unit tests)
# ---------------------------------------------------------------------------

def _process_crash(data_dir: str, log_path: str, old_pid: int, state: dict) -> str:
    """Process one ComfyUI exit event.

    state keys: 'attempts' (int), 'attempt_start_time' (float | None).
    Returns one of: 'graceful', 'graceful_stop', 'disabled', 'macos',
                    'mount_skip', 'halted', 'restarted', 'restart_intent',
                    'port_owned', 'no_cmdline', 'error', 'os_shutdown',
                    'logout' (pause, not exit).

    'graceful_stop' is returned ONLY for a JSON stop
    intent (action=="stop") on a non-crashed child; it signals _monitor_loop to
    EXIT the supervisor. Every other graceful/idle producer keeps 'graceful' and
    the loop keeps waiting (never exits). See the nonzero-exit guard below.
    """
    sentinel_path = os.path.join(data_dir, _SENTINEL_FILE)
    json_path = os.path.join(data_dir, _JSON_FILE)
    halted_path = os.path.join(data_dir, _HALTED_FILE)

    # The real exit code of the MAP-OWNED child we just reaped (None for an
    # adopted child whose code is unknowable). A nonzero code proves a CRASH and
    # overrides a graceful-stop intent written during the failure unwind.
    exit_code = _EXIT_CODES.pop(old_pid, None)
    # Reap race: did WE terminate this child (IPC stop/restart)? Then its
    # nonzero code is our own signal, not a crash -- regardless of which thread
    # reaped it. Only a FRESH pid-matched intent (below) turns this into a stop.
    _stamp = _TERMINATED_BY_US.pop(old_pid, None)
    # Expires with the intent TTL: a stale stamp (pid reused much later) must
    # never excuse a genuine crash.
    terminated_by_us = _stamp is not None and (time.time() - _stamp) <= INTENT_TTL_SECONDS
    # Evidence only -- never changes what happens next.
    if not terminated_by_us:
        _scan_app_control_block(data_dir, log_path, json_path, exit_code)

    # ── self-heal: did ComfyUI REJECT --disable-auto-launch? ────────
    # argparse answers an unknown argument with SystemExit(2) -- immediate and
    # non-zero. A real ComfyUI failure takes far longer than FLAG_PROBE_WINDOW_S
    # (imports, torch, custom nodes), so a FAST non-zero exit right after we
    # added the flag is the signature. TWO consecutive strikes, not one, so a
    # genuine fast crash (bad model, OOM at import) cannot disarm a correct flag.
    if state.get("launched_with_disable_auto_launch") and exit_code not in (None, 0):
        _started = state.get("attempt_start_time")
        _lived = (time.time() - _started) if _started else None
        if _lived is not None and _lived < FLAG_PROBE_WINDOW_S:
            state["flag_strikes"] = int(state.get("flag_strikes", 0)) + 1
            _log(log_path,
                 "ComfyUI exited in %.1fs with code %s while %s was set "
                 "(strike %d/%d)" % (_lived, exit_code, DISABLE_AUTO_LAUNCH,
                                     state["flag_strikes"], FLAG_PROBE_STRIKES))
            if state["flag_strikes"] >= FLAG_PROBE_STRIKES:
                _cfg_now = _read_json(json_path)
                _cfg_now["disable_auto_launch_unsupported"] = True
                _write_json(json_path, _cfg_now)
                state["flag_strikes"] = 0
                _log(log_path,
                     "This ComfyUI REJECTS %s -- disabling that flag permanently "
                     "for this install and relaunching WITHOUT it. A browser tab "
                     "may open on each restart; that is far better than a worker "
                     "that cannot start." % DISABLE_AUTO_LAUNCH)
        else:
            state["flag_strikes"] = 0
    elif exit_code in (None, 0):
        state["flag_strikes"] = 0

    # What the supervisor can actually SAY about this exit. Default "no
    # stop/restart intent recorded" -- the signature of an external kill as much
    # as of a genuine crash. The supervisor cannot tell those apart, so it
    # reports the evidence and never asserts a fault that was not established.
    _exit_evidence = "no stop/restart intent recorded"

    # Primary signal: graceful-stop INTENT file.
    # LOCKSTEP: intent schema duplicated in core/supervisor_link.py.
    kind, intent = _read_intent(sentinel_path)
    if kind == "legacy":
        # Empty/unparseable file = bare legacy sentinel.
        _log(log_path, "Legacy graceful-stop sentinel found  -  not restarting")
        _clear_intent_file(sentinel_path)
        return "graceful"
    if kind == "json":
        intent_pid = intent.get("pid")
        action = intent.get("action", "stop")
        source = intent.get("source")
        try:
            age = time.time() - float(intent.get("written_at", 0) or 0)
        except (TypeError, ValueError):
            age = INTENT_TTL_SECONDS + 1  # unparseable timestamp = treat as stale
        pid_ok = (intent_pid is None) or (intent_pid == old_pid)
        if pid_ok and age <= INTENT_TTL_SECONDS:
            _clear_intent_file(sentinel_path)
            if action == "restart":
                # Explicit user restart wins: attempts reset, backoff skipped,
                # auto_restart_on_crash deliberately NOT consulted. Mount check
                # is still enforced.
                _log(log_path,
                     "Restart intent honoured (pid=%s source=%s)  -  relaunching"
                     % (intent_pid, source))
                r_cfg = _read_json(json_path)
                state["attempts"] = 0
                mcp = r_cfg.get("mount_check_path")
                if mcp and not os.path.exists(mcp):
                    _log(log_path, f"WARNING: mount_check_path '{mcp}' missing  -  delaying restart")
                    time.sleep(30)
                    return "mount_skip"
                res = _launch_child(r_cfg, json_path, log_path, state, origin="restart")
                return "restart_intent" if res == "restarted" else res
            # Honor a graceful stop only when the
            # child did NOT crash. A MAP-OWNED child that exited with a nonzero
            # return code (CUDA-init failure / port conflict unwinding via
            # sys.exit(1), which writes an atexit/excepthook stop intent) is a
            # genuine CRASH; the stop intent must NOT suppress its relaunch. An
            # adopted child has no captured code (None) -> graceful stands.
            #
            # Carve-out: the ONE nonzero code that is NOT a crash is
            # STATUS_CONTROL_C_EXIT (0xC000013A) -- Windows' default CTRL_CLOSE
            # terminator. When the user closes a relaunched (map-owned) child's
            # console, our handler returns False, Windows kills it with exactly
            # this code, and the plain nonzero-exit rule would relaunch it (the
            # window pops back). Treat that ONE
            # code as an intentional stop, but ONLY when paired with a FRESH
            # (pid_ok + age<=TTL already enforced above), pid-matched,
            # console_close-sourced stop intent. A genuine crash never exits with
            # this precise value, and 0xC000013A WITHOUT a console_close intent (or
            # any OTHER nonzero rc) still falls through to relaunch.
            _is_console_close_terminate = (
                exit_code is not None
                and (exit_code & 0xFFFFFFFF) == _STATUS_CONTROL_C_EXIT
                and action == "stop"
                and source == "console_close"
            )
            if action == "handoff":
                # Windows: the old pid handed over (os.execv) to its own
                # successor (ComfyUI-Manager Restart). Not a crash, not a stop:
                # wait for the successor, then let the monitor adopt it. Only if
                # it never shows up does the normal crash path below relaunch.
                _log(log_path,
                     "Exec hand-off intent (pid=%s source=%s)  -  waiting for the "
                     "successor ComfyUI, not relaunching" % (intent_pid, source))
                if _await_handoff_successor(json_path, old_pid, log_path):
                    state["attempts"] = 0
                    return "graceful"
                _log(log_path,
                     "Exec hand-off: no successor within %ds  -  treating as a crash"
                     % HANDOFF_WAIT_SECONDS)
                _exit_evidence = "exec hand-off, successor never appeared"
                # Fall through to the normal crash/relaunch path below.
            elif (exit_code is not None and exit_code != 0 and not _is_console_close_terminate
                    and not terminated_by_us):
                _log(log_path,
                     "Stop intent present but map-owned child exited rc=%s (!=0) "
                     " -  treating as crash, relaunching (012)" % exit_code)
                # Fall through to the normal crash/relaunch path below.
            elif _is_console_close_terminate:
                _log(log_path,
                     "Console-close terminate (rc=STATUS_CONTROL_C_EXIT) with a "
                     "fresh console_close stop intent (pid=%s)  -  intentional "
                     "window close, not restarting (FLAG-1)" % intent_pid)
                return "graceful_stop"
            else:
                # A genuine user stop intent (action=="stop", e.g. the console CTRL_CLOSE
                # window-close) returns the DISTINCT "graceful_stop" so
                # _monitor_loop EXITS the supervisor -- an intentional stop must
                # not leave a headless comcon process resident forever. This is
                # the ONLY "graceful" producer that changes value: the legacy
                # bare-sentinel path above and the disabled/macos/port_owned
                # idlers still return "graceful" (they must NOT exit).
                # This else sits strictly AFTER the exit_code!=0 crash check -- a
                # crash-with-stale-stop-intent falls through to the relaunch path
                # below and never becomes a permanent stop.
                _log(log_path,
                     "Graceful stop intent honoured (pid=%s source=%s%s)  -  not restarting"
                     % (intent_pid, source,
                        (" reason=%s" % intent.get("reason")) if intent.get("reason") else ""))
                # INVARIANT (the stopped-process side): a USER stop must
                # leave the marker "stopped", or the boot hook would restart a
                # ComfyUI the user turned off (e.g. the node's marker write
                # failed). Shutdown/logout sources deliberately stay "running".
                if action == "stop" and source in _USER_STOP_SOURCES:
                    _reconcile_stopped_marker(data_dir, log_path)
                return "graceful_stop" if action == "stop" else "graceful"
        else:
            # Stale or mismatched: delete and fall through to the normal crash path.
            _log(log_path,
                 "Stale/mismatched intent ignored (action=%s pid=%s age=%.0fs)"
                 % (action, intent_pid, age))
            _clear_intent_file(sentinel_path)
            # Remember WHY we are about to relaunch so the relaunch line can
            # report evidence instead of asserting a crash. Deliberately NOT
            # treated as intentional -- a stale intent is exactly the shape a
            # crash-shortly-after-a-stop takes, and permission to record an
            # intended stop is never permission to HIDE a crash.
            _exit_evidence = "stale intent (action=%s, age=%.0fs)" % (action, age)

    # ── Re-read config so toggle changes while node was alive are honoured ──
    cfg = _read_json(json_path)

    if not cfg.get("auto_restart_on_crash", True):
        _log(log_path, "auto_restart_on_crash=false  -  skipping restart")
        return "disabled"

    # ── ANY managed launch context  -  explicit log, never a silent no-op.
    #    The legacy `macos_desktop_electron` value is still matched so records
    #    written by older nodes keep deferring.
    if _is_managed_context(cfg.get("launch_context")):
        _log(log_path,
             "auto-restart deferred: launch_context=%s (this ComfyUI is managed "
             "by another process manager)" % cfg.get("launch_context"))
        return "macos"

    # ── a previously CONFIRMED external manager. The verdict expires
    #    (TTL) and resets on a fingerprint change, both applied on read.
    _ext_state = _read_external_state(data_dir, cfg, time.time())
    if _external_manager_active(_ext_state):
        _log(log_path,
             "auto-restart deferred: an external process manager was confirmed "
             "(%d qualifying recurrences). Re-evaluated after the TTL."
             % EXTERNAL_RESTART_RECURRENCE_N)
        return "managed_externally"

    # ── mount check ─────────────────────────────────────────────────────────
    mcp = cfg.get("mount_check_path")
    if mcp and not os.path.exists(mcp):
        _log(log_path, f"WARNING: mount_check_path '{mcp}' missing  -  delaying restart")
        time.sleep(30)
        return "mount_skip"

    # ── port-already-owned guard (skip relaunch if a live listener serves
    #    the ComfyUI port). old_pid is dead (it just exited), so ANY live listener
    #    on the port is necessarily a DIFFERENT, fresh instance already serving
    #    ComfyUI -- e.g. start.sh's `fuser -k 8188` killed the adopted child while
    #    the intent was pid-bound to an OLDER pid (mismatched -> we fell through
    #    here), and a fresh instance is already up. Relaunching now would spawn a
    #    DUPLICATE. The discriminating signal is "is someone already serving the
    #    port", NOT widening pid-intent matching. Treat port-owned as not-a-crash
    #    and let the monitor's adopt-wait bind the instance that owns the port.
    #    A genuine crash leaves the port free (connect refused), so this is a
    #    no-op on the normal relaunch path.
    _port = _parse_port(cfg.get("cmdline", []))
    if _port is not None and _port_in_use(_port):
        _log(log_path,
             "Port %s already served by a live listener (old pid %s is dead)  - "
             " not relaunching; entering adopt-wait (009)" % (_port, old_pid))
        # COUNT, do not branch. The adopt-wait path above is the
        # CORRECT handling of a one-time manual restart (the user double-clicked
        # the .bat during our backoff, or restarted after a remote Stop) and it
        # returns "port_owned" as before.
        #
        # We only tally when this reappearance is CAUSALLY LINKED to our own
        # action and arrived faster than a human could act. A plain crash the
        # user then recovered from is neither, and must never count.
        _now = time.time()
        _released = _LAST_RELEASE_AT
        if _released and (_now - _released) <= EXTERNAL_RESTART_WINDOW_S:
            _note_external_restart(data_dir, cfg, _now, log_path)
        return "port_owned"

    # ── Reset backoff counter if last launch lived long enough ──────────────
    now = time.time()
    if state.get("attempt_start_time") is not None:
        if now - state["attempt_start_time"] >= ALIVE_THRESHOLD_SECONDS:
            _log(log_path, "Alive ≥10 min after restart  -  resetting backoff counter")
            state["attempts"] = 0
            # The same "healthy" notion, reused -- a long-lived run that was OURS is evidence nobody
            # is fighting us.
            _clear_external_tally(data_dir, cfg, now, log_path)

    # ── Halt guard: after MAX_ATTEMPTS consecutive failures ───────────
    if state["attempts"] >= MAX_ATTEMPTS:
        reason = f"Halted after {MAX_ATTEMPTS} consecutive failed restarts"
        _log(log_path, reason)
        _write_json(halted_path, {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "reason": reason,
            "attempts": state["attempts"],
        })
        # Tell the dashboard it stopped trying (otherwise a halted relaunch
        # looks like the generic "hasn't come back yet"). Best effort, bounded by the POST
        # timeout; never raises.
        try:
            _post_supervisor_status(data_dir, {
                "stage": "halted", "elapsed_s": 0,
                "launch_id": str(cfg.get("launch_id") or ""),
                "sac_state": None, "blocks": [],
            }, log_path, on_command=lambda c: _obey_supervisor_command(c, data_dir, log_path, halted=True))
        except Exception as _hexc:
            _log(log_path, "Supervisor halted status not sent (%s)" % type(_hexc).__name__)
        return "halted"

    # ── an OS shutdown is not a crash ───────────────────────────────────────
    _teardown = _os_shutting_down()
    if _teardown:
        _log(log_path,
             "ComfyUI exited while %s  -  not relaunching "
             "(desired run state left unchanged for boot recovery)"
             % _teardown_label(_teardown))
        return _teardown_result(_teardown)

    # ── Backoff delay then relaunch ──────────────────────────────────────────
    delay = BACKOFF[state["attempts"]]
    state["attempts"] += 1
    # The log line states only what was observed (rc plus the evidence), not
    # "crash": the same relaunch also follows an external kill or a node
    # update's own restart, and a bare "Restart attempt" would read as a crash
    # history. The relaunch itself is the same in every case.
    _log(log_path,
         "Relaunching: rc=%s, %s  -  restart attempt %d/%d in %ds"
         % (exit_code, _exit_evidence, state['attempts'], MAX_ATTEMPTS, delay))
    time.sleep(delay)

    # Re-check AFTER the backoff: the decision can precede the OS's shutdown
    # announcement and the launch follow it -- only this second look catches that.
    _teardown = _os_shutting_down()
    if _teardown:
        _log(log_path,
             "%s during the restart backoff  -  relaunch "
             "cancelled (desired run state left unchanged for boot recovery)"
             % ("User session began logging out" if _teardown == "logout"
                else "OS began shutting down"))
        return _teardown_result(_teardown)

    # A remote Stop that arrived DURING the backoff (the child
    # was already dead, so stop_child only wrote the intent) must win over the
    # relaunch. Re-read the intent now: fresh, pid-matched stop -> honour it.
    _bk_kind, _bk_intent = _read_intent(sentinel_path)
    if _bk_kind == "json" and _bk_intent.get("action", "stop") == "stop":
        try:
            _bk_age = time.time() - float(_bk_intent.get("written_at", 0) or 0)
        except (TypeError, ValueError):
            _bk_age = INTENT_TTL_SECONDS + 1
        if _bk_intent.get("pid") in (None, old_pid) and _bk_age <= INTENT_TTL_SECONDS:
            _clear_intent_file(sentinel_path)
            _log(log_path,
                 "Stop requested during the restart backoff (source=%s)  -  relaunch "
                 "cancelled" % _bk_intent.get("source"))
            if _bk_intent.get("source") in _USER_STOP_SOURCES:
                _reconcile_stopped_marker(data_dir, log_path)
            return "graceful_stop"

    # Do NOT assume a crashed child already
    # freed the port. The main pid exiting does not guarantee the listener is
    # released - OS socket teardown lags, a lingering ComfyUI worker subprocess
    # can still hold the bind, and in the parent-died-child-survives case the
    # port stays occupied. Launching immediately then fails to bind, the fresh
    # ComfyUI exits, and that counts as another crash - spiralling the backoff
    # toward a needless halt. _wait_port_free is bounded and returns at once
    # when the port is already free, so waiting here is safe and self-healing.
    return _launch_child(cfg, json_path, log_path, state, wait_for_port=True)


# ---------------------------------------------------------------------------
# IPC listener (optional  -  JSON file is the source of truth)
# ---------------------------------------------------------------------------

def _handle_ipc_message(msg: dict, data_dir: str, log_path: str) -> None:
    """Dispatch one parsed IPC command. Extracted for unit testing.

    Message types:
      settings      -- live auto_restart_on_crash toggle (unchanged)
      reset_halt    -- clear the halt file (unchanged)
      stop_child    -- write a stop intent to disk THEN terminate the child
      restart_child -- write a restart intent to disk THEN terminate the child
    For stop_child/restart_child the intent write MUST complete before terminate
    is attempted: the durable record predates the kill, so even a hard
    termination is classified as intentional.
    """
    json_path = os.path.join(data_dir, _JSON_FILE)
    halted_path = os.path.join(data_dir, _HALTED_FILE)
    sentinel_path = os.path.join(data_dir, _SENTINEL_FILE)
    mtype = msg.get("type")

    if mtype == "settings":
        val = bool(msg.get("auto_restart_on_crash", True))
        cfg = _read_json(json_path)
        cfg["auto_restart_on_crash"] = val
        _write_json(json_path, cfg)
    elif mtype == "reset_halt":
        try:
            os.unlink(halted_path)
        except OSError:
            pass
    elif mtype in ("stop_child", "restart_child"):
        action = "restart" if mtype == "restart_child" else "stop"
        cfg = _read_json(json_path)
        pid = cfg.get("comfyui_pid")
        # A PLANNED stop says why (allowlisted,
        # so a stray client cannot write arbitrary text into the intent).
        reason = msg.get("reason") if msg.get("reason") in IPC_STOP_REASONS else None
        # Durable-first ordering: write intent BEFORE terminating.
        _write_intent_file(sentinel_path, action, pid, cfg.get("launch_id", ""), "ipc",
                           reason=reason)
        _log(log_path,
             "IPC %s: wrote intent (action=%s pid=%s%s) before terminate"
             % (mtype, action, pid, (" reason=%s" % reason) if reason else ""))
        if action == "stop" and reason == "takeover":
            _say_moved_old_window(log_path, pid=pid)
        if pid:
            _terminate_child(pid, log_path)
        else:
            _log(log_path, "IPC %s: no comfyui_pid in JSON  -  nothing to terminate" % mtype)


def _bind_ipc_socket(log_path: str, sleep=time.sleep, fast_s: float = 30.0):
    """Bind 127.0.0.1:17188, retrying while it is held: every 0.5 s for fast_s, then
    every 10 s for good. After a launcher take-over the old supervisor can still hold
    the port for a moment after its pid file is gone; a single silent bind attempt
    would leave the new supervisor with no IPC for life (dashboard Stop/Restart and
    the next take-over could not reach it)."""
    tried, logged, reminded = 0.0, False, 0.0
    while True:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind((_IPC_HOST, _IPC_PORT))
            srv.listen(5)
            srv.settimeout(1.0)
            if logged:
                _log(log_path, "IPC listener bound on %s:%d after %.0fs" % (_IPC_HOST, _IPC_PORT, tried))
            return srv
        except OSError as exc:
            srv.close()
            if not logged or tried - reminded >= 600:
                _log(log_path, "IPC port %s:%d busy (%s)  -  retrying%s" % (
                    _IPC_HOST, _IPC_PORT, exc, " (%.0fs so far)" % tried if logged else ""))
                logged, reminded = True, tried
        step = 0.5 if tried < fast_s else 10.0
        sleep(step)
        tried += step


_IPC_SERVER: dict = {"sock": None}


def _close_ipc_listener() -> None:
    """Let go of 17188 BEFORE the pid file goes: a launcher take-over treats a missing
    pid file as "supervisor gone" and the next supervisor binds the port right after."""
    srv, _IPC_SERVER["sock"] = _IPC_SERVER["sock"], None
    if srv is not None:
        try:
            srv.close()
        except OSError:
            pass


def _start_ipc_listener(data_dir: str, log_path: str) -> None:
    """Bind 127.0.0.1:17188 (retried while held); accept live settings pushes."""
    def _serve() -> None:
        srv = _bind_ipc_socket(log_path)
        _IPC_SERVER["sock"] = srv
        # Only the supervisor that HOLDS the port
        # writes the token, so one that never binds cannot replace the live one's.
        tok_mod = _load_sibling("core/ipc_token")
        token = None
        if tok_mod is None:
            _log(log_path, "IPC token module missing  -  every IPC command will be refused")
        else:
            try:
                token = tok_mod.write_new(data_dir)
            except OSError as exc:
                _log(log_path, "IPC token could not be written (%s)  -  every IPC command will be refused" % exc)
        while True:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                buf = _ipc_recv_until_deadline(conn)
                line = buf.split(b"\n")[0].decode("utf-8", errors="replace")
                if not line.strip():
                    continue            # a liveness probe (ipc_port_held / supervisor_up)
                msg = json.loads(line)
                if token is None and tok_mod is not None:
                    # the write failed at bind: try again, so one bad
                    # moment never leaves Stop/Restart/take-over refused for good
                    try:
                        token = tok_mod.write_new(data_dir)
                        _log(log_path, "IPC token written on retry")
                    except OSError as exc:
                        _log(log_path, "IPC token retry failed (%s)" % exc)
                if not isinstance(msg, dict) or tok_mod is None or not tok_mod.matches(token, msg.get("token")):
                    _log(log_path, "IPC %s REFUSED: no valid token (not this install's ComfyUI or "
                         "Comcon; e.g. a test run)" % (msg.get("type") if isinstance(msg, dict) else "?",))
                    continue
                _handle_ipc_message(msg, data_dir, log_path)
            except Exception as exc:
                _log(log_path, "IPC message ignored: %s" % (exc,))
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
    threading.Thread(target=_serve, daemon=True, name="supervisor-ipc").start()


# ---------------------------------------------------------------------------
# Staged progress surface for the slow post-crash restart window
# ---------------------------------------------------------------------------

def _build_staged_status_message(elapsed_sec: float) -> str:
    """Pure staged status for the post-relaunch adopt-wait window.

    Mirrors the editor's _buildStagedStatusMessage (frontend
    useEditorLoad.ts): a side-effect-free thresholded string, exported
    (underscore-prefixed) for unit testing and wired from _await_adoption's
    poll loop. Its job is to tell the operator WHY a post-crash restart is
    slow: ComfyUI reruns every custom node's prestartup script on each launch,
    which on a large install is a 2 to 3 minute wait. Without this the operator
    stares at a silent window, assumes ComfyUI hung, and kills it, which is the
    exact human action that manufactures a duplicate ComfyUI.

    Thresholds (seconds since the relaunch settle began):
      0 to 5     just relaunched
      5 to 25    process up, waiting for the server socket
      25 to 75   custom nodes importing (the normal slow part)
      75 to 150  still importing; large node packs run prestartup scripts
      >= 150     finishing; closing now only restarts the wait
    """
    if elapsed_sec < 5:
        return "Restarting ComfyUI..."
    if elapsed_sec < 25:
        return "Waiting for ComfyUI to come back up..."
    if elapsed_sec < 75:
        return "Loading custom nodes. This can take a minute or two."
    if elapsed_sec < 150:
        return ("Still loading custom nodes. Large node packs run a prestartup "
                "script on every launch. Please keep this window open.")
    return ("Almost there. ComfyUI is finishing custom-node startup; closing "
            "now would only restart the wait.")


def _write_progress_status(data_dir: str, message: str, elapsed_sec: float,
                           stage: "str | None" = None) -> None:
    """Best-effort atomic write of the adopt-wait staged status. NEVER raises.

    Additive surface only: the recovery/adoption control flow is byte-identical
    whether or not this write lands. A node-side reader
    (core.supervisor_link.read_supervisor_progress) surfaces it to the console.
    """
    path = os.path.join(data_dir, _PROGRESS_FILE)
    tmp = path + ".tmp"
    payload = {
        "message": message,
        "elapsed_sec": int(elapsed_sec),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if stage:
        payload["stage"] = stage  # "not_serving" (the watchdog)
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp, path)
    except OSError:
        pass


def _clear_progress_status(data_dir: str) -> None:
    """Best-effort removal of the progress file once ComfyUI is adopted."""
    try:
        os.unlink(os.path.join(data_dir, _PROGRESS_FILE))
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Adopt-wait (extracted from _monitor_loop for unit testing)
# ---------------------------------------------------------------------------

def _await_adoption(json_path: str, old_pid, log_path: str, state: dict) -> int:
    """Block until the supervisor JSON records an alive, VALIDATED ComfyUI pid,
    then adopt it. Returns the adopted pid.

    The current JSON pid is validated UNCONDITIONALLY on every cycle. Adoption
    is not gated on `new_pid != old_pid`: a doomed duplicate's bootstrap could
    rewrite the JSON to its OWN pid (which equalled the pid the monitor was
    waiting on), and such a gate would deadlock forever while the real,
    connected instance ran unsupervised. The dead self-launched pid can never
    validate as alive, so keying purely on liveness + the pid-reuse guard
    excludes it and still adopts the real instance the moment its (live) pid is
    what the JSON records. A dead/ghost pid never triggers adoption.
    """
    seen_ghosts: set = set()
    # Staged-status clock + the data dir the progress surface lives in.
    # json_path is <data_dir>/comcon_supervisor.json, so its parent IS data_dir.
    wait_started_at = time.time()
    data_dir = os.path.dirname(json_path)
    while True:
        nc = _read_json(json_path)
        new_pid = nc.get("comfyui_pid", old_pid)
        if _validate_adoption(new_pid, nc, log_path):
            _log(log_path, f"Adopted new ComfyUI PID {new_pid} (validated)")
            # The wait is over; drop the progress surface so a stale
            # "still loading" record never outlives the restart it described.
            _clear_progress_status(data_dir)
            state["attempts"] = 0
            # Baseline the liveness clock at adoption time. The
            # alive-long-enough backoff reset (_process_crash) measures
            # now - attempt_start_time; without this it keeps the previous
            # launch's timestamp, so the first crash of an adopted child is
            # always scored "alive >= 10 min" no matter how briefly it ran.
            state["attempt_start_time"] = time.time()
            return new_pid
        if new_pid not in seen_ghosts:
            _log(log_path, f"Ignoring ghost/stale JSON pid {new_pid}")
            seen_ghosts.add(new_pid)
        # Emit the staged progress line each cycle so the console can
        # tell the operator WHY the post-crash wait is long instead of them
        # assuming it hung. Best-effort; adoption control flow is unchanged.
        elapsed = time.time() - wait_started_at
        _write_progress_status(data_dir, _build_staged_status_message(elapsed), elapsed)
        time.sleep(5)


# ---------------------------------------------------------------------------
# Alive-but-not-serving watchdog
# ---------------------------------------------------------------------------
# ComfyUI can be ALIVE and never serve (e.g. its main thread sits in a modal
# "Bad Image" dialog). The monitor loop is liveness-only and the exit scan
# never runs for a hang, so nothing would say why the worker is offline. This watch runs inside the liveness loop. It never kills, restarts or
# otherwise changes what happens to ComfyUI -- evidence and a report only:
#   * staged grace derived from the node's own readiness ceiling
#     (core/comfy_ready.py STARTUP_READY_WAIT_S, the one master);
#   * each stage: the progress record (stage "not_serving"), and on Windows the
#     CodeIntegrity refusals + a visible "Bad Image" dialog -> the SAME
#     comcon_app_control.json record the node reports in WORKER_HELLO;
#   * from the second stage (or at once when a dialog is up): one best-effort
#     HTTPS POST to the backend (connection/protocol.py SUPERVISOR_STATUS_*),
#     because a ComfyUI that never comes up never sends a HELLO.
NOT_SERVING_STAGE_FRACTIONS = (2.0 / 15.0, 1.0 / 3.0, 1.0)   # 120 s / 300 s / 900 s at 15 min
NOT_SERVING_PROBE_S = 10.0
# After ComfyUI has served, keep asking it every HUNG_PROBE_S; no answer for
# HUNG_AFTER_S is reported like a stuck start (+ the command poll), so a
# dashboard Restart reaches a frozen ComfyUI.
HUNG_PROBE_S = 30.0
HUNG_AFTER_S = 120.0
SERVING_PROBE_TIMEOUT_S = 3.0
_STARTUP_READY_WAIT_FALLBACK_S = 900.0
SUPERVISOR_POST_TIMEOUT_S = 5.0
SUPERVISOR_POST_BACKOFF_S = (30, 60, 120, 300, 600)
_SUPERVISOR_STATUS_TTL_FALLBACK_S = 1800


def _startup_ready_wait_s() -> float:
    """core/comfy_ready.py STARTUP_READY_WAIT_S, read as a literal (this script
    cannot import the package). Fallback only if the file is unreadable."""
    try:
        import ast
        path = os.path.join(_NODE_ROOT, "core", "comfy_ready.py")
        with open(path, "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        for node in tree.body:
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and getattr(node.targets[0], "id", None) == "STARTUP_READY_WAIT_S"):
                return float(ast.literal_eval(node.value))
    except Exception:
        pass
    return _STARTUP_READY_WAIT_FALLBACK_S


def _not_serving_stages() -> tuple:
    total = _startup_ready_wait_s()
    return tuple(int(round(total * f)) for f in NOT_SERVING_STAGE_FRACTIONS)


def _load_protocol():
    """connection/protocol.py (pure data, no imports) -- the catalog master."""
    try:
        import importlib.util as _ilu
        path = os.path.join(_NODE_ROOT, "connection", "protocol.py")
        spec = _ilu.spec_from_file_location("_comcon_sibling_protocol", path)
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


def _parse_listen_host(cmdline: list) -> str:
    """Where to probe ComfyUI's server: its --listen address when that is a
    specific one, else loopback (the default, and the wildcard binds)."""
    host = None
    for i, tok in enumerate(cmdline or []):
        if tok == "--listen":
            nxt = cmdline[i + 1] if i + 1 < len(cmdline) else ""
            host = "" if (not nxt or str(nxt).startswith("-")) else str(nxt)
        elif isinstance(tok, str) and tok.startswith("--listen="):
            host = tok.split("=", 1)[1]
    host = (host or "").split(",")[0].strip()
    if host in ("", "0.0.0.0", "::", "[::]", "*"):
        return "127.0.0.1"
    return host.strip("[]")


def _serving(host: str, port: int, timeout: float = SERVING_PROBE_TIMEOUT_S) -> bool:
    """True when ComfyUI's server ANSWERS on the port, not just when the port
    accepts: the OS completes a connect on a frozen process's listening socket by
    itself. Any reply byte, or the server closing or resetting the
    connection (a TLS ComfyUI drops a plain request), is an answer; a timeout is not."""
    connected = False
    try:
        with socket.create_connection((host, int(port)), timeout=timeout) as s:
            connected = True
            s.settimeout(timeout)
            s.sendall(b"GET /comcon_probe HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
            s.recv(1)
            return True
    except (ConnectionResetError, BrokenPipeError):
        return connected
    except (OSError, ValueError):
        return False


def _read_worker_link(data_dir: str) -> dict:
    """server_url / worker_id / worker_token from comcon_config.json. The token
    is used for ONE request header and never logged."""
    cfg = _read_json(os.path.join(data_dir, "comcon_config.json"))
    return {
        "server_url": str(cfg.get("server_url") or "").strip(),
        "worker_id": str(cfg.get("worker_id") or "").strip(),
        "worker_token": str(cfg.get("worker_token") or "").strip(),
    }


def _obey_supervisor_command(command, data_dir: str, log_path: str, halted: bool = False) -> None:
    """A Restart queued from the dashboard. A halted supervisor
    has no child: clearing the halt resumes the monitor, which relaunches. Otherwise
    the existing restart path: intent first, then terminate. Either way the launch
    goes through _launch_child, so the window shows it."""
    if command != "restart":
        return
    _log(log_path, "Dashboard restart received (%s)" % ("halted" if halted else "not serving"))
    _handle_ipc_message({"type": "reset_halt" if halted else "restart_child"}, data_dir, log_path)


def _post_supervisor_status(data_dir: str, payload: dict, log_path: str,
                            _urlopen=None, timeout: float = SUPERVISOR_POST_TIMEOUT_S,
                            on_command=None) -> bool:
    """One best-effort HTTPS POST of `payload` to SUPERVISOR_STATUS_PATH.
    Returns True on a 2xx. Never raises; never logs the token or the body."""
    import urllib.error
    import urllib.parse
    import urllib.request
    link = _read_worker_link(data_dir)
    url, wid, tok = link["server_url"], link["worker_id"], link["worker_token"]
    if not (url and wid and tok) or tok in _PLACEHOLDER_TOKENS:
        _log(log_path, "Supervisor status not sent: this worker is not signed in yet")
        return False
    proto = _load_protocol()
    path_tmpl = getattr(proto, "SUPERVISOR_STATUS_PATH", None)
    if not path_tmpl:
        _log(log_path, "Supervisor status not sent: connection/protocol.py missing")
        return False
    if "://" not in url:
        url = "https://" + url
    if urllib.parse.urlsplit(url).scheme not in ("https", "http"):
        _log(log_path, "Supervisor status not sent: unsupported server_url scheme")
        return False
    if not _server_url_is_secure(url):
        _log(log_path, "Supervisor status not sent: server_url is not https")
        return False
    if on_command is not None:
        payload = dict(payload, polls=True)   # this sender obeys a queued command
    full = url.rstrip("/") + path_tmpl.format(worker_id=urllib.parse.quote(wid, safe=""))
    req = urllib.request.Request(
        full, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "X-Worker-Token": tok,
                 "User-Agent": "comcon-supervisor"},
    )
    if _urlopen is None:
        # TLS verification stays ON (urllib's default context). Redirects are
        # NOT followed: urllib re-sends custom headers on a redirect, so a 30x
        # (a misconfigured proxy, an https->http bounce, another host) would
        # carry the worker token along. A 30x is reported as refused instead.
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        _urlopen = urllib.request.build_opener(_NoRedirect).open
    try:
        with _urlopen(req, timeout=timeout) as resp:
            code = int(getattr(resp, "status", 0) or resp.getcode())
            command = None
            if on_command is not None and 200 <= code < 300:
                try:
                    command = json.loads(resp.read(4096) or b"{}").get("command")
                except (ValueError, AttributeError, OSError):
                    command = None
        ok = 200 <= code < 300
        if command in tuple(getattr(proto, "SUPERVISOR_COMMANDS", ())):
            try:
                on_command(command)
            except Exception as exc:
                _log(log_path, "Supervisor command failed (%s)" % type(exc).__name__)
        _log(log_path, "Supervisor status %s (HTTP %d, stage %s, %d block(s))"
             % ("sent" if ok else "refused", code, payload.get("stage"), len(payload.get("blocks") or [])))
        return ok
    except urllib.error.HTTPError as exc:
        _log(log_path, "Supervisor status refused (HTTP %s)" % exc.code)
        return False
    except Exception as exc:
        _log(log_path, "Supervisor status not sent (%s)" % type(exc).__name__)
        return False


class _NotServingWatch:
    """Per-monitored-pid watchdog; tick() is called from the liveness loop.

    Every collaborator is injectable so the unit test drives it with a fake
    clock, probe, evidence source and poster."""

    def __init__(self, data_dir: str, log_path: str, pid, cfg: dict, now: float,
                 stages=None, probe=None, evidence=None, poster=None, sac=None,
                 async_post: "bool | None" = None, poll_poster=None):
        self.data_dir, self.log_path, self.pid = data_dir, log_path, pid
        cmdline = cfg.get("cmdline") or []
        self.port = _parse_port(cmdline) or 8188
        self.host = _parse_listen_host(cmdline)
        launched = cfg.get("launched_at")
        try:
            launched = float(launched)
        except (TypeError, ValueError):
            launched = None
        # the clock starts at THIS launch when the record is plausible for it,
        # else at the moment we began watching
        self.started_at = launched if (launched and 0 <= now - launched < 86400) else now
        self.launch_id = str(cfg.get("launch_id") or "")
        self.roots = []
        try:
            mod = _load_sibling("app_control")
            if mod is not None:
                self.roots = mod.install_roots(str(cfg.get("cwd") or ""), str(cfg.get("python_exe") or ""))
        except Exception:
            self.roots = []
        self.stages = tuple(stages) if stages is not None else _not_serving_stages()
        self._probe = probe or _serving
        self._evidence = evidence
        self._poster = poster or (lambda payload: _post_supervisor_status(
            data_dir, payload, log_path,
            on_command=None if payload.get("stage") == "serving"
            else (lambda c: _obey_supervisor_command(c, data_dir, log_path))))
        self._sac = sac
        proto = _load_protocol()
        self.ttl = int(getattr(proto, "SUPERVISOR_STATUS_TTL_S", _SUPERVISOR_STATUS_TTL_FALLBACK_S))
        self.served = False
        self.stage = 0              # stages reached so far
        self._last_probe = None
        self._wrote_progress = False
        self._blocks: list = []
        self._post_due = None       # when the next POST may go
        self._post_failures = 0
        self._posted_any = False
        self._last_ok_post = None   # when a POST last succeeded
        self._retract = False       # a "serving" retraction is still owed
        # The real POST (DNS + TLS + up to SUPERVISOR_POST_TIMEOUT_S; name
        # resolution has no timeout at all) runs on a daemon thread so the
        # liveness loop -- crash detection -- never waits on the network. One
        # request in flight at a time; an injected test poster runs inline
        # unless async_post=True.
        self._async = (poster is None) if async_post is None else bool(async_post)
        self._inflight = None       # [thread, stage, result-holder]
        # The report + command poll while not serving, off this thread.
        self._poll_s = int(getattr(proto, "SUPERVISOR_POLL_S", 20))
        self._next_poll = now
        self._poll_poster = poll_poster
        self._poll_thread = None
        self._evidence_sent = {"sac_state": None, "blocks": []}  # what the last stage report carried
        # Served once, then stopped answering (see _watch_answers)
        self.hung = False
        self._unanswered_since = None
        self._last_answer_probe = None

    def _collect(self, now: float) -> list:
        if self._evidence is not None:
            return list(self._evidence(now - self.started_at + 60.0) or [])
        if os.name != "nt":
            return []
        mod = _load_sibling("app_control")
        if mod is None:
            return []
        # roots: only CodeIntegrity refusals that concern THIS install (a SAC
        # block of some unrelated program on the PC is not ComfyUI's).
        return mod.not_serving_evidence(now - self.started_at + 60.0, now=now,
                                        roots=self.roots)

    def _sac_state(self):
        if self._sac is not None:
            return self._sac()
        mod = _load_sibling("app_control")
        return mod.read_sac_state() if mod is not None else None

    def _display(self, blocks: list) -> list:
        mod = _load_sibling("app_control")
        if mod is None:
            return [dict(b, path="") for b in blocks]
        return mod.with_display_paths(blocks, self.roots)

    def _maybe_poll(self, now: float) -> None:
        if self._poll_poster is None and not self._async:
            return  # an injected inline poster: the stage reports alone are under test
        if now < self._next_poll or (self._poll_thread is not None and self._poll_thread.is_alive()):
            return
        self._next_poll = now + self._poll_s
        self._posted_any = True     # a report may stand: serving must retract it
        ev = self._evidence_sent
        payload = {"stage": "not_serving", "elapsed_s": self._elapsed(now),
                   "launch_id": self.launch_id, "sac_state": ev["sac_state"], "blocks": list(ev["blocks"])}
        if self.hung:
            payload["hung"] = True
        if self._poll_poster is not None:
            self._poll_poster(payload)
            return

        def _go():
            _post_supervisor_status(
                self.data_dir, payload, self.log_path,
                on_command=lambda c: _obey_supervisor_command(c, self.data_dir, self.log_path))

        self._poll_thread = threading.Thread(target=_go, daemon=True, name="supervisor-poll")
        self._poll_thread.start()

    def _elapsed(self, now: float) -> int:
        """A freeze counts from its first unanswered probe, a start from the launch."""
        since = self._unanswered_since if self.hung else self.started_at
        return int(max(0, now - since))

    def _watch_answers(self, now: float) -> None:
        """After ComfyUI has served, keep asking it. No answer for HUNG_AFTER_S
        is reported like a stuck start, and the command poll runs, so a dashboard Restart
        reaches a frozen ComfyUI whose connection dropped. Report only, never a kill."""
        if self._last_answer_probe is not None and now - self._last_answer_probe < HUNG_PROBE_S:
            return
        self._last_answer_probe = now
        if self._probe(self.host, self.port):
            self._unanswered_since = None
            if self.hung:
                self.hung = False
                _log(self.log_path, "ComfyUI PID %s is answering again on port %s" % (self.pid, self.port))
                self._retract = True
                self._post_due = now
                self._post_failures = 0
            return
        if self._unanswered_since is None:
            self._unanswered_since = now
            return
        if not self.hung and now - self._unanswered_since >= HUNG_AFTER_S:
            self.hung = True
            _log(self.log_path, "ComfyUI PID %s stopped answering on port %s %ds ago  -  reported for "
                 "the dashboard (no restart from here)" % (self.pid, self.port, now - self._unanswered_since))
            self._retract = False
            self._post_due = now
            self._post_failures = 0
            self._next_poll = now

    def tick(self, now: float) -> None:
        if self.served:
            self._watch_answers(now)
            if self.hung:
                self._maybe_post(now)
                self._maybe_poll(now)
            elif self._retract or self._inflight is not None:
                self._maybe_post(now)
            return
        if self._last_probe is not None and now - self._last_probe < NOT_SERVING_PROBE_S:
            self._maybe_post(now)
            self._maybe_poll(now)
            return
        self._last_probe = now
        if self._probe(self.host, self.port):
            self.served = True
            if self._wrote_progress:
                _clear_progress_status(self.data_dir)
            if self.stage:
                _log(self.log_path, "ComfyUI PID %s is serving on port %s after %ds"
                     % (self.pid, self.port, now - self.started_at))
            if self._posted_any or self._inflight is not None:
                # retract the dashboard report now, and keep retrying (backoff)
                # until it lands or the backend's TTL has lapsed it anyway: a
                # slow cold boot must not leave "not responding" on a worker
                # that is up.
                self._retract = True
                self._post_due = now
                self._post_failures = 0
                self._maybe_post(now)
            return
        elapsed = now - self.started_at
        reached = sum(1 for s in self.stages if elapsed >= s)
        if reached > self.stage:
            self.stage = reached
            self._on_stage(now, elapsed)
        self._maybe_post(now)
        self._maybe_poll(now)

    def _on_stage(self, now: float, elapsed: float) -> None:
        _log(self.log_path, "ComfyUI PID %s is running but not serving on port %s after %ds "
             "(watch stage %d/%d)" % (self.pid, self.port, elapsed, self.stage, len(self.stages)))
        payload = {"message": _build_staged_status_message(elapsed), "stage": "not_serving"}
        _write_progress_status(self.data_dir, payload["message"], elapsed, stage="not_serving")
        self._wrote_progress = True
        try:
            blocks = self._collect(now)
        except Exception as exc:
            _log(self.log_path, "Not-serving evidence skipped (%s)" % type(exc).__name__)
            blocks = []
        if blocks:
            mod = _load_sibling("app_control")
            if mod is not None:
                mod.write_fatal_blocks(self.data_dir, blocks)
            names = ", ".join(str(b.get("file")) for b in blocks)
            _log(self.log_path, "Windows Application Control evidence while not serving: %s  -  "
                 "recorded for the dashboard" % names)
            by = {str(b.get("file", "")).lower(): b for b in self._blocks}
            for b in blocks:
                by.setdefault(str(b.get("file", "")).lower(), b)
            self._blocks = list(by.values())
        dialog = any(b.get("scope") == "comfyui" for b in self._blocks)
        if self.stage >= 2 or dialog:
            self._post_due = now          # a new stage posts now
            self._post_failures = 0

    def _payload(self) -> dict:
        if self.served and not self.hung:
            return {"stage": "serving", "elapsed_s": 0, "launch_id": self.launch_id,
                    "sac_state": None, "blocks": []}
        payload = {
            "stage": "not_serving",
            "elapsed_s": 0,
            "launch_id": self.launch_id,
            "sac_state": None,
            "blocks": self._display(self._blocks),
        }
        if self.hung:
            payload["hung"] = True
        try:
            payload["sac_state"] = self._sac_state()
        except Exception:
            payload["sac_state"] = None
        return payload

    def _call_poster(self, payload: dict) -> bool:
        try:
            return bool(self._poster(payload))
        except Exception as exc:
            _log(self.log_path, "Supervisor status not sent (%s)" % type(exc).__name__)
            return False

    def _maybe_post(self, now: float) -> None:
        if self._inflight is not None:
            thread, stage, holder = self._inflight
            if thread.is_alive():
                return
            self._inflight = None
            self._on_result(now, stage, bool(holder.get("ok")))
        if self._post_due is None or now < self._post_due:
            return
        payload = self._payload()
        payload["elapsed_s"] = self._elapsed(now)
        if payload["stage"] == "not_serving":
            # the 20 s poll REPLACES the backend's record: it must carry this
            # evidence too, or the stage-2 blocks vanish one poll later
            self._evidence_sent = {"sac_state": payload["sac_state"], "blocks": list(payload["blocks"])}
        if not self._async:
            self._on_result(now, payload["stage"], self._call_poster(payload))
            return
        holder: dict = {}

        def _run():
            holder["ok"] = self._call_poster(payload)
        thread = threading.Thread(target=_run, name="comcon-supervisor-status", daemon=True)
        self._inflight = [thread, payload["stage"], holder]
        self._post_due = None
        thread.start()

    def _on_result(self, now: float, stage: str, ok: bool) -> None:
        up = self.served and not self.hung   # a frozen ComfyUI is reported like a stuck start
        if ok:
            self._posted_any = True
            self._post_failures = 0
            self._last_ok_post = now
            if stage == "serving":
                self._retract = False
                self._post_due = None
            elif up:
                # a not_serving report landed after ComfyUI came up: retract it
                self._retract = True
                self._post_due = now
            else:
                # keep a live condition from lapsing: re-post at half the TTL
                self._post_due = now + max(60, self.ttl // 2)
            return
        if up and (stage == "serving" or self._retract):
            # nothing is left to retract once the backend's TTL has run out
            if self._last_ok_post is None or now - self._last_ok_post >= self.ttl:
                self._retract = False
                self._post_due = None
                return
            self._retract = True
        elif up:
            # a not_serving report failed after ComfyUI came up: nothing to do
            self._post_due = None
            return
        delay = SUPERVISOR_POST_BACKOFF_S[min(self._post_failures, len(SUPERVISOR_POST_BACKOFF_S) - 1)]
        self._post_failures += 1
        self._post_due = now + delay


# ---------------------------------------------------------------------------
# Main monitor loop
# ---------------------------------------------------------------------------

def _monitor_loop(data_dir: str, log_path: str) -> None:
    json_path = os.path.join(data_dir, _JSON_FILE)
    halted_path = os.path.join(data_dir, _HALTED_FILE)
    state: dict = {"attempts": 0, "attempt_start_time": None}
    _start_ipc_listener(data_dir, log_path)

    while True:
        try:
            cfg = _read_json(json_path)
            pid = cfg.get("comfyui_pid")
            if not pid:
                if not _heartbeat_pid_file(log_path):
                    return  # lost the PID file to another supervisor
                time.sleep(5)
                continue

            _log(log_path, f"Monitoring PID {pid}")
            _lost = False
            # Evidence + report only; never changes the loop.
            try:
                _watch = _NotServingWatch(data_dir, log_path, pid, cfg, time.time())
            except Exception as _wexc:
                _log(log_path, "Not-serving watch unavailable (%s)" % type(_wexc).__name__)
                _watch = None
            while _pid_alive(pid, log_path):
                if not _heartbeat_pid_file(log_path):
                    _lost = True
                    break
                if _watch is not None:
                    try:
                        _watch.tick(time.time())
                    except Exception as _wexc:
                        _log(log_path, "Not-serving watch stopped (%s)" % type(_wexc).__name__)
                        _watch = None
                time.sleep(2)
            if _lost:
                return  # another supervisor owns the file; it monitors now
            _log(log_path, f"PID {pid} exited")

            result = _process_crash(data_dir, log_path, pid, state)
            # A logout pauses relaunching; it never ends the
            # supervisor. If the session continues, re-evaluate this exit.
            while result == "logout":
                _pause = _pause_through_logout(log_path)
                if _pause == "lost":
                    return
                if _pause == "os_shutdown":
                    result = "os_shutdown"
                    break
                result = _process_crash(data_dir, log_path, pid, state)

            if result == "graceful_stop":
                # An INTENTIONAL stop (the user closed the ComfyUI console window
                # -> stop intent honoured). EXIT the loop and return; main()'s
                # finally releases the pid file, so the headless supervisor
                # terminates cleanly instead of idling invisibly forever. Only
                # "graceful_stop" exits -- a crash, a restart intent (returns
                # "restart_intent"), the legacy sentinel/disabled/macos/port_owned
                # idlers all keep the loop alive below, so crash-only recovery
                # is untouched.
                _log(log_path, "Intentional stop honoured  -  supervisor exiting (no relaunch)")
                return

            if result == "os_shutdown":
                # The OS is going down and will take us
                # with it; exit cleanly (pid file released in main()'s finally)
                # instead of idling into the final SIGKILL.
                _log(log_path, "OS shutdown in progress  -  supervisor exiting "
                     "(no relaunch; boot recovery restarts ComfyUI)")
                return

            if result in ("graceful", "disabled", "macos", "port_owned"):
                # Idle-wait until JSON shows an alive, VALIDATED PID (fresh ComfyUI
                # start, OR the instance that already owns the port in the
                # port_owned case). Adoption requires the pid be alive AND pass the
                # pid-reuse guard, so a dead/ghost pid never triggers a bogus
                # relaunch; it is validated unconditionally, so a JSON pid equal
                # to the pid we waited on does not deadlock when it is the real
                # live instance.
                pid = _await_adoption(json_path, pid, log_path, state)
            elif result == "halted":
                while os.path.isfile(halted_path):
                    # Stays reachable from the dashboard while halted.
                    _post_supervisor_status(
                        data_dir, {"stage": "halted", "elapsed_s": 0, "launch_id": str(cfg.get("launch_id") or ""),
                                   "sac_state": None, "blocks": []}, log_path,
                        on_command=lambda c: _obey_supervisor_command(c, data_dir, log_path, halted=True))
                    time.sleep(20)
                _log(log_path, "Halt cleared  -  resuming monitor")
                state["attempts"] = 0
        except Exception:
            import traceback as _tb
            _log(log_path, f"Monitor error: {_tb.format_exc()}")
            time.sleep(5)


# ---------------------------------------------------------------------------
# --boot-recover (run by the login hook)
# ---------------------------------------------------------------------------
# Rule: if ComfyUI was on it should autostart, if it was off it NEVER auto
# starts. The per-user login hook every OS gets
# (core/boot_autostart.py) runs `supervisor.py --boot-recover`; THIS is the only
# thing it does. The decision is boot_recovery_guard.boot_decision -- the same
# function the Windows .cmd guard and the panel consult -- and every doubt ends
# in "do not start": a missing/broken guard, a stopped/absent/corrupt/old-format
# marker, a crash-loop halt, no recorded launch command, a managed launcher, or
# a mount that never appears. When it does start, it is an ordinary supervised
# launch (_launch_child, same backoff/halt), rendered to the log (there is no
# terminal at login).
BOOT_RECOVER_MOUNT_WAIT_S = 120


def _comfy_owner(data_dir: str, port, log_path: "str | None" = None,
                 own_child=None) -> "dict | None":
    """THE "a ComfyUI is starting or running here" answer (ownership.py, the lease).
    The port is passed in only as the health signal for a ComfyUI from an older
    node, which holds no lease. Never raises: a missing module answers None (no
    owner)."""
    if port is None:
        return None
    try:
        mod = _load_sibling("ownership")
        # own_child: the ComfyUI this supervisor is relaunching is never a foreign owner
        return (mod.owner_present(data_dir, int(port), me=own_child, served=_port_in_use)
                if mod else None)
    except Exception as exc:
        if log_path:
            _log(log_path, "ComfyUI ownership check failed (%s)  -  treated as no owner"
                 % type(exc).__name__)
        return None


def _boot_recover_precheck(data_dir: str, log_path: str, _sleep=time.sleep):
    """Return an exit code to stop with, or None to proceed with a launch."""
    guard = _load_sibling("boot_recovery_guard")
    if guard is None:
        _log(log_path, "Boot recovery: decision module missing  -  NOT starting ComfyUI")
        return 3
    try:
        start, reason = guard.boot_decision(data_dir)
    except Exception as exc:
        _log(log_path, "Boot recovery: decision failed (%s)  -  NOT starting ComfyUI" % exc)
        return 3
    if not start:
        _log(log_path, "Boot recovery: %s  -  not starting ComfyUI" % reason)
        return 3
    cfg = _read_json(os.path.join(data_dir, _JSON_FILE))
    if not cfg.get("cmdline"):
        _log(log_path, "Boot recovery: no recorded launch command  -  not starting ComfyUI")
        return 3
    if _is_managed_context(cfg.get("launch_context")):
        _log(log_path, "Boot recovery: launch_context=%s is managed by another launcher  -  "
                       "not starting ComfyUI" % cfg.get("launch_context"))
        return 3
    # ONE owner answer, the lease (a user's ComfyUI holds it from its first
    # second, long before it serves the port).
    owner = _comfy_owner(data_dir, _parse_port(cfg.get("cmdline", [])) or 8188, log_path)
    if owner is not None:
        _log(log_path, "Boot recovery: ComfyUI is already starting or running here (pid %s, %s)"
                       "  -  not starting another" % (owner.get("pid"), owner.get("origin")))
        return 0
    mcp = cfg.get("mount_check_path")
    if mcp:
        waited = 0
        while not os.path.exists(mcp) and waited < BOOT_RECOVER_MOUNT_WAIT_S:
            _sleep(5)
            waited += 5
        if not os.path.exists(mcp):
            _log(log_path, "Boot recovery: mount_check_path '%s' never appeared  -  "
                           "not starting ComfyUI" % mcp)
            return 3
    return None


# ---------------------------------------------------------------------------
# Windows Application Control block on an early exit
# ---------------------------------------------------------------------------
# Smart App Control can refuse torch's DLLs (WinError 4551) so ComfyUI dies at
# import; without a report Comcon would only show "offline", no reason.
# On an early exit we read THIS launch's captured output (comfyui.log from the
# offset _launch_child recorded) with the ONE parser in app_control.py and keep
# what we found in comcon_app_control.json; the node reports it on the next
# launch that comes up (it is the only thing with a channel to the backend).
# Evidence only: the relaunch/backoff/halt decision is untouched.
SAC_EARLY_EXIT_S = 600


def _scan_app_control_block(data_dir, log_path, json_path, exit_code) -> list:
    try:
        cfg = _read_json(json_path)
        offset = cfg.get("comfy_log_offset")
        if offset is None:
            return []  # output not captured, or the node already loaded
        launched = cfg.get("launched_at")
        if launched and (time.time() - float(launched)) > SAC_EARLY_EXIT_S:
            return []
        mod = _load_sibling("app_control")
        if mod is None:
            return []
        text = mod.read_tail(os.path.join(data_dir, _COMFY_LOG_FILE), offset)
        blocks = mod.find_blocks(text, mod.SCOPE_COMFYUI)
        if blocks:
            mod.write_fatal_blocks(data_dir, blocks)
            _log(log_path,
                 "ComfyUI exited (rc=%s): Windows Application Control (Smart App "
                 "Control) blocked %s  -  recorded for the dashboard"
                 % (exit_code, ", ".join(b["file"] for b in blocks)))
        return blocks
    except Exception as exc:
        _log(log_path, "Application Control scan skipped (%s)" % exc)
        return []


def _boot_net_wait(data_dir, log_path, _wait=None, _budget=None) -> bool:
    """Boot recovery ONLY -- before launching, wait (bounded) until the Comcon
    server answers (no third-party host, 2.3.89). Then proceed either way. A user start and a crash
    relaunch never come here."""
    mod = _load_sibling("app_control")
    if mod is None:
        _log(log_path, "Boot recovery: app_control.py missing  -  no network wait")
        return False
    budget = mod.boot_net_wait_budget() if _budget is None else _budget
    if budget <= 0:
        return False
    targets = [mod.server_target(data_dir)]
    ok, waited, hit = (_wait or mod.wait_for_network)(targets, max_wait_s=budget)
    if ok:
        _log(log_path, "Boot recovery: network reachable (%s:%s) after %.0fs"
             % (hit[0], hit[1], waited))
    else:
        _log(log_path, "Boot recovery: network still unreachable after %.0fs  -  "
                       "starting ComfyUI anyway" % waited)
    return ok


def _boot_drive_wait(data_dir, log_path, _budget=None, _sleep=None, _clock=None) -> dict:
    """Boot recovery ONLY -- before launching, wait (bounded,
    COMCON_BOOT_DRIVE_WAIT_S, default 180 s) for a drive that held this
    ComfyUI's custom nodes / models at the last good start (a drive can fail to
    mount after a power outage). Then start either way. The ComfyUI
    it launches checks again in prestartup (no second wait: the loss is recorded)."""
    dw = _load_sibling("core/drive_wait")
    if dw is None:
        _log(log_path, "Boot recovery: drive_wait.py missing  -  no drive wait")
        return {}
    cfg = _read_json(os.path.join(data_dir, _JSON_FILE))
    cmd = cfg.get("cmdline") or []
    main = next((c for c in cmd if str(c).replace("\\", "/").endswith("main.py")), "")
    comfy = dw.comfy_dir_from_main(main, cfg.get("cwd"))
    budget = dw.wait_budget() if _budget is None else _budget
    t0 = time.monotonic()
    said = {}

    def _say(minutes, path):
        said["path"] = path
        _log(log_path, "Boot recovery: waiting up to %ds for a drive that held this "
                       "ComfyUI's custom nodes / models (%s)" % (budget, path))
    kw = {"sleep": _sleep} if _sleep is not None else {}
    if _clock is not None:
        kw["clock"] = _clock
    m = dw.wait(data_dir, comfy, budget, say=_say, **kw)
    if said:
        if m.get("custom_nodes") or m.get("roots"):
            _log(log_path, "Boot recovery: still missing after %.0fs (%d custom node(s), %s)  -  "
                           "starting ComfyUI anyway" % (time.monotonic() - t0, m.get("custom_nodes", 0),
                                                         ", ".join(m.get("folders") or [])[:300]))
        else:
            _log(log_path, "Boot recovery: drive back after %.0fs" % (time.monotonic() - t0))
    return m


def _boot_recover_launch(data_dir: str, log_path: str, _spawn_viewer=None) -> str:
    """Start the ComfyUI that was running before the reboot -- VISIBLY.

    ComfyUI is an ordinary supervised child (output -> comfyui.log, same
    backoff/halt/marker rules as a manual start), and then ONE auto-start window
    is opened by boot_console.py to show it live with the boot banner. On Linux
    the window waits (in a thread) for the desktop, because the systemd user
    unit starts before it.
    """
    json_path = os.path.join(data_dir, _JSON_FILE)
    cfg = _read_json(json_path)
    cfg["output_sink"] = SINK_HEADLESS  # the viewer shows the log; never a parent
    _log(log_path, "Boot recovery: ComfyUI was running when this machine went down  -  "
                   "starting it (output -> comfyui.log)")
    try:
        _offset = os.path.getsize(os.path.join(data_dir, _COMFY_LOG_FILE))
    except OSError:
        _offset = 0
    autostarted_at = time.time()
    res = _launch_child(
        cfg, json_path, log_path, {"attempts": 0, "attempt_start_time": None},
        origin="autostart",
        extra_env={"COMCON_AUTOSTARTED_AT": "%.3f" % autostarted_at,
                   # the viewer follows the log live; block buffering would
                   # hold output back for minutes
                   "PYTHONUNBUFFERED": "1"},
    )
    if res == "restarted":
        _open_autostart_window(data_dir, log_path, _offset,
                               int(cfg.get("comfyui_pid") or 0), _spawn_viewer)
    return res


def _comfy_log_size(data_dir: str) -> int:
    """Where this launch's output would start: a viewer never replays an older session."""
    try:
        return os.path.getsize(os.path.join(data_dir, _COMFY_LOG_FILE))
    except OSError:
        return 0


def _attached_offset(data_dir: str, cfg) -> int:
    """Where the attached viewer starts. The ComfyUI copies its own output into
    comfyui.log from `log_feed_offset` (its start lines included); an older node
    has no copy: the end of the file."""
    off = cfg.get("log_feed_offset")
    if isinstance(off, int) and not isinstance(off, bool) and 0 <= off <= _comfy_log_size(data_dir):
        return off
    return _comfy_log_size(data_dir)


def _born_invisible(cfg) -> bool:
    return (cfg.get("output_sink") or SINK_HEADLESS) == SINK_HEADLESS and cfg.get("launch_has_terminal") is False


_VIEWER_STALE_CLEARED = False
_VIEWER_SPAWN_IN_FLIGHT = threading.Event()


def _open_autostart_window(data_dir, log_path, offset, comfyui_pid, _spawn_viewer=None):
    """The boot-recovery viewer, with the boot banner."""
    _open_viewer_once(data_dir, log_path, offset, comfyui_pid, _spawn_viewer, reason="boot")


def _open_viewer_once(data_dir, log_path, offset, comfyui_pid, _spawn_viewer=None, reason="boot"):
    """Open the ONE read-only window (boot_console.spawn_viewer) for a log-floor
    launch, unless one is up or on its way: its lock says so. It follows the child
    across relaunches, so a live viewer needs nothing; a viewer the user closed comes
    back at the next launch. Never raises; a missing module or no desktop leaves
    ComfyUI running. The window has NO channel back to this supervisor: closing it
    never stops ComfyUI."""
    global _VIEWER_STALE_CLEARED
    if _VIEWER_SPAWN_IN_FLIGHT.is_set():
        return
    # A lock left by an earlier boot's viewer (and a pid since reused)
    # must not make this, the first spawn, think a window is already open.
    # The break mutex too: a breaker that died mid-break would otherwise make
    # every later acquire yield for the rest of this boot.
    if not _VIEWER_STALE_CLEARED:
        _VIEWER_STALE_CLEARED = True
        for _stale in ("comcon_autostart_view.lock", "comcon_autostart_view.lock.breaking"):
            try:
                os.unlink(os.path.join(data_dir, _stale))
            except OSError:
                pass
    spawn = _spawn_viewer
    if spawn is None:
        mod = _load_sibling("boot_console")
        if mod is None:
            _log(log_path, "Viewer: boot_console.py missing  -  no window "
                           "(ComfyUI keeps running, output -> comfyui.log)")
            return
        spawn = mod.spawn_viewer
    py = sys.executable
    _VIEWER_SPAWN_IN_FLIGHT.set()

    def _go():
        try:
            spawn(data_dir, py, os.getpid(), comfyui_pid, offset,
                  log=lambda m: _log(log_path, m), reason=reason)
        except Exception as exc:
            _log(log_path, "Viewer: window failed (%s)" % exc)
        finally:
            _VIEWER_SPAWN_IN_FLIGHT.clear()

    # Always off the calling thread: the spawn waits up to 20 s to
    # CONFIRM the window (and on Linux up to 30 min for the desktop); monitoring
    # and IPC must never wait on it.
    threading.Thread(target=_go, daemon=True, name="autostart-window").start()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

# The reasons a PLANNED stop may record. A bare taskkill of ComfyUI announces
# nothing: the supervisor would log an exit with "no stop/restart intent
# recorded" and relaunch, and its log would read as a crash history.
# `--planned-stop fleet_sync` asks THIS box's running supervisor to do the stop
# itself over the IPC stop_child path -- intent written BEFORE the terminate,
# then "Graceful stop intent honoured (... reason=fleet_sync)", no relaunch.
# It never hides a crash: only a stop that went through the sanctioned IPC is
# labelled; any other exit still logs the observed evidence and relaunches.
PLANNED_STOP_REASONS = ("fleet_sync",)
# What an IPC stop may record. "takeover" comes only from a launcher
# take-over (ownership.push_stop_child); it is not a --planned-stop reason.
IPC_STOP_REASONS = PLANNED_STOP_REASONS + ("takeover",)


# 2.3.78: the terminals a launch can be proven
# to own, and the stopped ComfyUI pids already told (the line is written once).
_LAUNCH_TTY_RE = re.compile(r"^/dev/(pts/\d+|tty[A-Za-z0-9]*)$")
_MOVED_LINE_SAID: set = set()


def _launch_tty_sink(pid, log_path: str, _proc: str = "/proc"):
    """POSIX, headless sink (a launcher that pipes ComfyUI, e.g. `start.sh 2>&1 | tee`):
    the launch terminal of the ComfyUI being stopped, read NOW from that live process's
    stdin (/proc/<pid>/fd/0 -> /dev/pts/N). Read at the stop, never stored: a closed
    terminal's number can be reused by another window. Proven or nothing: the link must
    name a terminal device AND the opened fd must be a tty. Returns an open file (caller
    closes) or None (logged)."""
    try:
        target = os.readlink(os.path.join(_proc, str(int(pid)), "fd", "0"))
    except (OSError, TypeError, ValueError) as exc:
        _log(log_path, "Take-over stop: no launch terminal for pid %s (%s)  -  no moved line" % (pid, exc))
        return None
    if not _LAUNCH_TTY_RE.match(target):
        _log(log_path, "Take-over stop: no launch terminal for pid %s (stdin %s)  -  no moved line" % (pid, target))
        return None
    try:
        fd = os.open(target, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError as exc:
        _log(log_path, "Take-over stop: launch terminal %s not writable (%s)  -  no moved line" % (target, exc))
        return None
    if not os.isatty(fd):
        os.close(fd)
        _log(log_path, "Take-over stop: no launch terminal for pid %s (%s is not a tty)  -  no moved line" % (pid, target))
        return None
    return os.fdopen(fd, "w")


def _say_moved_old_window(log_path: str, pid=None, _proc: str = "/proc", _stdout_isatty=None) -> None:
    """A take-over is stopping our ComfyUI.
    Tell the window it ran in (ours too when the sink is inherited) where it went,
    BEFORE the stop, so the line lands above a launcher's own "Press any key".
    The catalog line is printed by ownership.py (the one catalog printer outside
    ComfyUI's console module). Windows: our std handles are NUL by design
    (output_sink.birth_plan), so it goes to the ATTACHED console via CONOUT$, as the
    relaunch does; POSIX: the inherited stdout, or, when the sink is headless (a piped
    launcher: stdout DEVNULL), the launch terminal of the ComfyUI being stopped
    (_launch_tty_sink), once per pid. No provable terminal: our own stdout, as before
    (DEVNULL when headless, so no line)."""
    mod = _load_sibling("ownership")
    if mod is None:
        _log(log_path, "Take-over stop: ownership.py missing  -  no moved line")
        return
    out = _open_console_sink(log_path)
    if out is None and os.name != "nt" and pid:
        if _stdout_isatty is None:
            try:
                _stdout_isatty = os.isatty(1)
            except OSError:
                _stdout_isatty = False
        if not _stdout_isatty:
            if pid in _MOVED_LINE_SAID:
                _log(log_path, "Take-over stop: moved line already written for pid %s" % pid)
                return
            out = _launch_tty_sink(pid, log_path, _proc=_proc)
            if out is not None:
                _MOVED_LINE_SAID.add(pid)
                _log(log_path, "Take-over stop: moved line written to the launch terminal of pid %s" % pid)
            # else: as before -- our own stdout (DEVNULL when headless: nowhere; a pipe a
            # launcher shows, e.g. `| tee` with stderr on the terminal: shown there).
    try:
        mod._say_console("SUPERVISOR_MOVED_OLD_WINDOW", _out=out)
    finally:
        if out is not None:
            try:
                out.close()
            except OSError:
                pass


def send_planned_stop(reason: str, data_dir: str, wait_s: float = 30.0) -> int:
    """Ask the running supervisor to stop ComfyUI as a PLANNED stop.

    The answer is the EXIT CODE (this module never writes to the console --
    it shares the user's ComfyUI window); each outcome is also written to the
    supervisor log, next to the stop it requested:
      0  the supervisor took the request and ComfyUI exited within wait_s
      3  it took the request but ComfyUI is still alive
      2  no supervisor is listening (fall back to the runbook's taskkill; that
         exit is then logged as unattributed -- honestly)
      64 unknown reason (nothing sent)
    """
    log_path = os.path.join(data_dir, _LOG_FILE)
    if reason not in PLANNED_STOP_REASONS:
        _log(log_path, "Planned stop refused: unknown reason %r" % (reason,))
        return 64
    pid = _read_json(os.path.join(data_dir, _JSON_FILE)).get("comfyui_pid")
    tok_mod = _load_sibling("core/ipc_token")
    msg = json.dumps({"type": "stop_child", "reason": reason,
                      "token": tok_mod.read(data_dir) if tok_mod is not None else None}) + "\n"
    try:
        with socket.create_connection((_IPC_HOST, _IPC_PORT), timeout=2.0) as s_:
            s_.sendall(msg.encode("utf-8"))
    except OSError as exc:
        _log(log_path, "Planned stop (%s): no supervisor listening on %s:%d (%s)"
             % (reason, _IPC_HOST, _IPC_PORT, exc))
        return 2
    deadline = time.time() + max(0.0, wait_s)
    while pid and _pid_alive(pid) and time.time() < deadline:
        time.sleep(0.5)
    if pid and _pid_alive(pid):
        _log(log_path, "Planned stop (%s): ComfyUI pid %s still alive after %.0fs"
             % (reason, pid, wait_s))
        return 3
    _log(log_path, "Planned stop (%s) requested by CLI: ComfyUI pid %s stopped" % (reason, pid))
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Comcon supervisor")
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--boot-recover", action="store_true",
                        help="run by the login hook: start ComfyUI only if it was running")
    parser.add_argument("--planned-stop", metavar="REASON", default=None,
                        help="ask the running supervisor to stop ComfyUI as a planned "
                             "stop (e.g. fleet_sync), recorded as such; exits")
    a = parser.parse_args()
    dd = a.data_dir if a.data_dir else _data_dir()
    if a.planned_stop:
        sys.exit(send_planned_stop(a.planned_stop, dd))
    os.makedirs(dd, exist_ok=True)
    log_path = os.path.join(dd, _LOG_FILE)
    pid_path = os.path.join(dd, _PID_FILE)

    if a.boot_recover:
        _rc = _boot_recover_precheck(dd, log_path)
        if _rc is not None:
            sys.exit(_rc)
        # Only once we WOULD start; then decide again, so
        # a Stop (or a manual start) during the wait still wins.
        _boot_net_wait(dd, log_path)
        _boot_drive_wait(dd, log_path)
        _rc = _boot_recover_precheck(dd, log_path)
        if _rc is not None:
            sys.exit(_rc)

    if not _acquire_pid_file(pid_path, log_path):
        _log(log_path, "Another supervisor is already running  -  exiting%s"
             % ("  (boot recovery: NOT starting ComfyUI; PID file %s is held)"
                % pid_path if a.boot_recover else ""))
        sys.exit(0)

    # ── InheritedOutputSink: hold the surface we were born with ─────────────
    # Order matters. Capture FIRST (while fds 1/2 are certainly the ones we
    # inherited), then install the guards that keep that surface from killing
    # us: SIGPIPE on POSIX (a closed terminal must degrade the sink, never stop
    # the worker) and the console-ctrl handler on Windows (we share ComfyUI's
    # console, so Ctrl+C must be deferred rather than fatal -- there is no
    # CREATE_NEW_PROCESS_GROUP shield when born attached).
    _capture_inherited_sink(log_path)
    _ignore_sigpipe(log_path)
    _install_console_ctrl_handler(log_path)

    # Report the SINK KIND, not fd validity: the dup'd fds always fstat on
    # POSIX (_capture_inherited_sink dups 1/2 unconditionally), so a HEADLESS
    # launch (nohup'd, fd 1 is a file) would otherwise report "inherited" while
    # rendering to the log. Read the same master the render reads --
    # cfg["output_sink"] -- so the log and the behaviour cannot diverge.
    _sink_cfg = _read_json(os.path.join(dd, _JSON_FILE))
    _sink_kind = _sink_cfg.get("output_sink") or SINK_HEADLESS
    _log(
        log_path,
        "Supervisor started (PID %d, sink=%s%s)"
        % (
            os.getpid(),
            _sink_kind,
            "" if _sink_kind != SINK_INHERITED or _inherited_fds_valid()
            else " -- fds unusable, will render to log",
        ),
    )
    # A launch nobody can see (no terminal at all) is never a _launch_child, so
    # the relaunch viewer misses it: the viewer opens here, once. None = an older node.
    if not a.boot_recover and _born_invisible(_sink_cfg):
        _open_viewer_once(dd, log_path, _attached_offset(dd, _sink_cfg), int(_sink_cfg.get("comfyui_pid") or 0), reason="attached")
    try:
        if a.boot_recover:
            _res = _boot_recover_launch(dd, log_path)
            if _res != "restarted":
                _log(log_path, "Boot recovery: launch result %s  -  exiting" % _res)
                return
        _monitor_loop(dd, log_path)
    except Exception:
        import traceback as _tb
        _log(log_path, f"Fatal: {_tb.format_exc()}")
    finally:
        # Drop our pid file on a clean exit so it cannot be misread as a
        # live owner (via pid reuse) the next time a supervisor starts. The IPC
        # port goes first.
        _close_ipc_listener()
        _release_pid_file(pid_path)


if __name__ == "__main__":
    main()
