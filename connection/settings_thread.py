# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""Saves the settings the server sends, off the thread that reads the socket.

A save can be slow (a slow or locked disk, the Windows registry, systemctl). On the read thread it would hold up
every frame behind it, a Stop included. One daemon thread applies the settings in the order they came, so the last
value wins. Whoever needs a setting that may still be waiting takes `last()` on the read thread and waits on it.
"""
from __future__ import annotations

import queue
import threading

from ..core.state import diag

_jobs: "queue.SimpleQueue" = queue.SimpleQueue()
_lock = threading.Lock()
_thread: "threading.Thread | None" = None
_last = threading.Event()                  # set once the newest setting is applied
_last.set()


def apply(what: str, fn, *args) -> None:
    """Have `fn(*args)` run after every setting that came before it. Never raises; `what` names it in the log."""
    global _last
    done = threading.Event()
    with _lock:
        _jobs.put((what, fn, args, done))
        _last = done
        _ensure_running()


def last() -> threading.Event:
    """Set once every setting received so far has been applied (or has failed, which is logged)."""
    with _lock:
        if not _last.is_set():
            _ensure_running()
        return _last


def _ensure_running() -> None:
    """Start the thread when there is none (caller holds _lock). A failed start is tried again by the next setting
    and by the next last(), so a waiting setting is not stuck until another one comes."""
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    try:
        t = threading.Thread(target=_run, daemon=True, name="comcon-settings")
        t.start()
        _thread = t
    except Exception:
        diag.exception("[Comcon] the settings thread could not start; the settings wait for the next try")


def _run() -> None:
    while True:
        what, fn, args, done = _jobs.get()
        try:
            fn(*args)
        except Exception:
            diag.exception("[Comcon] %s could not be applied", what)
        finally:
            done.set()
