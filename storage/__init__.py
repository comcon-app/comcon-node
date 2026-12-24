# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""Comcon local SQLite storage — connection management, schema init, log_local.

Sub-modules:
- storage.jobs     — local_jobs queue (survives worker/backend restarts)
- storage.identity — machine_id + hardware ID

Shared infrastructure (connection helper, lock, init_db, log_local) lives here
in __init__.py so every submodule can import it via `from . import ...`.

Thread-safe: all public functions across the package acquire a module-level
lock and use WAL journal mode so reads and writes do not block each other.

NODE-1 sub-commit 2 of 5: db.py split into storage/{__init__,projects,jobs,
identity}. db.py becomes a re-export shim. log_local() canonical home moves
here from db.py:667 (NODE-0 DUP-1 fix preserved transitively via the shim).
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Optional


diag = logging.getLogger("comcon_node.storage")


# ---------------------------------------------------------------------------
# Database path — lives in platform AppData (survives reinstall/update)
# Imported lazily from core.config (canonical home of get_data_dir post-NODE-1).
# Try relative imports first; fall back to flat imports for the
# import-sanity-probe context which loads modules without parent package.
# ---------------------------------------------------------------------------

try:
    from ..core.config import get_data_dir
except ImportError:
    from core.config import get_data_dir  # flat-script / sanity-probe context


_DB_PATH: str = os.path.join(get_data_dir(), "comcon_local.db")

# Module-level lock — every storage operation in projects/jobs/identity acquires
_db_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Internal helpers — used by every storage submodule
# ---------------------------------------------------------------------------

def _now() -> str:
    """Return current UTC time as ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def _get_conn() -> sqlite3.Connection:
    """Open and return a new SQLite connection with sane defaults."""
    conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # WAL mode: concurrent reads don't block writes
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    # Reasonable timeout for the lock
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def _row_to_dict(row: sqlite3.Row) -> dict:
    """Convert a sqlite3.Row to a plain dict."""
    return dict(row)


# ---------------------------------------------------------------------------
# Schema initialisation — creates ALL tables for the package
# ---------------------------------------------------------------------------

def init_db(db_path: Optional[str] = None) -> None:
    """
    Create the local database tables if they do not already exist.

    Call once on node startup. Safe to call multiple times (idempotent).

    Args:
        db_path: Override the database file path (used by tests).
    """
    global _DB_PATH
    if db_path is not None:
        _DB_PATH = db_path

    with _db_lock:
        conn = _get_conn()
        try:
            with conn:
                # The local `projects` table is not created or used. An existing
                # file keeps its table untouched: no destructive migration on a
                # user's machine (zero data loss).
                # ---------------------------------------------------------------
                # Local job persistence — survives worker/backend restarts
                # ---------------------------------------------------------------
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS local_jobs (
                        job_id              TEXT PRIMARY KEY,
                        server_url          TEXT NOT NULL,
                        status              TEXT NOT NULL DEFAULT 'received',
                        comfyui_prompt_id   TEXT,
                        result_status       TEXT,
                        output_paths        TEXT,
                        error_message       TEXT,
                        received_at         TEXT NOT NULL,
                        completed_at        TEXT,
                        synced_at           TEXT,
                        retry_count         INTEGER DEFAULT 0,
                        last_retry_at       TEXT
                    )
                """)
                # Shared-worker isolation: additive ALTER TABLE migration that tags every local job row
                # with the owning user_id from the backend. Wrapped in
                # try/except because ALTER TABLE ADD COLUMN raises
                # sqlite3.OperationalError when the column already exists
                # (idempotent migration on subsequent boots). Pre-existing
                # rows backfill to '' to mark them as "unknown owner" so they
                # are not exposed via the user-scoped read helpers.
                try:
                    conn.execute(
                        "ALTER TABLE local_jobs ADD COLUMN user_id TEXT"
                    )
                except Exception:
                    # column already exists — migration is idempotent
                    pass
                try:
                    conn.execute(
                        "UPDATE local_jobs SET user_id = '' WHERE user_id IS NULL"
                    )
                except Exception as exc:
                    diag.debug(
                        "[Comcon-DB] local_jobs.user_id backfill skipped: %s",
                        exc,
                    )
                # A transport failure
                # (backend unreachable) does not burn retry_count; it is
                # counted here and drives a time-based backoff instead.
                for _col in ("transport_failures INTEGER DEFAULT 0", "next_retry_at TEXT", "output_files TEXT",
                             "result_facts TEXT"):
                    try:
                        conn.execute("ALTER TABLE local_jobs ADD COLUMN " + _col)
                    except sqlite3.OperationalError as _alt_exc:
                        if "duplicate column" not in str(_alt_exc).lower():
                            diag.warning("[Comcon-DB] local_jobs migration (%s) failed: %s",
                                         _col.split()[0], _alt_exc)
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_local_jobs_unsynced
                    ON local_jobs (synced_at)
                    WHERE synced_at IS NULL AND result_status IS NOT NULL
                """)
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_local_jobs_user_id
                    ON local_jobs (user_id)
                """)

                # ---------------------------------------------------------------
                # Config key-value store — machine_id, etc.
                # ---------------------------------------------------------------
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS config (
                        key     TEXT PRIMARY KEY,
                        value   TEXT NOT NULL
                    )
                """)

                # ---------------------------------------------------------------
                # Local log table — connections, errors, registration events
                # ---------------------------------------------------------------
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS comcon_logs (
                        id          INTEGER PRIMARY KEY AUTOINCREMENT,
                        level       TEXT NOT NULL,
                        message     TEXT NOT NULL,
                        created_at  TEXT NOT NULL DEFAULT (datetime('now'))
                    )
                """)
        finally:
            conn.close()

    # comcon_logs is capped; prune at every start too.
    prune_comcon_logs()

    # The DB path is in the user's own home dir and is not sensitive, but it is
    # startup noise -> debug (hygiene, not a security fix).
    diag.debug("[Comcon-DB] Initialised at %s", _DB_PATH)


# ---------------------------------------------------------------------------
# log_local — canonical home post-NODE-1 (was at db.py:667 in NODE-0).
# Operates on the comcon_logs table created in init_db.
# ---------------------------------------------------------------------------

def log_local(level: str, message: str) -> None:
    """Write a log entry to the local comcon_logs table.

    Only log connections, disconnections, errors, and registration events.
    NOT heartbeats.
    """
    with _db_lock:
        conn = _get_conn()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO comcon_logs (level, message) VALUES (?, ?)",
                    (level, message),
                )
        except Exception as exc:
            diag.debug("[Comcon-DB] Failed to write local log: %s", exc)
        finally:
            conn.close()


# comcon_logs only takes CRITICAL/auth events, so a row cap is plenty: keep the
# newest.
COMCON_LOGS_MAX_ROWS = 1000


def prune_comcon_logs(max_rows: int = COMCON_LOGS_MAX_ROWS) -> int:
    """Delete all but the newest `max_rows` comcon_logs rows. Returns the count
    deleted; 0 on error (logged)."""
    with _db_lock:
        conn = _get_conn()
        try:
            with conn:
                cur = conn.execute(
                    "DELETE FROM comcon_logs WHERE id NOT IN "
                    "(SELECT id FROM comcon_logs ORDER BY id DESC LIMIT ?)",
                    (int(max_rows),),
                )
                return int(cur.rowcount or 0)
        except Exception as exc:
            diag.warning("[Comcon-DB] comcon_logs prune failed: %s", exc)
            return 0
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Re-export the submodule public surface so consumers can call
# `storage.get_machine_id()`, `storage.log_local(...)`, etc. without
# knowing which submodule owns each function. The package as a whole is
# bound to `state.local_db` in __init__.py and used as the unified DB
# facade by api/routes.py, connection/handshake.py, and core/telemetry.py.
# ---------------------------------------------------------------------------

from .jobs import *      # noqa: F401, E402, F403
from .identity import *  # noqa: F401, E402, F403
