"""RUN-LATENCY E2: one reused HTTP connection for the job path.

Every claim (GET /api/worker/job), step progress POST and result POST used the
module-level ``httpx.get`` / ``httpx.post``, which open a new client -- a fresh
TCP + TLS setup through the tunnel -- per call. Between two jobs of a batch the
GPU waited on that (result POST, then claim), ~1 s idle per job.

``http_for(mod)`` hands those call sites ONE process-wide ``httpx.Client``
(thread-safe; the progress POSTs run on their own threads). Headers and timeout
stay per request, exactly as before. When the call site holds anything other
than the real httpx module (a test double, or None), it gets that object back
unchanged, so a double is never wrapped or cached.
"""
from __future__ import annotations

import threading
import types
from typing import Any

from . import backends

_lock = threading.Lock()
_client: Any = None


def _new_client(httpx_mod: Any) -> Any:
    """Build the pooled client (a seam for tests)."""
    return httpx_mod.Client()


def http_for(httpx_mod: Any) -> Any:
    """The object to call ``.get`` / ``.post`` on: the pooled client for the real
    httpx module, the given object itself otherwise."""
    global _client
    real = backends._httpx
    if httpx_mod is None or real is None or httpx_mod is not real \
            or not isinstance(httpx_mod, types.ModuleType):
        return httpx_mod
    with _lock:
        if _client is None or getattr(_client, "is_closed", False):
            _client = _new_client(httpx_mod)
        return _client
