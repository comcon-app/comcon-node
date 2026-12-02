# SPDX-License-Identifier: GPL-3.0-or-later
"""THE master for identifiers in log
lines (console AND the diag file <data_dir>/logs/comcon-node.log).

No log line may carry an email, user id, machine_id, worker/JWT token or any
other account identifier in clear or in a hand-rolled masked form
(``uid[:8]``). Route it through ``redact(value)``: a short keyed hash,
``#`` + 8 hex of HMAC-SHA256 under a per-process random key. Equal values map
to the same tag within one process run (so a diag file still correlates
"the same user" across lines), but the tag cannot be reversed or matched
against another run, another machine, or the backend.

Gate: scripts/check_node_console.py fails on any
logging call in comcon-node whose arguments name an identifier
(email / user_id / token / machine_id ...) outside ``redact(...)``.

Stdlib only; never raises.
"""
from __future__ import annotations

import hashlib
import hmac
import os

__all__ = ["redact"]

_KEY = os.urandom(32)
_EMPTY = "-"


def redact(value) -> str:
    """``#xxxxxxxx`` for any non-empty value, ``-`` for None / empty."""
    try:
        if value is None:
            return _EMPTY
        s = value if isinstance(value, str) else str(value)
        if not s.strip():
            return _EMPTY
        return "#" + hmac.new(_KEY, s.encode("utf-8", "replace"),
                              hashlib.sha256).hexdigest()[:8]
    except Exception:  # noqa: BLE001 -- a log helper must never raise
        return "#?"
