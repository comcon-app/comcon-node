# SPDX-License-Identifier: GPL-3.0-or-later
"""THE master for the content-free
description of a job failure.

A ComfyUI failure carries user content: a ``/prompt`` 400 body lists
``node_errors[].errors[].extra_info.received_value`` (the prompt text itself),
``details``/``message`` strings quote input values, and an ``execution_error``
``exception_message`` may embed any text the node saw. None of that may reach
a log line (diag file or console).

This module turns a failure into STRUCTURED, NON-CONTENT fields only:
error ``type`` codes, node ids, ``class_type`` names, exception class names,
HTTP status codes. Every value is clamped to an identifier charset, so a
prompt string can never pass through even if ComfyUI put one in a code field.

The full error text still goes to the job's own result (the user's dashboard)
and the local job row; only LOGS and the console use this module.

Stdlib only; never raises.
"""
from __future__ import annotations

import json
import re

__all__ = [
    "safe_code",
    "prompt_error_code",
    "prompt_error_log_fields",
    "execution_error_code",
    "execution_error_log_fields",
    "exception_code",
]

_CODE_RE = re.compile(r"[^A-Za-z0-9_.:\-]")
_CODE_MAX = 64
_MAX_NODES = 8


def safe_code(value, default: str = "") -> str:
    """Clamp ``value`` to an identifier: [A-Za-z0-9_.:-], <= 64 chars.

    Anything with a space (prose, a prompt) is cut at the first disallowed
    character, so free text never survives as more than its first word.
    """
    try:
        if value is None:
            return default
        s = str(value).strip()
        if not s:
            return default
        m = _CODE_RE.search(s)
        if m is not None:
            s = s[: m.start()]
        return s[:_CODE_MAX] or default
    except Exception:  # noqa: BLE001 -- a log helper must never raise
        return default


def _parse(body) -> dict:
    if isinstance(body, dict):
        return body
    try:
        data = json.loads(body or "")
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 -- non-JSON body: no structured fields
        return {}


def prompt_error_code(status, body) -> str:
    """``http_<status>`` plus ComfyUI's ``error.type`` when present,
    e.g. ``http_400:prompt_outputs_failed_validation``."""
    code = f"http_{safe_code(status, '0')}"
    err = _parse(body).get("error")
    etype = safe_code(err.get("type")) if isinstance(err, dict) else ""
    return f"{code}:{etype}" if etype else code


def prompt_error_log_fields(status, body) -> str:
    """Log-safe summary of a ``/prompt`` error: the code plus, per failing
    node, ``<node_id>:<class_type>[<error types>]``. Never a message,
    details, input name or received value."""
    parts = [prompt_error_code(status, body)]
    node_errors = _parse(body).get("node_errors")
    if isinstance(node_errors, dict) and node_errors:
        nodes = []
        for nid, ne in list(node_errors.items())[:_MAX_NODES]:
            ne = ne if isinstance(ne, dict) else {}
            types = []
            for e in ne.get("errors") or []:
                if isinstance(e, dict):
                    t = safe_code(e.get("type"))
                    if t and t not in types:
                        types.append(t)
            nodes.append(
                f"{safe_code(nid, '?')}:{safe_code(ne.get('class_type'), '?')}"
                f"[{','.join(types)}]"
            )
        more = len(node_errors) - len(nodes)
        parts.append("nodes=" + " ".join(nodes) + (f" +{more}" if more > 0 else ""))
    return " ".join(parts)


def execution_error_code(mdata) -> str:
    """The exception class of a ComfyUI ``execution_error`` (last dotted
    component, e.g. ``OutOfMemoryError``), else ``execution_error``."""
    if not isinstance(mdata, dict):
        return "execution_error"
    etype = safe_code(mdata.get("exception_type"))
    return etype.rsplit(".", 1)[-1] if etype else "execution_error"


def execution_error_log_fields(mdata) -> str:
    """``<exception class> node=<id>:<node_type>`` -- never the message."""
    mdata = mdata if isinstance(mdata, dict) else {}
    return (
        f"{execution_error_code(mdata)} "
        f"node={safe_code(mdata.get('node_id'), '?')}:"
        f"{safe_code(mdata.get('node_type'), '?')}"
    )


def exception_code(exc) -> str:
    """A Python exception as its class name only (``str(exc)`` may embed
    content, e.g. a JSON/encode error quoting the payload)."""
    try:
        return safe_code(type(exc).__name__, "Exception")
    except Exception:  # noqa: BLE001
        return "Exception"
