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
APPROVED_2026_12_14 = "founder 2026-12-14"   # node 2.3.95 minimum console
APPROVED_2026_12_24 = "founder 2026-12-24"   # node 2.3.110 copied disk, a result not made

# The auto-start viewer prints into a window of its own, under its own title,
# so its lines carry no prefix. Every other entry starts with PREFIX.
VERBATIM_LEGACY_IDS = frozenset({
    "BOOT_VIEWER_BANNER",
    "BOOT_VIEWER_RELAUNCH_BANNER",
    "BOOT_VIEWER_STARTED",
    "BOOT_VIEWER_ENDED",
    "BOOT_VIEWER_MOVED",
    "BOOT_VIEWER_ATTACHED_QUIET",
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


_ENTRIES = (
    # Pairing (core/pairing.py): written ONLY to the original terminal fd + an owner-only file, never
    # through console.user / logging (ComfyUI serves its log without a login at /internal/logs).
    Msg("PAIRING_CODE", "info", "user",
        "[Comcon] Pairing code: {code} (works for 10 minutes). Type it in the Comcon panel in ComfyUI to pair "
        "this browser.", approved=APPROVED_2026_12_03),
    # The ONE line of a normal start, written when the server accepts this machine.
    Msg("CONNECTED", "info", "user",
        "[Comcon] Connected to {server}.", approved=APPROVED_2026_12_14),
    # Once per process, when the account's usage data sharing is off.
    Msg("TELEMETRY_OFF", "info", "user",
        '[Comcon] Usage data sharing is off. To help improve Comcon, turn on '
        '"Share usage and diagnostics data" in Settings, Privacy on comcon.run.',
        approved=APPROVED_2026_12_14),
    Msg("NOT_SIGNED_IN", "info", "user",
        "[Comcon] Not signed in. Open the Comcon panel in ComfyUI to connect this machine."),
    Msg("UNREACHABLE", "warning", "user",
        "[Comcon] Can't reach {server}. Retrying in the background; ComfyUI keeps working."),
    Msg("RECONNECTED", "info", "user",
        "[Comcon] Reconnected to {server}."),
    Msg("AUTH_INVALID", "error", "user",
        "[Comcon] This machine's sign-in has expired. Open the Comcon panel to sign in again.",
        approved=APPROVED_2026_12_14),
    Msg("DUPLICATE_CONNECTION", "error", "user",
        "[Comcon] Another ComfyUI on this machine is already connected to Comcon. "
        "Close it, or restart this one."),
    # The same close code with the server's reason "copied_identity": two computers, one identity.
    Msg("COPIED_IDENTITY", "error", "user",
        "[Comcon] Another computer is already connected with this computer's identity. This looks like a "
        "copied disk. If this is the copy: close ComfyUI, delete the Comcon data folder ({folder}), then "
        "start ComfyUI and sign in.", approved=APPROVED_2026_12_24),
    Msg("CLOCK_SKEW", "error", "user",
        "[Comcon] Can't connect: this computer's clock is off by about {seconds} "
        "seconds. Turn on automatic date and time, then restart ComfyUI."),
    Msg("MISSING_DEPENDENCY", "error", "user",
        '[Comcon] Missing Python package "{package}". Run scripts/install.sh '
        "(scripts\\install.bat on Windows), then restart ComfyUI.",
        approved=APPROVED_2026_12_14),
    # {outputs}: node classes and numbers only (error_codes.not_made_codes), never the reason: it quotes input values.
    Msg("RESULT_NOT_MADE", "warning", "user",
        "[Comcon] ComfyUI did not make every result of this job. Not made: {outputs}. The ComfyUI message above "
        "says why. The other results are made as usual.", approved=APPROVED_2026_12_24),
    Msg("REMOTE_STOP", "warning", "user",
        "[Comcon] Stopping ComfyUI (requested from your Comcon dashboard)."),
    # Launch windows: a second start, a take-over, a missing drive.
    Msg("DUPLICATE_COMFYUI", "warning", "user",
        "[Comcon] Another ComfyUI (pid {pid}) is running under its own manager, so this "
        "start stops. Stop that one first.", approved=APPROVED_2026_12_14),
    Msg("LAUNCHER_TAKEOVER_START", "warning", "user",
        "[Comcon] ComfyUI is already running here (pid {pid}, {state}). Restarting it in "
        "this window (up to 30 s)...", approved=APPROVED_2026_12_14),
    Msg("LAUNCHER_TAKEOVER_RENDERING", "warning", "user",
        "[Comcon] ComfyUI (pid {pid}) is rendering. Press any key to restart it here, "
        "or wait 30 s to cancel this start; the render continues.", approved=APPROVED_2026_12_14),
    # Never promise the window closes (a .bat with `pause` keeps it open);
    # say what happens to THIS start.
    Msg("LAUNCHER_TAKEOVER_REFUSED", "info", "user",
        "[Comcon] No key pressed, so this start is cancelled and the render continues. "
        "You can close this window.", approved=APPROVED_2026_12_14),
    # A start waits for the drive that held its custom nodes / models at the
    # last good start; then one line.
    Msg("DRIVE_WAIT", "info", "user",
        "[Comcon] Waiting up to {minutes} min for the drive with your custom nodes "
        "({path}).", approved=APPROVED_2026_12_14),
    Msg("DRIVE_MISSING_SUMMARY", "warning", "user",
        "[Comcon] {count} custom nodes did not load: their drive is not available "
        "({path}). Mount it, then restart ComfyUI.", approved=APPROVED_2026_12_14),
    # Printed by the OLD supervisor into its ComfyUI's window on a take-over stop.
    Msg("SUPERVISOR_MOVED_OLD_WINDOW", "info", "user",
        "[Comcon] ComfyUI moved to the window you just started. You can close this window.",
        approved=APPROVED_2026_12_14),
    # An automatic start after a reboot finds the user's own launch already
    # starting, and stops (prestartup).
    Msg("LAUNCH_YIELD_TO_USER", "info", "user",
        "[Comcon] ComfyUI is already starting in the window you opened, so this automatic "
        "start stops.", approved=APPROVED_2026_12_14),
    # A take-over whose stop nobody answered is not a duplicate on the port.
    Msg("LAUNCHER_TAKEOVER_FAILED", "warning", "user",
        "[Comcon] ComfyUI is already running here and did not answer, so this start stops. "
        "Try again in a moment.", approved=APPROVED_2026_12_14),
    Msg("DUPLICATE_COMFYUI_PORT", "warning", "user",
        "[Comcon] Another ComfyUI is already using port {port}, so this start stops. "
        "The running one is not affected.", approved=APPROVED_2026_12_14),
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
    # Silent when ComfyUI simply stays off; a crash-loop halt needs the user.
    Msg("BOOT_GUARD_RECOVER", "info", "user",
        "[Comcon] Starting ComfyUI: it was running before the restart.",
        approved=APPROVED_2026_12_14),
    Msg("BOOT_GUARD_HALTED", "warning", "user",
        "[Comcon] ComfyUI is not started automatically: it stopped after repeated crashes. "
        "Start it yourself when ready.", approved=APPROVED_2026_12_14),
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
