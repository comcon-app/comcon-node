# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""
comcon-node/runtime/launch_env.py
=================================
NODE-ALLOC-CONF-GROWTH-001: the ONE rule for a ComfyUI launch environment's
PYTORCH_CUDA_ALLOC_CONF.

ComfyUI's cuda_malloc.py adds its own "backend:cudaMallocAsync" entry on every
start, APPENDED (",backend:cudaMallocAsync") when the variable already exists.
The node snapshots os.environ from inside ComfyUI (after that append) into
comcon_supervisor.json, and the supervisor relaunches the child with it, so
without this rule the value grew by one copy per relaunch (seen on Windows: the
third copy crashed torch.cuda in a custom node's import, ACCESS_VIOLATION).

A launch environment therefore never carries ComfyUI's own entry; ComfyUI adds
exactly one itself. Any other allocator option the user set is kept as is.
Used by the snapshot writer (comcon-node/__init__.py) and the supervisor's
relaunch (runtime/supervisor.py, loaded by path via _load_sibling). Stdlib only.
"""
from __future__ import annotations

ALLOC_CONF_KEY = "PYTORCH_CUDA_ALLOC_CONF"
COMFY_ALLOC_ENTRY = "backend:cudaMallocAsync"


def strip_comfy_alloc_entry(env: dict) -> dict:
    """Remove every ComfyUI "backend:cudaMallocAsync" entry from env's
    PYTORCH_CUDA_ALLOC_CONF, in place; drop the key when nothing else is left.
    Returns env."""
    value = env.get(ALLOC_CONF_KEY)
    if value is None:
        return env
    kept = [p for p in str(value).split(",") if p.strip() and p.strip() != COMFY_ALLOC_ENTRY]
    if kept:
        env[ALLOC_CONF_KEY] = ",".join(kept)
    else:
        env.pop(ALLOC_CONF_KEY, None)
    return env
