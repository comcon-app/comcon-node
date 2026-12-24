# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""The address of a ComfyUI route on this machine. The one place that decides it.

ComfyUI serves every route twice since June 2024: ``/prompt`` and ``/api/prompt``. Since 0.50.0 it warns about the
form without ``/api``, which it plans to remove. The node asks for ``/api``, and for the old form only on a ComfyUI
that has nothing else. It knows which from the route list of the ComfyUI it runs in, so no request is spent on
finding out and a POST is never tried twice.

Not for ``/ws``, ``/`` and the node's own ``/comcon/`` routes: ComfyUI keeps the first two as they are, and the last
have no ``/api`` copy.
"""
from __future__ import annotations

from typing import Optional

from .state import diag
from .utils import get_comfyui_port

__all__ = ["api_path", "comfy_url"]

_PREFIX = "/api"
_known: Optional[str] = None               # what this ComfyUI has; None = its routes are not there yet


def _read_prefix() -> Optional[str]:
    """``/api`` or ``""`` from ComfyUI's own route list; None while it is not filled in (or outside ComfyUI)."""
    try:
        from server import PromptServer
        paths = {r.canonical for r in PromptServer.instance.app.router.resources()}
    except Exception as exc:  # noqa: BLE001 - still starting, or a test without ComfyUI
        diag.debug("[Comcon] ComfyUI's route list is not readable yet: %s", exc)
        return None
    if _PREFIX + "/prompt" in paths:
        return _PREFIX
    return "" if "/prompt" in paths else None


def api_path(path: str) -> str:
    """``path`` (``/queue``, ``/view?filename=a.png``) as this ComfyUI serves it."""
    global _known
    if _known is None:
        _known = _read_prefix()
        if _known == "":
            diag.info("[Comcon] This ComfyUI has no /api routes; using the old addresses")
    return (_PREFIX if _known is None else _known) + path


def comfy_url(path: str, port: Optional[int] = None) -> str:
    """The full local URL of a ComfyUI route. ``port``: the one the caller already read, else the port master's."""
    return "http://127.0.0.1:%d%s" % (int(get_comfyui_port() if port is None else port), api_path(path))


def _reset_for_tests() -> None:
    global _known
    _known = None
