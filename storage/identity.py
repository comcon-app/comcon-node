# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""Comcon machine identity — machine_id + hardware ID.

machine_id is the identity of this install's worker, persisted in the local
SQLite config table (the node's data folder); it survives account switches.
A new install gets a random UUID v4. It is not read from hardware: machines
cloned from one image share their hardware ids, and would share one worker.
Wiping the data folder therefore makes a new worker.

Once stored, the existing machine_id is NEVER overwritten (installs made
before 2.3.84 keep their hardware-bound one). The hardware ID
(DMI/wmic/ioreg/machine-id) is stored beside it as hardware_id.
"""

from __future__ import annotations

import hashlib
import sys
import uuid

from . import _db_lock, _get_conn, diag
from ..core.redact import redact


__all__ = [
    "get_machine_id",
    "get_hardware_id",
]


_HARDWARE_ID_SALT = "comcon-v1"

# SMBIOS values that are NOT unique to a machine. See the block comment in
# _get_hardware_id for why these must be rejected rather than hashed.
#
# LOCKSTEP: backend/core/machine_fingerprint.py carries the same list (as
# precomputed hashes, because the backend only ever sees the digest) and is the
# load-bearing half for already-fielded nodes. Keep the two in sync; a test pins them.
#
# Compared case-insensitively after stripping, so the vendor casings that ship
# in the wild ("To Be Filled By O.E.M." vs "To be filled by O.E.M.") all match.
_BOGUS_RAW_HARDWARE_IDS = frozenset({
    "ffffffff-ffff-ffff-ffff-ffffffffffff",
    "ffffffffffffffffffffffffffffffff",
    "00000000-0000-0000-0000-000000000000",
    "00000000000000000000000000000000",
    # The AMI BIOS default -- the one that actually collides real users.
    "03000200-0400-0500-0006-000700080009",
    "03000200040005000006000700080009",
    # O.E.M. placeholders. The single-token form is not a typo: the wmic path
    # takes `result.strip().split()[-1]`, so "To be filled by O.E.M." arrives
    # here as "O.E.M."; the PowerShell fallback returns the whole string.
    "o.e.m.",
    "to be filled by o.e.m.",
    "to be filled by o.e.m",
    "default string",
    "system serial number",
    "not applicable",
    "not specified",
    "none",
    "0",
})


def _is_bogus_raw_hardware_id(raw_id: str) -> bool:
    """True when a raw SMBIOS value is empty, non-unique, or not id-shaped.

    Also rejects anything too short to be an identifier at all -- a 1-3 char
    value cannot be a real UUID and would group every box reporting it.
    """
    candidate = (raw_id or "").strip()
    if not candidate:
        return True
    if candidate.lower() in _BOGUS_RAW_HARDWARE_IDS:
        return True
    if len(candidate) < 8:
        return True
    return False


def _get_hardware_id() -> str:
    """Get a hardware-bound identifier for this machine.

    Returns a 32-char hex string derived from platform-specific hardware IDs,
    or empty string if hardware ID cannot be determined.
    """
    raw_id = ""
    if sys.platform == "win32":
        # CREATE_NO_WINDOW so the hardware-ID probe
        # (only runs when the hardware_id row is absent, e.g. first start) never
        # flashes a console window during a normal start.sh.
        import subprocess
        _no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            result = subprocess.check_output(
                ["wmic", "csproduct", "get", "UUID"],
                timeout=5, text=True, stderr=subprocess.DEVNULL,
                creationflags=_no_window,
            )
            raw_id = result.strip().split()[-1] if result.strip() else ""
        except FileNotFoundError:
            diag.debug("[Comcon] wmic not available, trying PowerShell Get-CimInstance")
            try:
                result = subprocess.check_output(
                    ["powershell", "-NoProfile", "-Command",
                     "Get-CimInstance -Class Win32_ComputerSystemProduct | "
                     "Select-Object -ExpandProperty UUID"],
                    timeout=8, text=True, stderr=subprocess.DEVNULL,
                    creationflags=_no_window,
                )
                raw_id = result.strip()
            except Exception as exc:
                diag.debug("[Comcon] PowerShell hardware ID also failed: %s -- using UUID fallback", exc)
                raw_id = ""
        except Exception as exc:
            diag.debug("[Comcon] Hardware ID detection failed: %s -- using UUID fallback", exc)
            raw_id = ""
    elif sys.platform == "darwin":
        try:
            import subprocess
            result = subprocess.check_output(
                ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                timeout=5, text=True, stderr=subprocess.DEVNULL,
            )
            for line in result.split("\n"):
                if "IOPlatformUUID" in line:
                    raw_id = line.split("=")[-1].strip().strip('"')
                    break
        except Exception as exc:
            diag.debug("[Comcon] macOS hardware ID (ioreg) failed: %s -- using UUID fallback", exc)
    else:  # Linux
        for path in ["/etc/machine-id", "/sys/class/dmi/id/product_uuid"]:
            try:
                with open(path, "r") as f:
                    candidate = f.read().strip()
                if candidate and candidate != "":
                    raw_id = candidate
                    break
            except (OSError, PermissionError):
                continue

    # Reject KNOWN NON-UNIQUE SMBIOS values on EVERY platform (all-Fs,
    # all-zeros, the AMI BIOS default, "To be filled by O.E.M." placeholders).
    # Such an id identifies a board MODEL, so two unrelated machines on the same
    # board with the same GPU/CPU/OS/RAM would collide onto ONE server-side
    # fingerprint.
    #
    # This is the BELT. The load-bearing half is server-side
    # (backend/core/machine_fingerprint.py), because a node that already cached
    # its hardware_id keeps sending it regardless of what this function does.
    if _is_bogus_raw_hardware_id(raw_id):
        diag.debug(
            "[Comcon] hardware ID is a known non-unique SMBIOS value -- "
            "treating as absent (UUID fallback)"
        )
        raw_id = ""

    if not raw_id:
        return ""

    return hashlib.sha256(
        f"{_HARDWARE_ID_SALT}-{raw_id}".encode("utf-8")
    ).hexdigest()[:32]


def get_machine_id() -> str:
    """Return the machine_id for this installation.

    On first call: a random UUID v4.
    Once stored, NEVER changes the existing machine_id.
    Also stores hardware_id alongside (a separate fact, see get_hardware_id).
    """
    with _db_lock:
        conn = _get_conn()
        try:
            row = conn.execute(
                "SELECT value FROM config WHERE key = 'machine_id'"
            ).fetchone()
            if row:
                existing_id = row["value"]
                # A row from before hardware_id existed: store it alongside
                hw_row = conn.execute(
                    "SELECT value FROM config WHERE key = 'hardware_id'"
                ).fetchone()
                if not hw_row:
                    try:
                        hw_id = _get_hardware_id()
                        if hw_id:
                            with conn:
                                conn.execute(
                                    "INSERT OR IGNORE INTO config (key, value) VALUES ('hardware_id', ?)",
                                    (hw_id,),
                                )
                            diag.debug("[Comcon-DB] Stored hardware_id alongside existing machine_id")
                    except Exception as exc:
                        diag.debug("[Comcon-DB] Could not store hardware_id: %s", exc)
                return existing_id

            # First call: random, never hardware-derived (see the module docstring)
            mid = str(uuid.uuid4())

            with conn:
                conn.execute(
                    "INSERT INTO config (key, value) VALUES ('machine_id', ?)",
                    (mid,),
                )
                # Also store hardware_id if available
                try:
                    hw_id = _get_hardware_id()
                    if hw_id:
                        conn.execute(
                            "INSERT OR IGNORE INTO config (key, value) VALUES ('hardware_id', ?)",
                            (hw_id,),
                        )
                except Exception as exc:
                    diag.debug("[Comcon-DB] Could not store hardware_id alongside machine_id: %s", exc)

            # Never the
            # identifier itself, not even a prefix -- the keyed tag only.
            diag.info("[Comcon-DB] machine_id: %s", redact(mid))
            return mid
        finally:
            conn.close()


def get_hardware_id() -> str:
    """Return the HARDWARE-bound id for this physical machine, or "" if none.

    The backend consumes this value as the keystone signal of the
    server-computed physical-machine fingerprint, because it is the only signal
    here with the two properties that matter:

      * it is DERIVED FROM HARDWARE, not read from our SQLite file, so wiping
        ``comcon_local.db`` recomputes the SAME value instead of minting a fresh
        identity; and
      * it is a property of the BOX, not of the install, so N portable ComfyUI
        folders on one machine all report it identically.

    Deliberately distinct from ``get_machine_id`` (two facts, two
    masters): machine_id is per-INSTALLATION worker identity and is what worker
    rows, USER_SWITCHED and schedule pinning key on; this is the per-PHYSICAL-BOX
    abuse key. They must never be merged.

    Read-through with a write-back: prefers the stored row (stable + cheap),
    falls back to probing hardware and stores the result so the probe runs at
    most once per install. "" means "no hardware id available on this box" (VM,
    locked-down Windows without wmic/PowerShell, container) -- the backend maps
    that to LOW confidence and NEVER penalises it.

    Never raises: a fingerprint signal is best-effort, and a probe fault must not
    break a worker coming online.
    """
    try:
        with _db_lock:
            conn = _get_conn()
            try:
                row = conn.execute(
                    "SELECT value FROM config WHERE key = 'hardware_id'"
                ).fetchone()
                if row and row["value"]:
                    return row["value"]

                hw_id = _get_hardware_id()
                if hw_id:
                    with conn:
                        conn.execute(
                            "INSERT OR IGNORE INTO config (key, value) VALUES ('hardware_id', ?)",
                            (hw_id,),
                        )
                return hw_id or ""
            finally:
                conn.close()
    except Exception as exc:
        diag.debug("[Comcon-DB] hardware_id read failed: %s", exc)
        return ""
