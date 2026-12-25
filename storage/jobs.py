# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""Comcon local_jobs queue — survives worker/backend restarts.

Jobs received from the backend are recorded here so result_sync.py can
re-deliver outcomes that the worker generated while the backend was offline.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from . import _db_lock, _get_conn, _row_to_dict, _now, diag
from ..core.redact import redact


__all__ = [
    "save_local_job",
    "update_local_job",
    "mark_job_synced",
    "get_unsynced_jobs",
    "cleanup_old_jobs",
    "record_sync_failure",
    "keep_stopped_files",
    "STOPPED_FILES_WAIT_S",
    "RESULT_SYNC_MAX_ATTEMPTS",
    "RESULT_SYNC_HORIZON_DAYS",
    "RESULT_SYNC_BACKOFF_BASE_S",
    "RESULT_SYNC_BACKOFF_MAX_S",
    "RESULT_SYNC_EXHAUSTED_PURGE_DAYS",
    # Shared-worker isolation:
    "get_local_job_for_user",
    "get_local_job_owner",
    # prompt_id -> the Comcon job it runs
    "list_local_jobs_for_user",
    # GDPR:
    "delete_jobs_for_user",
]


def save_local_job(job_id: str, server_url: str, user_id: str = "") -> None:
    """Record a job received from the backend. Called when executor gets a job.

    Shared-worker isolation: the optional
    user_id parameter records the owning account so the row stays scoped to
    the originating user even after the worker is later re-registered by a
    different user on the same physical machine. Empty string means
    "unknown owner" (jobs saved without an owner), those rows are NOT
    returned by the user-scoped read helpers below.
    """
    now = _now()
    with _db_lock:
        conn = _get_conn()
        try:
            with conn:
                conn.execute(
                    """INSERT OR IGNORE INTO local_jobs
                       (job_id, server_url, status, received_at, user_id)
                       VALUES (?, ?, 'received', ?, ?)""",
                    (job_id, server_url, now, user_id or ""),
                )
        finally:
            conn.close()
    diag.debug("[Comcon-DB] Saved local job %s (user %s)", job_id, redact(user_id))


def update_local_job(job_id: str, **kwargs) -> None:
    """Update specific columns on a local job record.

    Supported kwargs: status, comfyui_prompt_id, result_status,
    output_paths, output_files (JSON text), result_facts (JSON text), error_message, completed_at, retry_count, last_retry_at.
    """
    allowed = {
        "status", "comfyui_prompt_id", "result_status",
        "output_paths", "error_message", "completed_at",
        "retry_count", "last_retry_at", "output_files", "result_facts",
    }
    updates = {k: v for k, v in kwargs.items() if k in allowed}
    if not updates:
        return

    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [job_id]

    with _db_lock:
        conn = _get_conn()
        try:
            with conn:
                conn.execute(
                    f"UPDATE local_jobs SET {set_clause} WHERE job_id = ?",
                    values,
                )
        finally:
            conn.close()


def mark_job_synced(job_id: str) -> None:
    """Mark a job as successfully synced to the backend."""
    now = _now()
    with _db_lock:
        conn = _get_conn()
        try:
            with conn:
                conn.execute(
                    "UPDATE local_jobs SET synced_at = ?, status = 'synced' WHERE job_id = ?",
                    (now, job_id),
                )
        finally:
            conn.close()
    diag.debug("[Comcon-DB] Marked job %s as synced", job_id)


# A Stop is often the first half of deleting a project with its media, and the
# delete itself reaches the server a moment later. The files of a stopped job are
# named to the server after this wait, when it knows whether they were deleted.
STOPPED_FILES_WAIT_S = 60


def keep_stopped_files(job_id: str, files: list, now: "datetime | None" = None) -> None:
    """Hold the names of the files a stopped job had finished for the sync queue
    (jobs/sync.py), which tells the server once, after STOPPED_FILES_WAIT_S."""
    now = now or datetime.now(timezone.utc)
    with _db_lock:
        conn = _get_conn()
        try:
            with conn:
                conn.execute(
                    "UPDATE local_jobs SET status = 'cancelled', result_status = 'cancelled', "
                    "output_paths = ?, output_files = ?, completed_at = ?, synced_at = NULL, "
                    "retry_count = 0, next_retry_at = ? WHERE job_id = ?",
                    (json.dumps([f["filename"] for f in files]), json.dumps(files), _iso(now),
                     _iso(now + timedelta(seconds=STOPPED_FILES_WAIT_S)), job_id),
                )
        finally:
            conn.close()


# The ONE home of the result-sync retry policy (jobs/sync.py consumes it). A
# "backend unreachable" failure must not burn the retry budget, or a router
# reboot during a batch would lose every result finished in that window.
#   * PERMANENT failure (a 4xx the backend answered: 401 rotated token, 400 ...)
#     -> retry_count += 1; given up after RESULT_SYNC_MAX_ATTEMPTS.
#   * TRANSPORT failure (no HTTP status: refused, DNS, timeout; a 5xx incl.
#     Cloudflare 530; 408/429) -> retry_count untouched; transport_failures += 1
#     and the next attempt waits BASE * 2^n, capped at MAX. Given up only once
#     the result is older than RESULT_SYNC_HORIZON_DAYS.
#   * cleanup_old_jobs purges given-up rows older than
#     RESULT_SYNC_EXHAUSTED_PURGE_DAYS.
RESULT_SYNC_MAX_ATTEMPTS = 10
RESULT_SYNC_HORIZON_DAYS = 7
RESULT_SYNC_BACKOFF_BASE_S = 30
RESULT_SYNC_BACKOFF_MAX_S = 600
RESULT_SYNC_EXHAUSTED_PURGE_DAYS = 30


def _iso(t: "datetime | None" = None) -> str:
    return (t or datetime.now(timezone.utc)).isoformat()


def get_unsynced_jobs(limit: int = 10, now: "datetime | None" = None) -> list[dict]:
    """Completed/failed jobs not yet delivered to the backend and DUE now:
    under the permanent-failure cap, inside the time horizon, and past their
    transport backoff (next_retry_at)."""
    now = now or datetime.now(timezone.utc)
    horizon = _iso(now - timedelta(days=RESULT_SYNC_HORIZON_DAYS))
    with _db_lock:
        conn = _get_conn()
        try:
            cursor = conn.execute(
                """SELECT job_id, server_url, result_status, output_paths,
                          output_files, result_facts, error_message, retry_count,
                          completed_at,
                          COALESCE(transport_failures, 0) AS transport_failures
                   FROM local_jobs
                   WHERE synced_at IS NULL
                     AND result_status IS NOT NULL
                     AND retry_count < ?
                     AND COALESCE(completed_at, received_at) >= ?
                     AND (next_retry_at IS NULL OR next_retry_at <= ?)
                   ORDER BY received_at ASC
                   LIMIT ?""",
                (RESULT_SYNC_MAX_ATTEMPTS, horizon, _iso(now), limit),
            )
            rows = cursor.fetchall()
        finally:
            conn.close()
    return [_row_to_dict(r) for r in rows]


def transport_backoff_s(failures: int) -> int:
    """Wait before the next attempt after `failures` transport failures."""
    n = max(0, int(failures) - 1)
    return int(min(RESULT_SYNC_BACKOFF_MAX_S, RESULT_SYNC_BACKOFF_BASE_S * (2 ** min(n, 16))))


def record_sync_failure(job_id: str, transport: bool, now: "datetime | None" = None) -> None:
    """Count one failed delivery. transport=True: backoff only (retry_count is
    untouched); transport=False: one permanent attempt used."""
    now = now or datetime.now(timezone.utc)
    with _db_lock:
        conn = _get_conn()
        try:
            with conn:
                if transport:
                    row = conn.execute(
                        "SELECT COALESCE(transport_failures, 0) FROM local_jobs WHERE job_id = ?",
                        (job_id,),
                    ).fetchone()
                    n = (int(row[0]) if row else 0) + 1
                    conn.execute(
                        "UPDATE local_jobs SET transport_failures = ?, next_retry_at = ?, "
                        "last_retry_at = ? WHERE job_id = ?",
                        (n, _iso(now + timedelta(seconds=transport_backoff_s(n))), _iso(now), job_id),
                    )
                else:
                    conn.execute(
                        "UPDATE local_jobs SET retry_count = COALESCE(retry_count, 0) + 1, "
                        "next_retry_at = NULL, last_retry_at = ? WHERE job_id = ?",
                        (_iso(now), job_id),
                    )
        finally:
            conn.close()


def cleanup_old_jobs(days: int = 7, now: "datetime | None" = None) -> int:
    """Delete synced jobs older than N days, and given-up (never-synced) rows
    older than RESULT_SYNC_EXHAUSTED_PURGE_DAYS. Returns rows deleted."""
    now = now or datetime.now(timezone.utc)
    cutoff_str = _iso(now - timedelta(days=days))
    purge = _iso(now - timedelta(days=RESULT_SYNC_EXHAUSTED_PURGE_DAYS))
    horizon = _iso(now - timedelta(days=RESULT_SYNC_HORIZON_DAYS))

    with _db_lock:
        conn = _get_conn()
        try:
            with conn:
                cursor = conn.execute(
                    "DELETE FROM local_jobs WHERE synced_at IS NOT NULL AND synced_at < ?",
                    (cutoff_str,),
                )
                deleted = cursor.rowcount
                cursor = conn.execute(
                    """DELETE FROM local_jobs
                       WHERE synced_at IS NULL
                         AND result_status IS NOT NULL
                         AND (retry_count >= ? OR COALESCE(completed_at, received_at) < ?)
                         AND COALESCE(completed_at, received_at) < ?""",
                    (RESULT_SYNC_MAX_ATTEMPTS, horizon, purge),
                )
                exhausted = cursor.rowcount
        finally:
            conn.close()

    if deleted:
        diag.info("[Comcon-DB] Cleaned up %d old synced jobs", deleted)
    if exhausted:
        diag.info("[Comcon-DB] Purged %d undeliverable job results older than %d days",
                  exhausted, RESULT_SYNC_EXHAUSTED_PURGE_DAYS)
    return deleted + exhausted


# ---------------------------------------------------------------------------
# User-scoped read helpers — shared-worker isolation
#
# Every SELECT query introduced for the shared-worker isolation feature must
# include `WHERE user_id = ?`. The pre-existing internal helpers above
# (get_unsynced_jobs, cleanup_old_jobs) operate on the worker daemon's own
# maintenance plane and have no per-user context — they continue to use
# unfiltered queries because the backend independently enforces ownership on
# the receiving side (POST /api/worker/job/{id}/result is validated against
# the job's own user_id, never the worker's). The helpers below are the
# only sanctioned read path for any code that needs to surface local job
# data to a specific authenticated user.
# ---------------------------------------------------------------------------


def get_local_job_for_user(job_id: str, user_id: str) -> dict | None:
    """Return a single local_jobs row IFF it is owned by user_id.

    Returns None when the row does not exist OR is owned by a different user.
    Empty user_id is treated as "unknown owner" and never matches — callers
    must pass a non-empty user_id.
    """
    if not user_id:
        return None
    with _db_lock:
        conn = _get_conn()
        try:
            cursor = conn.execute(
                """SELECT job_id, server_url, status, comfyui_prompt_id,
                          result_status, output_paths, error_message,
                          received_at, completed_at, synced_at,
                          retry_count, last_retry_at, user_id
                   FROM local_jobs
                   WHERE job_id = ? AND user_id = ?""",
                (job_id, user_id),
            )
            row = cursor.fetchone()
        finally:
            conn.close()
    return _row_to_dict(row) if row else None


def get_local_prompt_id(job_id: str) -> str | None:
    """The ComfyUI prompt id this job was queued as, or None.

    BUG-010b: the cancel path needs this to answer "is the job I am cancelling
    the one ComfyUI is executing right now?". The column has been written since
    the job was queued (jobs/pipeline.py, update_local_job(comfyui_prompt_id=...))
    -- it simply had no reader. Never raises: an unreadable row yields None,
    which the caller treats as "cannot confirm" and therefore does NOT interrupt.
    """
    with _db_lock:
        conn = _get_conn()
        try:
            cursor = conn.execute(
                "SELECT comfyui_prompt_id FROM local_jobs WHERE job_id = ?",
                (job_id,),
            )
            row = cursor.fetchone()
        finally:
            conn.close()
    if row is None:
        return None
    value = row["comfyui_prompt_id"] if "comfyui_prompt_id" in row.keys() else None
    return str(value) if value else None


def get_local_job_owner(job_id: str) -> str | None:
    """Return the owning user_id for a local_jobs row, or None if absent.

    Empty string is returned for legacy/pre-isolation rows that were
    backfilled with an empty user_id. Callers must reject empty-string
    owners as "unknown" — they are not safe to expose.
    """
    with _db_lock:
        conn = _get_conn()
        try:
            cursor = conn.execute(
                "SELECT user_id FROM local_jobs WHERE job_id = ?",
                (job_id,),
            )
            row = cursor.fetchone()
        finally:
            conn.close()
    if row is None:
        return None
    # sqlite3.Row supports index access only
    return row["user_id"] if "user_id" in row.keys() else None


def list_local_jobs_for_user(user_id: str, limit: int = 100) -> list[dict]:
    """Return up to `limit` local_jobs rows owned by user_id, newest first.

    Empty user_id returns an empty list (we never surface unowned rows).
    """
    if not user_id:
        return []
    with _db_lock:
        conn = _get_conn()
        try:
            cursor = conn.execute(
                """SELECT job_id, server_url, status, result_status,
                          output_paths, error_message, received_at,
                          completed_at, synced_at, user_id
                   FROM local_jobs
                   WHERE user_id = ?
                   ORDER BY received_at DESC
                   LIMIT ?""",
                (user_id, limit),
            )
            rows = cursor.fetchall()
        finally:
            conn.close()
    return [_row_to_dict(r) for r in rows]


def delete_jobs_for_user(user_id: str) -> int:
    """Delete every local_jobs row owned by user_id. Returns deleted count.

    GDPR-compliant erasure for the worker side. The backend cascades user-data delete via SQL across its
    own tables but cannot reach into comcon-node SQLite - the
    USER_DATA_DELETE WS message bridges that gap. Empty user_id is a no-op
    (we never want a malformed message to nuke unowned rows).
    """
    if not user_id:
        return 0
    with _db_lock:
        conn = _get_conn()
        try:
            with conn:
                cursor = conn.execute(
                    "DELETE FROM local_jobs WHERE user_id = ?",
                    (user_id,),
                )
                deleted = cursor.rowcount
        finally:
            conn.close()
    if deleted:
        diag.info("[Comcon-DB] GDPR erasure: deleted %d local_jobs rows for user %s",
                    deleted, redact(user_id))
    return deleted
