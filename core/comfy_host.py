# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""comcon-node 2.3.67: THE answer to
"is this process a real ComfyUI, so the node may start?".

A test once started a REAL node on a developer's real data dir and stopped the live
ComfyUI (a renamed copy of comcon-node imported by pytest
before tests/conftest.py could isolate anything). The per-boot IPC token cannot stop
that: same machine, same data dir. Now the node's start (the ownership claim, the
supervisor record + spawn, the log copy, the WS connect) runs only when this is True:
  * ComfyUI's main.py is __main__ (its folder holds comfy/ and server.py), or
  * ComfyUI's server.PromptServer.instance exists (it is created before custom nodes
    are imported, main.py on 0.18.1 and 0.20.1);
  * under pytest only main.py counts (it cannot be faked): else the test host the node conftest installs AFTER
    it isolated the data dir (sys.modules[TEST_HOST_KEY]), and never on this user's
    real data dir.
A bare import (pytest, python -c, any other process) starts nothing.
Known degradation (fable MEDIUM-1): a launcher that IMPORTS main (so __main__ is not
main.py) gets no prestartup claim (no server yet: "not_comfyui"); the node import's
ensure() then claims once the server is up, so the node starts, but the take-over moves
from pre-torch to node-import time and the prestartup drive wait is skipped.

STANDALONE: stdlib only (ownership.py loads it by file path).
"""
from __future__ import annotations

import os
import platform
import sys

TEST_HOST_KEY = "_comcon_test_comfy_host"


def _main_is_comfyui(modules) -> bool:
    f = getattr(modules.get("__main__"), "__file__", None)
    if not f:
        return False
    p = os.path.realpath(f)
    d = os.path.dirname(p)
    return (os.path.basename(p) == "main.py" and os.path.isdir(os.path.join(d, "comfy"))
            and os.path.isfile(os.path.join(d, "server.py")))


def _server_up(modules) -> bool:
    ps = getattr(modules.get("server"), "PromptServer", None)
    return getattr(ps, "instance", None) is not None


def _under_pytest(modules) -> bool:
    return "_pytest" in modules or "pytest" in modules


def real_data_dir() -> str:
    """This user's real Comcon data dir, from the account's home (not $HOME /
    $XDG_CONFIG_HOME / %APPDATA%, which a test changes)."""
    home = os.path.expanduser("~")
    try:
        import pwd
        home = pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError, AttributeError):
        pass
    s = platform.system()
    if s == "Windows":
        return os.path.join(home, "AppData", "Roaming", "Comcon")
    if s == "Darwin":
        return os.path.join(home, "Library", "Application Support", "Comcon")
    return os.path.join(home, ".config", "Comcon")


def is_comfyui_host(data_dir: str = None, modules=None) -> bool:
    """True only inside a real ComfyUI (or an isolated node test). Never raises."""
    try:
        modules = sys.modules if modules is None else modules
        if _main_is_comfyui(modules):
            return True                  # never true under pytest (__main__ is pytest)
        if _server_up(modules) and not _under_pytest(modules):
            return True                  # a test can fake a `server` module, not main.py
        if TEST_HOST_KEY in modules and data_dir:
            return os.path.realpath(data_dir) != os.path.realpath(real_data_dir())
        return False
    except Exception:
        return False
