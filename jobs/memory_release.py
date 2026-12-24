# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""Free ComfyUI's memory before a job that uses other models (MV-1, node 2.3.107).

ComfyUI keeps the last job's models loaded. When the next step of a movie uses
different ones, both sets rarely fit, so the node asks ComfyUI to unload first.
It does so only when ComfyUI has nothing running and nothing waiting (the user's
own jobs count), and never before the first job after a start, because then it
does not know what is loaded. Only a job the server sent with ``media_prep`` (it
may be empty) or ``length_rule`` asks for it, see pipeline._execute_job_body. A failure here never fails the job.
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from typing import Iterator, Optional

from ..core.comfy_http import comfy_url
from ..core.state import diag

__all__ = ["main_models", "release_if_needed", "note_ran"]

_MAIN_FOLDERS = ("diffusion_models", "unet", "unet_gguf", "checkpoints")
_NOT_MODEL_FOLDERS = ("custom_nodes", "configs")
_WAIT_S = 5.0
_POLL_S = 0.25
_NAME_MAX = 1024                          # longer than any file name: a prompt, not a model

_lock = threading.Lock()
_last_values: Optional[frozenset] = None  # what the last job named; None = no job yet


def _strings(value) -> Iterator[str]:
    if isinstance(value, str):
        if 0 < len(value) <= _NAME_MAX:
            yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _strings(v)


def _values(workflow) -> frozenset:
    nodes = workflow.values() if isinstance(workflow, dict) else ()
    return frozenset(s for n in nodes if isinstance(n, dict) for s in _strings(n.get("inputs")))


def _models_among(values: frozenset) -> frozenset:
    import folder_paths
    known = getattr(folder_paths, "folder_names_and_paths", None) or {}

    def listed(folders) -> frozenset:
        found: set = set()
        for folder in folders:
            try:
                found |= values & set(folder_paths.get_filename_list(folder))
            except KeyError:               # this ComfyUI does not have the folder
                continue
            except Exception as exc:  # noqa: BLE001 - one unreadable folder (a drive that is off)
                diag.debug("[Comcon] cannot list %s: %s", folder, exc)
        return frozenset(found)

    return listed(_MAIN_FOLDERS) or listed(f for f in list(known) if f not in _NOT_MODEL_FOLDERS)


def main_models(workflow) -> frozenset:
    """The workflow's main model files: values ComfyUI lists as a diffusion model,
    unet or checkpoint, or (when it has none) under any model folder."""
    return _models_among(_values(workflow))


def note_ran(workflow) -> None:
    """ComfyUI accepted this workflow: its models are the loaded ones from now on."""
    global _last_values
    values = _values(workflow)
    with _lock:
        _last_values = values


def _reset_for_tests() -> None:
    global _last_values
    with _lock:
        _last_values = None


def _get(port: int, path: str) -> dict:
    with urllib.request.urlopen(comfy_url(path, port), timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _loaded_models() -> Optional[int]:
    """How many models ComfyUI holds on the device it renders on, from its own list; None when that cannot be
    read (not inside ComfyUI). With Dynamic VRAM the weights are outside PyTorch's memory, so
    ``torch_vram_total`` does not show them, and the card's free memory also moves with other programs.
    A model kept on the processor (often the text encoder) is not counted: ``/free`` leaves it loaded.
    The models are only counted: asking one for its size while ComfyUI unloads it is not safe from this thread."""
    comfy = sys.modules.get("comfy.model_management")
    if not hasattr(comfy, "loaded_models") or not hasattr(comfy, "get_torch_device"):
        return None
    device = comfy.get_torch_device().type
    return sum(getattr(getattr(m, "load_device", None), "type", None) == device for m in comfy.loaded_models())


def _vram_held(port: int) -> int:
    return sum(int(d.get("torch_vram_total") or 0) for d in _get(port, "/system_stats").get("devices") or [])


def release_if_needed(workflow, port: int) -> Optional[bool]:
    """Unload ComfyUI's models when this workflow uses others than the last job.
    True when ComfyUI let its models go, else None. Never raises; waits _WAIT_S at most."""
    try:
        with _lock:
            last = _last_values
        if last is None or _models_among(last) == main_models(workflow):
            return None
        queue = _get(port, "/queue")
        # Both keys must be there: an answer we do not understand is not an empty queue.
        if queue["queue_running"] or queue["queue_pending"]:
            return None
        loaded = _loaded_models()
        before = _vram_held(port) if loaded is None else loaded
        req = urllib.request.Request(
            comfy_url("/free", port),
            data=json.dumps({"unload_models": True, "free_memory": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5):
            pass
        if before <= 0:                    # nothing loaded: nothing to wait for
            return None
        deadline = time.monotonic() + _WAIT_S
        while time.monotonic() < deadline:
            time.sleep(_POLL_S)
            if (_vram_held(port) < before) if loaded is None else not _loaded_models():
                diag.info("[Comcon] ComfyUI freed its models before a job with other ones")
                return True
        diag.info("[Comcon] ComfyUI freed no memory in %.0f s; going on", _WAIT_S)
    except Exception as exc:  # noqa: BLE001 - freeing memory is a help, never a condition
        diag.warning("[Comcon] could not free ComfyUI's memory: %s", exc)
    return None
