# SPDX-License-Identifier: GPL-3.0-or-later
"""THE master of every line comcon-node shows
in ComfyUI's console.

Every user-visible console string lives here, frozen and reviewed. The
ONLY emitter is ``core/console.user(MSG_ID, **fields)``; everything else is a
diagnostic and goes to ``<data_dir>/logs/comcon-node.log`` via
``core/console.diag``.

Adding, removing or rewording an entry changes
``tests/golden/console_catalog.json`` and therefore needs the copy approval
token in the
commit message (tests/test_console_catalog_golden.py). Permission to edit the code does NOT
authorize wording.

STANDALONE: this module imports only the stdlib, so the separate-process
helpers (boot_console.py, boot_recovery_guard.py) load it by file path.
"""
from __future__ import annotations

import string
from dataclasses import dataclass

PREFIX = "[Comcon]"
APPROVED_2026_10_08 = "founder 2026-10-08"
APPROVED_2026_12_03 = "founder 2026-12-03"   # node 2.3.89 PAIRING_CODE

# Entries moved VERBATIM from reviewed text that predates the one
# prefix (boxes and the separate-process helpers). Frozen as-is; they are the
# only entries allowed to not start with PREFIX.
VERBATIM_LEGACY_IDS = frozenset({
    "DUPLICATE_COMFYUI",
    "DUPLICATE_COMFYUI_PORT",
    "LAUNCHER_TAKEOVER_START",
    "LAUNCHER_TAKEOVER_RENDERING",
    "LAUNCHER_TAKEOVER_FAILED",
    "LAUNCHER_TAKEOVER_REFUSED",
    "SUPERVISOR_MOVED_OLD_WINDOW",
    "DRIVE_WAIT",
    "DRIVE_MISSING_SUMMARY",
    "BOOT_VIEWER_BANNER",
    "BOOT_VIEWER_RELAUNCH_BANNER",
    "BOOT_VIEWER_STARTED",
    "BOOT_VIEWER_ENDED",
    "BOOT_VIEWER_MOVED",
    "BOOT_VIEWER_ATTACHED_QUIET",
    "LAUNCH_YIELD_TO_USER",
    "BOOT_GUARD_RECOVER",
    "BOOT_GUARD_NOOP",
})


class ConsoleTemplateError(ValueError):
    """A render call whose fields do not match the template exactly."""


@dataclass(frozen=True)
class Msg:
    id: str
    level: str          # "info" | "warning" | "error"
    audience: str       # always "user" (diagnostics are not catalogued)
    template: str
    frozen: bool = True
    approved: str = APPROVED_2026_10_08

    @property
    def fields(self) -> frozenset:
        return frozenset(
            name for _, name, _, _ in string.Formatter().parse(self.template)
            if name
        )


_BOX = "=" * 74

_ENTRIES = (
    # node 2.3.89 pairing (core/pairing.py): written ONLY to the original terminal fd + an owner-only file, never
    # through console.user / logging (ComfyUI serves its log without a login at /internal/logs).
    Msg("PAIRING_CODE", "info", "user",
        "[Comcon] Pairing code: {code} (works for 10 minutes). Type it in the Comcon panel in ComfyUI to pair "
        "this browser.", approved=APPROVED_2026_12_03),
    Msg("CONNECTED_TELEMETRY_OFF", "info", "user",
        '[Comcon] Connected to {server}. Usage analytics is off. To help improve '
        'Comcon, turn it on in Comcon Settings → Privacy → '
        '"Share usage and diagnostics data".'),
    Msg("CONNECTED_TELEMETRY_ON", "info", "user",
        "[Comcon] Connected to {server}. Usage analytics is on. Thank you "
        "(usage counts and file names, never your prompts or images)."),
    Msg("TELEMETRY_NOW_ON", "info", "user",
        "[Comcon] Usage analytics is now on."),
    Msg("TELEMETRY_NOW_OFF", "info", "user",
        "[Comcon] Usage analytics is now off."),
    Msg("NOT_SIGNED_IN", "info", "user",
        "[Comcon] Not signed in. Open the Comcon panel in ComfyUI to connect this machine."),
    Msg("UNREACHABLE", "warning", "user",
        "[Comcon] Can't reach {server}. Retrying in the background; ComfyUI keeps working."),
    Msg("RECONNECTED", "info", "user",
        "[Comcon] Reconnected to {server}."),
    Msg("AUTH_INVALID", "error", "user",
        "[Comcon] This machine's sign-in is no longer valid. Open the Comcon panel "
        "to sign in again."),
    Msg("DUPLICATE_CONNECTION", "error", "user",
        "[Comcon] Another ComfyUI on this machine is already connected to Comcon. "
        "Close it, or restart this one."),
    Msg("CLOCK_SKEW", "error", "user",
        "[Comcon] Can't connect: this computer's clock is off by about {seconds} "
        "seconds. Turn on automatic date and time, then restart ComfyUI."),
    Msg("MISSING_DEPENDENCY", "error", "user",
        '[Comcon] Missing Python package "{package}". Run scripts\\install.bat (Windows) or '
        "scripts/install.sh, or python -m pip install -r requirements.txt with the Python "
        "that runs ComfyUI, then restart ComfyUI."),
    Msg("REMOTE_STOP", "warning", "user",
        "[Comcon] Stopping ComfyUI (requested from your Comcon dashboard)."),
    Msg("JOB_FAILED", "warning", "user",
        "[Comcon] A Comcon job failed: {reason}. Details are on your dashboard."),
    # Duplicate-launch boxes, moved verbatim
    # from __init__.py (only the %-placeholders became named fields).
    # Restart and take-over lines.
    Msg("DUPLICATE_COMFYUI", "warning", "user",
        "COMCON: another ComfyUI (pid {pid}) is running under its own manager, so this "
        "start is cancelled. Stop it there first, then start again."),
    Msg("LAUNCHER_TAKEOVER_START", "warning", "user",
        "COMCON: ComfyUI is already running here (pid {pid}, {state}). Restarting it in "
        "this window: stopping the old one (up to 30 s)..."),
    Msg("LAUNCHER_TAKEOVER_RENDERING", "warning", "user",
        "COMCON: ComfyUI (pid {pid}) is rendering a job. Press any key to restart it here "
        "anyway, or wait 30 s: this start is cancelled and the render continues."),
    # 2.3.64: never promise the window closes
    # (a .bat with `pause` keeps it open); say what happens to THIS start.
    Msg("LAUNCHER_TAKEOVER_REFUSED", "info", "user",
        "COMCON: no key pressed, so this start is cancelled. The render continues in the "
        "other window. You can close this window."),
    # 2.3.66: a start waits for the
    # drive that held its custom nodes / models at the last good start; then one line.
    Msg("DRIVE_WAIT", "info", "user",
        "COMCON: waiting up to {minutes} min for the drive with your custom nodes/models "
        "({path}) to appear; ComfyUI starts as soon as it is there."),
    Msg("DRIVE_MISSING_SUMMARY", "warning", "user",
        "COMCON: {count} custom nodes are missing because their folder is not available "
        "({path}). Mount the drive, then restart ComfyUI."),
    # Printed by the OLD supervisor into its ComfyUI's window on a take-over stop.
    Msg("SUPERVISOR_MOVED_OLD_WINDOW", "info", "user",
        "COMCON: ComfyUI moved to the window you just started. You can close this window."),
    # a take-over whose stop nobody answered is not a
    # duplicate on the port (it once printed the port box for it).
    # 2.3.63: an automatic start after a
    # reboot finds the user's own launch already starting, and stops (prestartup).
    Msg("LAUNCH_YIELD_TO_USER", "info", "user",
        "COMCON: ComfyUI is already starting in the window you opened, so this automatic "
        "start stops."),
    Msg("LAUNCHER_TAKEOVER_FAILED", "warning", "user",
        "COMCON: ComfyUI is already running here and its manager did not answer, so this "
        "start is cancelled; the running ComfyUI is untouched. Wait a moment and start again."),
    Msg("DUPLICATE_COMFYUI_PORT", "warning", "user",
        "\n" + _BOX + "\n"
        "  COMCON: another ComfyUI is already listening on port {port}. THIS\n"
        "  start is a DUPLICATE and stops cleanly before its own\n"
        "  bind fails. Your running ComfyUI is UNAFFECTED.\n"
        + _BOX + "\n"),
    # boot_console.py (the read-only auto-start viewer, a separate process).
    Msg("BOOT_VIEWER_RELAUNCH_BANNER", "info", "user",
        "Comcon restarted ComfyUI after it stopped. Closing this window does not stop "
        "ComfyUI; use the Comcon dashboard (or panel) to stop it."),
    Msg("BOOT_VIEWER_BANNER", "info", "user",
        "Comcon started ComfyUI automatically because it was running before the "
        "restart. Closing this window does not stop ComfyUI - use the Comcon "
        "dashboard (or panel) to stop it."),
    Msg("BOOT_VIEWER_STARTED", "info", "user",
        "(auto-started at {time}; live output follows)"),
    Msg("BOOT_VIEWER_ENDED", "info", "user",
        "ComfyUI is no longer running. You can close this window."),
    # 2.3.63: the auto-start viewer whose
    # ComfyUI moved to the window the user started; then it closes.
    Msg("BOOT_VIEWER_MOVED", "info", "user",
        "ComfyUI is now running in the window you started. This window closes in 10 seconds."),
    # 2.3.67: the attached viewer
    # has shown nothing for 20 s (its ComfyUI's output cannot be copied here).
    Msg("BOOT_VIEWER_ATTACHED_QUIET", "info", "user",
        "ComfyUI is running, but its output goes to the program that started it, not to "
        "this window. You can close this window; it does not stop ComfyUI."),
    # boot_recovery_guard.py (a separate process, writes to its own stderr).
    Msg("BOOT_GUARD_RECOVER", "info", "user",
        "[Comcon boot-guard] desired-state='running' -> recovering ComfyUI"),
    Msg("BOOT_GUARD_NOOP", "info", "user",
        "[Comcon boot-guard] {reason} -> leaving ComfyUI off"),
)

CATALOG: "dict[str, Msg]" = {m.id: m for m in _ENTRIES}
if len(CATALOG) != len(_ENTRIES):  # pragma: no cover - import-time invariant
    raise RuntimeError("duplicate console message id in CATALOG")


def render(msg_id: str, **fields) -> str:
    """The rendered text. Raises ConsoleTemplateError on an unknown id or on a
    missing/extra field (never guessed)."""
    msg = CATALOG.get(msg_id)
    if msg is None:
        raise ConsoleTemplateError("unknown console message id %r" % (msg_id,))
    want = msg.fields
    got = frozenset(fields)
    if want != got:
        raise ConsoleTemplateError(
            "%s: fields mismatch (missing=%s extra=%s)"
            % (msg_id, sorted(want - got), sorted(got - want)))
    return msg.template.format(**fields)


def snapshot() -> dict:
    """The golden shape: {id: [level, audience, template, frozen]}."""
    return {m.id: [m.level, m.audience, m.template, m.frozen] for m in _ENTRIES}
