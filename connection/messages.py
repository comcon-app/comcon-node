# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""Incoming-frame dispatcher for the Comcon worker WebSocket.

`_handle_message(ws, raw)` is invoked from `connection.websocket._on_message`.
It decodes the JSON frame and routes by `type` field to the right handler:

- HTTP_REQUEST   — proxy to local ComfyUI HTTP, return HTTP_RESPONSE
- LOAD_WORKFLOW  — queue workflow for embedded editor iframe
- EMBED_MODE     — toggle embed mode, flush stale queue
- HELLO_ACK      — cache user tier + check for available updates
- PING           — echo back PONG with same ping_id
- JOB_AVAILABLE  — fetch + run job in dedicated thread
- GET_WORKFLOW   — return cached current workflow
- FORCE_LOGOUT   — clear credentials, mark connection DISABLED

NODE-FINAL: extracted from connection/websocket.py to keep frame handling
separate from the connection state machine.
"""

from __future__ import annotations

import base64
import json
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from ..core.state import (
    diag,
    COMCON_VERSION,
    ConnectionState,
    ws_send,
)
from ..core.config import drop_retired_fields, load_config, save_config_field, save_config_fields
from ..core import supervisor_link as _supervisor_link
from ..core.comfy_http import comfy_url
from ..core.redact import redact
from ..core.utils import get_comfyui_port, set_cached_tier
from ..core import state
from ..storage import _now
from ..storage.jobs import update_local_job, delete_jobs_for_user, get_local_prompt_id
from . import settings_thread
from .tunnel import is_request_allowed, make_http_request
from ..jobs.film_preview import trash_preview
from .llm_door import (
    make_llm_request,
    is_llm_path_allowed,
    is_llm_method_allowed,
    LLM_TOTAL_DEADLINE_S,
    begin_llm_request,
    end_llm_request,
    cancel_llm_request,
)
from .protocol import LLM_CANCEL_OUTCOMES, POWERTOOL_INSTALL_UNSUPPORTED
from ..jobs.pipeline import execute_job, _mark_recent_cancellation
from ..jobs.fetch import poll_fetch_job
from ..jobs import video_join


__all__ = ["_handle_message"]


# HTTP_REQUEST tunnel frames must not be proxied to local ComfyUI inline in
# _handle_message, which runs on the single WebSocket read thread. make_http_request
# can block up to ~25s on a slow or hung ComfyUI, and while it blocks NO other
# control frame is dispatched - PONG keepalives, JOB_AVAILABLE all
# stall, and the backend can drop the control connection. Each request is
# proxied on a small bounded pool instead: one slow request cannot wedge the
# reader, and a flood of requests cannot spawn unbounded threads (max_workers
# caps concurrency).
_HTTP_TUNNEL_POOL = ThreadPoolExecutor(
    max_workers=8, thread_name_prefix="comcon-http-tunnel"
)


# The local-LLM forward is a SEPARATE, small, bounded pool -
# NOT shared with _HTTP_TUNNEL_POOL. An 85s LLM call must never starve the
# ComfyUI/image tunnel (sized for ~25s hops); resource-coupling the two would be
# a ComfyUI regression by the back door. A BoundedSemaphore admits at most
# LLM_MAX_CONCURRENCY in-flight forwards and is checked WITHOUT blocking on the
# read thread: on saturation the door replies 503 immediately rather than queuing
# a frame whose 85s budget would start late and lose the race to the backend's
# 90s clock. max_workers == the semaphore bound so an admitted task never queues.
LLM_MAX_CONCURRENCY = 3
_LLM_TUNNEL_POOL = ThreadPoolExecutor(
    max_workers=LLM_MAX_CONCURRENCY, thread_name_prefix="comcon-llm-tunnel"
)
_LLM_SLOTS = threading.BoundedSemaphore(LLM_MAX_CONCURRENCY)

# Bounds for a backend-supplied per-turn LLM-door budget (`deadline_s` in the
# LLM_REQUEST frame). The backend sends a larger value for slow LOCAL models; the
# door clamps it so a bad/rogue value can never pin a door slot open forever.
_MIN_LLM_DEADLINE_S = 10.0
_MAX_LLM_DEADLINE_S = 600.0


def _coerce_frame_deadline_s(raw: object) -> "float | None":
    """Parse an optional backend-supplied total-budget (seconds) from an
    LLM_REQUEST frame. Returns a float clamped to [_MIN, _MAX], or None when the
    field is absent/blank/unparseable (caller falls back to LLM_TOTAL_DEADLINE_S).
    Never raises -- a malformed value must degrade to the safe default, not crash
    the read thread."""
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if val != val:  # NaN
        return None
    if val < _MIN_LLM_DEADLINE_S:
        return _MIN_LLM_DEADLINE_S
    if val > _MAX_LLM_DEADLINE_S:
        return _MAX_LLM_DEADLINE_S
    return val


def _llm_response_frame(request_id: str, result: dict) -> dict:
    """Wrap a make_llm_request `{status, headers, body}` reply into the
    HTTP_RESPONSE frame the backend router keys by request_id.

    The node's LLM door replies with type HTTP_RESPONSE carrying the ORIGINAL
    request_id -- the backend contract (an LLM_RESPONSE type would fall through the
    backend's unknown-type path and be dropped).
    """
    return {
        "type": "HTTP_RESPONSE",
        "request_id": request_id,
        "status": result["status"],
        "headers": result["headers"],
        "body": result["body"],
    }


def _parse_tunnel_chunks(offer) -> "dict | None":
    """The server's HELLO_ACK chunking offer, validated.
    Anything malformed = no offer (send one frame)."""
    if not isinstance(offer, dict):
        return None
    try:
        part, most = int(offer.get("part_bytes")), int(offer.get("max_parts"))
    except (TypeError, ValueError):
        return None
    if part < 64 * 1024 or most < 2:
        return None
    return {"part_bytes": part, "max_parts": most}


def tunnel_response_frames(payload: dict, offer) -> list:
    """The frames for one tunnelled HTTP response: the one HTTP_RESPONSE frame
    when the server made no chunk offer or the body fits one part; else
    HTTP_RESPONSE_CHUNK parts (status + headers on part 0), each body_part at
    most part_bytes of the base64 body. A body that needs more than max_parts
    parts is answered with an honest 413 instead (the server would refuse it)."""
    body = payload.get("body") or ""
    if not offer or len(body) <= offer["part_bytes"]:
        return [payload]
    size = offer["part_bytes"]
    total = -(-len(body) // size)
    rid = payload.get("request_id", "")
    if total > offer["max_parts"]:
        return [{
            "type": "HTTP_RESPONSE", "request_id": rid, "status": 413,
            "headers": {"content-type": "application/json"},
            "body": base64.b64encode(json.dumps(
                {"detail": "The file is too large to send through the tunnel."}).encode()).decode("ascii"),
        }]
    frames = []
    for seq in range(total):
        f = {"type": "HTTP_RESPONSE_CHUNK", "request_id": rid, "seq": seq, "total": total,
             "body_part": body[seq * size:(seq + 1) * size]}
        if seq == 0:
            f["status"] = payload.get("status", 200)
            f["headers"] = payload.get("headers", {})
        frames.append(f)
    return frames


def send_streamed_tunnel_response(request_id: str, result: dict) -> None:
    """Send a StreamedResponse (connection/tunnel.py) as HTTP_RESPONSE_CHUNK parts, one at a time, so the
    file is never held whole (2.3.105, critic F3). Frames equal what tunnel_response_frames would build.

    A local failure after the first part (short read, ComfyUI error, a length that lies) is answered
    with ONE plain HTTP_RESPONSE 502 for the same request_id: the backend resolves the pending request
    at once and drops the parts, instead of waiting for its 120 s part timeout. A control socket that
    dropped mid-stream is NOT retried (the whole body is not buffered any more; the backend fails that
    socket's requests on reconnect and the caller asks again)."""
    stream = result["stream"]
    try:
        for seq, part in stream.parts():
            frame = {"type": "HTTP_RESPONSE_CHUNK", "request_id": request_id, "seq": seq,
                     "total": stream.total, "body_part": part}
            if seq == 0:
                frame["status"] = result["status"]
                frame["headers"] = result["headers"]
            if not ws_send(frame):
                diag.warning("[Comcon] control socket dropped during a streamed tunnel answer (%s, part %d of %d)",
                             request_id, seq, stream.total)
                return
    except Exception as exc:
        diag.warning("[Comcon] streamed tunnel answer %s failed: %s", request_id, exc)
        ws_send({"type": "HTTP_RESPONSE", "request_id": request_id, "status": 502,
                 "headers": {"content-type": "application/json"},
                 "body": base64.b64encode(json.dumps(
                     {"detail": "The computer could not finish sending the file."}).encode()).decode("ascii")})
    finally:
        stream.close()


def send_tunnel_response(payload: dict, offer=None) -> bool:
    """Send one tunnelled HTTP response, in parts when the server offered it
    (so no single control-WS frame has to carry a whole large image). False
    when a frame could not be sent: the caller then buffers the WHOLE response
    for the re-send path. `offer`: the snapshot the transfer was sized for
    (default: the current state.tunnel_chunks)."""
    for frame in tunnel_response_frames(payload, offer or state.tunnel_chunks):
        if not ws_send(frame):
            return False
    return True


def _llm_error_frame(request_id: str, status: int, detail: str) -> dict:
    """Build an HTTP_RESPONSE error frame (403/405/503/502) that echoes request_id."""
    return {
        "type": "HTTP_RESPONSE",
        "request_id": request_id,
        "status": status,
        "headers": {"content-type": "application/json"},
        "body": base64.b64encode(
            json.dumps({"detail": detail}).encode("utf-8")
        ).decode("ascii"),
    }


def _llm_send_or_enqueue(payload: dict) -> None:
    """Send an LLM-door frame; buffer it for re-send if the control WS is down.

    F-3: the inline deny/error sends (403 path-deny, 405 method-deny, 503
    saturation) previously called ws_send and ignored its return. ws_send's
    OPEN guard returns False WITHOUT raising when the control WS has dropped, so
    a deny frame sent in that window was silently lost -- and the backend future
    then burned its full 90s clock waiting for a reply that never comes. Route
    every deny/error/success LLM-door send through here so it takes the SAME
    requeue path the ComfyUI HTTP tunnel success path uses (buffered, re-sent
    after reconnect, inside the backend tunnel future's window).
    """
    if not ws_send(payload):
        state.enqueue_pending_http_response(payload)


# Aggregate JOB_CANCEL frames into one human-friendly summary.
#
# A bulk-cancel produces N frames in rapid succession. Per-id INFO logs were
# noise (3 jobs × 2 lines = wall of text in worker stdout). Behavior:
# - Each cancel records its job_id into a buffer + arms a 150ms timer.
# - If more cancels arrive within the window, the timer is reset.
# - When the window settles, fire ONE INFO line:
#       "[Comcon] User cancelled batch — N job(s) marked cancelled, ComfyUI interrupted"
# - If only 1 cancel:
#       "[Comcon] User cancelled job <8-char-prefix> — ComfyUI interrupted"
import time as _time

_cancel_summary_lock = threading.Lock()
_cancel_summary_buffer: list[str] = []
_cancel_summary_timer: "threading.Timer | None" = None
_CANCEL_SUMMARY_DEBOUNCE_S = 0.150


def _emit_cancel_summary() -> None:
    """Fire one summary log line for the current burst of cancellations."""
    global _cancel_summary_timer
    with _cancel_summary_lock:
        ids = list(_cancel_summary_buffer)
        _cancel_summary_buffer.clear()
        _cancel_summary_timer = None
    if not ids:
        return
    if len(ids) == 1:
        diag.info("[Comcon] User cancelled job %s -- ComfyUI interrupted", ids[0][:8])
    else:
        diag.info(
            "[Comcon] User cancelled batch — %d job(s) marked cancelled, ComfyUI interrupted",
            len(ids),
        )


def _read_comfy_queue(port: int) -> dict:
    """GET ComfyUI /queue. Raises on any read failure -- the caller fails CLOSED."""
    with urllib.request.urlopen(comfy_url("/queue", port), timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _entry_contains_prompt(entry: object, prompt_id: str) -> bool:
    """Is `prompt_id` this queue_running entry's id?

    ComfyUI's queue_running entry is a POSITIONAL tuple
    ([number, prompt_id, prompt, extra_data, outputs] on the builds we see), and
    that layout is not guaranteed identical across ComfyUI versions (0.18.1 and
    0.20.1 are both supported). Indexing a fixed slot would silently mis-scope
    on a version that reorders it -- and mis-scoping here is either a missed
    Stop or a global kill of someone else's render. So the id is MATCHED, not indexed: scan the entry's own
    top-level values for it. Exact string equality only, so another prompt's id
    (or any unrelated string) can never read as ours.
    """
    if not prompt_id:
        return False
    items = entry if isinstance(entry, (list, tuple)) else [entry]
    for item in items:
        if isinstance(item, str) and item == prompt_id:
            return True
    return False


def _is_executing_prompt(job_id: str, port: int) -> bool:
    """True ONLY if this job's ComfyUI prompt is the one running right now.

    ComfyUI's /interrupt takes no prompt_id -- a body-less POST means
    "kill whatever is executing". So the request cannot be scoped; the DECISION
    to send it has to be. This is that decision.

    FAILS CLOSED, deliberately, and the two errors are not symmetric:
      * interrupting wrongly destroys an unrelated in-flight render -- unbounded
        and unrecoverable;
      * withholding it leaves one render running to completion while the job is
        still marked cancelled locally, so its result is discarded and nothing
        chains -- the user's intent is honoured and only GPU time is wasted.
    Bounded and recoverable beats unbounded and not. Every refusal is logged at
    WARNING with its reason, so a fleet that starts failing this probe
    is visible rather than silently never stopping anything.
    """
    try:
        prompt_id = get_local_prompt_id(job_id)
    except Exception as exc:
        diag.warning(
            "[Comcon] cancel %s: cannot read the job's prompt id (%s); NOT "
            "interrupting -- a body-less /interrupt would kill whatever is "
            "rendering now", job_id[:8], exc,
        )
        return False
    if not prompt_id:
        # Never queued to ComfyUI (or the id was never persisted), so it cannot
        # be what is executing. Not an error.
        diag.debug(
            "[Comcon] cancel %s: no ComfyUI prompt id; nothing to interrupt",
            job_id[:8],
        )
        return False
    try:
        queue = _read_comfy_queue(port) or {}
        running = queue.get("queue_running") or []
    except Exception as exc:
        diag.warning(
            "[Comcon] cancel %s: ComfyUI queue unreadable (%s); NOT interrupting "
            "-- an unverifiable interrupt is the global-kill bug this guard "
            "exists to prevent", job_id[:8], exc,
        )
        return False
    for entry in running:
        if _entry_contains_prompt(entry, prompt_id):
            return True
    diag.debug(
        "[Comcon] cancel %s: prompt %s is not the executing prompt; no interrupt",
        job_id[:8], str(prompt_id)[:8],
    )
    return False


def _interrupt_and_finalize(jid: str) -> None:
    """Stop the cancelled job at ComfyUI, but ONLY if it is the one running.

    An unconditional body-less /interrupt would make ComfyUI log "Global
    interrupt (no prompt_id specified)" and kill whatever is executing -- and
    from a detached daemon thread, "whatever is executing" could be a
    completely different job minutes later.

    So the interrupt is gated on FACT: send it only when this job's own prompt
    is the executing one, in which case a body-less interrupt is correctly
    scoped by circumstance. In every other case send nothing at all.

    The local cancel persist below is UNCONDITIONAL and that is what makes the
    fail-closed gate safe: the Stop still takes effect (result post suppressed,
    chain suppressed) even when the interrupt is withheld.

    Hoisted to module level from a closure inside the JOB_CANCEL branch so the
    guard is directly testable -- an untestable cancel path is how this shipped.
    """
    try:
        port = get_comfyui_port()
        if _is_executing_prompt(jid, port):
            req = urllib.request.Request(
                comfy_url("/interrupt", port),
                data=b"",
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                diag.debug(
                    "[Comcon] /interrupt POSTed for job %s (status=%s)",
                    jid, r.status,
                )
    except Exception as exc:
        diag.warning("[Comcon] /interrupt failed for job %s: %s", jid, exc)
    try:
        update_local_job(
            jid,
            status="cancelled",
            result_status="cancelled",
            completed_at=_now(),
        )
    except Exception as exc:
        diag.debug(
            "[Comcon] local cancel persist failed for %s: %s", jid, exc,
        )


def _record_cancel_for_summary(job_id: str) -> None:
    """Add a job_id to the pending summary buffer + (re)arm the debounce timer."""
    global _cancel_summary_timer
    with _cancel_summary_lock:
        _cancel_summary_buffer.append(job_id)
        if _cancel_summary_timer is not None:
            _cancel_summary_timer.cancel()
        _cancel_summary_timer = threading.Timer(_CANCEL_SUMMARY_DEBOUNCE_S, _emit_cancel_summary)
        _cancel_summary_timer.daemon = True
        _cancel_summary_timer.start()


# Module-init reference: ensures _time is imported above (used by the
# debounce timer's threading.Timer).
_ = _time


#: IMAGE_DELETE refusal codes (catalogued in connection/protocol.py
#: IMAGE_DELETE_ERROR_CODES; the backend closes these rows ``failed``).
_IMG_DEL_OUTSIDE = "path_outside_output_dir"
_IMG_DEL_NOT_FILE = "not_a_regular_file"
_IMG_DEL_IDENTITY = "identity_mismatch"


def _image_delete_refusal(p: str, allowed_root, expect_mtime_max=None):
    """Why the IMAGE_DELETE target ``p`` must NOT be trashed, or None.

    Returns ``"already_gone"`` when nothing is there (a success for the
    backend), else one of the fixed refusal codes:

    * path_outside_output_dir: the resolved target must sit strictly INSIDE the
      output root. The root itself is refused (a filename "." would trash the
      whole output folder).
    * not_a_regular_file: a directory (or socket / device) inside the output
      root is never trashed; IMAGE_DELETE targets one output file.
    * identity_mismatch: the backend sends
      ``expect_mtime_max`` = the job's finish time + slack. A file modified
      AFTER that is a NEWER file that reused the name (ComfyUI's counter
      restarts when the higher-numbered outputs are gone), not the one the
      user deleted. Absent / non-numeric -> name-only (older backends).
      The file's time is the LATER of its mtime and its creation / inode-change
      time (``_file_identity_time``): a copy that preserves an old mtime
      (Explorer copy, ``cp -p``) is still a new file and is refused. A false
      refusal (the original's metadata touched later) fails safe: kept.
    """
    import os
    import stat as _stat
    from pathlib import Path

    root = Path(allowed_root).resolve()
    target = Path(p).resolve()
    if root not in target.parents:
        return _IMG_DEL_OUTSIDE
    try:
        st = os.stat(p)
    except FileNotFoundError:
        return "already_gone"
    except OSError:
        return None  # let send2trash report the real OS error
    if not _stat.S_ISREG(st.st_mode):
        return _IMG_DEL_NOT_FILE
    if isinstance(expect_mtime_max, (int, float)) and not isinstance(expect_mtime_max, bool):
        if _file_identity_time(st) > float(expect_mtime_max):
            return _IMG_DEL_IDENTITY
    return None


def _file_identity_time(st) -> float:
    """The newest of a file's mtime and its creation time (st_birthtime where
    the platform has it; st_ctime = creation on Windows/NTFS, inode change on
    POSIX). mtime alone is copyable."""
    created = getattr(st, "st_birthtime", None)
    newest = max(float(st.st_mtime), float(st.st_ctime))
    if isinstance(created, (int, float)):
        newest = max(newest, float(created))
    return newest


_inventory_lock = threading.Lock()         # guards the two below
_inventory_waiting: list = []              # request ids that no scan has started for yet
_inventory_running = False                 # True while the one scan thread is alive


def _request_inventory(request_id) -> None:
    """Have ``request_id`` answered by a scan that starts after now. There is one scan thread at most, and all
    requests that come during a scan share the next one, so a burst never queues a scan each."""
    global _inventory_running
    with _inventory_lock:
        _inventory_waiting.append(request_id)
        if _inventory_running:
            return
        _inventory_running = True
    try:
        threading.Thread(target=_answer_inventory, daemon=True, name="comcon-inventory").start()
    except Exception:                      # no thread left: the next request tries again and answers this one too
        with _inventory_lock:
            _inventory_running = False
        diag.exception("[Comcon] INVENTORY_REFRESH scan could not start")


def _answer_inventory() -> None:
    """Scan and answer until no request is waiting."""
    global _inventory_running
    try:
        while True:
            with _inventory_lock:
                request_ids = _inventory_waiting[:]
                _inventory_waiting.clear()
                if not request_ids:
                    _inventory_running = False
                    return
            inventory = _scan_inventory()
            for request_id in request_ids:
                try:
                    ws_send({"type": "INVENTORY_REFRESH_RESULT", "request_id": request_id, **inventory})
                except Exception:
                    diag.exception("[Comcon] INVENTORY_REFRESH answer could not be sent")
    except BaseException:                  # this thread ends: let the next request start a new one
        with _inventory_lock:              # (not a finally: after the return above the flag may be a new thread's)
            _inventory_running = False
        raise


def _scan_inventory() -> dict:
    """This machine's nodes, models and free disk space. A part that fails is left empty, so the server always
    gets its answer."""
    nodes, models, free_disk = [], [], {}
    try:
        from ..core.telemetry import get_installed_nodes, get_installed_models
        nodes = get_installed_nodes()
        models = get_installed_models()
    except Exception:
        diag.exception("[Comcon] INVENTORY_REFRESH node/model scan failed")
    try:
        from ..power_tools import free_disk_by_folder
        free_disk = free_disk_by_folder()
    except Exception:
        diag.exception("[Comcon] INVENTORY_REFRESH disk scan failed")
    return {"nodes": nodes, "models": models, "free_disk": free_disk}


# The settings the server sends. Each runs on the settings thread (connection/settings_thread.py), never on the
# thread that reads the socket.

def _apply_account_consent(enabled: bool) -> None:
    """The account's analytics consent, under its OWN key (ACCOUNT_CONSENT_KEY), never over the local config key --
    both must be true (core.config.telemetry_effectively_enabled), and the last received value survives a restart
    without a connection."""
    from ..core.config import ACCOUNT_CONSENT_KEY
    save_config_field(ACCOUNT_CONSENT_KEY, enabled)
    diag.debug("[Comcon] TELEMETRY_CONFIG received: telemetry_enabled=%s", enabled)


def _apply_auto_restart(value: bool) -> None:
    """(1) Persist to comcon_config.json (source of truth for the node). (2) Update comcon_supervisor.json so the
    supervisor reads it on the next restart cycle. (3) Best-effort live push to supervisor IPC 127.0.0.1:17188."""
    save_config_field("auto_restart_on_crash", value)
    _supervisor_link.update_supervisor_json_field("auto_restart_on_crash", value)
    _supervisor_link.push_ipc_update(value)
    diag.debug("[Comcon] WORKER_SETTINGS_UPDATE: auto_restart_on_crash=%s", value)


def _apply_boot_autostart(wanted: bool) -> None:
    """The login entry that starts ComfyUI after a reboot: save the setting and install or remove the entry, then
    report the real state, so the dashboard shows what is on this machine."""
    from ..core import boot_autostart as _ba
    try:
        save_config_field("boot_autostart_enabled", wanted)
        _ba.reapply(load_config())
        diag.info("[Comcon] login entry setting applied: enabled=%s", wanted)
    except Exception:
        diag.exception("[Comcon] login entry setting could not be applied")
    try:
        ws_send({"type": "WORKER_SETTINGS_RESULT", "boot_autostart": _ba.hello_fact(load_config())})
    except Exception:
        diag.exception("[Comcon] WORKER_SETTINGS_RESULT could not be built")


def _apply_llm_config(data: dict) -> None:
    """The user's validated local LLM endpoint (host/port/model), so the LLM door dials the right address. Persisted
    to comcon_config.json so a restart reads it back."""
    llm_host = str(data.get("host") or "").strip()
    llm_port = data.get("port")
    llm_model = str(data.get("model") or "").strip()
    # The server may only PICK a model server the owner allowed on this worker (2.3.89: llm_door).
    from .llm_door import llm_host_allowed, plain_llm_host
    plain = plain_llm_host(llm_host) if llm_host else None
    if llm_host and (plain is None or not llm_host_allowed(plain, load_config())):
        diag.error("[Comcon] COMI_LLM_CONFIG refused: %r is not a model server allowed on this "
                   "computer (add it in the Comcon panel)", llm_host)
        llm_host = ""
    elif plain:
        llm_host = plain
    if llm_host and llm_port is not None:
        save_config_field("llm_host", llm_host)
        save_config_field("llm_port", int(llm_port))
    if llm_model:
        save_config_field("llm_model", llm_model)
    diag.info("[Comcon] COMI_LLM_CONFIG: host=%s port=%s model=%s", llm_host, llm_port, llm_model)


def _handle_message(ws, raw: str, parsed=None) -> None:
    """Dispatch incoming WebSocket messages from the Comcon server.

    `parsed` lets the caller hand in an already-decoded dict so an inbound
    frame is JSON-parsed once per message. _on_message parses the frame to
    learn the worker_id from a HELLO_ACK. When `parsed` is None we decode `raw`.
    """
    if parsed is not None:
        data = parsed
    else:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            diag.debug("[Comcon] Received non-JSON message, ignoring.")
            return

    if not isinstance(data, dict):
        diag.debug("[Comcon] Received non-object message, ignoring.")
        return

    msg_type = data.get("type", "")

    if msg_type == "HTTP_REQUEST":
        request_id = data.get("request_id", "")
        method = data.get("method", "GET")
        path = data.get("path", "/")
        headers = data.get("headers", {})
        body_b64 = data.get("body", "")
        # The backend's budget for the local fetch. Passed only when present
        # (make_http_request falls back to 25 s).
        frame_timeout_s = data.get("timeout_s")

        if not is_request_allowed(method, path):
            diag.warning("[Comcon] Blocked disallowed tunnel path: %s", path)
            ws_send({
                "type": "HTTP_RESPONSE",
                "request_id": request_id,
                "status": 403,
                "headers": {"content-type": "application/json"},
                "body": base64.b64encode(b'{"detail":"Path not allowed"}').decode("ascii"),
            })
            return

        def _proxy_http(request_id=request_id, method=method, path=path,
                        headers=headers, body_b64=body_b64,
                        frame_timeout_s=frame_timeout_s):
            # make_http_request swallows its own errors and always returns a
            # dict, so the only thing that can raise here is ws_send; guard it
            # so a send failure logs instead of dying silently in the pool.
            try:
                # The server's chunk offer, SNAPSHOT once for the whole transfer (a reconnect mid-way can
                # change or clear state.tunnel_chunks; the offer this answer was sized for is the one used).
                _offer = state.tunnel_chunks
                _kw = {} if frame_timeout_s is None else {"timeout_s": frame_timeout_s}
                if _offer:
                    _kw["offer"] = _offer
                result = make_http_request(method, path, headers, body_b64, **_kw)
                if "stream" in result:
                    send_streamed_tunnel_response(request_id, result)
                    return
                response_payload = {
                    "type": "HTTP_RESPONSE",
                    "request_id": request_id,
                    "status": result["status"],
                    "headers": result["headers"],
                    "body": result["body"],
                }
                if not send_tunnel_response(response_payload, **({"offer": _offer} if _offer else {})):
                    # WS-SEND-STORM: the control WS is down (ws_send's OPEN guard
                    # returned False WITHOUT raising, so no per-response warning
                    # storm). Do NOT drop the image bytes: buffer them so they
                    # are re-sent after reconnect, inside the backend tunnel
                    # future's window, and the browser fetch still resolves.
                    state.enqueue_pending_http_response(response_payload)
            except Exception as exc:
                diag.warning(
                    "[Comcon] HTTP tunnel proxy failed for request %s: %s",
                    request_id, exc,
                )

        _HTTP_TUNNEL_POOL.submit(_proxy_http)

    elif msg_type == "LLM_REQUEST":
        # Node-side LLM door. Forward a backend LLM_REQUEST frame to the
        # user's LOCAL LLM (LM Studio / vLLM / authed Ollama proxy) over the
        # config-pinned base URL. SSRF-hardened (redirects off, host pinned,
        # exact-match path, inbound-credential strip); the dial runs on the
        # DEDICATED _LLM_TUNNEL_POOL so a long LLM call never starves the ComfyUI
        # tunnel. Sibling of the HTTP_REQUEST->ComfyUI branch above, which it
        # leaves untouched.
        #
        # The TOTAL wall-clock deadline is stamped HERE, at frame receipt, so a
        # request that waits for a pool slot does not get a fresh budget on thread
        # pickup (its budget must expire before the backend's await clock).
        #
        # The budget defaults to LLM_TOTAL_DEADLINE_S (85s, the cloud-tuned value)
        # but the backend MAY send a larger per-turn `deadline_s` for a slow LOCAL
        # model (a reasoning model at ~13 tok/s can need minutes to build a plan).
        # Clamped to [10s, 600s] so a malformed/rogue value can never pin a door
        # slot open indefinitely; the backend always keeps its own await strictly
        # ABOVE this so the door's clean 504 surfaces, not an ambiguous backend
        # await-timeout. Absent (every ComfyUI/HTTP frame), the default applies ->
        # byte-identical for all existing traffic.
        _budget_s = _coerce_frame_deadline_s(data.get("deadline_s"))
        deadline = _time.monotonic() + (_budget_s or LLM_TOTAL_DEADLINE_S)
        request_id = data.get("request_id", "")
        method = data.get("method", "POST")
        path = data.get("path", "")
        headers = data.get("headers", {})
        body_b64 = data.get("body", "")

        # Validate the path + method INLINE on the read thread (cheap) before
        # touching the pool — a disallowed frame is refused without spending a
        # slot. The deny reply goes through _llm_send_or_enqueue so a control-WS
        # drop can't silently lose it (F-3).
        if not is_llm_path_allowed(path):
            diag.warning("[Comcon] Blocked disallowed LLM door path: %r", path)
            _llm_send_or_enqueue(_llm_error_frame(request_id, 403, "Path not allowed"))
            return

        # F-4: method allowlist ({GET, POST}); anything else is 405-shaped.
        if not is_llm_method_allowed(method):
            diag.warning("[Comcon] Blocked disallowed LLM door method: %r", method)
            _llm_send_or_enqueue(_llm_error_frame(request_id, 405, "Method not allowed"))
            return

        # Reject-on-saturation: acquire a bounded slot WITHOUT blocking. A queued
        # frame would start its total budget late (the deadline is stamped at frame
        # receipt, above) and lose the race to the backend's await clock, so refuse
        # immediately with a 503-shaped reply.
        if not _LLM_SLOTS.acquire(blocking=False):
            diag.warning(
                "[Comcon] LLM door saturated (%d in flight) - rejecting %s (503)",
                LLM_MAX_CONCURRENCY, request_id,
            )
            _llm_send_or_enqueue(_llm_error_frame(request_id, 503, "LLM door busy"))
            return

        # Registered on THIS (read)
        # thread before the pool picks it up, so an LLM_CANCEL right behind this
        # frame always finds it.
        begin_llm_request(request_id)
        # The server sends the model server's address (COMI_LLM_CONFIG) right before a request: the forward must
        # not dial the address from before, so it waits for the settings that came ahead of it.
        settings_applied = settings_thread.last()

        def _forward_llm(request_id=request_id, method=method, path=path,
                         headers=headers, body_b64=body_b64, deadline=deadline):
            # make_llm_request swallows its own errors and always returns a shaped
            # dict, so the only thing that can raise here is ws_send; guard it so a
            # send failure logs instead of dying silently in the pool.
            try:
                if not settings_applied.wait(max(0.0, deadline - _time.monotonic())):
                    diag.warning("[Comcon] LLM request %s not sent: the settings before it are still being saved",
                                 request_id)
                    _llm_send_or_enqueue(_llm_error_frame(request_id, 504, "LLM door deadline exceeded"))
                    return
                result = make_llm_request(
                    method, path, headers, body_b64, deadline=deadline,
                    request_id=request_id,
                )
                # WS-SEND-STORM / F-3: a control-WS drop buffers the reply for
                # re-send inside the backend tunnel future's window (same requeue
                # path the ComfyUI tunnel uses).
                _llm_send_or_enqueue(_llm_response_frame(request_id, result))
            except Exception as exc:
                # F-1 belt-and-braces: make_llm_request is designed never to
                # raise, but if ANY future raise reaches here (a raise inside
                # make_llm_request, or a non-ws_send fault) we MUST still echo a
                # frame carrying request_id -- a dropped reply is the one shape
                # that burns the backend's full 90s clock. Send a 502-shaped
                # error frame through the same requeue path.
                diag.warning(
                    "[Comcon] LLM door forward failed for request %s: %s",
                    request_id, exc,
                )
                try:
                    _llm_send_or_enqueue(
                        _llm_error_frame(request_id, 502, "LLM door internal error")
                    )
                except Exception as send_exc:
                    diag.warning(
                        "[Comcon] LLM door could not send 502 fallback for %s: %s",
                        request_id, send_exc,
                    )
            finally:
                end_llm_request(request_id)
                _LLM_SLOTS.release()

        try:
            _LLM_TUNNEL_POOL.submit(_forward_llm)
        except RuntimeError as exc:
            # The pool refuses work once it is shut down (node stopping). The
            # forward will never run: undo what this branch took (the in-flight
            # entry, the concurrency slot) and answer, so the backend does not
            # burn its whole clock on a request nobody will serve.
            end_llm_request(request_id)
            _LLM_SLOTS.release()
            diag.warning("[Comcon] LLM door pool refused request %s (%s); replying 503",
                         request_id, exc)
            _llm_send_or_enqueue(_llm_error_frame(request_id, 503, "LLM door shutting down"))

    elif msg_type == "LLM_CANCEL":
        # The backend no longer waits for LLM_REQUEST request_id.
        # Shut that forward's dial socket so the local model stops generating
        # (cheap, non-blocking: runs on the read thread) and ACK with the
        # command's cmd_id. Nothing in flight with that id (already answered /
        # never seen) is a logged no-op.
        cmd_id = data.get("cmd_id")
        cancel_rid = data.get("request_id")
        if not isinstance(cancel_rid, str) or not cancel_rid:
            diag.warning("[Comcon] LLM_CANCEL without a request_id (cmd_id=%r); ignored", cmd_id)
            outcome = LLM_CANCEL_OUTCOMES[2]  # "invalid"
            cancel_rid = ""
        else:
            outcome = cancel_llm_request(cancel_rid)
            if outcome == LLM_CANCEL_OUTCOMES[1]:  # "unknown"
                diag.info("[Comcon] LLM_CANCEL for %s: nothing in flight (already "
                          "answered or never seen); no-op", cancel_rid)
        ack = {"type": "LLM_CANCEL_ACK", "cmd_id": str(cmd_id or ""),
               "request_id": cancel_rid, "outcome": outcome}
        if not ws_send(ack):
            diag.warning("[Comcon] LLM_CANCEL_ACK for %s not sent (control WS down); "
                         "the cancel itself was applied (%s)", cancel_rid, outcome)

    elif msg_type == "LOAD_WORKFLOW":
        workflow_json = data.get("workflow_json", "")
        if workflow_json:
            # Clear stale commands so only the latest workflow is pending.
            # Without this, old LOAD_WORKFLOW commands accumulate and the
            # editor shows a stale workflow on the next open cycle.
            cleared = state.clear_embed_queue()
            if cleared:
                diag.info("[Comcon] Cleared %d stale embed queue item(s) before new LOAD_WORKFLOW.", cleared)
            load_payload = {"__type": "LOAD_WORKFLOW", "workflow_json": workflow_json}
            wf_name = data.get("workflow_name")
            if wf_name:
                load_payload["workflow_name"] = wf_name
            # Route to embed queue — only the embedded iframe polls this
            state.pending_embed_queue.put(load_payload)
            diag.info("[Comcon] Queued LOAD_WORKFLOW to embed queue (name=%s).", wf_name or "(none)")

    elif msg_type == "EMBED_MODE":
        active = data.get("active", False)
        if not active:
            # Editor closing — flush stale commands so the next open cycle
            # doesn't replay old LOAD_WORKFLOW commands.
            cleared = state.clear_embed_queue()
            if cleared:
                diag.info("[Comcon] Cleared %d stale embed queue item(s) on EMBED_MODE deactivation.", cleared)
        state.pending_embed_queue.put({"__type": "EMBED_MODE", "active": active})
        diag.info("[Comcon] Queued EMBED_MODE to embed queue (active=%s).", active)

    elif msg_type == "HELLO_ACK":
        tier = data.get("tier", "free")
        set_cached_tier(tier)
        state.tunnel_chunks = _parse_tunnel_chunks(data.get("tunnel_chunks"))
        state.accepted_generation = state.ws_generation
        diag.debug("[Comcon] HELLO_ACK received -- tier cached as '%s'", tier)
        # The ONE startup line, written once per process when the server
        # ACCEPTED this machine. An open socket is not acceptance: a refused
        # token is closed right after it, so "Connected" would be followed by
        # "Not signed in".
        from ..core import console as _console
        _console.user("CONNECTED", once=True)
        if data.get("update_available"):
            state.update_available = True
            state.latest_version = data.get("latest_version", "")
            diag.debug(
                "[Comcon] Update available: current=%s, latest=%s",
                COMCON_VERSION, state.latest_version,
            )
        else:
            state.update_available = False
            state.latest_version = ""

    elif msg_type == "PING":
        # Backend-initiated ping: echo back ping_id so backend can correlate latency
        ping_id = data.get("ping_id")
        diag.debug("[Comcon] PING received (ping_id=%s)", ping_id)
        pong = {"type": "PONG"}
        if ping_id:
            pong["ping_id"] = ping_id
        result = ws_send(pong)
        diag.debug("[Comcon] PONG sent (result=%s, ping_id=%s)", result, ping_id)

    elif msg_type == "PONG":
        # HALF-OPEN-HEARTBEAT: the backend echoes PONG for every app-level PING
        # our keepalive loop sends. Record the arrival time so the keepalive loop
        # can notice a half-open peer (PONGs stop arriving even though writes
        # still appear to succeed into a dead socket's kernel buffer) and force a
        # reconnect via the existing run_forever backoff plumbing.
        state.last_pong_at = _time.time()
        diag.debug("[Comcon] PONG received (ping_id=%s)", data.get("ping_id"))

    elif msg_type == "JOB_AVAILABLE":
        job_id = data.get("job_id", "")
        diag.debug("[Comcon] JOB_AVAILABLE received (job_id=%s), fetching...", job_id)

        def _fetch_and_run():
            cfg = load_config()
            server_url = cfg.get("server_url", "")
            worker_token = cfg.get("worker_token", "")
            if not server_url or not worker_token:
                diag.warning("[Comcon] JOB_AVAILABLE: missing server_url or worker_token")
                return
            job = poll_fetch_job(server_url, worker_token)
            if job:
                execute_job(job, server_url, worker_token)
            else:
                diag.debug("[Comcon] JOB_AVAILABLE: no job returned from poll (may already be claimed)")
        t = threading.Thread(target=_fetch_and_run, daemon=True, name="comcon-job-dispatch")
        t.start()

    elif msg_type == "JOB_CANCEL":
        # Backend pushes this when the user cancels a job.
        # Mark locally first, then hand off to _interrupt_and_finalize, which
        # interrupts ComfyUI ONLY if this job is the executing prompt, and always
        # persists the cancelled state.
        # Order matters: marking BEFORE the result handler runs is what causes the
        # completion handler to skip its poll_post_result + _chain_next_job to
        # short-circuit (see pipeline._is_cancelled and _has_recent_cancellation).
        #
        # A bulk-cancel produces N JOB_CANCEL frames in rapid
        # succession (one per job). Logging "JOB_CANCEL received" + "/interrupt
        # POSTed" per id was wall-of-text noise — the operator only needs ONE
        # human-friendly summary line per cancellation event. Per-id details
        # are demoted to DEBUG; a debounced INFO summary fires ~150ms after
        # the first cancel, with the count of jobs cancelled in that burst.
        cancel_job_id = str(data.get("job_id", ""))
        # A join's stop carries batch_id null and is not a ComfyUI prompt: stop
        # the join and leave the chain guard and the interrupt alone.
        if cancel_job_id and video_join.cancel_join(cancel_job_id):
            diag.debug("[Comcon] JOB_CANCEL for join %s", cancel_job_id)
            return
        # The frame carries the cancelled job's
        # DISPATCH-INTENT id (backend jobs.batch_id) so the chain guard can be
        # scoped to the batch the user actually stopped, instead of suppressing
        # every chain on this worker for 30s. CROSS-SIDE CONTRACT: this key name
        # must stay in lockstep with the backend senders in
        # backend/core/live_sessions.py and backend/core/pg_notify.py.
        #
        # An absent/None batch_id is NOT an error: such a job simply cannot be
        # attributed. _mark_recent_cancellation records that as UNSCOPABLE and
        # suppresses ALL chaining until the settle time has passed.
        cancel_batch_id = data.get("batch_id") or None
        diag.debug(
            "[Comcon] JOB_CANCEL received (job_id=%s, batch_id=%s)",
            cancel_job_id, cancel_batch_id,
        )
        if cancel_job_id:
            # A repeat frame (the backend's backstop re-send) changes nothing
            # and prints no second "User cancelled" line.
            if _mark_recent_cancellation(cancel_job_id, cancel_batch_id):
                _record_cancel_for_summary(cancel_job_id)

        cancel_thread = threading.Thread(
            target=_interrupt_and_finalize,
            args=(cancel_job_id,),
            daemon=True,
            name=f"comcon-cancel-{cancel_job_id[:8]}",
        )
        cancel_thread.start()

    elif msg_type == "VIDEO_LAST_FRAME":
        video_join.start_last_frame(data, lambda p: ws_send(p))

    elif msg_type == "VIDEO_JOIN":
        video_join.start_join(data, lambda p: ws_send(p))

    elif msg_type == "IMAGE_DELETE":
        # QG-2: Backend dispatched DELETE /api/images/{id}. Call send2trash on
        # the file at abs_path so the OS moves it to its native trash (Windows
        # Recycle Bin, macOS Trash, Linux ~/.local/share/Trash). The cache row
        # is already soft-marked trashed on the backend side; this is the
        # filesystem half of the operation. Reports IMAGE_DELETE_RESULT back
        # so the backend can reconcile (out of scope for QG-2; v1.1 wires the
        # reconcile loop). Cross-platform via send2trash from PyPI.
        image_id = str(data.get("image_id", ""))
        abs_path = str(data.get("abs_path") or "")
        expect_mtime_max = data.get("expect_mtime_max")
        # TRASH-02: local-worker jobs carry only a bare `filename` (no abs_path,
        # because the backend never knows the worker's filesystem layout).
        # Reconstruct the absolute path from ComfyUI's output directory — the
        # same `folder_paths.get_output_directory()` the metadata reader uses —
        # then fall through to the identical send2trash + IMAGE_DELETE_RESULT
        # path. Guard the import defensively so a non-ComfyUI host degrades to
        # a reported failure rather than crashing the message loop.
        if not abs_path:
            filename = str(data.get("filename") or "")
            if filename:
                import os
                try:
                    from folder_paths import get_output_directory
                    output_dir = get_output_directory()
                    abs_path = os.path.normpath(os.path.join(output_dir, filename))
                    diag.info(
                        "[Comcon] IMAGE_DELETE resolved local filename %r -> %s",
                        filename, abs_path,
                    )
                except Exception as exc:
                    diag.warning(
                        "[Comcon] IMAGE_DELETE could not resolve output dir for "
                        "filename %r: %s",
                        filename, exc,
                    )
                    try:
                        ws_send({
                            "type": "IMAGE_DELETE_RESULT",
                            "image_id": image_id,
                            "success": False,
                            "error": "output_dir_unavailable",
                        })
                    except Exception as send_exc:
                        diag.debug(
                            "[Comcon] IMAGE_DELETE_RESULT send failed for %s: %s",
                            image_id, send_exc,
                        )
        if not image_id or not abs_path:
            diag.error(
                "[Comcon] IMAGE_DELETE missing image_id or abs_path/filename: %r",
                data,
            )
        else:
            def _trash_and_report(
                iid: str = image_id, p: str = abs_path, emax=expect_mtime_max,
            ) -> None:
                # C37 - path containment. The IMAGE_DELETE frame's abs_path /
                # filename is attacker-influenced data: the trust boundary today
                # is the authenticated WS handshake (X-Worker-Token signs the
                # connection), but a single authenticated frame must NOT be able
                # to send2trash a file outside ComfyUI's output directory, the
                # output directory itself, a folder inside it, or a newer file
                # that reused the name (_image_delete_refusal). Fail closed: if
                # the output dir can't be resolved, reject.
                # A resend of an id this node
                # already trashed (the result was lost) is answered settled
                # WITHOUT touching the filesystem -- the name may now belong
                # to a newer output written inside the identity bound's slack.
                from ..storage.image_deletes import was_trashed, record_trashed
                if was_trashed(iid):
                    diag.info(
                        "[Comcon] IMAGE_DELETE %s already trashed earlier; not touching %s",
                        iid, p,
                    )
                    try:
                        ws_send({
                            "type": "IMAGE_DELETE_RESULT",
                            "image_id": iid,
                            "success": True,
                            "note": "already_gone",
                        })
                    except Exception as exc:
                        diag.debug(
                            "[Comcon] IMAGE_DELETE_RESULT send failed for %s: %s",
                            iid, exc,
                        )
                    return
                try:
                    from folder_paths import get_output_directory
                    refusal = _image_delete_refusal(p, get_output_directory(), emax)
                except Exception as exc:
                    diag.warning(
                        "[Comcon] IMAGE_DELETE rejected: cannot resolve output "
                        "dir for containment check (%s): %s", p, exc,
                    )
                    refusal = _IMG_DEL_OUTSIDE
                if refusal == "already_gone":
                    diag.warning(
                        "[Comcon] IMAGE_DELETE: file not found (already gone?) %s",
                        p,
                    )
                    try:
                        ws_send({
                            "type": "IMAGE_DELETE_RESULT",
                            "image_id": iid,
                            "success": True,
                            "note": "already_gone",
                        })
                    except Exception as exc:
                        diag.debug(
                            "[Comcon] IMAGE_DELETE_RESULT send failed for %s: %s",
                            iid, exc,
                        )
                    return
                if refusal is not None:
                    diag.warning(
                        "[Comcon] IMAGE_DELETE rejected (%s): %s", refusal, p,
                    )
                    try:
                        ws_send({
                            "type": "IMAGE_DELETE_RESULT",
                            "image_id": iid,
                            "success": False,
                            "error": refusal,
                        })
                    except Exception as exc:
                        diag.debug(
                            "[Comcon] IMAGE_DELETE_RESULT send failed for %s: %s",
                            iid, exc,
                        )
                    return
                try:
                    # Lazy import — keeps comcon-node startup fast when this
                    # message type never arrives. send2trash is in requirements.txt.
                    from send2trash import send2trash as _s2t
                    _s2t(p)
                    diag.info("[Comcon] IMAGE_DELETE moved to trash: %s", p)
                    record_trashed(iid)
                    trash_preview(p, _s2t)
                    ws_send({
                        "type": "IMAGE_DELETE_RESULT",
                        "image_id": iid,
                        "success": True,
                    })
                except ImportError:
                    diag.error(
                        "[Comcon] IMAGE_DELETE: send2trash not installed. "
                        "Run `pip install send2trash>=1.8.2` and restart ComfyUI."
                    )
                    ws_send({
                        "type": "IMAGE_DELETE_RESULT",
                        "image_id": iid,
                        "success": False,
                        "error": "send2trash_missing",
                    })
                except OSError as exc:
                    # send2trash raises OSError on Windows for protected files,
                    # permission issues, etc. Report failure — do not silently
                    # swallow.
                    diag.error(
                        "[Comcon] IMAGE_DELETE OS error for %s: %s", p, exc,
                    )
                    ws_send({
                        "type": "IMAGE_DELETE_RESULT",
                        "image_id": iid,
                        "success": False,
                        "error": str(exc),
                    })
                except Exception as exc:
                    diag.exception(
                        "[Comcon] IMAGE_DELETE unexpected error for %s: %s",
                        p, exc,
                    )
                    ws_send({
                        "type": "IMAGE_DELETE_RESULT",
                        "image_id": iid,
                        "success": False,
                        "error": "unexpected_error",
                    })

            trash_thread = threading.Thread(
                target=_trash_and_report,
                daemon=True,
                name=f"comcon-trash-{image_id[:8]}",
            )
            trash_thread.start()

    elif msg_type == "GET_WORKFLOW":
        if state.current_workflow_cache:
            ws_send({
                "type": "WORKFLOW_CHANGED",
                "workflow_json": state.current_workflow_cache,
            })
        else:
            diag.debug("[Comcon] GET_WORKFLOW requested but no cached workflow.")

    elif msg_type == "WORKER_STOP":
        # Owner-authenticated remote Stop. This is a STOP, not a kick:
        # the worker stays REGISTERED and reconnects on its existing token once
        # the user starts ComfyUI again.
        #
        # The whole body is one call into the EXISTING sanctioned path --
        # request_stop writes the durable intent with record_user_stop=True
        # BEFORE touching IPC, so (a) the supervisor sees an intentional stop and
        # does not crash-relaunch, and (b) the boot-recovery guard sees
        # desired-state "stopped" and does not resume at next boot. No new stop
        # machinery is introduced.
        _stop_status = "stopping"
        _stop_reason = None
        # The dashboard's Restart is THIS command with intent "restart"
        # (catalog WORKER_STOP_INTENTS). Absent or any other value == "stop".
        _intent = "restart" if data.get("intent") == "restart" else "stop"
        try:
            from ..core import supervisor_link as _sv_link
            if _intent == "restart":
                diag.warning("[Comcon] Remote RESTART received from server -- "
                             "restarting ComfyUI through the supervisor")
                # The SAME sanctioned path as Stop, action "restart": the intent
                # is written durably first (record_user_stop stays False, so the
                # desired-state marker stays "running"), then the supervisor is
                # told restart_child -> it stops ComfyUI exactly like a Stop and
                # relaunches it through _launch_child. request_stop("restart")
                # does not raise when no supervisor received it (power_tools
                # relies on that); it rolls its intent back and returns False,
                # which is the same "nothing will act on this" as a Stop's
                # StopUnavailable -- so it is reported with the same reason.
                if _sv_link.request_stop("restart") is False:
                    raise _sv_link.StopUnavailable(
                        "no supervisor received the restart",
                        reason=_sv_link.stop_unavailable_reason())
                # No console line for a restart. Diagnostics only.
            else:
                diag.warning("[Comcon] Remote STOP received from server -- stopping ComfyUI")
                # Raises StopUnavailable when no supervisor received it
                # (marker rolled back to "running") -> the fail-soft branch below
                # reports stop_unavailable instead of a false "stopping".
                _sv_link.request_stop("stop")
                # The one user line for a remote Stop,
                # written only once the stop intent actually landed.
                from ..core import console as _console
                _console.user("REMOTE_STOP")
        except Exception as exc:
            # FAIL-SOFT. The common reason to land here is that there IS no
            # supervisor: under a competing process manager comcon-node never
            # starts one, and killing that manager's child ourselves is
            # precisely the destructive act we refuse to perform. Report an
            # honest outcome instead of silence, so the dashboard can resolve to
            # "couldn't stop" rather than spin forever.
            _stop_status = "stop_unavailable"
            # Say WHY. StopUnavailable
            # carries no_supervisor / managed_context; any other failure of the
            # stop path itself is "other".
            # Allow-listed here too: an unrelated exception type may carry its
            # own non-string `.reason` (urllib's URLError does), which would
            # make the frame unserializable and the result silently undelivered.
            _r = getattr(exc, "reason", None)
            _stop_reason = _r if _r in ("no_supervisor", "managed_context", "other") else "other"
            diag.warning(
                "[Comcon] Remote %s could not be actioned (%s) -- reporting "
                "stop_unavailable, reason=%s", _intent.upper(), exc, _stop_reason,
            )
        try:
            _stop_frame = {"type": "WORKER_STOP_RESULT", "status": _stop_status}
            if _stop_reason:
                _stop_frame["reason"] = _stop_reason
            ws_send(_stop_frame)
        except Exception as exc:
            # Best-effort by design: a delivery failure must never break the
            # WS loop.
            diag.debug("[Comcon] WORKER_STOP_RESULT not delivered: %s", exc)

    elif msg_type == "FORCE_LOGOUT":
        diag.warning("[Comcon] Force logout received from server. Clearing credentials.")
        if not save_config_fields({"worker_token": "paste-your-token-here", "user_email": "",
                                   "user_tier": "free", "jwt": ""}):
            diag.error("[Comcon] FORCE_LOGOUT: the credentials could NOT be cleared from comcon_config.json "
                       "(file locked or damaged); they are dropped from memory only")
        drop_retired_fields()       # a cloud_token an older node saved (2.3.89: never stored any more)
        # Defence in depth. Clearing the DISK config is NOT
        # enough: api/routes.py holds the minted worker JWT in a MODULE-LEVEL
        # cache, and _mint_worker_jwt serves that cache while it has headroom.
        # So a force-logged-out node would keep presenting a live user JWT, and
        # /api/auth/worker-token could mint full dashboard sessions from it for
        # the account the machine had just been removed from. The backend gate
        # also refuses this; clearing it here means the node stops offering a
        # credential at all.
        #
        # It also makes /comcon/status honest: `logged_in` is derived from
        # _mint_worker_jwt(), so with the cache cleared and minting disabled it
        # reports false instead of "logged in" with an empty user_email. ONE
        # credential master, so the status line cannot disagree with it.
        try:
            from ..api import routes as _routes
            _routes.end_sign_in()
        except Exception as _fl_exc:
            # Never silent. The backend gate still protects us, but a
            # node that failed to drop its cached credential must say so.
            diag.warning(
                "[Comcon] Force logout: could not clear the cached worker JWT: %s",
                _fl_exc,
            )
        state.connection_state = ConnectionState.DISABLED
        # The WS loop will see DISABLED state and stop reconnecting

    elif msg_type == "USER_SWITCHED":
        # Shared-worker isolation.
        #
        # The backend notifies that this physical machine has been re-claimed
        # by a different user (POST /api/workers/register). The backend
        # closes the WS immediately after sending this frame — connection.
        # _on_close + the existing ws_loop reconnect path then take over;
        # the NEW user's session opens a fresh WS on their own
        # /api/workers/register call.
        #
        # The handler is intentionally LIGHT:
        #   * NO local_jobs rows are deleted. Rows stay tagged with the
        #     ORIGINAL user_id (ownership persists across
        #     user switches so the original owner can still see their
        #     history if they later reconnect).
        #   * NO running job thread is interrupted. Job-execution threads
        #     run in their own daemon threads (see jobs/pipeline.py) and
        #     deliver results via HTTP (POST /api/worker/job/{id}/result),
        #     not via this WS. Closing the WS does not kill in-flight jobs;
        #     they complete naturally and the backend validates the result
        #     post against the job's own user_id (worker_poll.py).
        #   * machine_id is NEVER touched here — it is the permanent
        #     identity of the physical machine and stays unchanged.
        prev_user = data.get("previous_user_id")
        new_user = data.get("new_user_id")
        reason = data.get("reason") or "user switch"
        diag.warning(
            "[Comcon] USER_SWITCHED received: %s -> %s (%s). "
            "Local job rows are preserved tagged to original owner. "
            "Any running job thread will finish and deliver its result via "
            "HTTP against the original user's job record.",
            redact(prev_user), redact(new_user), reason,
        )
        # Clear in-memory caches that were specific to the previous user's
        # session (workflow cache + tier cache). These are repopulated on
        # the next HELLO_ACK / GET_WORKFLOW from the new user's session.
        try:
            set_cached_tier(None)
        except Exception as exc:
            diag.debug("[Comcon] USER_SWITCHED: tier cache clear failed: %s", exc)
        # Do not change connection_state — the WS close that follows will
        # naturally drive reconnect via the existing ws_loop. The new user
        # opens their own session by calling POST /api/workers/register.

    elif msg_type == "USER_DATA_DELETE":
        # GDPR-compliant erasure for the worker side. The backend cascades user delete
        # across its own SQL tables but cannot reach into comcon-node's
        # local SQLite -- this WS message bridges that gap so prompt/
        # workflow content stored in local_jobs is purged within seconds
        # of the user pressing "Delete account" on the dashboard.
        #
        # Payload: { "user_id": "<uuid>" }.
        # No reply frame is required; the backend treats this as
        # best-effort (any disconnected worker catches up via the
        # cleanup_old_jobs sweep, which already drops synced rows older
        # than 7 days -- the gap is at most 7d worth of *unsynced* rows,
        # which are by definition tagged with the original owner and
        # never accessible to a different user).
        target_user_id = (data.get("user_id") or "").strip()
        if not target_user_id:
            diag.warning("[Comcon] USER_DATA_DELETE missing user_id; ignoring")
        else:
            try:
                deleted = delete_jobs_for_user(target_user_id)
                diag.info(
                    "[Comcon] USER_DATA_DELETE for user %s deleted %d local_jobs rows",
                    redact(target_user_id), deleted,
                )
            except Exception:
                diag.exception("[Comcon] USER_DATA_DELETE handler failed")

    elif msg_type == "TELEMETRY_CONFIG":
        # The backend pushes the owner's
        # current analytics-consent state so a Settings/Privacy toggle reaches
        # this worker live, without waiting for the next reconnect handshake.
        enabled = bool(data.get("telemetry_enabled", False))
        settings_thread.apply("TELEMETRY_CONFIG", _apply_account_consent, enabled)
        # The backend sends this right after HELLO_ACK on every connect. When
        # the ACCOUNT switch on comcon.run is off, ask once per process. The
        # line names that switch, so the node's own local flag never triggers it.
        if not enabled:
            from ..core import console as _console
            _console.user("TELEMETRY_OFF", once=True)

    elif msg_type == "WORKER_SETTINGS_UPDATE":
        # Backend pushes worker-level settings so the
        # supervisor can honour the toggle without comcon-node being alive.
        # Each setting is applied only when the frame carries it (the
        # login-entry switch sends only boot_autostart_enabled).
        if "auto_restart_on_crash" in data or "boot_autostart_enabled" not in data:
            settings_thread.apply("auto_restart_on_crash", _apply_auto_restart,
                                  bool(data.get("auto_restart_on_crash", True)))
        if "boot_autostart_enabled" in data:
            settings_thread.apply("boot_autostart_enabled", _apply_boot_autostart,
                                  data.get("boot_autostart_enabled") is True)

    elif msg_type == "COMI_LLM_CONFIG":
        # An LLM_REQUEST behind this frame waits until it is saved (see there).
        settings_thread.apply("COMI_LLM_CONFIG", _apply_llm_config, data)

    elif msg_type == "INVENTORY_REFRESH":
        # Off this thread: a scan of a large or slow models folder must not hold up a Stop.
        _request_inventory(data.get("request_id"))

    elif msg_type == "POWERTOOL_DOWNLOAD":
        # Authorized model download (RCE surface). Trust ONLY the fields in the approved
        # command - name, url, sha256, folder_type, size_bytes - and nothing inferred. The
        # download executor itself re-enforces the approve-the-hash gate (a
        # missing or invalid approved sha256 is refused before any byte is
        # fetched), resolves the write path inside the containment zone,
        # pre-checks free disk (refuse, never evict), verifies the hash,
        # and only then atomically renames into place. The work runs OFF the WS
        # receive loop via the async command pattern so a multi-minute
        # download never blocks dispatch or the 30s HTTP tunnel; progress rides
        # POWERTOOL_STATUS frames correlated by command_id.
        command_id = data.get("command_id") or ""
        name = data.get("name")
        url = data.get("url")
        sha256 = data.get("sha256")
        folder_type = data.get("folder_type")
        # The approved size bounds the stream
        # (Content-Length must equal it; abort past it). Missing -> refused by
        # the executor, never downloaded unbounded.
        size_bytes = data.get("size_bytes")
        if not command_id:
            diag.warning(
                "[Comcon] POWERTOOL_DOWNLOAD missing command_id; ignoring"
            )
        else:
            try:
                from ..power_tools.download import download as _download
                from ..power_tools.async_command import run_async_command

                def _run_download(
                    reporter,
                    _n=name, _u=url, _s=sha256, _f=folder_type, _z=size_bytes,
                ):
                    # A refusal or failure raises; run_async_command's runner
                    # catches it and emits a terminal POWERTOOL_STATUS failure
                    # frame.
                    _download(_n, _u, _s, _f, _z, reporter=reporter)

                handle = run_async_command(
                    command_id, _run_download, send=ws_send
                )
                # None = this command_id is already running (a
                # duplicated frame); the running one reports, nothing else.
                if handle is not None:
                    ws_send(handle.ack)
            except Exception:
                diag.exception(
                    "[Comcon] POWERTOOL_DOWNLOAD dispatch failed command_id=%s",
                    command_id,
                )
                ws_send({
                    "type": "POWERTOOL_STATUS",
                    "command_id": command_id,
                    "percent": None,
                    "phase": "failed",
                    "ok": False,
                    "message": "download could not be started",
                })

    elif msg_type == "POWERTOOL_INSTALL":
        # This node never installs custom nodes or Python packages on a backend
        # command (Comfy Registry: no installs at run time). Answer with one
        # terminal failure so the dashboard shows why instead of waiting.
        command_id = data.get("command_id") or ""
        if not command_id:
            diag.warning(
                "[Comcon] POWERTOOL_INSTALL missing command_id; ignoring"
            )
        else:
            diag.info(
                "[Comcon] POWERTOOL_INSTALL refused (not supported) command_id=%s",
                command_id,
            )
            ws_send({
                "type": "POWERTOOL_STATUS",
                "command_id": command_id,
                "percent": None,
                "phase": "failed",
                "ok": False,
                "message": POWERTOOL_INSTALL_UNSUPPORTED,
            })

    else:
        diag.debug("[Comcon] Unknown message type from server: %s", msg_type)
