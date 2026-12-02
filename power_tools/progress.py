"""
comcon-node/power_tools/progress.py
===================================
POWERTOOL_STATUS progress reporter.

ProgressReporter emits POWERTOOL_STATUS WebSocket frames for a long-running
power-tool command. Every frame carries the command_id (the request/response
correlation id) so the backend can match progress to the command it issued.
Frames are throttled to a minimum cadence, but the first frame (0 percent) and
the terminal frame (100 percent, or a failure) are always emitted so the backend
sees a clean start and end.

These frames ride the control WebSocket, NOT the 30s HTTP tunnel: a large
download or a node install plus restart runs off-thread (see async_command.py)
and stays alive on the WS heartbeat (websocket.py run_forever ping_interval=30,
ping_timeout=10) while progress frames report liveness.
"""
from __future__ import annotations

import logging
import time
from typing import Callable, Optional

diag = logging.getLogger("comcon_node.power_tools.progress")

POWERTOOL_STATUS = "POWERTOOL_STATUS"

# The most free text one frame carries. MIRROR of the
# backend relay clamp backend/api/routes/worker_live.py _POWERTOOL_MESSAGE_MAX
# (the master: the relay clamps again before anything reaches a browser).
# Detector: backend/tests/test_machine_downloads_m5_node_allowlist.py.
MESSAGE_MAX = 300


def _clamp_message(raw: Optional[str]) -> Optional[str]:
    """Printable characters only, whitespace collapsed, at most MESSAGE_MAX."""
    if raw is None:
        return None
    text = " ".join("".join(c if c.isprintable() else " " for c in str(raw)).split())
    return text[:MESSAGE_MAX] or None


# Structured booleans a terminal frame may carry, so the
# backend never parses the free-text message. already_present: done with no
# fetch (an identical file was in place). kept_partial: failed but the .part was
# kept for a resume. The backend relay reads only these keys, only as real bools.
STATUS_FLAGS = ("already_present", "kept_partial")


def _apply_flags(frame: dict, flags: Optional[dict]) -> dict:
    for key in STATUS_FLAGS:
        if flags and flags.get(key) is True:
            frame[key] = True
    return frame


def _resolve_default_send() -> Optional[Callable]:
    """Lazily resolve the real ws_send.

    Keeps importing this module cheap and avoids dragging core.state in at import
    time (also keeps the self-test import-light). Returns None when unavailable;
    tests and dispatch inject their own send.
    """
    try:
        from ..core.state import ws_send
        return ws_send
    except Exception:
        return None


class ProgressReporter:
    """Throttled POWERTOOL_STATUS emitter bound to one command_id."""

    def __init__(
        self,
        command_id: str,
        send: Optional[Callable] = None,
        min_interval_s: float = 0.5,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not command_id:
            raise ValueError("command_id is required for progress correlation")
        self.command_id = command_id
        self._send = send
        self._min_interval_s = max(0.0, float(min_interval_s))
        self._clock = clock
        self._last_emit: Optional[float] = None
        self._last_percent: Optional[float] = None
        self._frames_sent = 0

    def _emit(self, frame: dict, force: bool) -> bool:
        now = self._clock()
        percent = frame.get("percent")
        # only REACHING 0/100 skips the throttle. A
        # repeat (the fingerprint heartbeat beats at 0 after every chunk) is
        # throttled like any frame; unthrottled it sent ~330 frames/s, the
        # backend relay fell behind and the control WS dropped.
        boundary = (isinstance(percent, (int, float)) and (percent <= 0 or percent >= 100)
                    and percent != self._last_percent)
        if not force and not boundary and self._last_emit is not None:
            if (now - self._last_emit) < self._min_interval_s:
                return False  # throttled; a dropped intermediate frame is not an error
        send = self._send if self._send is not None else _resolve_default_send()
        if send is None:
            diag.warning(
                "[Comcon] POWERTOOL_STATUS not sent (no ws_send available) "
                "command_id=%s percent=%s", self.command_id, percent,
            )
            return False
        try:
            ok = send(frame)
        except Exception as exc:
            diag.warning(
                "[Comcon] POWERTOOL_STATUS send failed command_id=%s: %s",
                self.command_id, exc,
            )
            return False
        self._last_emit = now
        self._last_percent = percent
        self._frames_sent += 1
        return True if ok is None else bool(ok)

    def update(
        self,
        percent: Optional[float] = None,
        phase: Optional[str] = None,
        bytes_done: Optional[int] = None,
        bytes_total: Optional[int] = None,
        message: Optional[str] = None,
        force: bool = False,
    ) -> bool:
        """Emit one POWERTOOL_STATUS frame (subject to throttling unless force)."""
        frame = {
            "type": POWERTOOL_STATUS,
            "command_id": self.command_id,
            "percent": percent,
            "phase": phase,
            "bytes_done": bytes_done,
            "bytes_total": bytes_total,
            "message": _clamp_message(message),
        }
        return self._emit(frame, force=force)

    def start(self, phase: str = "starting", message: Optional[str] = None) -> bool:
        """Always-emitted opening frame at 0 percent."""
        return self.update(percent=0, phase=phase, message=message, force=True)

    def finish(self, phase: str = "done", message: Optional[str] = None,
               flags: Optional[dict] = None) -> bool:
        """Always-emitted terminal frame at 100 percent (+ STATUS_FLAGS)."""
        frame = {
            "type": POWERTOOL_STATUS,
            "command_id": self.command_id,
            "percent": 100,
            "phase": phase,
            "bytes_done": None,
            "bytes_total": None,
            "message": _clamp_message(message),
        }
        return self._emit(_apply_flags(frame, flags), force=True)

    def fail(self, message: str, phase: str = "failed",
             flags: Optional[dict] = None) -> bool:
        """Always-emitted terminal failure frame (no silent failures)."""
        frame = {
            "type": POWERTOOL_STATUS,
            "command_id": self.command_id,
            "percent": None,
            "phase": phase,
            "ok": False,
            "message": _clamp_message(message),
        }
        return self._emit(_apply_flags(frame, flags), force=True)

    @property
    def frames_sent(self) -> int:
        return self._frames_sent
