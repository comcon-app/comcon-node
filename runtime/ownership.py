"""THE owner of "a ComfyUI is starting or running on this install" (comcon-node 2.3.63).

There is ONE answer to that question. The fact used to be re-guessed by ~9 deciders from 4 proxies (port, pid
file, record + 300 s grace, WS) and was born only at custom-node import, 1-3 min
into a launch on a slow machine.

THE MASTER: a lease, comcon_comfyui_<port>.lock in the Comcon data dir, an OS lock
HELD BY THE COMFYUI PROCESS ITSELF for its whole life (Windows msvcrt.locking on a
non-inheritable handle; POSIX fcntl.lockf, per process, not inherited by fork). The
kernel drops it the instant that process ends -- crash, kill, power-off -- so "is
there an owner" needs no pid, clock, grace or identity rule and a stale owner can
never block a start. Per port: another port is a second GPU (PRE-BETA A5).

Taken first thing in every ComfyUI, from prestartup_script.py (before torch); the
node import calls ensure() as the fallback. Every start path decides through
claim(origin): the user's launcher, boot auto-start, crash relaunch, dashboard
Restart / D3 (supervisor children carry COMCON_ORIGIN), and the take-over. The
supervisor's one spawn site asks owner_present() first. The port is a HEALTH
signal (bind settle), never an owner -- except for a ComfyUI from a node older
than 2.3.63, which holds no lease (legacy_owner, transitional).

Standalone: stdlib + core/*.py siblings loaded by path (this runs inside ComfyUI
before our package is imported). Detector: scripts/check_comfy_owner.py
(G-COMFY-OWNER in check-vetoes).
"""
from __future__ import annotations

import json
import os
import platform
import socket
import sys
import time

LEASE_FMT = "comcon_comfyui_%d.lock"
NOTE_FMT = "comcon_comfyui_%d.json"
ORIGINS = ("user", "autostart", "relaunch", "restart")
ORIGIN_ENV = "COMCON_ORIGIN"
_SUPERVISOR_JSON = "comcon_supervisor.json"
_SUPERVISOR_PID = "comcon_supervisor.pid"
# Mirror of core/supervisor_link.py + supervisor.py (detector: tests/test_comfy_ownership.py).
_IPC_HOST = "127.0.0.1"
_IPC_PORT = 17188
_HERE = os.path.dirname(os.path.abspath(__file__))
_NODE_ROOT = os.path.dirname(_HERE)   # core/ lives beside runtime/
_HELD: dict = {}            # port -> fd this process holds for its life
# ONE instance per process: prestartup_script.py and the node import must share
# _HELD, so both load this file under this key (load() below / prestartup_script).
MODULE_KEY = "_comcon_ownership"


def load(path: str):
    """This module, the one instance per process (sys.modules[MODULE_KEY])."""
    mod = sys.modules.get(MODULE_KEY)
    if mod is not None:
        return mod
    import importlib.util as _ilu
    spec = _ilu.spec_from_file_location(MODULE_KEY, path)
    mod = _ilu.module_from_spec(spec)
    sys.modules[MODULE_KEY] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(MODULE_KEY, None)
        raise
    return mod


# -- siblings, data dir ---------------------------------------------------------

def _sibling(rel: str, name: str):
    """A stdlib-only module of this node, by path (never the package)."""
    import importlib.util as _ilu
    key = "_comcon_owner_" + name
    if key in sys.modules:
        return sys.modules[key]
    spec = _ilu.spec_from_file_location(key, os.path.join(_NODE_ROOT, rel))
    mod = _ilu.module_from_spec(spec)
    sys.modules[key] = mod      # BEFORE exec: a @dataclass module needs it
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(key, None)
        raise
    return mod


def _data_dir() -> str:
    """Mirror of core/config.get_data_dir + supervisor._data_dir (same detector)."""
    s = platform.system()
    if s == "Windows":
        base = os.environ.get("APPDATA", os.path.expanduser("~/AppData/Roaming"))
        return os.path.join(base, "Comcon")
    if s == "Darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "Comcon")
    base = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    return os.path.join(base, "Comcon")


def port_from_argv(argv) -> int:
    argv = list(argv or [])
    for i, tok in enumerate(argv):
        try:
            if tok == "--port" and i + 1 < len(argv):
                return int(argv[i + 1])
            if isinstance(tok, str) and tok.startswith("--port="):
                return int(tok.split("=", 1)[1])
        except ValueError:
            break
    return 8188


def _read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


# -- the lease ------------------------------------------------------------------

def lease_path(data_dir: str, port: int) -> str:
    return os.path.join(data_dir, LEASE_FMT % int(port))


def note_path(data_dir: str, port: int) -> str:
    return os.path.join(data_dir, NOTE_FMT % int(port))


# "Another process holds it" -- every other lock error means "this filesystem gives
# no lock" (a network home dir, ENOLCK): then the lease cannot decide anything and
# this process runs without one (never a false owner); the boot precheck's record +
# served check and the 015 port settle still apply (the retired guards stay retired).
_HELD_ERRNOS = {getattr(__import__("errno"), n) for n in ("EAGAIN", "EACCES", "EDEADLK", "EWOULDBLOCK")
                if hasattr(__import__("errno"), n)}
LOCK_UNSUPPORTED: dict = {}     # port -> errno, when the lock itself is unavailable


def _try_lock(fd: int) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in _HELD_ERRNOS or exc.errno is None:
            return False
        LOCK_UNSUPPORTED["last"] = exc.errno
        return True


def _unlock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.lockf(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _open_lease(data_dir: str, port: int) -> int:
    os.makedirs(data_dir, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOINHERIT", 0)
    return os.open(lease_path(data_dir, port), flags, 0o644)


def acquire(data_dir: str, port: int) -> bool:
    """Take the lease for this process's life. True if this process holds it."""
    port = int(port)
    if port in _HELD:
        return True
    fd = _open_lease(data_dir, port)
    if _try_lock(fd):
        _HELD[port] = fd
        return True
    os.close(fd)
    return False


def holds(port: int) -> bool:
    return int(port) in _HELD


def held_elsewhere(data_dir: str, port: int) -> bool:
    """Another live process holds the lease. Probes and lets go at once."""
    port = int(port)
    if port in _HELD or not os.path.isfile(lease_path(data_dir, port)):
        return False
    try:
        fd = os.open(lease_path(data_dir, port), os.O_RDWR | getattr(os, "O_NOINHERIT", 0))
    except OSError:
        return False
    try:
        if _try_lock(fd):
            _unlock(fd)
            return False
        return True
    finally:
        os.close(fd)


def wait_free(data_dir: str, port: int, timeout: float, sleep=time.sleep,
              clock=time.monotonic) -> bool:
    end = clock() + timeout
    while held_elsewhere(data_dir, port):
        if clock() >= end:
            return False
        sleep(0.25)
    return True


def write_note(data_dir: str, port: int, *, pid: int, origin: str, context: str,
               took_over=None) -> dict:
    """Who holds the lease (information; the lock is the truth). Holder only."""
    note = {"pid": int(pid), "origin": origin, "launch_context": context,
            "since": time.time()}
    try:   # Linux: exact, clock-step-proof identity for _identity (None elsewhere)
        _pi = _sibling("core/proc_info.py", "proc_info")
        note["boot_id"], note["start_ticks"] = _pi.linux_boot_id(), _pi.linux_start_ticks(pid)
    except Exception:
        pass
    if took_over:
        note["took_over"] = took_over
    path = note_path(data_dir, port)
    tmp = path + ".%d.tmp" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(note, fh)
    os.replace(tmp, path)
    return note


def read_note(data_dir: str, port: int) -> dict:
    return _read_json(note_path(data_dir, port))


def _identity(pid: int, note: dict) -> str:
    """Is the live `pid` the holder that wrote `note`? proc_info.record_pid_identity
    (the one pid-reuse rule): "match" | "reused" | "unknown". Never raises."""
    try:
        return _sibling("core/proc_info.py", "proc_info").record_pid_identity(
            int(pid), note.get("since"), boot_id=note.get("boot_id"),
            start_ticks=note.get("start_ticks"))
    except Exception:
        return "unknown"


# -- owner present: the one answer every start path asks -------------------------

def _served(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.5):
            return True
    except (OSError, ValueError):
        return False


def legacy_identity(data_dir: str, pid: int) -> str:
    """Is `pid` the ComfyUI the supervisor record describes? record_pid_identity on the
    record's launched_at / boot_id + start_ticks: "match" | "reused" | "unknown"."""
    rec = _read_json(os.path.join(data_dir, _SUPERVISOR_JSON))
    return _identity(pid, {"since": rec.get("launched_at"), "boot_id": rec.get("boot_id"),
                           "start_ticks": rec.get("start_ticks")})


def legacy_owner(data_dir: str, port: int, *, me=None, alive=None, served=None, identity=None):
    """TRANSITIONAL (remove once no pre-2.3.63 node runs): a ComfyUI from an older
    node holds no lease. It is the recorded ComfyUI, alive, on this port, serving,
    and not proven to be another process (LEGACY-OWNER-LAUNCHED-AT-IDENTITY-001: a
    dead ComfyUI's pid handed to another program is no owner). "unknown" still
    counts here, so nothing starts a second ComfyUI over it; the take-over in claim()
    stops it only on "match". Returns its pid or None."""
    rec = _read_json(os.path.join(data_dir, _SUPERVISOR_JSON))
    try:
        pid = int(rec.get("comfyui_pid") or 0)
    except (TypeError, ValueError):
        return None
    if not pid or (me is not None and pid == int(me)):
        return None
    rec_port = rec.get("comfy_port")
    if rec_port is not None and int(rec_port) != int(port):
        return None
    alive = alive or _sibling("core/proc_info.py", "proc_info").pid_definitely_alive
    served = served or _served
    if not (alive(pid) and served(port)):
        return None
    identity = identity or (lambda p: legacy_identity(data_dir, p))
    return pid if identity(pid) != "reused" else None


def owner_present(data_dir: str, port: int, *, me=None, alive=None, served=None) -> "dict | None":
    """THE "a ComfyUI is starting or running here" answer: {"pid", "origin", "lease"}
    or None. The lease first; the legacy owner only when no lease is held."""
    if held_elsewhere(data_dir, port):
        n = read_note(data_dir, port)
        return {"pid": n.get("pid"), "origin": n.get("origin"), "lease": True}
    if holds(port):
        return None
    pid = legacy_owner(data_dir, port, me=me, alive=alive, served=served)
    if pid:
        return {"pid": pid, "origin": "legacy", "lease": False}
    return None


# -- the IPC stop and the supervisor --------------------------------------------

def push_stop_child(data_dir: str = None) -> bool:
    """The supervisor's stop_child verb (core/supervisor_link.push_ipc_command).
    reason "takeover" (2.3.64): the old supervisor tells ITS window where ComfyUI went
    (SUPERVISOR_MOVED_OLD_WINDOW); an older supervisor ignores the field.
    token (2.3.65, SUPERVISOR-IPC-TOKEN-001): read from THIS install's data dir; the
    supervisor refuses a command without it (a test's temp data dir has none)."""
    try:
        tok = _sibling("core/ipc_token.py", "ipc_token").read(data_dir or _data_dir())
    except Exception:
        tok = None              # refused by a 2.3.65+ supervisor; an older one ignores it
    try:
        with socket.create_connection((_IPC_HOST, _IPC_PORT), timeout=1.0) as s:
            s.sendall((json.dumps({"type": "stop_child", "reason": "takeover", "token": tok})
                       + "\n").encode("utf-8"))
        return True
    except OSError:
        return False


def supervisor_up(data_dir: str) -> bool:
    """The recorded supervisor still lives, or its IPC port is still held."""
    try:
        with open(os.path.join(data_dir, _SUPERVISOR_PID), "r", encoding="utf-8") as fh:
            pid = int((fh.read().split() or ["0"])[0])
    except (OSError, ValueError):
        pid = 0
    if pid:
        try:
            if _sibling("core/proc_info.py", "proc_info").pid_definitely_alive(pid):
                return True
        except Exception:
            pass
    try:
        with socket.create_connection((_IPC_HOST, _IPC_PORT), timeout=0.3):
            return True
    except OSError:
        return False


def _terminate_pid(pid: int) -> bool:
    """A lease holder with no supervisor yet (still in its imports): this launch ends
    it itself. Safe: the lease proves it is OUR ComfyUI on this port. Never a pid <= 1:
    os.kill(0, ...) would signal this whole process group, -1 every process."""
    try:
        if int(pid) <= 1:
            return False
        if os.name == "nt":
            import ctypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            h = k32.OpenProcess(0x0001, False, int(pid))      # PROCESS_TERMINATE
            if not h:
                return False
            try:
                return bool(k32.TerminateProcess(h, 1))
            finally:
                k32.CloseHandle(h)
        import signal
        os.kill(int(pid), signal.SIGTERM)
        return True
    except Exception:
        return False


# -- the decision ----------------------------------------------------------------

def _say_console(key: str, _out=None, **fields) -> None:
    """A catalogued line (core/console_messages.py, the master) on this launch's output,
    or on `_out` (the supervisor's attached Windows console, whose stdout is NUL)."""
    try:
        _cm = _sibling("core/console_messages.py", "console_messages")
        print(_cm.render(key, **fields), file=_out, flush=True)
    except Exception:
        pass


def launch_context(argv=None) -> str:
    try:
        le = _sibling("core/launch_env.py", "launch_env")
        pi = _sibling("core/proc_info.py", "proc_info")
        return le.detect_launch_context(list(argv if argv is not None else sys.argv),
                                        sys.executable, pi.parent_process_name(),
                                        os.getcwd(), sys.platform)
    except Exception:
        return "bare_python"


def _no_second_browser_tab(modules=None) -> bool:
    """2.3.64: a take-over restart keeps the browser tab the
    old ComfyUI opened (it reconnects by itself), so this ComfyUI does not open another.
    ComfyUI parses its args at import (main.py) and reads args.auto_launch only after
    the prestartup scripts, on 0.18.1 and 0.20.1. Never imports ComfyUI: no parsed
    args in this process (a test, an older layout) means nothing to change."""
    mod = (sys.modules if modules is None else modules).get("comfy.cli_args")
    args = getattr(mod, "args", None)
    if args is None or not getattr(args, "auto_launch", False):
        return False
    try:
        args.auto_launch = False
    except Exception:
        return False
    return True


def claim(origin: str = None, *, data_dir=None, port=None, me=None, env=None, argv=None,
          context=None, say=None, push_stop=None, terminate=None, sup_up=None,
          rendering=None, key_within=None, sleep=time.sleep, exit_now=None,
          served=None, alive=None, takeover=None, lease_wait_s: float = 35.0) -> str:
    """Every start path, one decision. Returns "won" | "took_over" | "yield" |
    "duplicate" | "refused" | "failed" | "not_comfyui". Holding the lease afterwards
    <=> won/took_over. `origin` defaults to $COMCON_ORIGIN (a supervisor child) or "user"."""
    env = os.environ if env is None else env
    origin = origin or env.get(ORIGIN_ENV) or "user"
    data_dir = data_dir or _data_dir()
    # NODE-START-ONLY-IN-COMFYUI-001 (2.3.67): only a real ComfyUI (or an isolated
    # node test) may take the lease, stop an owner or write a note (core/comfy_host.py).
    if not _sibling("core/comfy_host.py", "comfy_host").is_comfyui_host(data_dir):
        return "not_comfyui"
    argv = argv if argv is not None else sys.argv
    port = int(port if port is not None else port_from_argv(argv))
    me = int(me if me is not None else os.getpid())
    say = say or _say_console
    exit_now = exit_now or (lambda: os._exit(0))
    context = context or launch_context(argv)
    if not acquire(data_dir, port):
        # held_elsewhere() takes the lock for an instant to probe it: one short retry
        # so a probe at the same moment is never read as an owner (fable LOW-2)
        sleep(0.2)
        acquire(data_dir, port)
    if not holds(port):
        # ComfyUI-Manager's restart is os.execv: on Windows a NEW process whose parent
        # is the old one, still letting go of the lease. That is a hand-over, not a
        # second ComfyUI (POSIX keeps the pid; the lease fd closes on exec).
        n = read_note(data_dir, port)
        if n.get("pid") and int(n.get("pid")) == os.getppid():
            if wait_free(data_dir, port, lease_wait_s, sleep=sleep):
                acquire(data_dir, port)
    if holds(port):
        legacy = legacy_owner(data_dir, port, me=me, alive=alive, served=served)
        if legacy is None:
            write_note(data_dir, port, pid=me, origin=origin, context=context)
            return "won"
        if legacy_identity(data_dir, legacy) != "match":
            say("DUPLICATE_COMFYUI_PORT", port=port)   # serving, not proven ours: never stop it
            fd = _HELD.pop(int(port), None)      # "failed" never holds the lease (count LOW-1)
            if fd is not None:
                os.close(fd)
            exit_now()
            return "failed"
        owner = {"pid": legacy, "origin": "legacy", "lease": False}
    else:
        # The holder writes its note right AFTER it takes the lock: in that gap the
        # note is missing, or names an earlier, dead holder. Never act on a pid that
        # is not proven live (a blind stop of pid 0 would signal our own group).
        _alive = alive or _sibling("core/proc_info.py", "proc_info").pid_definitely_alive
        n = read_note(data_dir, port)
        for _ in range(20):
            try:
                # live AND not a reused pid (a dead earlier holder's note can name a
                # live, unrelated process: fable MEDIUM on 959470b8)
                if (n.get("pid") and int(n["pid"]) > 1 and _alive(int(n["pid"]))
                        and _identity(int(n["pid"]), n) != "reused"):
                    break
            except (TypeError, ValueError):
                pass
            sleep(0.25)
            n = read_note(data_dir, port)
        else:
            say("LAUNCHER_TAKEOVER_FAILED")      # an owner we cannot name: never stop blind
            exit_now()
            return "failed"
        owner = {"pid": n.get("pid"), "origin": n.get("origin"),
                 "context": n.get("launch_context"), "lease": True, "note": n}
    if origin != "user":
        # a supervisor child that lost: never a second ComfyUI; its supervisor stops it
        if owner.get("origin") == "user":
            say("LAUNCH_YIELD_TO_USER")
        (push_stop or (lambda: push_stop_child(data_dir)))()
        for _ in range(60):
            sleep(0.5)
        # the stop never landed: still never a second ComfyUI (fable LOW-1). Our
        # supervisor's relaunch asks owner_present() first and will not spawn again.
        exit_now()
        return "yield"
    le = _sibling("core/launch_env.py", "launch_env")
    if le.is_managed_context(context) or le.is_managed_context(owner.get("context")):
        say("DUPLICATE_COMFYUI", pid=owner.get("pid"))
        exit_now()
        return "duplicate"
    sup_up = sup_up or (lambda: supervisor_up(data_dir))
    supervised = sup_up()
    owner_pid = int(owner.get("pid") or 0)

    def _stop():
        if supervised:
            return (push_stop or (lambda: push_stop_child(data_dir)))()
        # ending a process ourselves needs POSITIVE proof it is the holder that wrote
        # the note (started no later than the note): otherwise no stop, "failed"
        if owner.get("lease") and _identity(owner_pid, owner.get("note") or {}) != "match":
            return False
        return (terminate or _terminate_pid)(owner_pid)

    def _owner_alive(_pid):
        if owner.get("lease"):
            return held_elsewhere(data_dir, port)
        return (alive or _sibling("core/proc_info.py", "proc_info").pid_definitely_alive)(_pid)

    lt = takeover or _sibling("core/launcher_takeover.py", "launcher_takeover")
    seen = {}

    def _say(key, **f):
        if key == "LAUNCHER_TAKEOVER_START":
            seen["state"] = f.get("state")
        if key == "LAUNCHER_TAKEOVER_FAILED":
            say(key)
        else:
            say(key, pid=owner_pid, **f)
    verdict = lt.take_over(
        owner_pid, push_stop=_stop, owner_alive=_owner_alive,
        port_bound=lambda: (served or _served)(port),
        supervisor_up=(lambda: supervised and sup_up()),
        rendering=rendering or (lambda: lt.rendering_now(port)),
        key_within=key_within or lt.key_within, say=_say, sleep=sleep)
    if verdict == "took_over" and wait_free(data_dir, port, lease_wait_s, sleep=sleep) \
            and acquire(data_dir, port):
        took = {"pid": owner_pid, "state": seen.get("state") or "still starting"}
        write_note(data_dir, port, pid=me, origin=origin, context=context, took_over=took)
        # only a USER launch opened a tab; an auto-start or supervisor relaunch runs with
        # --disable-auto-launch, so ending it must leave this ComfyUI's own tab (fable 2.3.64)
        if owner.get("origin") == "user":
            _no_second_browser_tab()
        return "took_over"
    if verdict == "refused":
        say("LAUNCHER_TAKEOVER_REFUSED")
        exit_now()
        return "refused"
    say("LAUNCHER_TAKEOVER_FAILED")
    exit_now()
    return "failed"


def ensure(origin: str = None, **kw) -> str:
    """The node import's call: a no-op when prestartup already won the lease (normal);
    the same decision otherwise (an older ComfyUI that skipped prestartup)."""
    port = int(kw.get("port") if kw.get("port") is not None
               else port_from_argv(kw.get("argv") if kw.get("argv") is not None else sys.argv))
    if holds(port):
        return "held"
    kw["port"] = port
    return claim(origin, **kw)


def own_takeover(data_dir: str, port: int) -> "dict | None":
    """The take-over this process did (its own note), for the repeat-when-serving line."""
    n = read_note(data_dir, port)
    if n.get("pid") == os.getpid() and isinstance(n.get("took_over"), dict):
        return n["took_over"]
    return None
