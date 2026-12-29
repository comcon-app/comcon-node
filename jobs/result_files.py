# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""Results ComfyUI names that are no longer on disk.

ComfyUI does not run an unchanged node again: it names the earlier run's files as this run's too. When those
files were deleted meanwhile, the job would be Done with a picture nobody can open.
"""
from __future__ import annotations

import json
import os
import urllib.request

from ..core.comfy_http import comfy_url
from ..core.state import diag

__all__ = ["FILE_DELETED", "drop_deleted", "forget_cached_results"]

FILE_DELETED = "The file of this result was deleted. Run it again."


def _is_gone(meta: dict) -> bool:
    """True only when the file is certainly not there: its ComfyUI folder is, and it is not in it.
    Anything that cannot be told (no ComfyUI, another folder type, a drive that does not answer) is False."""
    try:
        import folder_paths
        getter = {"output": folder_paths.get_output_directory,
                  "temp": folder_paths.get_temp_directory}[meta.get("type") or "output"]
        root = getter()
        if not os.path.isdir(root):
            return False
        os.stat(os.path.join(root, str(meta.get("subfolder") or ""), meta["filename"]))
    except FileNotFoundError:
        return True
    except Exception as exc:  # noqa: BLE001 - a check that cannot be made keeps the result
        diag.debug("[Comcon] cannot check a result file: %s", exc)
    return False


def drop_deleted(names: list, files: list) -> bool:
    """Take the deleted files out of the two parallel lists, in place. True when none of them is left."""
    kept = [(n, m) for n, m in zip(names, files) if not _is_gone(m)]
    if len(kept) == len(files):
        return False
    diag.warning("[Comcon] ComfyUI named %d result file(s) that were deleted", len(files) - len(kept))
    names[:] = [n for n, _ in kept]
    files[:] = [m for _, m in kept]
    return not kept


def forget_cached_results(port: int) -> None:
    """Have ComfyUI forget its finished results, so that running again makes the file again. Without this an
    unchanged workflow is answered from the cache with the deleted file for ever.

    ComfyUI unloads its models too (its main.py takes an unset "unload_models" from "free_memory", and the
    route sets only flags that are True), so the next run starts a little slower."""
    try:
        req = urllib.request.Request(
            comfy_url("/free", port),
            data=json.dumps({"unload_models": False, "free_memory": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5):
            pass
    except Exception as exc:  # noqa: BLE001 - the job is already reported as failed with its reason
        diag.warning("[Comcon] could not clear ComfyUI's cached results: %s", exc)
