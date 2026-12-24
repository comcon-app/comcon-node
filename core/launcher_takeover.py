"""The launcher takes over.

A second launch of the SAME ComfyUI does not simply exit. When a Comcon
supervisor owns the running one and this launch is not that supervisor's own child,
ask that supervisor to stop it over the existing IPC verb, wait for it to go, and
carry on booting here, in this launch's own window. stop_child is used, not a new
verb, so it works with a supervisor already running an older node: supervisors
outlive ComfyUI restarts. That supervisor exits after the stop; this process
spawns its own, born with this console.

Never: another port (a second GPU), a parent that is the supervisor (a
relaunch losing a race), a managed launcher (never stop another manager's child).
A launch with no console is shown by the viewer its new supervisor opens.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Callable

WAIT_SECONDS = 30.0
REFUSE_SECONDS = 30.0
_POLL_SECONDS = 0.5


def should_take_over(existing_sv, *, my_port, parent_pid, supervisor_pid,
                     is_managed: bool, supervisor_up: bool) -> bool:
    """Pure decision. ``existing_sv`` already names a different, live ComfyUI."""
    if not isinstance(existing_sv, dict) or not existing_sv.get("comfyui_pid"):
        return False
    rec_port = existing_sv.get("comfy_port")
    if rec_port is not None and my_port is not None and rec_port != my_port:
        return False
    if is_managed or not supervisor_up:
        return False
    if supervisor_pid and parent_pid == supervisor_pid:
        return False
    return True


def take_over(owner_pid, *, push_stop: Callable[[], bool], owner_alive: Callable[[int], bool],
              port_bound: Callable[[], bool], supervisor_up: Callable[[], bool],
              rendering: Callable[[], bool], key_within: Callable[[float], bool],
              say: Callable[..., None], sleep=time.sleep, now=time.monotonic,
              wait_seconds: float = WAIT_SECONDS) -> str:
    """"took_over" once the owner, its port and its supervisor are all gone.
    "refused": a render is running and nobody pressed a key; it keeps running.
    "failed": the owner may still run; the caller must not boot a second one."""
    if rendering():
        say("LAUNCHER_TAKEOVER_RENDERING")
        if not key_within(REFUSE_SECONDS):
            return "refused"
    say("LAUNCHER_TAKEOVER_START", state="serving" if port_bound() else "still starting")
    if not push_stop():
        return "failed"
    deadline = now() + wait_seconds
    while now() < deadline:
        if not owner_alive(owner_pid) and not port_bound() and not supervisor_up():
            return "took_over"
        sleep(_POLL_SECONDS)
    return "failed"


def rendering_now(port, timeout: float = 2.0, urlopen=urllib.request.urlopen) -> bool:
    """A job on the owner, per ComfyUI's own /queue. A hung owner answers nothing:
    not rendering, so the take-over can end it. It may be another version than this one, and its
    routes cannot be seen from here (core/comfy_http.py), so a 404 is asked again the old way."""
    for path in ("/api/queue", "/queue"):
        try:
            with urlopen("http://127.0.0.1:%d%s" % (int(port), path), timeout=timeout) as r:
                return bool(json.loads(r.read() or b"{}").get("queue_running"))
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                return False
        except Exception:
            return False
    return False


def key_within(seconds: float, stdin=None) -> bool:
    """True when a person pressed a key. No terminal: nobody can answer, so False."""
    stdin = stdin if stdin is not None else sys.stdin
    try:
        if not stdin.isatty():
            return False
        if os.name == "nt":
            import msvcrt
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                if msvcrt.kbhit():
                    msvcrt.getch()
                    return True
                time.sleep(0.1)
            return False
        # A terminal in canonical mode shows select() nothing until Enter: cbreak for
        # the wait, then give it back ('Press any key' would never see the key).
        import select
        import termios
        import tty
        fd = stdin.fileno()
        saved = termios.tcgetattr(fd)
        try:
            # TCSANOW, not the default TCSAFLUSH: a flush throws away a key the user
            # typed before this line showed.
            tty.setcbreak(fd, termios.TCSANOW)
            hit = bool(select.select([fd], [], [], seconds)[0])
            if hit:
                os.read(fd, 1024)
            return hit
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)
    except Exception:
        return False
