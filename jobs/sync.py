# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""
Background sync queue for un-delivered job results.

When the backend is down (restarting, maintenance, network issue), job results
are saved locally in the local_jobs SQLite table by executor.py. This module
runs a daemon thread that periodically checks for un-synced completed/failed
jobs and retries POSTing results to the backend.

Thread-safe. Designed to run as a single instance per worker process.
"""

import json
import logging
import threading
import urllib.request
import urllib.error
from datetime import datetime, timezone
from typing import Optional

from ..core.state import diag
from ..core.backends import get_httpx_module, HTTP_BACKEND
from ..core import state
from ..core.worker_headers import worker_auth_headers
from .media_prep import result_facts
from ..storage.jobs import (
    RESULT_SYNC_MAX_ATTEMPTS,
    cleanup_old_jobs,
    get_unsynced_jobs,
    mark_job_synced,
    record_sync_failure,
)

# How often the sync loop checks for un-synced jobs (seconds)
_SYNC_INTERVAL = 30

# Permanent-failure cap; the policy (transport vs permanent, horizon, backoff)
# lives in storage/jobs.py.
_MAX_RETRIES = RESULT_SYNC_MAX_ATTEMPTS

# Local housekeeping from this long-lived loop, not only at
# import (a worker that runs for weeks never re-imported).
_MAINTENANCE_INTERVAL_S = 24 * 3600

# Outcome of one delivery attempt.
SYNC_OK = "ok"
SYNC_TRANSPORT = "transport"   # backend not reached / not answering properly
SYNC_PERMANENT = "permanent"   # the backend answered and refused


def classify_status(status_code: "int | None") -> str:
    """None (no HTTP status: refused, DNS, timeout, TLS) and 5xx (incl.
    Cloudflare 52x/530) and 408/429 are transport-class; 200/201/404 are
    delivered (404 = the backend already dropped the job); any other 4xx is a
    permanent refusal."""
    if status_code in (200, 201, 404):
        return SYNC_OK
    if status_code is None or status_code >= 500 or status_code in (408, 425, 429):
        return SYNC_TRANSPORT
    return SYNC_PERMANENT


def _seconds_since(stamp: "str | None", now: datetime) -> "float | None":
    """Whole seconds from ``stamp`` (local_jobs.completed_at) to ``now``; None when it is unreadable."""
    try:
        return float(max(0, int((now - datetime.fromisoformat(str(stamp))).total_seconds())))
    except (TypeError, ValueError):
        return None


class ResultSyncQueue:
    """Background thread that retries failed result POSTs to the backend."""

    def __init__(self, worker_token: str, clock=None) -> None:
        self._worker_token = worker_token
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._last_maintenance: Optional[datetime] = None

    def start(self) -> None:
        """Start the background sync thread."""
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._sync_loop,
            daemon=True,
            name="comcon-result-sync",
        )
        self._thread.start()
        diag.debug("[Comcon-Sync] Result sync queue started (interval=%ds)", _SYNC_INTERVAL)

    def stop(self) -> None:
        """Signal the sync thread to stop."""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _sync_loop(self) -> None:
        """Main loop: check for un-synced jobs every _SYNC_INTERVAL seconds."""
        while not self._stop_event.is_set():
            try:
                self._process_pending()
            except Exception as exc:
                diag.warning("[Comcon-Sync] Sync loop error: %s", exc)
            try:
                self._maintenance()
            except Exception as exc:
                diag.warning("[Comcon-Sync] Local housekeeping failed: %s", exc)
            self._stop_event.wait(timeout=_SYNC_INTERVAL)

    def _maintenance(self) -> bool:
        """Every _MAINTENANCE_INTERVAL_S: sweep old local_jobs rows and cap
        comcon_logs. The first sweep is one interval after start (startup
        already ran both). Returns True when it ran."""
        now = self._clock()
        if self._last_maintenance is None:
            self._last_maintenance = now
            return False
        if (now - self._last_maintenance).total_seconds() < _MAINTENANCE_INTERVAL_S:
            return False
        self._last_maintenance = now
        cleanup_old_jobs(days=7, now=now)
        from ..storage import prune_comcon_logs
        prune_comcon_logs()
        return True

    def _process_pending(self) -> None:
        """Find completed/failed but un-synced jobs and POST results."""
        now = self._clock()
        try:
            jobs = get_unsynced_jobs(limit=10, now=now)
        except Exception as exc:
            diag.debug("[Comcon-Sync] Failed to query unsynced jobs: %s", exc)
            return

        if not jobs:
            return

        diag.info("[Comcon-Sync] Found %d un-synced job(s), attempting delivery", len(jobs))

        for job in jobs:
            job_id = job["job_id"]
            server_url = job["server_url"]
            result_status = job["result_status"]
            output_paths_str = job.get("output_paths") or "[]"
            error_message = job.get("error_message")
            retry_count = job.get("retry_count", 0)

            try:
                output_paths = json.loads(output_paths_str) if output_paths_str else []
            except (json.JSONDecodeError, TypeError):
                output_paths = []

            # output_files (subfolder+type metadata) is stored with the row as JSON
            # text, so a retried result keeps its subfolders; a row from before this
            # column (or an unreadable value) sends none and the backend falls back to
            # type=output/no-subfolder.
            output_files = None
            _of_raw = job.get("output_files")
            if _of_raw:
                try:
                    _of = json.loads(_of_raw) if isinstance(_of_raw, str) else _of_raw
                    output_files = _of if isinstance(_of, list) and _of else None
                except (json.JSONDecodeError, TypeError):
                    output_files = None

            ago = _seconds_since(job.get("completed_at"), now)
            if result_status == "cancelled":
                # The server closed this job itself. It only hears which files were
                # finished, on a door that can never change the job.
                outcome = self._post_late_files(server_url, job_id, output_files, ago) if output_files else SYNC_OK
            else:
                facts = {**result_facts(job.get("result_facts")), **({"finished_ago_s": ago} if ago else {})}
                outcome = self._post_result(
                    server_url, job_id, result_status, output_paths, error_message,
                    output_files=output_files, **({"facts": facts} if facts else {}),
                )

            if outcome == SYNC_OK:
                try:
                    mark_job_synced(job_id)
                    diag.info("[Comcon-Sync] Job %s synced successfully", job_id)
                except Exception as exc:
                    diag.warning("[Comcon-Sync] Failed to mark job %s as synced in local DB: %s", job_id, exc)
                continue
            try:
                record_sync_failure(job_id, transport=(outcome == SYNC_TRANSPORT), now=now)
            except Exception as exc:
                diag.warning("[Comcon-Sync] Failed to record the retry for job %s: %s", job_id, exc)
            if outcome == SYNC_TRANSPORT:
                # The backend is not reachable: every other row would fail the
                # same way. Stop this pass; each row keeps its own backoff.
                for rest in jobs[jobs.index(job) + 1:]:
                    try:
                        record_sync_failure(rest["job_id"], transport=True, now=now)
                    except Exception as exc:
                        diag.warning("[Comcon-Sync] Failed to record the retry for job %s: %s",
                                     rest["job_id"], exc)
                break
            if retry_count + 1 >= _MAX_RETRIES:
                diag.warning("[Comcon-Sync] Job %s result refused %d times by the backend; "
                             "giving up on it", job_id, retry_count + 1)

    def _post_result(
        self,
        server_url: str,
        job_id: str,
        result_status: str,
        output_paths: list,
        error_message: Optional[str],
        output_files: Optional[list] = None,
        facts: Optional[dict] = None,
    ) -> str:
        """Attempt to POST job result to backend. Returns SYNC_OK,
        SYNC_TRANSPORT or SYNC_PERMANENT (classify_status)."""
        payload = {
            "status": result_status,
            "output_paths": output_paths,
            **(facts or {}),
        }
        if output_files:
            payload["output_files"] = output_files
        if error_message:
            payload["error"] = error_message
        return self._post(server_url, job_id, "result", payload)

    def _post_late_files(self, server_url: str, job_id: str, files: list, ago: Optional[float]) -> str:
        """Name the files a stopped job had finished. An older server has no such door
        (404): delivered, and the files stay where they are."""
        return self._post(server_url, job_id, "late-files", {"output_files": files, "finished_ago_s": ago})

    def _post(self, server_url: str, job_id: str, door: str, payload: dict) -> str:
        _httpx = get_httpx_module()
        url = server_url.rstrip("/") + f"/api/worker/job/{job_id}/{door}"
        headers = worker_auth_headers(self._worker_token, {"Content-Type": "application/json"})
        body = json.dumps(payload).encode("utf-8")

        try:
            if HTTP_BACKEND == "httpx" and _httpx is not None:
                resp = _httpx.post(url, content=body, headers=headers, timeout=30)
                status_code = resp.status_code
            else:
                req = urllib.request.Request(url, data=body, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=30) as r:
                    status_code = r.status

            # 200/201 = success, 404 = job already cleaned up (consider success)
            outcome = classify_status(int(status_code))
            if outcome != SYNC_OK:
                diag.debug(
                    "[Comcon-Sync] POST %s for job %s returned %d (%s)",
                    door, job_id, status_code, outcome,
                )
            return outcome
        except urllib.error.HTTPError as exc:
            # urllib raises for >= 400: the backend (or the CDN) DID answer.
            outcome = classify_status(int(exc.code))
            diag.debug("[Comcon-Sync] POST %s for job %s returned %d (%s)",
                       door, job_id, exc.code, outcome)
            return outcome
        except Exception as exc:
            diag.debug("[Comcon-Sync] POST %s for job %s failed (transport): %s", door, job_id, exc)
            return SYNC_TRANSPORT


# Module-level singleton
_sync_queue: Optional[ResultSyncQueue] = None


def get_sync_queue(worker_token: str = "") -> ResultSyncQueue:
    """Get or create the singleton sync queue."""
    global _sync_queue
    if _sync_queue is None:
        _sync_queue = ResultSyncQueue(worker_token)
    return _sync_queue


def start_sync_queue(worker_token: str) -> None:
    """Initialize and start the sync queue. Call once on worker startup."""
    queue = get_sync_queue(worker_token)
    queue._worker_token = worker_token
    queue.start()


def stop_sync_queue() -> None:
    """Stop the sync queue."""
    if _sync_queue:
        _sync_queue.stop()
