# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""The ONE visible window for a ComfyUI that Comcon auto-started after a reboot.

Boot recovery without a window is invisible or worse. On Linux the systemd
user unit runs before the desktop, so ComfyUI would render only to comfyui.log.
On Windows the pythonw hook starts a pythonw supervisor with no console of its
own, so Windows would hand ComfyUI a brand-new, permanently BLANK console
window. This module is the one window that shows what is happening.

DESIGN -- a VIEWER, never a parent:
  * ComfyUI stays the supervisor's DIRECT child (so crash detection, the remote
    Stop/Restart, the relaunch backoff and the run-state marker invariant are
    byte-for-byte the manual-start behaviour). Its output goes to comfyui.log;
    on Windows it runs with CREATE_NO_WINDOW (a hidden console, which its own
    git/pip children inherit instead of each flashing a window).
  * The supervisor then opens exactly ONE window running `boot_console.py
    --view`: the banner as the first line, then comfyui.log followed
    live across relaunches. Windows: a new console (python.exe, titled);
    Linux: the user's terminal once a graphical session exists (detected, not
    assumed -- the systemd unit starts before the desktop), else headless + log;
    macOS: Terminal via a generated .command file.
  * A terminal must never be ComfyUI's parent (supervisor._launch_child:
    that would make proc.poll() describe the terminal, not ComfyUI). A viewer
    has no such coupling: if it dies, ComfyUI is unaffected.
  * READ-ONLY. "Closing the window = user stop" is wrong: a logout, a menu
    reboot and a Windows shutdown all look like a window close from inside the
    window, and one misread leaves ComfyUI off after a reboot the user expected
    it back from. Closing the window NEVER stops
    ComfyUI and NEVER touches the run-state marker; this module has no channel
    to the supervisor at all. Stop is the dashboard /
    panel, exactly as for any other worker.
  * The viewer follows the ComfyUI CHILD pid (adopting a crash relaunch by the
    same supervisor), and one lock file per supervisor instance means one
    viewer, never two.

One window only: the viewer is spawned ONCE per boot-recovery
supervisor, only from the boot-recover path, and every relaunch still creates
no surface at all. `CREATE_NEW_CONSOLE` lives here, never in supervisor.py.

Stdlib-only and standalone: supervisor.py loads it by path.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time

WINDOW_TITLE = "ComfyUI (Comcon auto-start)"
# These viewer lines are a MIRROR of the catalog entries BOOT_VIEWER_BANNER /
# BOOT_VIEWER_STARTED / BOOT_VIEWER_ENDED in core/console_messages.py (the
# master). The viewer cannot import it: the viewer's read-only import allowlist. Detector:
# comcon-node/tests/test_console_ssot.py::test_boot_viewer_text_mirrors_the_catalog.
BANNER = (
    "Comcon started ComfyUI automatically because it was running before the "
    "restart. Closing this window does not stop ComfyUI - use the Comcon "
    "dashboard (or panel) to stop it."
)
# Mirror of BOOT_VIEWER_RELAUNCH_BANNER (same detector).
RELAUNCH_BANNER = (
    "Comcon restarted ComfyUI after it stopped. Closing this window does not stop "
    "ComfyUI; use the Comcon dashboard (or panel) to stop it."
)
# The approved second sentence alone: nothing was restarted, nobody can see this launch.
ATTACHED_BANNER = (
    "Closing this window does not stop ComfyUI; use the Comcon dashboard (or panel) to stop it."
)
DESKTOP_WAIT_S = 30 * 60.0       # how long a login hook waits for the desktop
CONFIRM_S = 20.0                 # the window must PROVE it is up within this
RELAUNCH_GRACE_S = 120.0         # keep following across a crash relaunch
LOCK_FILE = "comcon_autostart_view.lock"
_GUI_KEYS = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS",
             "XDG_RUNTIME_DIR", "XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE",
             "XDG_SESSION_DESKTOP", "DESKTOP_SESSION")


# ---------------------------------------------------------------------------
# Pure decisions (unit-tested per OS)
# ---------------------------------------------------------------------------

def gui_env_from(environ: dict) -> "dict | None":
    """The graphical-session variables a terminal needs, or None if no display."""
    if not (environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY")):
        return None
    return {k: environ[k] for k in _GUI_KEYS if environ.get(k)}


def parse_show_environment(text: str) -> dict:
    """`systemctl --user show-environment` output -> dict."""
    out = {}
    for line in (text or "").splitlines():
        k, sep, v = line.partition("=")
        if sep and k and " " not in k:
            if len(v) >= 2 and v[0] == v[-1] == "'":
                v = v[1:-1]
            out[k] = v
    return out


def _systemd_user_env(run=subprocess.run) -> dict:
    try:
        out = run(["systemctl", "--user", "show-environment"], capture_output=True,
                  text=True, timeout=3, check=False)
        return parse_show_environment(out.stdout or "")
    except Exception:
        return {}


def _graphical_session_active(run=subprocess.run) -> bool:
    """Is a GRAPHICAL login session actually up? DISPLAY alone is not proof: a
    systemd user manager keeps stale session variables after a logout."""
    try:
        out = run(["systemctl", "--user", "is-active", "graphical-session.target"],
                  capture_output=True, text=True, timeout=3, check=False)
        if (out.stdout or "").strip() == "active":
            return True
    except Exception:
        pass
    try:
        uid = str(os.getuid())
        out = run(["loginctl", "list-sessions", "--no-legend"], capture_output=True,
                  text=True, timeout=3, check=False)
        for line in (out.stdout or "").splitlines():
            parts = line.split()
            if len(parts) < 2 or parts[1] != uid:
                continue
            info = run(["loginctl", "show-session", parts[0], "-p", "Type", "-p", "State"],
                       capture_output=True, text=True, timeout=3, check=False)
            kv = parse_show_environment(info.stdout or "")
            if kv.get("Type") in ("x11", "wayland") and kv.get("State") == "active":
                return True
    except Exception:
        pass
    return False


def linux_desktop_env(wait_s: float = DESKTOP_WAIT_S, sleep=time.sleep, environ=None,
                      sysenv=_systemd_user_env, active=_graphical_session_active,
                      clock=time.monotonic, log=lambda _m: None):
    """Wait for the user's desktop session (bounded, long). Returns the GUI
    environment for a terminal, or None after `wait_s`.

    Launched from INSIDE the session (XDG autostart) the display is already in
    our environment: use it. Launched by the systemd user unit, which starts
    BEFORE the desktop, wait until a graphical session is active AND the session
    has exported its display into the user manager."""
    environ = os.environ if environ is None else environ
    env = gui_env_from(environ)
    if env:
        return env
    deadline = clock() + max(0.0, wait_s)
    told = False
    while True:
        if active():
            env = gui_env_from(sysenv())
            if env:
                return env
        if clock() >= deadline:
            return None
        if not told:
            log("Boot recovery: waiting for the desktop to open the auto-start window "
                "(ComfyUI is already running)")
            told = True
        sleep(5.0)


def _session_default_terminal(env: dict, run=subprocess.run) -> "str | None":
    """GNOME/Cinnamon record a default terminal in gsettings."""
    desk = (env.get("XDG_CURRENT_DESKTOP") or "").lower()
    schema = ("org.cinnamon.desktop.default-applications.terminal" if "cinnamon" in desk
              else "org.gnome.desktop.default-applications.terminal")
    try:
        out = run(["gsettings", "get", schema, "exec"], capture_output=True, text=True,
                  timeout=3, check=False, env=env)
        val = (out.stdout or "").strip().strip("'\"")
        return val or None
    except Exception:
        return None


_DESKTOP_TERMINALS = {
    "xfce": ("xfce4-terminal",),
    "gnome": ("ptyxis", "kgx", "gnome-terminal"),
    "unity": ("gnome-terminal",),
    "cinnamon": ("gnome-terminal",),
    "kde": ("konsole",),
    "mate": ("mate-terminal",),
    "lxqt": ("qterminal",),
}
_FALLBACK_TERMINALS = ("ptyxis", "kgx", "gnome-terminal", "konsole", "xfce4-terminal",
                       "mate-terminal", "qterminal", "kitty", "alacritty", "foot",
                       "tilix", "xterm")


def terminal_candidates(env: dict, which=shutil.which, default_terminal=None) -> list:
    """Installed terminals, best first: the session's own default (xdg-terminal-exec,
    the desktop's configured terminal, the Debian x-terminal-emulator alternative),
    then the desktop's native terminal, then any known terminal."""
    order = ["xdg-terminal-exec"]
    if default_terminal:
        order.append(default_terminal.split()[0])
    order.append("x-terminal-emulator")
    desk = (env.get("XDG_CURRENT_DESKTOP") or env.get("XDG_SESSION_DESKTOP")
            or env.get("DESKTOP_SESSION") or "").lower()
    for key, terms in _DESKTOP_TERMINALS.items():
        if key in desk:
            order.extend(terms)
    order.extend(_FALLBACK_TERMINALS)
    out = []
    for t in order:
        if t not in out and which(t):
            out.append(t)
    return out


def choose_terminal(environ: dict, which=shutil.which) -> "str | None":
    c = terminal_candidates(environ, which=which)
    return c[0] if c else None


def terminal_argv(term: str, title: str, cmd: list) -> list:
    """argv that opens ONE window of `term` titled `title` running `cmd`."""
    name = os.path.basename(term)
    if name == "gnome-terminal":
        return [term, "--title", title, "--"] + list(cmd)
    if name in ("xfce4-terminal", "mate-terminal"):
        return [term, "--title", title, "-x"] + list(cmd)
    if name == "konsole":
        return [term, "-p", "tabtitle=" + title, "-e"] + list(cmd)
    if name == "ptyxis":
        return [term, "--new-window", "--"] + list(cmd)
    if name in ("kgx", "xdg-terminal-exec"):
        return [term, "--"] + list(cmd) if name == "kgx" else [term] + list(cmd)
    if name in ("kitty", "foot"):
        return [term, "--title", title] + list(cmd)
    if name == "alacritty":
        return [term, "--title", title, "-e"] + list(cmd)
    if name == "tilix":
        return [term, "-t", title, "-e", " ".join(shlex.quote(c) for c in cmd)]
    if name == "qterminal":
        return [term, "-e", " ".join(shlex.quote(c) for c in cmd)]
    # x-terminal-emulator (Debian policy: -T title, -e command) and xterm.
    return [term, "-T", title, "-e"] + list(cmd)


def console_python(python_exe: str) -> str:
    """Windows: the viewer must be a CONSOLE program; the supervisor may be
    pythonw.exe (no console). Use python.exe beside it when present."""
    d, base = os.path.split(python_exe)
    if base.lower() == "pythonw.exe":
        cand = os.path.join(d, "python.exe")
        if os.path.isfile(cand):
            return cand
    return python_exe


def own_console_window(cmd: list, system_root=None, exists=None) -> list:
    """On Windows 11 every new console goes to Windows Terminal, which can put the
    NEXT one (the user's own launcher) as a tab in THIS window and switch to it:
    the viewer's "now running in the window you started" line would then print in
    a hidden tab that closes 10 s later. conhost.exe (a GUI program) hosts the
    viewer in its own classic window, which no later console can join. Missing
    conhost.exe: the plain command is returned unchanged."""
    root = system_root or os.environ.get("SystemRoot") or r"C:\Windows"
    host = os.path.join(root, "System32", "conhost.exe")
    return [host] + list(cmd) if (exists or os.path.isfile)(host) else list(cmd)


def viewer_cmd(python_exe: str, data_dir: str, supervisor_pid: int, comfyui_pid: int,
               offset: int, reason: str = "boot") -> list:
    return [python_exe, os.path.abspath(__file__), "--view", "--data-dir", data_dir,
            "--supervisor-pid", str(int(supervisor_pid)),
            "--comfyui-pid", str(int(comfyui_pid)), "--offset", str(int(offset)),
            "--reason", reason if reason in ("relaunch", "attached") else "boot"]


def macos_command_file_text(cmd: list) -> str:
    return "#!/bin/sh\nexec " + " ".join(shlex.quote(c) for c in cmd) + "\n"


# ---------------------------------------------------------------------------
# The one-viewer lock (one per supervisor instance)
# ---------------------------------------------------------------------------

def _lock_path(data_dir: str) -> str:
    return os.path.join(data_dir, LOCK_FILE)


def read_lock(data_dir: str) -> dict:
    return _read_lock_path(_lock_path(data_dir))


def viewer_running_for(data_dir: str, supervisor_pid: int, alive=None) -> bool:
    """A live viewer already serves THIS supervisor instance."""
    alive = alive or _pid_alive
    lk = read_lock(data_dir)
    try:
        return (int(lk.get("supervisor_pid", -1)) == int(supervisor_pid)
                and alive(int(lk.get("viewer_pid", -1))))
    except (TypeError, ValueError):
        return False


LOCK_FRESH_S = 5.0  # a just-created lock may still be empty: treat as held


LOCK_BREAK_SUFFIX = ".breaking"   # the one-breaker mutex beside the lock


def _read_lock_path(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _lock_stale(path: str, alive, clock) -> bool:
    """The lock at `path` may be broken: its viewer is dead, or it names no
    viewer AND is older than LOCK_FRESH_S (a competitor may be mid-write)."""
    lk = _read_lock_path(path)
    try:
        vpid = int(lk.get("viewer_pid", 0))
    except (TypeError, ValueError):
        vpid = 0
    if vpid:
        return not alive(vpid)
    try:
        return clock() - os.path.getmtime(path) >= LOCK_FRESH_S
    except OSError:
        return True                                   # already gone


def acquire_lock(data_dir: str, supervisor_pid: int, alive=None, clock=time.time) -> bool:
    """Take the one-viewer lock by EXCLUSIVE create (O_CREAT|O_EXCL: atomic on
    POSIX and Windows), never check-then-write. Returns True if ours.

    A provably stale lock is broken under a one-breaker mutex (its own O_EXCL
    file): the breaker re-verifies staleness while holding it, renames the stale
    lock to a unique tombstone, then contends with a normal O_EXCL create. Only
    the process whose O_EXCL on the lock succeeds wins. Without the mutex two
    contenders that both judged the old lock stale could each remove a lock -- the
    second one removing the FIRST winner's fresh lock -- and both win. A contender that finds another breaker mid-break yields."""
    alive = alive or _pid_alive
    path = _lock_path(data_dir)
    payload = json.dumps({"supervisor_pid": int(supervisor_pid), "viewer_pid": os.getpid(),
                          "at": clock()}).encode("utf-8")

    def _create() -> bool:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except OSError:                               # FileExistsError included
            return False
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
        return True

    if _create():
        return True
    if not _lock_stale(path, alive, clock):
        return False                                  # a live viewer holds it
    brk = path + LOCK_BREAK_SUFFIX
    try:
        bfd = os.open(brk, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except OSError:
        # Another breaker holds the mutex -- or one died mid-break. Either way
        # YIELD: the supervisor's pre-spawn cleanup is the ONLY remover of a
        # leftover mutex. (Aging the mutex out races: 2+ winners were seen.)
        return False
    try:
        os.write(bfd, str(os.getpid()).encode("ascii"))
        os.close(bfd)
        if _lock_stale(path, alive, clock):           # re-verify under the mutex
            tomb = "%s.stale-%d-%d" % (path, os.getpid(), time.time_ns())
            try:
                os.rename(path, tomb)
            except OSError:
                pass                                  # already gone
            else:
                try:
                    os.unlink(tomb)
                except OSError:
                    pass
        return _create()
    finally:
        try:
            os.unlink(brk)
        except OSError:
            pass


def _release_lock(data_dir: str) -> None:
    if read_lock(data_dir).get("viewer_pid") == os.getpid():
        try:
            os.unlink(_lock_path(data_dir))
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Spawning (supervisor side)
# ---------------------------------------------------------------------------

def wait_confirmed(data_dir: str, supervisor_pid: int, timeout: float = CONFIRM_S,
                   sleep=time.sleep, clock=time.monotonic, alive=None) -> bool:
    """A launched terminal is only 'shown' once the viewer inside it is RUNNING
    (it writes the lock). Popen succeeding proves nothing: gnome-terminal's
    client exits at once, and a broken terminal can exit 0 with no window."""
    deadline = clock() + timeout
    while True:
        if viewer_running_for(data_dir, supervisor_pid, alive=alive):
            return True
        if clock() >= deadline:
            return False
        sleep(0.5)


def notify_desktop(env: dict, log_path: str, run=subprocess.run) -> bool:
    """Last resort when no terminal could show the window: a desktop notification
    saying ComfyUI is running and where its output is."""
    try:
        r = run(["notify-send", "--app-name=Comcon", "ComfyUI started automatically",
                 "Comcon started ComfyUI because it was running before the restart. "
                 "Its output is in %s. Stop it from the Comcon dashboard." % log_path],
                env=env, capture_output=True, timeout=10, check=False)
        return r.returncode == 0
    except Exception:
        return False


def _kill_exact(proc) -> None:
    """Our own launcher process only (exact handle)."""
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:
        pass


def spawn_viewer(data_dir: str, python_exe: str, supervisor_pid: int, comfyui_pid: int,
                 offset: int, log=lambda _m: None, os_name=None, platform=None,
                 popen=subprocess.Popen, desktop_env_fn=None, which=shutil.which,
                 confirm=None, notify=None, default_terminal_fn=None, reason="boot"):
    """Open the ONE read-only auto-start window. Returns what was shown
    ("console" / "terminal:<name>" / "notification") or None. Never raises."""
    os_name = os_name or os.name
    platform = platform or sys.platform
    confirm = confirm or (lambda: wait_confirmed(data_dir, supervisor_pid))
    # Never a real window from a test run (tests must not pop windows). Not an
    # env var: one stray variable on a worker would bring back the hidden console.
    if popen is subprocess.Popen and "pytest" in sys.modules:
        return None
    if viewer_running_for(data_dir, supervisor_pid):
        log("Boot recovery: the auto-start window is already open")
        return "already-open"
    try:
        if os_name == "nt":
            cmd = own_console_window(viewer_cmd(console_python(python_exe), data_dir,
                                                supervisor_pid, comfyui_pid, offset, reason))
            flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
            popen(cmd, creationflags=flags, close_fds=True)
            if confirm():
                log("Boot recovery: opened the auto-start console window")
                return "console"
            log("Boot recovery: the auto-start console window did not appear -- "
                "ComfyUI keeps running (output -> comfyui.log)")
            return None
        cmd = viewer_cmd(python_exe, data_dir, supervisor_pid, comfyui_pid, offset, reason)
        if platform == "darwin":
            path = os.path.join(data_dir, "comcon_autostart_view.command")
            with open(path, "w") as fh:
                fh.write(macos_command_file_text(cmd))
            os.chmod(path, 0o755)
            popen(["open", "-a", "Terminal", path], stdin=subprocess.DEVNULL,
                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  start_new_session=True, close_fds=True)
            if confirm():
                log("Boot recovery: opened Terminal for the auto-started ComfyUI")
                return "terminal:Terminal"
            log("Boot recovery: Terminal did not show the auto-start window -- "
                "ComfyUI keeps running (output -> comfyui.log)")
            return None
        env_extra = (desktop_env_fn or (lambda: linux_desktop_env(log=log)))()
        if not env_extra:
            log("Boot recovery: no desktop session appeared within %.0f min -- ComfyUI "
                "keeps running headless (output -> comfyui.log)" % (DESKTOP_WAIT_S / 60))
            return None
        env = dict(os.environ)
        env.update(env_extra)
        default = (default_terminal_fn or (lambda: _session_default_terminal(env)))()
        for term in terminal_candidates(env, which=which, default_terminal=default):
            try:
                proc = popen(terminal_argv(term, WINDOW_TITLE, cmd), env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True,
                             close_fds=True)
            except OSError as exc:
                log("Boot recovery: %s could not start (%s)" % (term, exc))
                continue
            if confirm():
                log("Boot recovery: opened %s for the auto-started ComfyUI" % term)
                return "terminal:" + term
            log("Boot recovery: %s did not show the auto-start window -- trying the next "
                "terminal" % term)
            _kill_exact(proc)
        log_path = os.path.join(data_dir, "comfyui.log")
        if (notify or (lambda: notify_desktop(env, log_path)))():
            log("Boot recovery: no terminal could show the window -- sent a desktop "
                "notification instead (output -> comfyui.log)")
            return "notification"
        log("Boot recovery: no terminal or notification available -- ComfyUI keeps "
            "running (output -> comfyui.log)")
        return None
    except Exception as exc:
        log("Boot recovery: could not open the auto-start window (%s) -- ComfyUI "
            "keeps running (output -> comfyui.log)" % exc)
        return None


# ---------------------------------------------------------------------------
# Viewer (runs inside the window) -- READ-ONLY
# ---------------------------------------------------------------------------

def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.restype = ctypes.c_void_p
            k32.OpenProcess.argtypes = (ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong)
            k32.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
            k32.CloseHandle.argtypes = (ctypes.c_void_p,)
            h = k32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            try:
                code = ctypes.c_ulong()
                if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return False
                return code.value == 259  # STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _read_child_pid(data_dir: str):
    try:
        with open(os.path.join(data_dir, "comcon_supervisor.json"), "r", encoding="utf-8") as fh:
            return int(json.load(fh).get("comfyui_pid") or 0)
    except (OSError, ValueError, TypeError):
        return 0


class ChildTracker:
    """Keyed on the ComfyUI CHILD pid. Follows a crash relaunch by the SAME
    supervisor (the JSON names a new live child while that supervisor lives),
    waits a bounded grace for one, and then goes inert for good."""

    def __init__(self, data_dir, comfyui_pid, supervisor_pid, alive=None,
                 read_child=None, clock=time.monotonic, grace=RELAUNCH_GRACE_S,
                 say=lambda _m: None):
        self.data_dir, self.pid, self.sup = data_dir, int(comfyui_pid), int(supervisor_pid)
        self.alive = alive or _pid_alive
        self.read_child = read_child or _read_child_pid
        self.clock, self.grace, self.say = clock, grace, say
        self.dead_since = None
        self.inert = False

    def __call__(self) -> bool:
        if self.inert:
            return False
        if self.alive(self.pid):
            self.dead_since = None
            return True
        cur = self.read_child(self.data_dir)
        if cur and cur != self.pid and self.alive(self.sup) and self.alive(cur):
            self.say("\n[Comcon] ComfyUI was restarted (PID %d); following it.\n" % cur)
            self.pid, self.dead_since = cur, None
            return True
        if self.dead_since is None:
            self.dead_since = self.clock()
        if self.alive(self.sup) and self.clock() - self.dead_since < self.grace:
            return True
        self.inert = True
        return False


def follow(path: str, offset: int, write, alive, sleep=time.sleep, idle_limit=None,
           quiet_after=None, on_quiet=None):
    """Stream `path` from `offset`, reopening on rotation/truncation, until
    `alive()` is False and the file is drained. Returns bytes written.
    on_quiet() runs once if nothing at all came in `quiet_after` seconds."""
    written = 0
    pos = max(0, int(offset))
    idle = 0
    waited = 0.0
    while True:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = -1
        if 0 <= size < pos:
            pos = 0  # rotated (comfyui.log -> comfyui.log.1) or truncated
        got = b""
        if size > pos:
            try:
                with open(path, "rb") as fh:
                    fh.seek(pos)
                    got = fh.read(size - pos)
            except OSError:
                got = b""
        if got:
            pos += len(got)
            written += len(got)
            write(got)
            idle = 0
            continue
        if not alive():
            return written
        idle += 1
        if idle_limit is not None and idle >= idle_limit:
            return written
        if on_quiet is not None and not written and waited >= quiet_after:
            on_quiet()
            on_quiet = None
        sleep(0.25)
        waited += 0.25


def _prepare_windows_console(title: str) -> None:
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.SetConsoleTitleW(title)
        k32.SetConsoleOutputCP(65001)
        h = k32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_ulong()
        if k32.GetConsoleMode(h, ctypes.byref(mode)):
            k32.SetConsoleMode(h, mode.value | 0x0004)  # VIRTUAL_TERMINAL_PROCESSING
    except Exception:
        pass
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _exit_quietly_on_close(data_dir: str) -> None:
    """Closing the window just ends THIS viewer (drop our lock). It never stops
    ComfyUI and never touches the run-state marker."""
    def _bye(_signum, _frame):
        _release_lock(data_dir)
        os._exit(0)
    for name in ("SIGHUP", "SIGTERM", "SIGINT"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, _bye)
            except (OSError, ValueError):
                pass


# When ComfyUI was handed to the window the user started (a take-over, or this
# auto-start yielding), this viewer says so and closes instead of staying open
# as a dead window. Mirror of the catalog's BOOT_VIEWER_MOVED (and ENDED below),
# same detector as the other viewer lines (test_console_ssot.py).
MOVED_LINE = ("ComfyUI is now running in the window you started. "
              "This window closes in 10 seconds.")
ENDED_LINE = "ComfyUI is no longer running. You can close this window."
# Mirror of BOOT_VIEWER_ATTACHED_QUIET (same detector): an attached viewer that has shown nothing for ATTACHED_QUIET_S says why, once.
ATTACHED_QUIET_LINE = ("ComfyUI is running, but its output goes to the program that started it, "
                       "not to this window. You can close this window; it does not stop ComfyUI.")
ATTACHED_QUIET_S = 20.0
MOVED_CLOSE_S = 10
MOVED_WAIT_S = 30.0
ENDED_KEEP_S = 600


def _other_owner_pid(data_dir: str, mine: int) -> int:
    """A different ComfyUI that now owns this machine's ComfyUI: the lease holder's
    note (ownership.py, comcon_comfyui_<port>.json) or the supervisor record.
    Read-only: the viewer never takes or tests the lease."""
    port = 8188
    try:
        with open(os.path.join(data_dir, "comcon_supervisor.json"), "r", encoding="utf-8") as fh:
            port = int(json.load(fh).get("comfy_port") or 8188)
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    for name, key in (("comcon_comfyui_%d.json" % port, "pid"), ("comcon_supervisor.json", "comfyui_pid")):
        try:
            with open(os.path.join(data_dir, name), "r", encoding="utf-8") as fh:
                pid = int(json.load(fh).get(key) or 0)
        except (OSError, ValueError, AttributeError):
            continue
        if pid and pid != int(mine):
            return pid
    return 0


def end_of_run(data_dir: str, comfyui_pid: int, write, sleep=time.sleep, alive=None,
               wait_s: float = MOVED_WAIT_S, clock=time.monotonic) -> str:
    """After the followed ComfyUI is gone: "moved" (another live ComfyUI owns the slot:
    say so, then close) or "ended" (the old words; the window stays for reading)."""
    alive = alive or _pid_alive
    deadline = clock() + wait_s
    while True:
        other = _other_owner_pid(data_dir, comfyui_pid)
        if other and alive(other):
            write("\n" + MOVED_LINE + "\n")
            sleep(MOVED_CLOSE_S)
            return "moved"
        if clock() >= deadline:
            write("\n" + ENDED_LINE + "\n")
            return "ended"
        sleep(1.0)


def viewer_main(argv=None) -> int:
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--view", action="store_true")
    p.add_argument("--data-dir", required=True)
    p.add_argument("--supervisor-pid", type=int, default=0)
    p.add_argument("--comfyui-pid", type=int, default=0)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--reason", default="boot")
    a = p.parse_args(argv)
    if not acquire_lock(a.data_dir, a.supervisor_pid):
        return 0  # a viewer already holds the lock: never a second window
    _exit_quietly_on_close(a.data_dir)
    how = "ended"
    try:
        if os.name == "nt":
            _prepare_windows_console(WINDOW_TITLE)
        else:
            sys.stdout.write("\033]0;%s\007" % WINDOW_TITLE)
        if a.reason == "relaunch":
            sys.stdout.write(RELAUNCH_BANNER + "\n\n")
        elif a.reason == "attached":
            sys.stdout.write(ATTACHED_BANNER + "\n\n")
        else:
            sys.stdout.write(BANNER + "\n")
            sys.stdout.write("(auto-started at %s; live output follows)\n\n" % time.strftime("%H:%M"))
        sys.stdout.flush()
        out = getattr(sys.stdout, "buffer", None)

        def _write(b):
            try:
                if out is not None:
                    out.write(b)
                    out.flush()
                else:
                    sys.stdout.write(b.decode("utf-8", "replace"))
                    sys.stdout.flush()
            except (OSError, ValueError):
                pass

        def _say(m):
            _write(m.encode("utf-8"))

        tracker = ChildTracker(a.data_dir, a.comfyui_pid, a.supervisor_pid, say=_say)
        quiet = (lambda: _say(ATTACHED_QUIET_LINE + "\n")) if a.reason == "attached" else None
        follow(os.path.join(a.data_dir, "comfyui.log"), a.offset, _write, tracker,
               quiet_after=ATTACHED_QUIET_S, on_quiet=quiet)
        how = end_of_run(a.data_dir, tracker.pid, _say)
    finally:
        _release_lock(a.data_dir)
    if how == "moved":
        return 0
    try:
        time.sleep(ENDED_KEEP_S)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(viewer_main(sys.argv[1:]))
