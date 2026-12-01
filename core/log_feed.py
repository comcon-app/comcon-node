# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""VIEWER-ATTACHED-BLANK-001 (comcon-node 2.3.67): THE
writer of <data_dir>/comfyui.log for a ComfyUI that was started WITHOUT a terminal.

The read-only viewer (boot_console.py) tails comfyui.log. Only a supervisor-launched
ComfyUI wrote it (its stdout IS that file), so the "attached" viewer that the
supervisor opens for a launch nobody can see (Finding B, 2.3.60) stayed blank by
construction: that ComfyUI's output goes to whatever started it (a pipe, /dev/null).

Now such a launch copies its own output into comfyui.log:
  * through ComfyUI's log interceptor (app/logger.py, the stdout/stderr wrappers its
    terminal panel reads; identical on 0.18.1 and 0.20.1): a tee on the interceptor
    INSTANCE's write, so print(), logging and tqdm all land. Not on_flush: its
    callbacks share one buffer that the first callback empties (ComfyUI's own
    terminal service registers first), so a second callback only ever gets [];
  * else (no interceptor: another launcher) a logging handler on the root logger;
  * first, the lines ComfyUI already printed (the interceptor's history), so the
    viewer opened a moment later shows the start too.
It never runs when stdout/stderr already IS comfyui.log (a supervisor launch: no
doubled lines), and every failure just stops the copy: ComfyUI never notices.

STANDALONE: stdlib only.
"""
from __future__ import annotations

import logging
import os
import sys
import threading

LOG_FILE = "comfyui.log"
MAX_BYTES = 10 * 1024 * 1024      # same cap + one-generation rotation as supervisor.py


def _same_file(fd: int, path: str) -> bool:
    try:
        a, b = os.fstat(fd), os.stat(path)
    except (OSError, ValueError):
        return False
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


class _Sink:
    """Append-only, size-capped, lock-guarded; disables itself on the first error."""

    def __init__(self, path: str, max_bytes: int = MAX_BYTES):
        self.path, self.max_bytes = path, max_bytes
        self.lock = threading.Lock()
        self.fh = None
        self.dead = False
        self.size = 0

    def open(self) -> int:
        """Open for append; returns the offset this launch's output starts at."""
        try:
            if os.path.getsize(self.path) > self.max_bytes:
                os.replace(self.path, self.path + ".1")
        except OSError:
            pass
        self.fh = open(self.path, "ab")
        self.size = self.fh.tell()
        return self.size

    def write(self, data) -> None:
        if self.dead or self.fh is None or not data:
            return
        try:
            b = data.encode("utf-8", "replace") if isinstance(data, str) else bytes(data)
            with self.lock:
                if self.size + len(b) > self.max_bytes:
                    self.fh.close()
                    try:
                        os.replace(self.path, self.path + ".1")
                    except OSError:
                        pass          # Windows: the viewer has it open; rotate next time
                    self.fh = open(self.path, "ab")
                    self.size = self.fh.tell()
                self.fh.write(b)
                self.fh.flush()
                self.size += len(b)
        except Exception:
            self.dead = True          # the copy stops; ComfyUI's own output is untouched
            try:
                self.fh.close()
            except Exception:
                pass


class _Handler(logging.Handler):
    def __init__(self, sink):
        super().__init__()
        self.sink = sink
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record):
        try:
            self.sink.write(self.format(record) + "\n")
        except Exception:
            pass                       # logging.Handler contract: never raise


def _tee(interceptor, sink) -> bool:
    orig = interceptor.write

    def write(data, _orig=orig, _sink=sink):
        n = _orig(data)
        _sink.write(data)
        return n

    interceptor.write = write          # this instance only; the class is untouched
    return True


def install(data_dir: str, modules=None, fds=(1, 2)) -> "int | None":
    """Start the copy. Returns the offset in comfyui.log where this launch's output
    starts (the viewer begins there), or None when nothing was installed. Never raises."""
    try:
        path = os.path.join(data_dir, LOG_FILE)
        if any(_same_file(fd, path) for fd in fds):
            return None                # a supervisor launch: its output already is the file
        modules = sys.modules if modules is None else modules
        lg = modules.get("app.logger")
        icpts = [i for i in (getattr(lg, "stdout_interceptor", None),
                             getattr(lg, "stderr_interceptor", None)) if i is not None]
        sink = _Sink(path, MAX_BYTES)
        offset = sink.open()
        if icpts:
            for e in list(getattr(lg, "logs", None) or ()):
                m = e.get("m") if isinstance(e, dict) else None
                if isinstance(m, str):
                    sink.write(m)
            for i in icpts:
                _tee(i, sink)
        else:
            logging.getLogger().addHandler(_Handler(sink))
        return offset
    except Exception:
        return None
