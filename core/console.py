# SPDX-License-Identifier: GPL-3.0-or-later
"""The ONLY writer to ComfyUI's console.

Two channels, nothing else:

* ``user(MSG_ID, **fields)`` -- a catalogued, approved line from
  core/console_messages.CATALOG, written to the logger ``comcon_node.console``.
  That logger is the ONE comcon logger whose records reach ComfyUI's root
  logger (so they appear in the terminal AND in ComfyUI's in-app log viewer).
* ``diag`` -- the package logger ``comcon_node``. Everything that is not a
  catalogued line is a diagnostic: it goes to
  ``<data_dir>/logs/comcon-node.log`` (DEBUG, 1 MB x 3 rotation) and NEVER to
  the console (``propagate=False``). ``COMCON_CONSOLE_VERBOSE=1`` mirrors diag
  to the console for troubleshooting.

Logger hierarchy (configure_logging):
  * ``comcon_node`` -- the name every node module uses (core.state.logger and
    the explicit ``logging.getLogger("comcon_node.<sub>")`` loggers).
  * the package's ACTUAL ``__name__`` -- ComfyUI imports a custom-node
    directory under ``module_path.replace(".", "_x_")`` (an absolute path, see
    ComfyUI nodes.py load_custom_node), tests import it as ``comcon_node``, so
    a stray ``logging.getLogger(__name__)`` lands under that name. It is
    configured identically as a safety net; (gate G-NODE-CONSOLE-001) bans
    ``getLogger(__name__)`` so the net should stay empty.
  * ``comcon`` -- legacy name (app_control_report debug lines).
  Each gets propagate=False + the shared file handler.

``comcon_node.console`` has propagate=False too (its parent would swallow it)
and a handler that forwards each record to the ROOT logger's handlers, plus
the file handler (so the diag file has the full story).

The data dir is core.config.get_data_dir() -- the same master that holds
comcon_config.json and comcon_supervisor.log.

Never raises into ComfyUI: a render error is logged to diag and a safe
fallback line is emitted (strict mode, COMCON_CONSOLE_STRICT=1, re-raises --
the test suite sets it).
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import threading
from typing import Optional

from . import console_messages as _cm

PKG_LOGGER = "comcon_node"
CONSOLE_LOGGER = "comcon_node.console"
LEGACY_LOGGERS = ("comcon",)
LOG_FILE_NAME = "comcon-node.log"
LOG_MAX_BYTES = 1_000_000
LOG_BACKUPS = 3
TELEMETRY_FALLBACK_S = 10.0

diag = logging.getLogger(PKG_LOGGER)
_console = logging.getLogger(CONSOLE_LOGGER)

_lock = threading.Lock()
_configured_names: set = set()
_file_handler: Optional[logging.Handler] = None
_log_path: Optional[str] = None
_open_error: Optional[str] = None  # exception name when the diag file could not be opened
_emitted_once: set = set()

_LEVELS = {"info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}


def _truthy(name: str) -> bool:
    return str(os.environ.get(name, "")).strip().lower() in ("1", "true", "yes", "on")


class _RootForwardHandler(logging.Handler):
    """Hand a record to the ROOT logger's handlers (ComfyUI's console + log
    buffer). Used by the console logger, and by the package loggers when
    COMCON_CONSOLE_VERBOSE=1."""

    def emit(self, record):
        try:
            logging.getLogger().handle(record)
        except Exception:
            self.handleError(record)


_root_forward = _RootForwardHandler()


def log_path() -> Optional[str]:
    return _log_path


ROTATION_RETRY_S = 300.0


class _DiagFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that can never flood ComfyUI's console.

    The stdlib handler answers EVERY failed emit with a multi-line
    "--- Logging error ---" traceback on stderr (a read-only or locked
    comcon-node.log would turn each DEBUG line into a console traceback) while
    the WARNING itself never reached the console.
    * emit failure (open/write): the handler retires itself ONCE
      (_degrade_file_handler): removed from every comcon logger, WARNING+ diag
      falls back to the console, one catalogue-free diag line says why.
    * rotation failure (Windows PermissionError while another process holds
      the file, e.g. a duplicate launch): keep appending to the
      current file, retry the rotation after ROTATION_RETRY_S, never drop the
      record, never print a traceback.
    """

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._degraded = False
        self._rotation_blocked_until = 0.0

    def shouldRollover(self, record):
        import time as _t
        if self._rotation_blocked_until and _t.monotonic() < self._rotation_blocked_until:
            if self.stream is None:
                self.stream = self._open()
            return False
        return super().shouldRollover(record)

    def doRollover(self):
        import time as _t
        try:
            super().doRollover()
        except OSError as exc:
            # The old stream is closed; re-open the SAME file and keep writing.
            self._rotation_blocked_until = _t.monotonic() + ROTATION_RETRY_S
            self.stream = self._open()
            self.stream.write(
                "%s WARNING %s: [Comcon] diag log rotation failed (%s); "
                "appending to the current file, retry in %.0f s\n"
                % (_t.strftime("%Y-%m-%d %H:%M:%S"), PKG_LOGGER,
                   type(exc).__name__, ROTATION_RETRY_S))

    def handleError(self, record):
        if self._degraded:
            return
        self._degraded = True
        _degrade_file_handler(self, record)


def _degrade_file_handler(fh: logging.Handler, record: Optional[logging.LogRecord]) -> None:
    """Retire a diag file handler that cannot write: WARNING+ diag now reaches
    the console (never silent), nothing else does, and the failure
    is said ONCE."""
    global _file_handler
    import sys as _sys
    exc = _sys.exc_info()[1]
    with _lock:
        if _file_handler is fh:
            _file_handler = None
        names = list(_configured_names) + [CONSOLE_LOGGER]
        for n in names:
            lg = logging.getLogger(n)
            lg.removeHandler(fh)
            if n != CONSOLE_LOGGER and not any(
                    isinstance(h, _RootForwardHandler) for h in lg.handlers):
                lg.addHandler(_RootForwardHandler(level=logging.WARNING))
    try:
        fh.close()
    except Exception:
        pass
    diag.warning("[Comcon] diag log file %s is not writable (%s): diagnostics "
                 "WARNING+ now go to this console", _log_path,
                 type(exc).__name__ if exc is not None else "unknown error")
    if record is not None and record.levelno >= logging.WARNING:
        diag.handle(record)


def _make_file_handler(data_dir: Optional[str]) -> Optional[logging.Handler]:
    global _log_path, _open_error
    try:
        if data_dir is None:
            from .config import get_data_dir
            data_dir = get_data_dir()
        logs = os.path.join(data_dir, "logs")
        os.makedirs(logs, exist_ok=True)
        path = os.path.join(logs, LOG_FILE_NAME)
        # delay=False: open NOW, inside this try -- an unwritable file must
        # select the console fallback here, not fail on every later emit.
        fh = _DiagFileHandler(
            path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS,
            encoding="utf-8", delay=False)
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s"))
        _log_path = path
        return fh
    except Exception as exc:
        _log_path = None
        _open_error = type(exc).__name__
        return None


def _attach(lg: logging.Logger, handler: logging.Handler) -> None:
    if handler not in lg.handlers:
        lg.addHandler(handler)


def configure_logging(package_name: Optional[str] = None,
                      data_dir: Optional[str] = None) -> Optional[str]:
    """Idempotent bootstrap of the comcon logger hierarchy. Returns the diag
    file path (None when the file could not be opened -- then WARNING+ diag
    falls back to the console so a failure is never silent)."""
    global _file_handler, _open_error
    with _lock:
        names = [PKG_LOGGER, *LEGACY_LOGGERS]
        if package_name and package_name not in names:
            names.append(package_name)
        # 1. Stop propagation FIRST, buffering anything logged while the data
        #    dir resolves (config import runs the data-dir migration).
        buf = None
        if _file_handler is None:
            buf = logging.handlers.MemoryHandler(
                capacity=10_000, flushLevel=logging.CRITICAL + 1, target=None)
        for n in names:
            lg = logging.getLogger(n)
            lg.propagate = False
            lg.setLevel(logging.DEBUG)
            if buf is not None:
                _attach(lg, buf)
        if _file_handler is None:
            _file_handler = _make_file_handler(data_dir)
            for n in names:
                if buf is not None:
                    logging.getLogger(n).removeHandler(buf)
            if buf is not None:
                if _file_handler is not None:
                    buf.setTarget(_file_handler)
                else:
                    # No diag file: the buffered WARNING+ lines still reach
                    # the console, the rest is dropped.
                    buf.setTarget(_RootForwardHandler(level=logging.WARNING))
                buf.flush()
                buf.close()
        verbose = _truthy("COMCON_CONSOLE_VERBOSE")
        for n in names:
            lg = logging.getLogger(n)
            if _file_handler is not None:
                _attach(lg, _file_handler)
            if verbose:
                _attach(lg, _root_forward)
            elif _file_handler is None:
                # No diag file: never silent -- WARNING+ reaches the console.
                fallback = _RootForwardHandler(level=logging.WARNING)
                if not any(isinstance(h, _RootForwardHandler) for h in lg.handlers):
                    lg.addHandler(fallback)
            _configured_names.add(n)
        # 2. The console logger: the one path to the root logger.
        _console.propagate = False
        _console.setLevel(logging.INFO)
        _attach(_console, _root_forward)
        if _file_handler is not None:
            _attach(_console, _file_handler)
        open_error, _open_error = _open_error, None
    if open_error is not None:
        # Said once, AFTER the fallback is wired so it is actually visible.
        diag.warning("[Comcon] diag log file could not be opened (%s): diagnostics "
                     "WARNING+ go to this console", open_error)
    return _log_path


def configured_logger_names() -> frozenset:
    return frozenset(_configured_names)


def server_name() -> str:
    """The server this node uses, as a person reads it: host, plus the port when it
    has one. comcon.run when the config cannot be read."""
    try:
        from urllib.parse import urlsplit
        from .config import load_config, resolve_server_url
        parts = urlsplit(resolve_server_url(load_config()) or "")
        host = (parts.hostname or "").removeprefix("www.")
        return ("%s:%d" % (host, parts.port) if parts.port else host) or "comcon.run"
    except Exception as exc:
        diag.debug("[Comcon] server name unreadable (%s)", exc)
        return "comcon.run"


def user(msg_id: str, *, once: bool = False, once_key: Optional[str] = None,
         **fields) -> bool:
    """Emit ONE catalogued line. ``once``/``once_key`` emit at most once per
    process per (msg_id, once_key) until reset_once(). Returns True iff a line
    was written. Never raises (except in strict test mode)."""
    msg = _cm.CATALOG.get(msg_id)
    if msg is not None and "server" in msg.fields:
        fields.setdefault("server", server_name())
    try:
        text = _cm.render(msg_id, **fields)
    except _cm.ConsoleTemplateError as exc:
        diag.error("[Comcon] console.user(%r) render failed: %s", msg_id, exc)
        if _truthy("COMCON_CONSOLE_STRICT"):
            raise
        if msg is None:
            return False
        text = msg.template  # safe fallback: the approved words, unfilled
    if once or once_key is not None:
        key = (msg_id, once_key)
        with _lock:
            if key in _emitted_once:
                return False
            _emitted_once.add(key)
    level = _LEVELS.get(msg.level if msg else "info", logging.INFO)
    _console.log(level, text)
    return True


def reset_once(msg_id: str, once_key: Optional[str] = None) -> None:
    with _lock:
        _emitted_once.discard((msg_id, once_key))


def was_emitted(msg_id: str, once_key: Optional[str] = None) -> bool:
    with _lock:
        return (msg_id, once_key) in _emitted_once


# ---------------------------------------------------------------------------
# Telemetry: ONE startup line (CONNECTED_TELEMETRY_*), then only changes.
# The effective state master is core.config.telemetry_effectively_enabled().
# ---------------------------------------------------------------------------
_tele_reported: Optional[bool] = None
_tele_timer: Optional[threading.Timer] = None
# The ONE decision point. Reading the effective state, comparing it
# with what was reported and writing the line all happen under this lock, so
# the 10 s fallback and a TELEMETRY_CONFIG (or a panel toggle) racing each
# other can never write a stale value over a fresher one or emit a line for a
# transition that did not happen. (Separate from _lock: user() takes _lock.)
_tele_lock = threading.Lock()


def _effective_telemetry() -> bool:
    from .config import telemetry_effectively_enabled
    return bool(telemetry_effectively_enabled())


def _tele_decide_locked(enabled: Optional[bool]) -> bool:
    """Caller holds _tele_lock. Read -> compare -> record -> emit."""
    global _tele_reported, _tele_timer
    try:
        eff = _effective_telemetry() if enabled is None else bool(enabled)
    except Exception:
        diag.exception("[Comcon] effective telemetry state unreadable")
        return False
    prev = _tele_reported
    _tele_reported = eff
    timer, _tele_timer = _tele_timer, None
    if timer is not None:
        timer.cancel()
    if prev is None:
        return user("CONNECTED_TELEMETRY_ON" if eff else "CONNECTED_TELEMETRY_OFF")
    if prev != eff:
        return user("TELEMETRY_NOW_ON" if eff else "TELEMETRY_NOW_OFF")
    return False


def telemetry_state_known(enabled: Optional[bool] = None) -> bool:
    """The effective state is known (TELEMETRY_CONFIG landed, or the fallback
    fired). First call -> CONNECTED_TELEMETRY_*; later calls -> TELEMETRY_NOW_*
    only on a change. Returns True iff a line was written."""
    with _tele_lock:
        return _tele_decide_locked(enabled)


def telemetry_on_connect(fallback_s: float = TELEMETRY_FALLBACK_S) -> None:
    """Called on every successful connect. Arms a <=10 s fallback to the
    persisted account consent in case TELEMETRY_CONFIG never arrives; a no-op
    once the startup line has been written."""
    global _tele_timer
    with _tele_lock:
        if _tele_reported is not None or _tele_timer is not None:
            return
        t = threading.Timer(fallback_s, _telemetry_fallback)
        t.daemon = True
        _tele_timer = t
    t.start()


def _telemetry_fallback() -> None:
    """Re-checks under the decision lock: if TELEMETRY_CONFIG arrived first,
    it already decided and the fallback is a no-op."""
    with _tele_lock:
        if _tele_reported is not None:
            return
        _tele_decide_locked(None)


def _reset_for_tests() -> None:
    global _tele_reported, _tele_timer
    with _lock:
        _emitted_once.clear()
    with _tele_lock:
        timer, _tele_timer = _tele_timer, None
        _tele_reported = None
    if timer is not None:
        timer.cancel()
