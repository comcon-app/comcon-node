# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""HTTP fetch + result POST for the Comcon job pipeline.

Two endpoints:

- poll_fetch_job:  GET  /api/worker/job  — claim the next pending job for
  this worker. Returns the job dict or None if the queue is empty.
  Waits up to 10 s for `state.worker_hostname` to resolve before claiming
  (without it, get_worker_by_token is ambiguous when multiple workers
  share the same token).
- poll_post_result: POST either /api/worker/job/{id}/progress or
  /api/worker/job/{id}/result depending on `status`. Marks the local
  job row as synced when the backend returns 200/201/404.

Both prefer httpx (faster, supports streaming) when available, fall back
to urllib otherwise.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from typing import Optional

from ..core.state import diag
from ..core.backends import get_httpx_module, HTTP_BACKEND
from ..core.http_pool import http_for
from ..core import state
from ..core.worker_headers import worker_auth_headers
from ..storage.jobs import mark_job_synced


__all__ = ["poll_fetch_job", "poll_post_result"]


# Client-side progress-POST throttle.
#
# A pathological sampler (or a very fast GPU) can emit ComfyUI 'progress'
# events many times per second. Each one would fire a POST to
# /api/worker/job/{id}/progress. That floods the backend (and its
# DB-write throttle) and the watch WS. We cap progress POSTs at ~2/sec PER
# JOB: a frame is skipped when its predecessor for the same job posted less
# than _PROGRESS_MIN_INTERVAL_S ago. The final step (step == total) always
# posts so the bar reaches 100%, and terminal result/error POSTs are never
# throttled (they take a different code path below). The realtime WS still
# receives whatever the backend broadcasts; this only bounds the POST rate.
_PROGRESS_MIN_INTERVAL_S = 0.5  # ~2 posts/sec/job
_last_progress_post: dict[str, float] = {}
_last_progress_post_lock = threading.Lock()


def _progress_post_allowed(job_id: str, step, total, node_change: bool = False) -> bool:
    """Return True if a progress POST for *job_id* may go out now.

    Always allows the final step (step == total) so the bar completes, and a
    node-change frame (one per executed node, so a long
    step-less node such as a model load is named instead of showing the
    previous node). Otherwise enforces a per-job minimum interval.
    """
    if node_change:
        with _last_progress_post_lock:
            _last_progress_post[job_id] = time.monotonic()
        return True
    is_final = (
        isinstance(step, (int, float))
        and isinstance(total, (int, float))
        and total > 0
        and step >= total
    )
    now = time.monotonic()
    with _last_progress_post_lock:
        if is_final:
            _last_progress_post[job_id] = now
            return True
        prev = _last_progress_post.get(job_id)
        if prev is not None and (now - prev) < _PROGRESS_MIN_INTERVAL_S:
            return False
        _last_progress_post[job_id] = now
        return True


def _claim_refused(body: str) -> None:
    """A 401 on the job claim. Only the polling fallback acts on it (the control link hears its own close), and only
    on the server's exact word that this worker must sign in again."""
    if not state.poll_active:
        return
    from ..api import routes
    try:
        detail = json.loads(body).get("detail")
    except (ValueError, AttributeError) as exc:
        diag.debug("[Comcon-Poll] unreadable 401 body: %s", exc)
        return
    if detail == routes.REAUTH_REFUSAL:
        routes.check_relogin()


def poll_fetch_job(server_url: str, worker_token: str) -> Optional[dict]:
    """GET /api/worker/job -- retrieve the next pending job for this worker."""
    # Wait for hostname to resolve before claiming jobs.
    # Without hostname, get_worker_by_token is ambiguous when multiple
    # workers share the same token — the backend returns 401.
    if not state.worker_hostname:
        for _hw in range(10):  # up to 10s
            if state.worker_hostname:
                break
            time.sleep(1)
        if not state.worker_hostname:
            diag.warning("[Comcon-Poll] Skipping job claim: hostname not yet resolved")
            return None
    _httpx = get_httpx_module()
    url = server_url.rstrip("/") + "/api/worker/job"
    headers = worker_auth_headers(worker_token)
    # A 429 must not end the claim (the chain would idle until the backend's
    # 30 s backstop woke it): wait the server's Retry-After (bounded) and ask
    # again, at most _CLAIM_429_RETRIES times.
    for _attempt in range(_CLAIM_429_RETRIES + 1):
        retry_after = None
        try:
            if HTTP_BACKEND == "httpx" and _httpx is not None:
                resp = http_for(_httpx).get(url, headers=headers, timeout=10)
                if resp.status_code == 204:
                    return None
                if resp.status_code == 200:
                    return resp.json()
                if resp.status_code == 429:
                    retry_after = resp.headers.get("Retry-After")
                elif resp.status_code == 401:
                    _claim_refused(resp.text)
            else:
                req = urllib.request.Request(url, headers=headers, method="GET")
                with urllib.request.urlopen(req, timeout=10) as r:
                    if r.status == 204:
                        return None
                    if r.status == 200:
                        return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code != 429:
                diag.debug("[Comcon-Poll] GET /api/worker/job failed: %s", exc)
                if exc.code == 401:
                    try:
                        body = exc.read().decode("utf-8", errors="replace")
                    except Exception as read_exc:       # a cut connection must not end the polling loop
                        diag.debug("[Comcon-Poll] could not read the 401 body: %s", read_exc)
                        return None
                    _claim_refused(body)
                return None
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
        except Exception as exc:
            diag.debug("[Comcon-Poll] GET /api/worker/job failed: %s", exc)
            return None
        if retry_after is None or _attempt == _CLAIM_429_RETRIES:
            return None
        wait = _claim_retry_wait(retry_after)
        diag.info("[Comcon-Poll] job claim rate-limited; retrying in %.1f s", wait)
        time.sleep(wait)
    return None


#: Retries of a 429'd claim, and the longest wait.
_CLAIM_429_RETRIES = 2
_CLAIM_429_MAX_WAIT_S = 10.0


def _claim_retry_wait(retry_after) -> float:
    try:
        return max(0.5, min(_CLAIM_429_MAX_WAIT_S, float(retry_after)))
    except (TypeError, ValueError):
        return 2.0


def poll_post_result(
    server_url: str,
    worker_token: str,
    job_id: str,
    status: str,
    result_json: Optional[str] = None,
) -> None:
    """POST /api/worker/job/{job_id}/result -- report job completion to the server."""
    _httpx = get_httpx_module()

    # Progress POSTs are "running" only (a "queued" frame would carry no
    # step/max and always hit the early return below).
    if status == "running":
        progress_url = server_url.rstrip("/") + f"/api/worker/job/{job_id}/progress"
        headers = worker_auth_headers(worker_token, {"Content-Type": "application/json"})
        parsed = json.loads(result_json) if result_json else {}
        step = parsed.get("progress")
        total = parsed.get("max")
        # ETA forwarded from monitor_comfyui_ws (rolling step-time EWMA).
        eta_seconds = parsed.get("eta_seconds")
        # Skip progress POST when step data is absent — avoids sending null fields
        # that would show as 0% / Step 0/0 on the frontend.
        # Node position from the monitor (jobs/node_position.py).
        node_index = parsed.get("node_index")
        node_total = parsed.get("node_total")
        node_label = parsed.get("node_label")
        node_only = step is None and total is None and node_index is not None
        alive = bool(parsed.get("alive"))  # nothing new to say, only that ComfyUI still holds the job
        if step is None and total is None and not node_only and not alive and not parsed.get("error"):
            return
        # Task 5: cap the POST rate at ~2/sec/job. The final step always posts;
        # intermediate frames past the cap are dropped (the WS remains realtime).
        # A node-change frame (node-only) always posts.
        if not alive and not _progress_post_allowed(str(job_id), step, total, node_change=node_only):
            return
        progress_payload: dict = {
            "current_step": step,
            "total_steps": total,
            # A node-only frame logs nothing (no job_logs line per node).
            "message": None if node_only else f"Status: {status}",
        }
        if eta_seconds is not None:
            progress_payload["eta_seconds"] = eta_seconds
        elif node_only:
            # A node change ENDS the previous
            # node's steps. The frame says so explicitly (step/total/eta all
            # null); the backend's update_progress clears them on a node change.
            progress_payload["eta_seconds"] = None
        if node_index is not None:
            progress_payload["node_index"] = node_index
            progress_payload["node_total"] = node_total
            progress_payload["node_label"] = node_label or ""
        # an empty frame: every field the server has stays as it is
        progress_body = json.dumps({} if alive else progress_payload).encode("utf-8")

        # VIS-031j: ship the progress POST on a daemon thread so the WS
        # message-handler loop in monitor_comfyui_ws() doesn't block on the
        # round-trip. Without this, on a fast GPU (~4 steps/sec) the
        # synchronous POST queues subsequent ComfyUI 'progress' events,
        # causing the frontend to see step jumps like 14 → 17 when the
        # backlog flushes. Daemon thread = fire-and-forget; if the worker
        # process exits the thread is killed without blocking shutdown.
        # Result/error POSTs (status != running/queued) stay synchronous
        # below — those carry final state we cannot afford to lose.
        def _post_progress() -> None:
            try:
                if HTTP_BACKEND == "httpx" and _httpx is not None:
                    http_for(_httpx).post(progress_url, content=progress_body, headers=headers, timeout=10)
                else:
                    req = urllib.request.Request(progress_url, data=progress_body, headers=headers, method="POST")
                    urllib.request.urlopen(req, timeout=10).close()
            except Exception as exc:
                diag.debug("[Comcon-Poll] POST progress failed: %s", exc)

        threading.Thread(
            target=_post_progress,
            name=f"progress-post-{job_id}-{step}",
            daemon=True,
        ).start()
        return

    parsed = json.loads(result_json) if result_json else {}
    output_paths = parsed.get("output_paths", [])
    output_files = parsed.get("output_files")  # list[{filename,subfolder,type}] or None
    error = parsed.get("error")
    ksamplers = parsed.get("ksamplers")  # list[dict] or None
    # Structured execution_error detail (RAW, unscrubbed): forwarded as siblings
    # of `error`. A backend that does not know these keys ignores them. `error`
    # itself stays a plain string -- these are additive siblings only.
    node_id = parsed.get("node_id")
    node_type = parsed.get("node_type")
    traceback = parsed.get("traceback")

    url = server_url.rstrip("/") + f"/api/worker/job/{job_id}/result"
    headers = worker_auth_headers(worker_token, {"Content-Type": "application/json"})
    payload: dict = {"status": status, "output_paths": output_paths}
    if output_files:
        payload["output_files"] = output_files
    if error:
        payload["error"] = error
    if ksamplers is not None:
        payload["ksamplers"] = ksamplers
    if node_id is not None:
        payload["node_id"] = node_id
    if node_type is not None:
        payload["node_type"] = node_type
    if traceback is not None:
        payload["traceback"] = traceback
    from .media_prep import result_facts as _result_facts
    payload.update(_result_facts(parsed))
    # How long the job waited between claim and the /prompt POST
    # (monotonic, node-measured). ADVISORY: the backend logs it and never
    # subtracts it from billing. Peeked here, dropped once the result is delivered.
    from . import render_start as _render_start
    _delay = _render_start.peek_render_start_delay(str(job_id))
    if _delay is not None:
        payload["render_start_delay_s"] = round(float(_delay), 3)
    body = json.dumps(payload).encode("utf-8")
    try:
        if HTTP_BACKEND == "httpx" and _httpx is not None:
            resp = http_for(_httpx).post(url, content=body, headers=headers, timeout=10)
            success = resp.status_code in (200, 201, 404)
        else:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=10) as r:
                success = r.status in (200, 201, 404)
        if success:
            _render_start.pop_render_start_delay(str(job_id))
            # Mark as synced in local DB — result was delivered
            try:
                mark_job_synced(str(job_id))
            except Exception as e:
                diag.debug("[Comcon-Poll] Failed to mark job %s as synced in local DB: %s", job_id, e)
    except Exception as exc:
        diag.debug("[Comcon-Poll] POST result failed: %s -- will retry via sync queue", exc)
