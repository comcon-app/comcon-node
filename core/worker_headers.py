# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""THE headers a worker sends on every call that presents its worker_token (2.3.105).

The server used to find the worker row by (token, X-Worker-Hostname), where the hostname is the
human label "OS - GPU name". Any label change (a driver update, a GPU swap, new ComfyUI wording, the
": native" allocator suffix) then answered "unknown worker token". X-Worker-Machine-Id is the stable
install identity the control connection already used; the server resolves it only INSIDE the rows the
token already owns, so it narrows a lookup and never grants access.

Not sent from here: runtime/supervisor.py (a stdlib-only process: it addresses its worker by id and
needs no label) and uninstall.py (its logout route resolves by token alone). tests/test_worker_headers.py
names both as the only exceptions.
"""
from __future__ import annotations

from . import state
from .state import COMCON_VERSION, diag

_machine_id_cache = ""


def machine_id() -> str:
    """This install's machine_id ("" until the local db is up; only a real value is cached)."""
    global _machine_id_cache
    if _machine_id_cache:
        return _machine_id_cache
    try:
        db = state.local_db
        mid = db.get_machine_id() if db is not None else ""
    except Exception as exc:
        diag.debug("[Comcon] machine_id not available for the worker headers: %s", exc)
        return ""
    _machine_id_cache = mid or ""
    return _machine_id_cache


def worker_auth_headers(worker_token: str, extra: "dict | None" = None) -> dict:
    headers = {
        "X-Worker-Token": worker_token,
        "User-Agent": "ComconNode/%s" % COMCON_VERSION,
    }
    if state.worker_hostname:
        headers["X-Worker-Hostname"] = state.worker_hostname
    mid = machine_id()
    if mid:
        headers["X-Worker-Machine-Id"] = mid
    if extra:
        headers.update(extra)
    return headers
