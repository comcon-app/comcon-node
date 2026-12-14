# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""ComfyUI Manager install hook for Comcon.

Runs non-interactively when the node is installed or updated via ComfyUI Manager.
Creates the persistent data directory. It installs nothing: ComfyUI-Manager and
the Comfy Registry install requirements.txt themselves.

NODE-FINAL Sub-phase H: dedupes get_data_dir() against core/config.py — the
canonical implementation. Try the import first (works once the node has been
unpacked into ComfyUI's custom_nodes/), fall back to a stand-alone copy of
the same logic so the script remains runnable in environments where the
package can't yet be imported (e.g. during a fresh ComfyUI Manager install
before sys.path has been wired up).
"""

import os
import platform
import sys


def _local_get_data_dir() -> str:
    """Stand-alone fallback for get_data_dir — kept in lockstep with core/config.py.

    Used when the core/config import fails (e.g. ComfyUI Manager invokes
    install.py before the package is on sys.path). The body must stay
    byte-identical with core/config.get_data_dir() minus the os.makedirs call,
    which the install-script's main() does explicitly afterwards.
    """
    system = platform.system()
    if system == "Windows":
        base = os.environ.get("APPDATA", os.path.expanduser("~/AppData/Roaming"))
        return os.path.join(base, "Comcon")
    elif system == "Darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "Comcon")
    else:
        base = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
        return os.path.join(base, "Comcon")


def _import_canonical_get_data_dir():
    """Try to import the canonical get_data_dir from core/config; return None on failure."""
    try:
        _self_dir = os.path.dirname(os.path.abspath(__file__))
        if _self_dir not in sys.path:
            sys.path.insert(0, _self_dir)
        from core.config import get_data_dir as _canonical  # noqa: I001
        return _canonical
    except Exception:
        return None


# Resolve once at import time. If the canonical import succeeds, install.py
# uses it directly; otherwise we fall back to the byte-identical local copy.
_canonical_gdd = _import_canonical_get_data_dir()
get_data_dir = _canonical_gdd if _canonical_gdd is not None else _local_get_data_dir


def main():
    data_dir = get_data_dir()
    os.makedirs(data_dir, exist_ok=True)
    print("[Comcon] Install complete. Restart ComfyUI to activate.")


# main() runs only when ComfyUI-Manager executes `python install.py`, never on
# import (the package and the tests import this module to reach get_data_dir).
if __name__ == "__main__":
    main()
