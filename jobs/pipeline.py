# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""Job execution pipeline — workflow override, ComfyUI queue + monitor.

Top-level entry: `execute_job(job, server_url, worker_token)`. Called from
the WS dispatcher (connection.messages on JOB_AVAILABLE) and from
poll_loop (connection.polling fallback path).

Responsibilities:
- Pre-flight ComfyUI readiness check (core.comfy_ready; never version-gated).
- Persist job locally on receive (save_local_job — survives restarts).
- Apply node_overrides + prompt-substitution into the workflow.
- POST {workflow, client_id} to ComfyUI /prompt and capture prompt_id.
- Spawn `_monitored_job_thread` to listen on ComfyUI's /ws for the
  duration of execution.
- On completion, embed PNG metadata + ksamplers, persist locally,
  POST result to backend, then chain the next pending job.

Concurrency: `_job_monitor_semaphore` caps concurrent monitor threads
at 10. If acquisition fails, the monitor still runs (best-effort) but
without semaphore tracking — job execution is never blocked.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Optional

from ..core.state import diag, ConnectionState
from ..core.utils import get_comfyui_port
from ..core.stats import (
    record_generation_time,
    record_error,
    record_workflow_node_count,
    update_peak_vram,
)
from ..core import console as _console
from ..core import state
from ..storage import _now
from ..storage.jobs import keep_stopped_files, mark_job_synced, save_local_job, update_local_job
from ..core import comfy_ready
from ..core.comfy_http import comfy_url
from . import render_start
from . import preview_frames
from . import memory_release
from . import result_files
from .metadata import _extract_ksamplers, _embed_metadata_in_outputs
from .fetch import poll_fetch_job, poll_post_result
from . import error_codes


__all__ = [
    "apply_node_overrides",
    "monitor_comfyui_ws",
    "poll_history_for_completion",
    "_chain_next_job",
    "_monitored_job_thread",
    "_split_prompt_for_nodes",
    "execute_job",
    "_job_monitor_semaphore",
    "_mark_recent_cancellation",
    "_is_cancelled",
    "_has_recent_cancellation",
    # Batch-scoped chain guard surface.
    "_note_job_batch",
    "_batch_of",
    "_batch_was_cancelled",
    "_has_unscopable_cancellation",
]


# Maximum number of concurrent job monitor threads.
# Prevents unbounded thread growth under rapid batch submissions.
_job_monitor_semaphore = threading.Semaphore(10)


# Track recently-cancelled job_ids so:
#   1. The completion handler skips poll_post_result for that id (avoids the
#      silent "already cancelled" round-trip on the backend).
#   2. _chain_next_job short-circuits when a cancellation has landed in the last
#      _CHAIN_RESUME_AFTER_CANCEL_S seconds (the settle time) — the user pressed
#      Stop and we must NOT auto-claim the next pending job; it asks the backend
#      again once the settle has passed. RECENT_CANCEL_TTL only bounds how long
#      the registries keep an entry, it is not the chain guard's window.
#
# Guard (2) is scoped by batch, so a Stop on batch A does not suppress an
# unrelated batch B on the same worker. Jobs carry a `batch_id` (the backend's
# DISPATCH-INTENT id, jobs.batch_id), delivered at claim time and on every
# JOB_CANCEL frame, and the guard is scoped to the finished job's OWN batch.
#
# THE SAFETY PROPERTY. Scoping never weakens "a Stop stops": a
# cancellation is recorded in the per-job registry AND the per-batch registry by
# the SAME call, so every cancel in the finished job's own batch still
# suppresses its chain — including the hard case where the finished job itself
# was never cancelled (it completed naturally microseconds before the Stop
# landed) but a SIBLING was. Only cancellations from a DIFFERENT batch are
# ignored. Narrowing instead to the finished job's OWN id loses exactly that
# sibling case and is pinned as unsafe by tests/test_stop_cascade_chain.py.
#
# UNSCOPABLE CANCELLATIONS (fail-safe): a cancel that arrives with no batch_id
# (an older backend, or a job created before the column existed) cannot be
# attributed, so it suppresses EVERYTHING for the settle. We never narrow a guard
# on information we do not have.
_recent_cancellations: dict[str, float] = {}
# batch_id -> time.time() of the most recent cancellation seen for that batch.
_recent_cancelled_batches: dict[str, float] = {}
# Time of the most recent cancellation that carried NO batch, else None.
_unscopable_cancel_at: Optional[float] = None
# job_id -> batch_id, learned from the claim payload, so the chain guard can ask
# "which batch did the job that just finished belong to?".
_job_batches: dict[str, str] = {}
_recent_cancellations_lock = threading.Lock()
_RECENT_CANCEL_TTL = 30.0  # seconds: how long the registries keep an entry (one fact)

# Resume after a cancel: the chain guard
# below once gave up for the whole 30 s TTL, so cancelling ONE row of a run
# left the worker idle for 20-35 s (until the backend's backstop sweep) while
# the run's other rows were ready. The guard still never claims in the gap right
# after a cancel (a Stop still stops: P1 of tests/test_stop_cascade_chain.py),
# but it now asks the BACKEND again once the cancel has been quiet for this long.
# The backend is the authority: a Stop cancelled every pending row of the batch,
# so the re-ask gets nothing; a single-row cancel left the rest pending, so the
# run carries on. A cancel that lands meanwhile pushes the re-ask out again.
_CHAIN_RESUME_AFTER_CANCEL_S = 3.0
# batch key (or "" for the coarse / unscopable guard) -> a re-ask is scheduled.
_chain_resume_pending: set[str] = set()

# job_id -> time.time() of a cancel, kept for the JOB'S LIFETIME
# (bounded by count, never by the 30 s registry TTL). A job can wait up
# to comfy_ready.JOB_READY_WAIT_S before its /prompt POST; a cancel that lands
# during that wait must still be honoured when the wait ends, long after the
# 30 s window above has expired. Separate from _recent_cancellations on
# purpose. The completion handler reads this one too: a render often outlives
# the 30 s window.
_cancel_requested: dict[str, float] = {}
_CANCEL_LEDGER_MAX = 1024


def _note_job_batch(job_id: str, batch_id: Optional[str]) -> None:
    """Record which batch a claimed job belongs to (from the claim payload).

    A job with no batch_id is simply not recorded, and the chain guard then
    treats it as unscopable (coarse guard). The map is bounded so it cannot grow
    without limit on a long-lived worker.
    """
    if not job_id or not batch_id:
        return
    with _recent_cancellations_lock:
        _job_batches[str(job_id)] = str(batch_id)
        # 512 is far above any real in-flight job count; trimming the oldest
        # half keeps lookups cheap and the map bounded.
        if len(_job_batches) > 512:
            for k in list(_job_batches)[:256]:
                _job_batches.pop(k, None)


def _batch_of(job_id: Optional[str]) -> Optional[str]:
    """The batch a job belongs to, or None when unknown/unrecorded."""
    if not job_id:
        return None
    with _recent_cancellations_lock:
        return _job_batches.get(str(job_id))


def _mark_recent_cancellation(job_id: str, batch_id: Optional[str] = None) -> bool:
    """Record that this job_id was cancelled. Used by completion handler + chain skip.
    Returns False for a repeat of a cancel already recorded (nothing changes).

    Writes the per-job AND the per-batch registry in ONE call -- that lockstep is
    what preserves the §4.3 safety lemma (any cancel in a batch is visible to
    every job of that batch). A cancel with no batch is recorded as UNSCOPABLE
    and suppresses all chaining until the settle time has passed.
    """
    global _unscopable_cancel_at
    now = time.time()
    with _recent_cancellations_lock:
        if str(job_id) in _cancel_requested:
            # A repeat of a cancel this process already holds: the backend's
            # backstop re-sends JOB_CANCEL to cover a lost NOTIFY. It carries
            # no new stop, so it must not restart the chain guard's settle:
            # stamping the batch NOW made a hand-over seconds later wait
            # another re-ask. The first frame's time stands.
            diag.debug("[Comcon] JOB_CANCEL for %s again: already recorded", job_id)
            return False
        stale = [k for k, t in _recent_cancellations.items() if now - t > _RECENT_CANCEL_TTL]
        for k in stale:
            _recent_cancellations.pop(k, None)
        _recent_cancellations[job_id] = now
        _cancel_requested[str(job_id)] = now
        if len(_cancel_requested) > _CANCEL_LEDGER_MAX:
            for k in list(_cancel_requested)[: _CANCEL_LEDGER_MAX // 2]:
                _cancel_requested.pop(k, None)
        stale_b = [
            k for k, t in _recent_cancelled_batches.items()
            if now - t > _RECENT_CANCEL_TTL
        ]
        for k in stale_b:
            _recent_cancelled_batches.pop(k, None)
        # Prefer the batch the frame carried; fall back to the batch recorded for
        # this job at claim time, so a re-sent frame (or a cancel for a job we
        # are already running) still scopes correctly.
        _b = batch_id or _job_batches.get(str(job_id))
        if _b:
            _recent_cancelled_batches[str(_b)] = now
        else:
            _unscopable_cancel_at = now
    return True


def _batch_was_cancelled(batch_id: Optional[str], window: float) -> bool:
    """True if a cancellation landed for THIS batch within ``window`` seconds
    (the chain guard passes the re-ask settle)."""
    if not batch_id:
        return False
    now = time.time()
    with _recent_cancellations_lock:
        ts = _recent_cancelled_batches.get(str(batch_id))
        if ts is None:
            return False
        if now - ts > _RECENT_CANCEL_TTL:
            _recent_cancelled_batches.pop(str(batch_id), None)
            return False
        return now - ts <= window


def _has_unscopable_cancellation(window: float) -> bool:
    """True if a cancellation we could NOT attribute to a batch landed within
    ``window`` seconds. Such a cancel suppresses every chain."""
    global _unscopable_cancel_at
    now = time.time()
    with _recent_cancellations_lock:
        ts = _unscopable_cancel_at
        if ts is None:
            return False
        if now - ts > _RECENT_CANCEL_TTL:
            _unscopable_cancel_at = None
            return False
        return now - ts <= window


def _cancel_was_requested(job_id: str) -> bool:
    """True if a cancel for this job was EVER received by this process.

    No TTL: used to decide whether a job may still be POSTed to ComfyUI."""
    with _recent_cancellations_lock:
        return str(job_id) in _cancel_requested


def _never_resend(job_id) -> None:
    """The result of a cancelled job stays here: without this mark the re-send queue
    (sync.py) would post what the completion handler just skipped."""
    try:
        mark_job_synced(str(job_id))
    except Exception as e:
        diag.warning("[Comcon-Monitor] Could not close cancelled job %s locally: %s", job_id, e)


def _close_cancelled(job_id, files: list) -> None:
    """End a job whose cancel this node received. Its result is not sent: the server
    closed the job already. The files it had finished stay where they are; the server
    is told their names later, because the user may have deleted the job's media."""
    diag.info("[Comcon] Job %s was cancelled locally; skipping result POST", job_id)
    finished = [
        {"filename": f["filename"], "subfolder": f.get("subfolder") or "", "type": "output"}
        for f in files if (f.get("type") or "output") == "output"
    ]
    if finished:
        try:
            keep_stopped_files(str(job_id), finished)
            return
        except Exception as e:
            diag.warning("[Comcon-Monitor] Could not hold the files of cancelled job %s: %s", job_id, e)
    _never_resend(job_id)


def _abandon_before_render(job_id, server_url, worker_token) -> None:
    """A cancelled job that never reached ComfyUI: record it locally and move on.

    No /prompt POST, no /interrupt (nothing of ours is executing), no result
    POST (the backend already holds the terminal 'cancelled' state)."""
    diag.info("[Comcon] Job %s was cancelled before it reached ComfyUI; not queuing it", job_id)
    try:
        update_local_job(str(job_id), status="cancelled", result_status="cancelled",
                         completed_at=_now())
    except Exception as e:
        diag.debug("[Comcon] Failed to persist pre-render cancel for job %s: %s", job_id, e)
    render_start.pop_render_start_delay(str(job_id))
    _chain_next_job(server_url, worker_token, job_id)


def _fail_before_render(job_id, server_url, worker_token, error: str, code: str) -> None:
    """A job that failed before ComfyUI got it: store it, report it, move on."""
    diag.warning("[Comcon] Job %s failed before its render: %s", job_id, error)
    try:
        record_error(error)
    except Exception as e:
        diag.debug("[Comcon] Failed to record error metric for job %s: %s", job_id, e)
    try:
        update_local_job(str(job_id), status="failed", result_status="failed",
                         error_message=error, completed_at=_now())
    except Exception as e:
        diag.warning("[Comcon] Failed to persist local failure for job %s: %s", job_id, e)
    poll_post_result(server_url, worker_token, job_id, status="failed",
                     result_json=json.dumps({"error": error, "error_code": code}))
    _chain_next_job(server_url, worker_token, job_id)


def _is_cancelled(job_id: str) -> bool:
    """True if this specific job_id was cancelled within the TTL window."""
    now = time.time()
    with _recent_cancellations_lock:
        ts = _recent_cancellations.get(job_id)
        if ts is None:
            return False
        if now - ts > _RECENT_CANCEL_TTL:
            _recent_cancellations.pop(job_id, None)
            return False
        return True


def _has_recent_cancellation(window: float) -> bool:
    """True if ANY cancellation landed within ``window`` seconds."""
    now = time.time()
    with _recent_cancellations_lock:
        for k, t in list(_recent_cancellations.items()):
            if now - t > _RECENT_CANCEL_TTL:
                _recent_cancellations.pop(k, None)
        return any(now - t <= window for t in _recent_cancellations.values())


def _schedule_chain_resume(delay: float, fn) -> None:
    """Run ``fn`` once after ``delay`` seconds (a daemon timer). A test seam."""
    t = threading.Timer(delay, fn)
    t.daemon = True
    t.name = "comcon-chain-resume"
    t.start()


def _resume_chain_after_cancel(
    server_url: str, worker_token: str, finished_job_id: Optional[str], key: str,
) -> None:
    """Schedule ONE re-ask of the backend per
    suppressed batch, once its cancel has been quiet for the settle time."""
    with _recent_cancellations_lock:
        if key in _chain_resume_pending:
            return
        _chain_resume_pending.add(key)

    def _again() -> None:
        with _recent_cancellations_lock:
            _chain_resume_pending.discard(key)
        _chain_next_job(server_url, worker_token, finished_job_id)

    diag.debug(
        "[Comcon] _chain_next_job: asking for the next job again in %.0f s "
        "(the backend says what the cancel left)", _CHAIN_RESUME_AFTER_CANCEL_S,
    )
    _schedule_chain_resume(_CHAIN_RESUME_AFTER_CANCEL_S, _again)


def apply_node_overrides(workflow_data: dict, overrides: dict) -> dict:
    """
    Apply node_overrides to an API-format workflow dict (mutates a copy).

    ``overrides`` is a dict keyed by node_id with values that are dicts
    of {widget_name: new_value}.
    Unknown node_ids are logged at WARNING with the offending id list
    (post-translation an unmatched key is a bug, never routine); unknown
    widget names within a matched node stay a debug-level skip.
    Returns a shallow copy of ``workflow_data`` with modified nodes.
    """
    if not overrides:
        return workflow_data

    result = dict(workflow_data)
    unmatched = []
    for node_id, widget_overrides in overrides.items():
        if not isinstance(widget_overrides, dict):
            continue
        node_str = str(node_id)
        if node_str not in result:
            unmatched.append(node_str)
            continue
        node = dict(result[node_str])
        inputs = dict(node.get("inputs") or {})
        for widget_name, new_value in widget_overrides.items():
            if widget_name in inputs:
                inputs[widget_name] = new_value
                diag.debug(
                    "[Comcon] Override node %s widget %s = %r", node_id, widget_name, new_value
                )
            else:
                diag.debug(
                    "[Comcon] Override: widget %s not in node %s inputs, skipping",
                    widget_name, node_id,
                )
        node["inputs"] = inputs
        result[node_str] = node

    if unmatched:
        diag.warning(
            "[Comcon] apply_node_overrides: %d override key(s) matched no node "
            "and were skipped (post-translation this is a bug): %s",
            len(unmatched), ", ".join(unmatched),
        )

    return result


# A short monitor ceiling would false-fail a render that legitimately runs
# longer (large batches, slow GPUs, 4K upscales): when the monitor times out,
# execute_job finds no output yet and posts `completed` with empty output_paths,
# which the backend's zero-output guard fails while ComfyUI is still rendering.
# The backend JOB_TIMEOUT_SECONDS (24h) is irrelevant if the node gives up first.
#
# COMCON_MONITOR_TIMEOUT_SECONDS is read at import time and used as the
# default (7200s = 2h); users can set the env var to override. Negative or
# unparsable values fall back to 7200s.
def _monitor_default_timeout_seconds() -> float:
    try:
        raw = os.environ.get("COMCON_MONITOR_TIMEOUT_SECONDS", "").strip()
        if not raw:
            return 7200.0
        v = float(raw)
        if v <= 0:
            return 7200.0
        return v
    except Exception:
        return 7200.0


_MONITOR_DEFAULT_TIMEOUT_SECONDS: float = _monitor_default_timeout_seconds()
# How often the monitor wakes to poll /history while the WS is silent (a
# module constant so the in-loop history path is testable without a 5 s wait).
_MONITOR_POLL_INTERVAL_SECONDS: float = 5
# A render is not late while ComfyUI still holds it: past the limit above the monitor goes on as long as /queue
# lists the job (asked every _ALIVE_EVERY, silence forgiven for _HELD_GRACE), up to _MAX. The same ask tells the
# server the job is alive: it fails a job it hears nothing of for 5 to 30 minutes.
_MONITOR_ALIVE_EVERY_SECONDS: float = 120
_MONITOR_HELD_GRACE_SECONDS: float = 1800
_MONITOR_MAX_SECONDS: float = 86400


def monitor_comfyui_ws(
    prompt_id: str,
    job_id: str,
    server_url: str,
    worker_token: str,
    timeout_seconds: Optional[float] = None,
    _exec_start_time: Optional[float] = None,
    _job_meta: Optional[dict] = None,
) -> None:
    """
    Listen to ComfyUI's WebSocket for execution events for the given prompt_id.
    Reports progress and completion to the cloud via poll HTTP endpoints.
    """
    # Resolve the default timeout when the caller passed None.
    if timeout_seconds is None or timeout_seconds <= 0:
        timeout_seconds = _MONITOR_DEFAULT_TIMEOUT_SECONDS
    port = get_comfyui_port()
    ws_url = f"ws://127.0.0.1:{port}/ws?clientId=comcon-monitor-{job_id[:8]}"

    output_filenames: list[str] = []
    # Parallel to output_filenames by index: the subfolder+type ComfyUI's /view
    # endpoint needs to resolve outputs written into a subfolder or the temp dir.
    # output_filenames stays bare-filename-only (a backend contract).
    output_files: list[dict] = []
    loaded_files: list[str] = []  # names a node only opened (Load Video): never a result
    finished = threading.Event()
    # Set by ComfyUI's execution_interrupted for this prompt.
    interrupted = threading.Event()
    error_msg: list[str] = []
    # Structured fields from ComfyUI's execution_error message (node_id/node_type/
    # traceback). Kept RAW here -- the backend error_signature module is the sole
    # scrubber (SSOT). Forwarded as siblings of `error`; populated only with keys
    # ComfyUI actually put on the message.
    error_detail: dict = {}
    saw_queue_nonzero = [False]

    # ETA computation state.
    # ComfyUI emits a "progress" message after every sampling step. We measure
    # the wall-time between consecutive progress messages to derive an EWMA of
    # seconds-per-step, then estimate eta = (max - value) * avg_step_seconds.
    # Tracked per-call (closure) so concurrent monitor threads don't share state.
    _eta_state: dict = {
        "last_value": None,        # last seen step index
        "last_value_time": None,   # wall-time when last_value was seen
        "avg_step_seconds": None,  # EWMA seconds per step
    }
    _ETA_EWMA_ALPHA = 0.4  # weight of the most recent sample

    # Node position is derived HERE from the executing events this monitor
    # already receives + the API prompt the node queued, and sent on the same
    # step POST (the one progress master).
    from .node_position import NodePositionTracker
    _node_pos = NodePositionTracker((_job_meta or {}).get("workflow"))

    def _post_node_position() -> None:
        _fields = _node_pos.fields()
        if _fields:
            poll_post_result(
                server_url, worker_token, job_id,
                status="running",
                result_json=json.dumps(_fields),
            )

    def on_message(ws_obj, message):
        try:
            if isinstance(message, bytes):
                # RUN-LATENCY G: a sampler preview frame of THIS job (ComfyUI
                # sends previews only to the prompt's client id, this socket).
                preview_frames.put(str(job_id), message)
                return
            msg = json.loads(message)
        except Exception as e:
            diag.warning("[Comcon-Monitor] Failed to parse WS message for job %s: %s", job_id, e)
            return

        mtype = msg.get("type", "")
        mdata = msg.get("data", {})
        mpid = mdata.get("prompt_id", "")

        if mpid and mpid != prompt_id:
            return

        if mtype == "status":
            status_data = mdata.get("status", {})
            exec_info = status_data.get("exec_info", {})
            queue_remaining = exec_info.get("queue_remaining")
            if queue_remaining is not None:
                if queue_remaining > 0:
                    saw_queue_nonzero[0] = True
                elif queue_remaining == 0 and saw_queue_nonzero[0]:
                    diag.info("[Comcon-Monitor] Job %s: queue_remaining=0, execution complete", job_id)
                    finished.set()

        elif mtype == "execution_start":
            saw_queue_nonzero[0] = True
            diag.info("[Comcon-Monitor] Job %s started (prompt %s)", job_id, prompt_id)

        elif mtype == "progress":
            saw_queue_nonzero[0] = True
            value = mdata.get("value", 0)
            maximum = mdata.get("max", 1)
            diag.debug("[Comcon-Monitor] Job %s progress: %d/%d", job_id, value, maximum)
            # Compute eta_seconds from rolling step time.
            now = time.time()
            eta_seconds: Optional[float] = None
            try:
                last_v = _eta_state["last_value"]
                last_t = _eta_state["last_value_time"]
                if last_v is not None and last_t is not None and value > last_v:
                    delta_steps = value - last_v
                    delta_secs = max(now - last_t, 1e-6)
                    sample = delta_secs / delta_steps  # seconds per step
                    prev_avg = _eta_state["avg_step_seconds"]
                    if prev_avg is None:
                        _eta_state["avg_step_seconds"] = sample
                    else:
                        _eta_state["avg_step_seconds"] = (
                            _ETA_EWMA_ALPHA * sample + (1 - _ETA_EWMA_ALPHA) * prev_avg
                        )
                _eta_state["last_value"] = value
                _eta_state["last_value_time"] = now
                avg = _eta_state["avg_step_seconds"]
                if avg is not None and maximum > value:
                    eta_seconds = (maximum - value) * avg
            except Exception as exc:
                diag.debug("[Comcon-Monitor] Job %s: ETA calc failed: %s", job_id, exc)
            # A node-bearing progress event can name a node whose executing
            # event we missed; record it so the step frame names the right node.
            if mdata.get("node") is not None:
                _node_pos.on_executing(mdata.get("node"))
            payload: dict = {"progress": value, "max": maximum, **_node_pos.fields()}
            if eta_seconds is not None:
                payload["eta_seconds"] = round(eta_seconds, 2)
            poll_post_result(
                server_url, worker_token, job_id,
                status="running",
                result_json=json.dumps(payload),
            )

        elif mtype == "progress_state":
            saw_queue_nonzero[0] = True
            nodes = mdata.get("nodes", {})
            all_finished = all(
                n.get("state") == "finished" for n in nodes.values()
            ) if nodes else False
            if all_finished and len(nodes) > 1:
                diag.debug("[Comcon-Monitor] Job %s: all %d nodes finished", job_id, len(nodes))

        elif mtype == "executed":
            # 2.3.93: data.node names the node that wrote these files.
            for desc in _output_files_from_node(mdata.get("node"), mdata.get("output", {}), loaded_files):
                output_filenames.append(desc["filename"])
                output_files.append(desc)
                diag.debug(
                    "[Comcon-Monitor] Job %s: captured output %s (type=%s node=%s)",
                    job_id, desc["filename"], desc["type"], desc.get("node_id", "?"),
                )

        elif mtype in ("execution_error",):
            err = mdata.get("exception_message") or "Unknown ComfyUI execution error"
            # exception_message may embed user text (a prompt) --
            # the log carries only the exception class + node id/type.
            diag.warning("[Comcon-Monitor] Job %s error: %s", job_id,
                         error_codes.execution_error_log_fields(mdata))
            error_msg.append(err)
            error_detail["error_code"] = error_codes.execution_error_code(mdata)
            # Forward the structured fields ComfyUI puts on the execution_error
            # message (node_id / node_type / traceback). Only capture keys that
            # are actually present -- omit the rest. RAW, unscrubbed: the backend
            # error_signature module owns normalization (SSOT).
            for _k in ("node_id", "node_type", "traceback"):
                if _k in mdata and mdata[_k] is not None:
                    error_detail[_k] = mdata[_k]
            finished.set()

        elif mtype == "executing":
            node = mdata.get("node")
            if node is not None and (not mpid or mpid == prompt_id):
                if _node_pos.on_executing(node):
                    # The ETA EWMA belongs to the
                    # node that just ended; the next sampler starts fresh.
                    _eta_state["last_value"] = None
                    _eta_state["last_value_time"] = None
                    _eta_state["avg_step_seconds"] = None
                    _post_node_position()
            if node is None and (not mpid or mpid == prompt_id):
                diag.info("[Comcon-Monitor] Job %s execution finished (prompt %s)", job_id, prompt_id)
                finished.set()

        elif mtype == "execution_interrupted":
            # An interrupted prompt (a cancel while it renders) ends here: no
            # outputs will come, so the monitor ends at once and skips the
            # /history fallback retries (4 s of sleep that kept the worker idle).
            # Another prompt's interrupt never gets here (the prompt filter above).
            diag.info("[Comcon-Monitor] Job %s interrupted (prompt %s)", job_id, prompt_id)
            interrupted.set()
            finished.set()

        elif mtype == "execution_success":
            # `execution_cached` must not be treated as a
            # completion signal. It is NOT a completion event, ComfyUI
            # emits `execution_cached` at the START of execution to announce
            # which nodes are served from cache. Treating it as completion
            # called finished.set() ~1s into the run, so the monitor exited
            # before the `executed` event (which carries the output image
            # filenames) was ever received — leaving output_filenames empty.
            # Only `execution_success` is a genuine completion signal.
            diag.info("[Comcon-Monitor] Job %s completed (prompt %s)", job_id, prompt_id)
            finished.set()

    def on_error(ws_obj, err):
        diag.warning("[Comcon-Monitor] WS error for job %s: %s", job_id, err)

    # a closed line is not the end of a render; ComfyUI is then asked what became of it
    line_lost = threading.Event()

    def on_close(ws_obj, *_):
        line_lost.set()

    def _comfy_holds() -> bool:
        """This prompt is running or waiting in ComfyUI's queue."""
        with urllib.request.urlopen(comfy_url("/queue", port), timeout=5) as qr:
            queue = json.loads(qr.read().decode("utf-8"))
        held = [*queue.get("queue_running", []), *queue.get("queue_pending", [])]
        return any(len(item) > 1 and item[1] == prompt_id for item in held)

    def _ask_after_lost_line(entry: Optional[dict]) -> bool:
        """``entry``: this prompt's /history row, not completed, or None. True = it is over without a result."""
        if entry is None:
            absent.append(not _comfy_holds())
            if absent[-2:] != [True, True]:  # twice: it can leave the queue a moment before it is in history
                return False
            if not output_filenames:  # a picture already captured is still sent
                error_msg.append("ComfyUI no longer knows this job, so its result is lost. Run it again.")
            return True
        for kind, data in (entry.get("status") or {}).get("messages") or []:
            if kind == "execution_interrupted":
                interrupted.set()
                return True
            if kind == "execution_error":
                on_message(None, json.dumps({"type": kind, "data": data}))
                return True
        if (entry.get("status") or {}).get("status_str") != "error":
            return False
        error_msg.append("ComfyUI could not finish this job.")
        return True

    absent: list = []

    def _ask_history() -> dict:
        with urllib.request.urlopen(comfy_url(f"/history/{prompt_id}", port), timeout=10) as hr:
            return json.loads(hr.read().decode("utf-8"))

    try:
        import websocket as _wsc_mon
        ws = _wsc_mon.WebSocketApp(
            ws_url,
            on_message=on_message,
            on_error=on_error,
            on_close=on_close,
        )
        t = threading.Thread(target=ws.run_forever, daemon=True)
        t.start()

        poll_interval = _MONITOR_POLL_INTERVAL_SECONDS
        elapsed = 0
        held_at: Optional[float] = None
        next_alive = _MONITOR_ALIVE_EVERY_SECONDS
        while not finished.is_set() and elapsed < _MONITOR_MAX_SECONDS and (
                elapsed < timeout_seconds
                or (held_at is not None and elapsed - held_at <= _MONITOR_HELD_GRACE_SECONDS)):
            if not t.is_alive():
                line_lost.set()
            finished.wait(timeout=poll_interval)
            elapsed += poll_interval
            if finished.is_set():
                break
            if elapsed >= next_alive:
                next_alive = elapsed + _MONITOR_ALIVE_EVERY_SECONDS
                try:
                    if _comfy_holds():
                        held_at = elapsed
                        poll_post_result(server_url, worker_token, job_id, status="running",
                                         result_json=json.dumps({"alive": True}))
                except Exception as e:
                    diag.debug("[Comcon-Monitor] Queue ask failed for job %s: %s", job_id, e)
            # Fallback: poll ComfyUI history
            try:
                hist_url = comfy_url(f"/history/{prompt_id}", port)
                with urllib.request.urlopen(hist_url, timeout=5) as hr:
                    hist = json.loads(hr.read().decode("utf-8"))
                    if line_lost.is_set() and not (hist.get(prompt_id) or {}).get("status", {}).get("completed"):
                        if _ask_after_lost_line(hist.get(prompt_id)):
                            finished.set()
                            break
                    if prompt_id in hist:
                        entry = hist[prompt_id]
                        status_info = entry.get("status", {})
                        if status_info.get("completed"):
                            # Extract filenames from outputs
                            _hist_files = _output_files_from_history(entry.get("outputs", {}), loaded_files)
                            _hist_filenames = [f["filename"] for f in _hist_files]
                            if _hist_filenames:
                                # NODE-2376: the WS "executed" event may already
                                # have captured these (both can land in one tick).
                                _merge_new_outputs(output_filenames, output_files,
                                                   _hist_filenames, _hist_files)
                                diag.info(
                                    "[Comcon-Monitor] Job %s detected complete via history poll (%d files)",
                                    job_id, len(_hist_filenames),
                                )
                            else:
                                diag.info("[Comcon-Monitor] Job %s detected complete via history poll (outputs pending)", job_id)
                            finished.set()
                            break
            except Exception as e:
                diag.debug("[Comcon-Monitor] History poll failed for job %s: %s", job_id, e)

        if line_lost.is_set() and not finished.is_set() and not output_filenames and not error_msg:
            error_msg.append("The connection to ComfyUI was lost and this job's result never came back. Run it again.")

        if not finished.is_set() and not line_lost.is_set() and not error_msg:
            # the wait ran out: without a finished row this job did not complete, whatever it saved on the way
            try:
                row = _ask_history().get(prompt_id) or {}
            except Exception as e:
                diag.debug("[Comcon-Monitor] Last history ask failed for job %s: %s", job_id, e)
                row = {}
            if not row.get("status", {}).get("completed"):
                error_msg.append("Comcon stopped waiting for this job. If ComfyUI finishes it, "
                                 "the file is on your computer.")

        try:
            ws.close()
        except Exception as e:
            diag.debug("[Comcon-Monitor] WS close failed for job %s: %s", job_id, e)
    except ImportError:
        diag.debug("[Comcon-Monitor] websocket-client not available, skipping WS monitor")
        poll_history_for_completion(prompt_id, job_id, server_url, worker_token, _job_meta=_job_meta)
        _chain_next_job(server_url, worker_token, job_id)
        return

    # Final history poll: if WS didn't capture any filenames, check ComfyUI history
    # as the authoritative source. This handles cases where the WS `executed` event
    # was missed or had an unexpected format.
    # Retry up to 3 times with 2s delay — ComfyUI may set `completed: true` in
    # the status before the outputs dict is fully populated (race condition).
    if not output_filenames and not error_msg and not interrupted.is_set():
        for _hist_retry in range(3):
            if _hist_retry > 0:
                time.sleep(2)
            try:
                hist = _ask_history()
                if prompt_id in hist:
                    entry = hist[prompt_id]
                    for desc in _output_files_from_history(entry.get("outputs", {}), loaded_files):
                        output_filenames.append(desc["filename"])
                        output_files.append(desc)
                    if output_filenames:
                        diag.info(
                            "[Comcon-Monitor] Job %s: recovered %d filenames from history fallback (attempt %d)",
                            job_id, len(output_filenames), _hist_retry + 1,
                        )
                        break
                    else:
                        diag.debug(
                            "[Comcon-Monitor] Job %s: history poll attempt %d found no outputs yet",
                            job_id, _hist_retry + 1,
                        )
            except Exception as exc:
                diag.debug("[Comcon-Monitor] Final history poll failed: %s", exc)

    # Track execution duration and VRAM for telemetry
    try:
        update_peak_vram()
    except Exception as e:
        diag.debug("[Comcon-Monitor] VRAM update failed for job %s: %s", job_id, e)
    if _exec_start_time is not None:
        try:
            record_generation_time(time.time() - _exec_start_time)
        except Exception as e:
            diag.debug("[Comcon-Monitor] Failed to record generation time for job %s: %s", job_id, e)

    # A stop pressed in ComfyUI itself (not a Comcon cancel) interrupts the
    # prompt with no outputs: that job did not complete, it was stopped.
    stopped_in_comfyui = interrupted.is_set() and not output_filenames and not error_msg
    if stopped_in_comfyui:
        error_msg.append("Stopped in ComfyUI")
    if not error_msg and result_files.drop_deleted(output_filenames, output_files):
        error_msg.append(result_files.FILE_DELETED)
        result_files.forget_cached_results(port)
    if output_filenames and not error_msg:
        # Count the images this run made (gated on the telemetry state inside).
        try:
            from ..core import telemetry as _telemetry  # lazy: hosts that stub core load without it
            _telemetry.increment_generation(len(output_filenames))
        except Exception as e:
            diag.debug("[Comcon-Monitor] generation count failed for job %s: %s", job_id, e)

    _facts, _facts_col = _facts_of_finished_job(
        _job_meta, output_files, only_loaded=bool(loaded_files) and not output_filenames and not error_msg)

    # Persist result locally before attempting to send to backend
    if error_msg:
        try:
            update_local_job(
                str(job_id),
                status="failed",
                result_status="failed",
                error_message=error_msg[0],
                completed_at=_now(),
                **_facts_col,
            )
        except Exception as e:
            diag.warning("[Comcon-Monitor] Failed to persist local failure for job %s: %s", job_id, e)
        if not stopped_in_comfyui:  # a stop is not an error
            try:
                record_error(error_msg[0])
            except Exception as e:
                diag.debug("[Comcon-Monitor] Failed to record error metric for job %s: %s", job_id, e)
        if _cancel_was_requested(str(job_id)):
            _close_cancelled(job_id, output_files)
        else:
            poll_post_result(
                server_url, worker_token, job_id,
                status="failed",
                # `error` stays a plain string (exception_message); node_id/
                # node_type/traceback ride along as siblings when present.
                result_json=json.dumps({"error": error_msg[0], **error_detail, **_facts}),
            )
    else:
        # Extract KSampler params from workflow (before embedding — needed for both)
        _ksamplers: list = []
        if _job_meta:
            _workflow_dict = _job_meta.get("workflow") or {}
            if _workflow_dict:
                try:
                    _ksamplers = _extract_ksamplers(_workflow_dict)
                except Exception as _ks_exc:
                    diag.debug("[Comcon-Monitor] KSampler extraction failed for job %s: %s", job_id, _ks_exc)

        # Embed Comcon metadata into PNG outputs before reporting result — always
        if _job_meta and output_filenames:
            # One entry per output FILE (its subfolder included), not per bare name.
            _embed_metadata_in_outputs(output_files or output_filenames, job_id, _job_meta)

        try:
            update_local_job(
                str(job_id),
                status="completed",
                result_status="completed",
                output_paths=json.dumps(output_filenames),
                output_files=json.dumps(output_files) if output_files else None,
                completed_at=_now(),
                **_facts_col,
            )
        except Exception as e:
            diag.warning("[Comcon-Monitor] Failed to persist local completion for job %s: %s", job_id, e)
        if _cancel_was_requested(str(job_id)):
            _close_cancelled(job_id, output_files)
        else:
            poll_post_result(
                server_url, worker_token, job_id,
                status="completed",
                result_json=json.dumps({
                    "output_paths": output_filenames,
                    "output_files": output_files,
                    "ksamplers": _ksamplers,
                    **_facts,
                }),
            )

            # The worker does not upload a server thumbnail: the browser captures
            # every thumbnail from the completed job on the client.

    # RUN-LATENCY G: the job is over; its preview frame is no longer served.
    preview_frames.drop(str(job_id))

    # Claim next pending job immediately after this job completes or fails.
    # Backend sends no new JOB_AVAILABLE after completion when WS is live.
    _chain_next_job(server_url, worker_token, job_id)


def _facts_of_finished_job(
    job_meta: Optional[dict], output_files: list, only_loaded: bool = False,
) -> "tuple[dict, dict]":
    """What the preparation measured, the results ComfyUI refused, and the clip this
    render made (its length only for a job whose length followed its sound: the
    server compares the two), and whether the run only opened a file and made none
    (the server then says that instead of "zero images"). Returned twice:
    for the result POST, and as the local row's column, so a result that is sent
    again after an outage still has them. Both empty for an ordinary job."""
    facts = dict((job_meta or {}).get("result_facts") or {})
    if only_loaded:
        facts["only_loaded"] = True
    if not facts:
        return {}, {}
    from . import media_prep  # lazy, like every module only a prepared job needs
    if output_files and "length_used" in facts:
        facts["clip_s"] = media_prep.clip_seconds(output_files)
    facts = media_prep.result_facts(facts)
    return facts, {"result_facts": json.dumps(facts)}


def poll_history_for_completion(
    prompt_id: str,
    job_id: str,
    server_url: str,
    worker_token: str,
    max_wait: int = 300,
    _job_meta: Optional[dict] = None,
) -> None:
    """Fallback: poll ComfyUI /history/{prompt_id} until execution appears."""
    port = get_comfyui_port()
    for _ in range(max_wait // 3):
        try:
            url = comfy_url(f"/history/{prompt_id}", port)
            with urllib.request.urlopen(url, timeout=5) as r:
                hist = json.loads(r.read().decode("utf-8"))
                if prompt_id in hist:
                    entry = hist[prompt_id]
                    loaded_files: list[str] = []
                    files_meta = _output_files_from_history(entry.get("outputs", {}), loaded_files)
                    filenames = [f["filename"] for f in files_meta]
                    status = entry.get("status", {})
                    if status.get("completed"):
                        if result_files.drop_deleted(filenames, files_meta):
                            result_files.forget_cached_results(port)
                            _report_failed(server_url, worker_token, job_id, result_files.FILE_DELETED)
                            return
                        _facts, _facts_col = _facts_of_finished_job(
                            _job_meta, files_meta, only_loaded=bool(loaded_files) and not files_meta)
                        # Persist result locally before sending
                        try:
                            update_local_job(
                                str(job_id),
                                status="completed",
                                result_status="completed",
                                output_paths=json.dumps(filenames),
                                output_files=json.dumps(files_meta) if files_meta else None,
                                completed_at=_now(),
                                **_facts_col,
                            )
                        except Exception as e:
                            diag.warning("[Comcon-Monitor] Failed to persist local completion for job %s: %s", job_id, e)
                        if _cancel_was_requested(str(job_id)):
                            _close_cancelled(job_id, files_meta)
                            return
                        poll_post_result(
                            server_url, worker_token, job_id,
                            status="completed",
                            result_json=json.dumps({"output_paths": filenames, "output_files": files_meta, **_facts}),
                        )
                        return
        except Exception as exc:
            diag.debug("[Comcon-Monitor] History poll error: %s", exc)
        time.sleep(3)
    diag.warning("[Comcon-Monitor] Timed out waiting for prompt %s", prompt_id)


def _report_failed(server_url: str, worker_token: str, job_id: str, reason: str) -> None:
    try:
        update_local_job(str(job_id), status="failed", result_status="failed",
                         error_message=reason, completed_at=_now())
    except Exception as e:
        diag.warning("[Comcon-Monitor] Failed to persist local failure for job %s: %s", job_id, e)
    if _cancel_was_requested(str(job_id)):
        _close_cancelled(job_id, [])
    else:
        poll_post_result(server_url, worker_token, job_id, status="failed",
                         result_json=json.dumps({"error": reason}))


def _chain_next_job(
    server_url: str, worker_token: str, finished_job_id: Optional[str] = None,
) -> None:
    """Claim the next pending job immediately after the current job completes or fails.

    When WebSocket is live, the backend sends no new JOB_AVAILABLE
    after completion. Without this call, all pending jobs after the first sit at
    "pending" indefinitely.

    Guards — only claims when:
    - state.connected is True (WS live; if disconnected, poll_loop handles dispatch)
    - connection_state != DISABLED (node has valid config and is allowed to run)
    - no cancellation for THE FINISHED JOB'S BATCH in the last
      _CHAIN_RESUME_AFTER_CANCEL_S seconds (the settle time).

    ``finished_job_id`` is the job that just completed/failed; it names the batch
    to scope against. When it is absent, or the node never learned that job's
    batch (a legacy job, or an older backend that sends no batch_id), the guard
    falls back to the ORIGINAL coarse "any cancellation" test -- conservative by
    construction, never weaker than the pre-fix behaviour.

    A suppressed chain is not dropped. One re-ask
    is scheduled for when the cancel has been quiet for
    _CHAIN_RESUME_AFTER_CANCEL_S. The backend holds no pending row of a
    Stopped batch, so a Stop still stops.
    """
    # Every chain judges a cancel over the same settle time as the re-ask. A job
    # that finishes once the cancel has been quiet that long asks at once: with
    # the 30 s TTL here, each later finish of the cancelled run (its next rows)
    # also waited a 3 s re-ask (2.3.97 judged only the re-ask by the settle).
    _window = _CHAIN_RESUME_AFTER_CANCEL_S
    if not state.connected:
        diag.debug("[Comcon] _chain_next_job: WS disconnected -- poll_loop handles dispatch")
        return
    if state.connection_state == ConnectionState.DISABLED:
        diag.debug("[Comcon] _chain_next_job: node DISABLED -- skipping chain")
        return
    # An un-attributable cancellation suppresses everything, whatever batch this
    # job is in: we cannot prove it was not this one. Checked FIRST so the
    # fail-safe cannot be skipped by a job that happens to know its batch.
    if _has_unscopable_cancellation(_window):
        diag.info(
            "[Comcon] _chain_next_job: a cancellation with no batch was observed -- "
            "not chaining now (cannot prove it was a different batch)"
        )
        _resume_chain_after_cancel(server_url, worker_token, finished_job_id, "")
        return
    _batch = _batch_of(finished_job_id)
    if _batch is None:
        # Unknown batch -> the pre-fix coarse guard, unchanged.
        if _has_recent_cancellation(_window):
            diag.info(
                "[Comcon] _chain_next_job: recent cancellation observed and this "
                "job's batch is unknown -- not chaining now (conservative fallback)"
            )
            _resume_chain_after_cancel(server_url, worker_token, finished_job_id, "")
            return
    elif _batch_was_cancelled(_batch, _window):
        diag.info(
            "[Comcon] _chain_next_job: batch %s was cancelled -- not chaining now "
            "(user wanted THIS batch stopped; asking again shortly)", _batch,
        )
        _resume_chain_after_cancel(server_url, worker_token, finished_job_id, str(_batch))
        return
    try:
        next_job = poll_fetch_job(server_url, worker_token)
    except Exception as exc:
        diag.warning("[Comcon] _chain_next_job: poll_fetch_job raised: %s", exc)
        return
    if next_job:
        next_job_id = next_job.get("job_id") or next_job.get("id", "")
        diag.info("[Comcon] Job chain: claiming %s after previous job completion", next_job_id)
        t = threading.Thread(
            target=execute_job,
            args=(next_job, server_url, worker_token),
            daemon=True,
            name="comcon-job-chain",
        )
        t.start()
    else:
        diag.debug("[Comcon] _chain_next_job: no pending jobs -- worker idle")


def _output_files_from_node(node_id, node_output, loaded: Optional[list] = None) -> list[dict]:
    """The output file descriptors ONE ComfyUI node reported (2.3.93).

    ``node_output`` is that node's ui output dict (a WS ``executed`` event's
    ``data.output`` or one ``/history`` ``outputs[node_id]`` value). Each file
    becomes ``{filename, subfolder, type, node_id}``; ``node_id`` is the
    ComfyUI node id string (the history key / ``executed`` ``data.node``), so
    the backend can tell two Save nodes, or a Save and a Preview, apart when a
    chain picks an image. Unknown id (None) -> the field is left out, never
    guessed. The ONE descriptor builder: every collection path calls it.
    A file of type ``input`` is one the node only loaded (Load Video shows its
    clip this way), not something this run made: left out, its name added to
    ``loaded`` when the caller asks.
    """
    files: list[dict] = []
    if not isinstance(node_output, dict):
        return files
    for val in node_output.values():
        if not isinstance(val, list):
            continue
        for item in val:
            if not isinstance(item, dict) or not item.get("filename"):
                continue
            if item.get("type") == "input":
                if loaded is not None:
                    loaded.append(item["filename"])
            else:
                desc = {
                    "filename": item["filename"],
                    "subfolder": item.get("subfolder", ""),
                    "type": item.get("type", "output"),
                }
                if node_id is not None:
                    desc["node_id"] = str(node_id)
                files.append(desc)
    return files


def _output_files_from_history(outputs, loaded: Optional[list] = None) -> list[dict]:
    """Every node's files from a ``/history`` entry's ``outputs`` dict, in its order."""
    files: list[dict] = []
    if isinstance(outputs, dict):
        for nid, nout in outputs.items():
            files.extend(_output_files_from_node(nid, nout, loaded))
    return files


def _merge_new_outputs(names: list, files: list, new_names: list, new_files: list) -> None:
    """NODE-2376: add the outputs a history poll found that were not already
    captured (parallel lists, bare filename + its /view metadata). A WS
    ``executed`` event and the history fallback can both see the same file;
    adding it twice listed it twice and embedded the metadata twice.

    A file is the same file only when its
    (filename, subfolder, type) match -- the key ComfyUI's /view and the backend
    use. Two Save nodes may write the same bare name into different subfolders;
    keyed by name alone the second was dropped and never reported."""
    seen = {_output_key(m) for m in files}
    for name, meta in zip(new_names, new_files):
        key = _output_key(meta)
        if key not in seen:
            seen.add(key)
            names.append(name)
            files.append(meta)


def _output_key(meta) -> tuple:
    """(filename, subfolder, type): one output file's identity."""
    m = meta if isinstance(meta, dict) else {}
    return (m.get("filename") or "", m.get("subfolder") or "", m.get("type") or "output")


# NODE-2376: ONE in-flight set per process. The backend re-delivers a job it
# thinks this computer lost (crash recovery after a reconnect, by design); a
# second start of a job that is still running here would render it twice into
# the same output file. A job id is in flight from execute_job until its monitor
# ends (or execute_job returns without handing off to one).
_inflight_lock = threading.Lock()
_inflight_jobs: set = set()


def _claim_inflight(job_id: str) -> bool:
    with _inflight_lock:
        if job_id in _inflight_jobs:
            return False
        _inflight_jobs.add(job_id)
        return True


def _release_inflight(job_id: str) -> None:
    with _inflight_lock:
        _inflight_jobs.discard(job_id)


def _reset_inflight_for_tests() -> None:
    with _inflight_lock:
        _inflight_jobs.clear()


def _monitored_job_thread(
    prompt_id: str,
    job_id: str,
    server_url: str,
    worker_token: str,
    _exec_start_time: Optional[float] = None,
    _job_meta: Optional[dict] = None,
) -> None:
    """Wrapper around monitor_comfyui_ws that enforces the concurrent-monitor semaphore.

    Attempts to acquire _job_monitor_semaphore within 5 seconds. If the semaphore
    is full (10 monitors already running), logs a warning and proceeds without it —
    job execution is never blocked regardless of monitor slot availability.
    """
    try:
        acquired = _job_monitor_semaphore.acquire(timeout=5)
        if not acquired:
            diag.warning(
                "[Comcon] Job monitor semaphore full (10 concurrent monitors). "
                "Job %s will run without dedicated monitoring.", job_id
            )
            monitor_comfyui_ws(
                prompt_id, job_id, server_url, worker_token,
                _exec_start_time=_exec_start_time, _job_meta=_job_meta,
            )
            return
        try:
            monitor_comfyui_ws(
                prompt_id, job_id, server_url, worker_token,
                _exec_start_time=_exec_start_time, _job_meta=_job_meta,
            )
        finally:
            _job_monitor_semaphore.release()
    finally:
        _release_inflight(str(job_id))   # NODE-2376: the job's run is over here


# comcon-node 2.3.77: the inputs a
# bound text node's prompt is written to, in order. The node's OWN text widget (a string value)
# wins over a key whose value is a link: a StringConstantMultiline holds "string", an ACE-Step
# encoder "tags", a CLIPTextEncode "text". Mirrors backend workflow.TEXT_INPUT_KEYS + "tags".
PROMPT_INPUT_KEYS = ("text", "text_positive", "value", "prompt", "string", "tags")


def _write_prompt_input(inputs: dict, text: str) -> str:
    """Write ``text`` into the node's own text widget and return the key written.

    First the first PROMPT_INPUT_KEYS key whose value is a string (the widget the user's
    field shows); else the first key present (a linked input -- replacing the link, as the
    worker always did); else a new "text" key."""
    for key in PROMPT_INPUT_KEYS:
        if isinstance(inputs.get(key), str):
            inputs[key] = text
            return key
    for key in PROMPT_INPUT_KEYS:
        if key in inputs:
            inputs[key] = text
            return key
    inputs["text"] = text
    return "text"


def _split_prompt_for_nodes(prompt: str) -> tuple[str, str]:
    """Split a prompt on || for positive/negative text nodes.

    Returns (node1_text, node2_text).
    If no || present, node1 gets full prompt, node2 gets empty string.
    """
    parts = prompt.split("||", 1)
    node1 = parts[0].strip()
    node2 = parts[1].strip() if len(parts) > 1 else ""
    return node1, node2


def _count_execution(workflow_data, job_id) -> None:
    """Count one accepted workflow run and the node types
    it used. The counters (core.telemetry.increment_execution / track_nodes, gated on
    the effective telemetry state) lost their only caller with the /comcon/run route in
    2.3.43, so every frame since sent workflow_executions = generation_count = 0 and the
    admin's averages (generation time, complexity, weighted by those counts) stayed 0."""
    try:
        from ..core import telemetry as _telemetry  # lazy: hosts that stub core load without it
        _telemetry.increment_execution()
        if isinstance(workflow_data, dict):
            _telemetry.track_nodes(
                str(n.get("class_type")) for n in workflow_data.values()
                if isinstance(n, dict) and n.get("class_type"))
    except Exception as e:
        diag.debug("[Comcon] execution count failed for job %s: %s", job_id, e)


def execute_job(job: dict, server_url: str, worker_token: str) -> None:
    """Execute a job fetched from the server: queue to ComfyUI and monitor progress.

    NODE-2376: a job id already running in this process is not started again
    (the backend's reconnect re-delivery of a job this computer still runs)."""
    job_id = str(job.get("job_id") or job.get("id", "") or "")
    if job_id and not _claim_inflight(job_id):
        diag.info("[Comcon] Job %s is already running on this computer; not starting it twice", job_id)
        return
    handed_off = False
    try:
        handed_off = bool(_execute_job_body(job, server_url, worker_token))
    finally:
        if job_id and not handed_off:
            _release_inflight(job_id)


def _execute_job_body(job: dict, server_url: str, worker_token: str) -> bool:
    """The job run itself. True only when a monitor thread took the job over
    (it releases the in-flight claim when the job ends)."""
    job_id = job.get("job_id") or job.get("id", "")
    # Record which DISPATCH INTENT this job belongs to, straight from the claim
    # payload, BEFORE anything can fail. _chain_next_job looks this up when the
    # job finishes to scope its Stop guard to the right batch. Absent on an
    # older backend, in which case the guard stays on the coarse path.
    _note_job_batch(job_id, job.get("batch_id"))
    diag.info("[Comcon] Executing job %s", job_id)

    # Pre-flight: is ComfyUI answering? Decided LIVE by the one readiness gate,
    # never by a cached version detection (a probe taken before ComfyUI bound its
    # port would cache "unknown"). A job claimed while ComfyUI is still importing
    # custom nodes waits for it instead of failing.
    render_start.mark_claimed(str(job_id))
    try:
        # F2: no pinned port -- the gate re-derives it from the SSOT each round.
        # F1: a cancel during the wait ends it; the ledger is re-checked below.
        _ready = comfy_ready.wait_until_serving(
            comfy_ready.JOB_READY_WAIT_S,
            should_abort=lambda: _cancel_was_requested(str(job_id)),
        )
        if _cancel_was_requested(str(job_id)):
            _abandon_before_render(job_id, server_url, worker_token)
            return
        if not _ready:
            blocker_msg = (
                f"ComfyUI is not answering on 127.0.0.1:{get_comfyui_port()} "
                f"(waited {int(comfy_ready.JOB_READY_WAIT_S)}s)"
            )
            diag.warning("[Comcon] Job %s blocked: %s", job_id, blocker_msg)
            try:
                update_local_job(
                    str(job_id), status="failed", result_status="failed",
                    error_message=f"ComfyUI not available: {blocker_msg}",
                    completed_at=_now(),
                )
            except Exception as e:
                diag.warning("[Comcon] Failed to persist blocker failure for job %s: %s", job_id, e)
            poll_post_result(
                server_url, worker_token, job_id, status="failed",
                result_json=json.dumps({"error": f"ComfyUI not available: {blocker_msg}",
                                         "error_code": "comfyui_unavailable"}),
            )
            _chain_next_job(server_url, worker_token, job_id)
            return
    except Exception as exc:
        diag.debug("[Comcon] Readiness pre-flight check failed (proceeding anyway): %s", exc)

    # Persist job locally on receive — survives backend/worker restarts.
    # Shared-worker isolation: pass the originating user_id from the backend
    # job payload so the local_jobs row is scoped to the owner.
    # Older backends omit the field; user_id falls back to "" which marks
    # the row as "unknown owner" (unreachable via user-scoped read helpers).
    try:
        save_local_job(str(job_id), server_url, user_id=str(job.get("user_id") or ""))
    except Exception as exc:
        diag.debug("[Comcon] Failed to persist local job %s: %s", job_id, exc)

    _exec_start_time = time.time()

    workflow_data = job.get("workflow")
    node_overrides = job.get("node_overrides") or {}
    prompt_id = None
    _created: list = []   # input files made for this job (media_prep), removed if it cannot render

    if not workflow_data:
        wf_json = job.get("workflow_snapshot") or job.get("workflow_json", "")
        if wf_json:
            try:
                workflow_data = json.loads(wf_json)
            except Exception as exc:
                diag.warning("[Comcon] Failed to parse workflow for job %s: %s", job_id, exc)
                workflow_data = None
            # Security: the worker must NEVER normalize a workflow itself. A
            # UI-format graph ({"nodes": [...]}) arriving here means an
            # un-normalized workflow slipped past the server dispatch gate.
            # Normalizing here would redo server-side work (skipping every
            # tier/entitlement/size check the gate enforces) and produce a graph
            # ComfyUI cannot run. Fail LOUD instead of silently fabricating.
            if isinstance(workflow_data, dict) and "nodes" in workflow_data:
                bypass_msg = "unnormalized workflow reached worker (gate bypass); refusing"
                diag.warning("[Comcon] Refusing job %s: %s", job_id, bypass_msg)
                try:
                    record_error(bypass_msg)
                except Exception as e:
                    diag.debug("[Comcon] Failed to record error metric for job %s: %s", job_id, e)
                try:
                    update_local_job(
                        str(job_id),
                        status="failed",
                        result_status="failed",
                        error_message=bypass_msg,
                        completed_at=_now(),
                    )
                except Exception as e:
                    diag.warning("[Comcon] Failed to persist local failure for job %s: %s", job_id, e)
                poll_post_result(
                    server_url, worker_token, job_id,
                    status="failed",
                    result_json=json.dumps({"error": bypass_msg,
                                            "error_code": "unnormalized_workflow"}),
                )
                _chain_next_job(server_url, worker_token, job_id)
                return

    if workflow_data:
        # Track workflow complexity (node count) for telemetry
        try:
            if isinstance(workflow_data, dict):
                record_workflow_node_count(len(workflow_data))
        except Exception as e:
            diag.debug("[Comcon] Failed to record node count for job %s: %s", job_id, e)

        # Poll VRAM before execution
        try:
            update_peak_vram()
        except Exception as e:
            diag.debug("[Comcon] VRAM update failed before job %s: %s", job_id, e)

        try:
            if node_overrides:
                workflow_data = apply_node_overrides(workflow_data, node_overrides)

            prompts = job.get("prompts", [])
            selected_text_node = job.get("selected_text_node", "")
            selected_text_node_2 = job.get("selected_text_node_2")
            if prompts and selected_text_node and selected_text_node in workflow_data:
                positive, negative = _split_prompt_for_nodes(prompts[0])
                node = workflow_data[selected_text_node]
                _write_prompt_input(node.get("inputs", {}), positive)
            elif prompts and (not selected_text_node or selected_text_node not in workflow_data):
                # A caller supplied a prompt but
                # there is no bindable positive text node, so the prompt would be
                # SILENTLY dropped and the baked workflow text rendered instead
                # Defensive: the server (queue_job) refuses
                # unbound MCP jobs up front; this warning surfaces any that slip
                # through so the desync is never silent at the worker.
                diag.warning(
                    "[Comcon] job %s: prompt supplied but no positive text node "
                    "bound (selected_text_node=%r); prompt is being DROPPED and the "
                    "baked workflow prompt will render.",
                    job_id, selected_text_node,
                )

            if prompts and selected_text_node_2 and selected_text_node_2 in workflow_data:
                positive, negative = _split_prompt_for_nodes(prompts[0])
                if negative:
                    node2 = workflow_data[selected_text_node_2]
                    _write_prompt_input(node2.get("inputs", {}), negative)

            port = get_comfyui_port()
            # Use a deterministic client_id that matches the WS monitor's clientId,
            # so ComfyUI sends 'executed' events (with output filenames) to the monitor.
            comfy_client_id = f"comcon-monitor-{job_id[:8]}"

            # Defensive malformed-workflow guard. At this point workflow_data has ALREADY been
            # normalized to ComfyUI API format (node-id -> node object dict), so
            # every value MUST be a dict. If a node value is a bare scalar (e.g.
            # an int), ComfyUI core (node_replace_manager.py) and the impact-pack
            # hook (impact_server.py) do an `'class_type' in v` membership test on
            # it, which raises `TypeError: argument of type 'int' is not iterable`
            # and returns an opaque HTTP 500 "Server got itself in trouble". Refuse
            # the malformed prompt here with an honest error instead of forwarding
            # it (no silent/opaque failure). This is false-positive-free
            # ONLY post-normalization: raw UI-format workflows legitimately carry
            # non-dict top-level values (a numeric `version` key, a `nodes` list),
            # so this check must never move upstream of the normalization above.
            _bad_node_id = None
            _bad_node_type = None
            if not isinstance(workflow_data, dict):
                _bad_node_id = "<root>"
                _bad_node_type = type(workflow_data).__name__
            else:
                for _node_id, _node_val in workflow_data.items():
                    if not isinstance(_node_val, dict):
                        _bad_node_id = str(_node_id)
                        _bad_node_type = type(_node_val).__name__
                        break
            if _bad_node_id is not None:
                malformed_msg = (
                    f"Malformed workflow: node '{_bad_node_id}' is not a node "
                    f"object (got {_bad_node_type}); job refused before dispatch "
                    f"to ComfyUI."
                )
                diag.warning("[Comcon] Refusing job %s: %s", job_id, malformed_msg)
                try:
                    record_error(malformed_msg)
                except Exception as e:
                    diag.debug("[Comcon] Failed to record error metric for job %s: %s", job_id, e)
                try:
                    update_local_job(
                        str(job_id),
                        status="failed",
                        result_status="failed",
                        error_message=malformed_msg,
                        completed_at=_now(),
                    )
                except Exception as e:
                    diag.warning("[Comcon] Failed to persist local failure for job %s: %s", job_id, e)
                poll_post_result(
                    server_url, worker_token, job_id,
                    status="failed",
                    result_json=json.dumps({"error": malformed_msg,
                                            "error_code": "malformed_workflow"}),
                )
                _chain_next_job(server_url, worker_token, job_id)
                return

            # F1: last check before anything reaches ComfyUI. Workflow prep
            # above can take a while; a cancel that landed meanwhile wins.
            if _cancel_was_requested(str(job_id)):
                _abandon_before_render(job_id, server_url, worker_token)
                return

            # Files and length first (MV-1), only when the server sent either key; an
            # empty media_prep means "no files, but this is a step of a movie run", so
            # the memory release still applies. Copying a clip takes a while, so the
            # cancel is checked again afterwards.
            _facts: dict = {}
            if job.get("media_prep") is not None or job.get("length_rule") is not None:
                from . import media_prep
                try:
                    workflow_data, _facts = media_prep.run(
                        str(job_id), workflow_data, job.get("media_prep"), job.get("length_rule"),
                        lambda: _cancel_was_requested(str(job_id)), _created,
                    )
                    if memory_release.release_if_needed(workflow_data, port):
                        _facts["memory_freed"] = True
                except media_prep.PrepCancelled:
                    pass  # the check below ends the job
                except media_prep.MediaPrepError as exc:
                    media_prep.remove_created(_created)
                    _fail_before_render(job_id, server_url, worker_token, exc.wire, exc.code)
                    return
                if _cancel_was_requested(str(job_id)):
                    media_prep.remove_created(_created)
                    _abandon_before_render(job_id, server_url, worker_token)
                    return

            _prompt_body = {"prompt": workflow_data, "client_id": comfy_client_id}
            # RUN-LATENCY G: ask for sampler previews for this prompt (only when
            # the user's ComfyUI has none on; preview_frames.prompt_extra_data).
            _extra = preview_frames.prompt_extra_data()
            if _extra:
                _prompt_body["extra_data"] = _extra
            payload = json.dumps(_prompt_body).encode("utf-8")
            req = urllib.request.Request(
                comfy_url("/prompt", port),
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                resp = json.loads(r.read().decode("utf-8"))
                prompt_id = resp.get("prompt_id")
                # The ONE "render started" mark (reported as advisory telemetry).
                render_start.mark_render_started(str(job_id))
                memory_release.note_ran(workflow_data)
                diag.info("[Comcon] Queued prompt %s for job %s", prompt_id, job_id)
                # ComfyUI can refuse one result and still make the others: it then answers
                # 200 with node_errors, and the missing result is said with the job's result.
                _not_made = error_codes.results_not_made(resp.get("node_errors"), workflow_data)
                if prompt_id and _not_made:
                    _facts["logs"] = _not_made
                    diag.warning("[Comcon] Job %s: ComfyUI refused some results: %s", job_id,
                                 error_codes.prompt_error_log_fields(200, resp))
                    _outputs = error_codes.not_made_codes(resp.get("node_errors"), workflow_data)
                    _console.user("RESULT_NOT_MADE", once_key=_outputs, outputs=_outputs)
                # Persist prompt_id locally
                try:
                    update_local_job(
                        str(job_id),
                        status="queued_to_comfy",
                        comfyui_prompt_id=prompt_id,
                    )
                except Exception as e:
                    diag.debug("[Comcon] Failed to persist prompt_id for job %s: %s", job_id, e)
        except urllib.error.HTTPError as exc:
            # ComfyUI refused the prompt, so nothing will open the job's prepared files.
            # A 5xx or a lost answer (below) leaves them: the render may still have started.
            if _created and exc.code < 500:
                from . import media_prep
                media_prep.remove_created(_created)
            # Capture the response body for detailed error info
            error_body = ""
            try:
                error_body = exc.read().decode("utf-8", errors="replace")
            except Exception as _read_exc:
                diag.debug("[Comcon] Could not read HTTP error body for job %s: %s", job_id, _read_exc)
            error_msg = f"HTTP Error {exc.code}: {exc.reason}"
            if error_body:
                error_msg += f" — {error_body[:500]}"
            # error_body lists node_errors[].extra_info.received_value
            # (the prompt). The full text goes to the user's own job result
            # only; the log gets type codes + node ids/class_types.
            error_code = error_codes.prompt_error_code(exc.code, error_body)
            diag.warning("[Comcon] Failed to queue job %s: %s", job_id,
                         error_codes.prompt_error_log_fields(exc.code, error_body))
            try:
                record_error(error_msg)
            except Exception as e:
                diag.debug("[Comcon] Failed to record error metric for job %s: %s", job_id, e)
            # Persist failure locally before reporting
            try:
                update_local_job(
                    str(job_id),
                    status="failed",
                    result_status="failed",
                    error_message=error_msg,
                    completed_at=_now(),
                )
            except Exception as e:
                diag.warning("[Comcon] Failed to persist local failure for job %s: %s", job_id, e)
            poll_post_result(
                server_url, worker_token, job_id,
                status="failed",
                result_json=json.dumps({"error": error_msg, "error_code": error_code}),
            )
            _chain_next_job(server_url, worker_token, job_id)
            return
        except Exception as exc:
            diag.warning("[Comcon] Failed to queue job %s: %s", job_id,
                         error_codes.exception_code(exc))
            try:
                record_error(str(exc))
            except Exception as e:
                diag.debug("[Comcon] Failed to record error metric for job %s: %s", job_id, e)
            # Persist failure locally before reporting
            try:
                update_local_job(
                    str(job_id),
                    status="failed",
                    result_status="failed",
                    error_message=str(exc),
                    completed_at=_now(),
                )
            except Exception as e:
                diag.warning("[Comcon] Failed to persist local failure for job %s: %s", job_id, e)
            poll_post_result(
                server_url, worker_token, job_id,
                status="failed",
                result_json=json.dumps({"error": str(exc),
                                        "error_code": error_codes.exception_code(exc)}),
            )
            _chain_next_job(server_url, worker_token, job_id)
            return

    if job_id:
        # No "queued" progress POST here: it would carry no step/max and
        # poll_post_result would drop it (fetch.py's progress branch returns
        # early when step and total are both None). The failed branch below
        # reports real error state when ComfyUI accepted no prompt.
        if not prompt_id:
            poll_post_result(
                server_url, worker_token, job_id,
                status="failed",
                result_json=json.dumps({"error": "No workflow data",
                                        "error_code": "no_workflow_data"}),
            )
        if prompt_id:
            _count_execution(workflow_data, job_id)
            job_meta = {
                "node_overrides": node_overrides,
                "workflow_name": job.get("workflow_name", ""),
                "batch_label": job.get("batch_label", ""),
                "created_at": job.get("created_at", ""),
                "result_facts": _facts,
                "workflow": workflow_data,  # full API-format workflow for KSampler extraction + PNG embed
            }
            mon_thread = threading.Thread(
                target=_monitored_job_thread,
                args=(prompt_id, job_id, server_url, worker_token),
                kwargs={"_exec_start_time": _exec_start_time, "_job_meta": job_meta},
                daemon=True,
                name=f"comcon-monitor-{job_id[:8]}",
            )
            mon_thread.start()
            return True
        else:
            # No workflow queued to ComfyUI — chain next job immediately
            _chain_next_job(server_url, worker_token, job_id)
