# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""At-boot crash-recovery guard. Stdlib-only, standalone.

An at-boot task that launched ComfyUI unconditionally whenever port 8188 was
free would resurrect ComfyUI after every clean reboot, so the user could not
keep it off. This guard recovers ONLY after a crash, honoring the last-known
desired run state that comcon-node persists (comcon_desired_state.json):

  - "running" when the box went down  -> the user wanted it up (crash / unclean
    shutdown / mid-generation power loss) -> recover: exit 0.
  - "stopped" (a clean user-initiated stop) or an absent/unreadable marker (never
    started, or a conservative first-ever boot) -> stay off: exit 3.

This script is invoked by the boot task (comfyui-autostart-guard.cmd) before
launching. It decides ONLY whether recovery is warranted;
the caller keeps the existing clobber-guard / port-8188 race protection before it
actually relaunches. In-session crash recovery (process dies, OS stays up) is
unchanged -- the supervisor handles that while desired-state is still "running".

LOCKSTEP with core/supervisor_link.py: DESIRED_STATE_FILE and the payload schema
are duplicated here because this script MUST remain stdlib-only and standalone
(it cannot import the comcon_node package, which pulls heavy deps). Change both
files together.
"""
import argparse
import json
import os
import platform
import sys

# LOCKSTEP with supervisor_link.DESIRED_STATE_FILE. Keep in sync.
DESIRED_STATE_FILE = "comcon_desired_state.json"

# If ComfyUI was on it should autostart; if it was off it must NEVER autostart.
# Markers of schema version 1 are NOT trusted: those nodes never recorded a
# POSIX Ctrl-C / `kill` / launcher-quit as a stop, so a v1 "running" may
# describe a ComfyUI the user turned off. A v1 marker therefore means "do not
# start"; the next start rewrites it at version 2.
# LOCKSTEP with supervisor_link.DESIRED_STATE_VERSION and supervisor.py.
MIN_TRUSTED_DESIRED_STATE_VERSION = 2
# LOCKSTEP with supervisor.py _HALTED_FILE: the supervisor's crash-loop halt.
HALTED_FILE = "comcon_supervisor_halted.json"

# Exit codes are the guard's contract with the boot .cmd:
#   0 -> RECOVER (relaunch ComfyUI, subject to the caller's port/clobber guard)
#   3 -> NO-OP   (leave ComfyUI off)
RECOVER_EXIT = 0
NOOP_EXIT = 3


def _default_data_dir() -> str:
    """Platform data dir, mirroring core.config.get_data_dir (read-only: no mkdir).

    - Windows: %APPDATA%/Comcon/
    - macOS:   ~/Library/Application Support/Comcon/
    - Linux:   $XDG_CONFIG_HOME/Comcon/  (default ~/.config/Comcon/)
    """
    system = platform.system()
    if system == "Windows":
        base = os.environ.get("APPDATA", os.path.expanduser("~/AppData/Roaming"))
        return os.path.join(base, "Comcon")
    if system == "Darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "Comcon")
    base = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    return os.path.join(base, "Comcon")


def read_desired_state(data_dir):
    """Return the parsed desired-state marker, or {} if absent/unreadable/non-dict."""
    path = os.path.join(data_dir, DESIRED_STATE_FILE)
    try:
        with open(path, "r", encoding="utf-8") as f:
            record = json.load(f)
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(record, dict):
        return {}
    return record


def decide_recovery(record):
    """Pure: True iff the desired run-state was "running" (=> recover on boot).

    Any other value, a missing "state" key, or a non-dict/empty record means do
    not recover -- the conservative choice that leaves a cleanly-stopped or
    never-started box off.
    """
    if not isinstance(record, dict):
        return False
    try:
        version = int(record.get("version", 0))
    except (TypeError, ValueError):
        return False
    if version < MIN_TRUSTED_DESIRED_STATE_VERSION:
        return False
    return record.get("state") == "running"


def boot_decision(data_dir):
    """THE boot-autostart decision (single authority for every OS's boot hook,
    the Windows .cmd guard, supervisor.py --boot-recover, and the panel).

    Returns (start: bool, reason: str). Fail CLOSED: anything but a trusted
    "running" marker means do not start.
      was_running           -> start
      stopped_by_user       -> the user stopped ComfyUI; stay off
      no_marker             -> absent / unreadable / corrupt; stay off
      untrusted_old_marker  -> written at schema version 1; stay off until next start
      crash_loop_halted     -> the supervisor gave up after repeated crashes;
                               respect that, stay off until the user starts it
    """
    record = read_desired_state(data_dir)
    if not record:
        return False, "no_marker"
    if record.get("state") == "stopped":
        return False, "stopped_by_user"
    if record.get("state") != "running":
        return False, "no_marker"
    if not decide_recovery(record):
        return False, "untrusted_old_marker"
    if os.path.exists(os.path.join(data_dir, HALTED_FILE)):
        return False, "crash_loop_halted"
    return True, "was_running"


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Decide whether ComfyUI should be recovered at boot."
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Comcon data dir (default: platform AppData location).",
    )
    args = parser.parse_args(argv)

    data_dir = args.data_dir or _default_data_dir()
    recover, reason = boot_decision(data_dir)
    # The words live in core/console_messages.py
    # (loaded by path: this guard is a separate process).
    _cm = _load_console_messages()
    if recover:
        sys.stderr.write(_cm.render("BOOT_GUARD_RECOVER") + "\n")
        return RECOVER_EXIT
    # ComfyUI simply staying off needs no line; a crash-loop halt needs the user.
    if reason == "crash_loop_halted":
        sys.stderr.write(_cm.render("BOOT_GUARD_HALTED") + "\n")
    return NOOP_EXIT


def _load_console_messages():
    import importlib.util as _ilu
    if "comcon_console_messages" in sys.modules:
        return sys.modules["comcon_console_messages"]
    _p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core", "console_messages.py")
    _spec = _ilu.spec_from_file_location("comcon_console_messages", _p)
    _mod = _ilu.module_from_spec(_spec)
    # dataclasses resolve the defining module via sys.modules.
    sys.modules["comcon_console_messages"] = _mod
    _spec.loader.exec_module(_mod)
    return _mod


if __name__ == "__main__":
    sys.exit(main())
