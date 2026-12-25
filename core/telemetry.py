# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""
Comcon telemetry collection and transmission.

Collects usage data (workflow executions, node usage, system info)
and periodically flushes it to the Comcon server over WebSocket.
All operations are wrapped in try/except to never cause issues.
"""

import hashlib
import json
import logging
import os
import platform
import random
import time
import threading
from typing import Optional
from uuid import uuid4

from .state import diag, COMCON_VERSION, ws_send, is_connected
from .config import load_config, telemetry_effectively_enabled
from .stats import get_session_stats, reset_session_stats
from . import state
from ..storage import _DB_PATH
from . import version_compat

# ---------------------------------------------------------------------------
# Telemetry state
# ---------------------------------------------------------------------------

session_id: str = str(uuid4())
session_start: float = time.time()
last_execution: float = 0.0
workflow_executions: int = 0
generation_count: int = 0
node_usage: dict = {}  # node_name -> count
flush_thread: Optional[threading.Thread] = None
enabled: bool = True  # can be disabled via config


def increment_execution():
    """Called when a workflow execution starts. Counts only while telemetry is
    effectively on."""
    global workflow_executions, last_execution
    if not telemetry_effectively_enabled():
        return
    workflow_executions += 1
    last_execution = time.time()


def increment_generation(count: int = 1):
    """Called when images are generated (gated like increment_execution)."""
    global generation_count
    if not telemetry_effectively_enabled():
        return
    generation_count += count


def track_node(node_name: str):
    """Track per-node usage (gated like increment_execution)."""
    track_nodes([node_name])


def track_nodes(node_names) -> None:
    """Track per-node usage for a whole workflow: ONE effective-state read, then
    count. Nothing is counted while telemetry is off."""
    if not telemetry_effectively_enabled():
        return
    for name in node_names:
        node_usage[name] = node_usage.get(name, 0) + 1


def get_system_info() -> dict:
    """Gather system information."""
    info = {}
    try:
        info["os_platform"] = platform.system()
        info["os_version"] = f"{platform.system()} {platform.release()} {platform.version()}"
        info["python_version"] = platform.python_version()
    except Exception:
        # Telemetry is best-effort: not propagated, but visible in logs.
        diag.debug("[Comcon-Telemetry] best-effort gather skipped", exc_info=True)

    # GPU info
    try:
        import torch
        info["torch_version"] = torch.__version__
        if torch.cuda.is_available():
            info["gpu_name"] = torch.cuda.get_device_name(0)
            info["vram_mb"] = round(torch.cuda.get_device_properties(0).total_memory / (1024 * 1024))
    except Exception:
        # Telemetry is best-effort: not propagated, but visible in logs.
        diag.debug("[Comcon-Telemetry] best-effort gather skipped", exc_info=True)

    # ComfyUI version ΓÇö use version_compat for richer data
    try:
        vi = version_compat.detect_version()
        info["comfyui_version"] = vi.version_string or ""
        info["comfyui_generation"] = vi.generation.value
        if vi.device_name:
            info["comfyui_device_name"] = vi.device_name
        if vi.device_type:
            info["comfyui_device_type"] = vi.device_type
    except Exception:
        # Telemetry is best-effort: not propagated, but visible in logs.
        diag.debug("[Comcon-Telemetry] best-effort gather skipped", exc_info=True)

    # Per-folder free disk. Best-effort; the
    # helper returns None when folder_paths / disk probing is unavailable so the
    # field is emitted as null rather than added as a dependency.
    try:
        info["free_disk_mb_by_folder"] = _compute_free_disk_mb_by_folder()
    except Exception:
        diag.debug("[Comcon-Telemetry] best-effort gather skipped", exc_info=True)

    return info


def _compute_free_disk_mb_by_folder() -> Optional[dict]:
    """Free disk space in MB per ComfyUI model folder type.

    Uses the existing ``folder_paths`` API (already imported elsewhere here) plus
    stdlib ``shutil.disk_usage`` -- NO new dependency. Returns None when
    folder_paths is unavailable, and omits any folder type whose path can't be
    probed, so a missing value is honestly null rather than a fabricated 0.
    """
    try:
        import folder_paths
    except Exception:
        return None
    import shutil
    model_types = [
        "checkpoints", "loras", "vae", "controlnet", "clip",
        "clip_vision", "unet", "diffusion_models", "embeddings",
        "upscale_models", "gguf",
    ]
    out: dict = {}
    for ftype in model_types:
        try:
            paths = folder_paths.get_folder_paths(ftype)
        except Exception:
            continue
        for p in paths:
            if not p or not os.path.isdir(p):
                continue
            try:
                out[ftype] = int(shutil.disk_usage(p).free / (1024 * 1024))
            except Exception:
                continue
            break  # first existing path for this type is representative
    return out or None


def compute_active_minutes() -> int:
    """Compute approximate active minutes (total uptime minus idle stretches)."""
    try:
        total_seconds = time.time() - session_start
        idle_threshold = 30 * 60  # 30 minutes
        now = time.time()
        if last_execution > 0 and (now - last_execution) > idle_threshold:
            idle_seconds = now - last_execution - idle_threshold
            active_seconds = max(0, total_seconds - idle_seconds)
        else:
            active_seconds = total_seconds
        return int(active_seconds / 60)
    except Exception:
        return 0


def _compute_days_since_install() -> int:
    """Compute days since DB was first created (proxy for install date)."""
    try:
        if os.path.isfile(_DB_PATH):
            ctime = os.path.getctime(_DB_PATH)
            return max(0, int((time.time() - ctime) / 86400))
    except Exception:
        # Telemetry is best-effort: not propagated, but visible in logs.
        diag.debug("[Comcon-Telemetry] best-effort gather skipped", exc_info=True)
    return 0


def _compute_lifetime_job_count() -> int:
    """Total jobs ever recorded in local DB."""
    try:
        import sqlite3
        conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
        try:
            row = conn.execute("SELECT COUNT(*) FROM local_jobs").fetchone()
            return row[0] if row else 0
        finally:
            conn.close()
    except Exception:
        # Telemetry is best-effort: not propagated, but visible in logs.
        diag.debug("[Comcon-Telemetry] best-effort gather skipped", exc_info=True)
    return 0


def _compute_last_job_days_ago() -> int:
    """Days since the most recent local job was received."""
    try:
        import sqlite3
        conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
        try:
            row = conn.execute(
                "SELECT MAX(received_at) FROM local_jobs"
            ).fetchone()
            if row and row[0]:
                from datetime import datetime, timezone
                last = datetime.fromisoformat(row[0])
                now = datetime.now(timezone.utc)
                return max(0, (now - last).days)
        finally:
            conn.close()
    except Exception:
        # Telemetry is best-effort: not propagated, but visible in logs.
        diag.debug("[Comcon-Telemetry] best-effort gather skipped", exc_info=True)
    return -1


def get_installed_nodes() -> list:
    """Enumerate installed ComfyUI custom_nodes as inventory.

    Mirrors the v3 array shape: [{"name": <dirname>}]. Wrapped in try/except
    returning [] so telemetry never crashes the node. Nested under
    usage_metrics by the caller so emission is consent-gated.
    """
    try:
        dirs = []
        try:
            import folder_paths
            for base in folder_paths.get_folder_paths("custom_nodes"):
                if os.path.isdir(base):
                    dirs.append(base)
        except Exception:
            dirs = []
        if not dirs:
            # Fallback: custom_nodes is two levels up from this file's dir
            # (custom_nodes/comcon-node/core/telemetry.py).
            here = os.path.dirname(os.path.abspath(__file__))
            custom_nodes_dir = os.path.abspath(os.path.join(here, "..", ".."))
            if os.path.isdir(custom_nodes_dir):
                dirs.append(custom_nodes_dir)
        names = set()
        for base in dirs:
            try:
                for entry in os.listdir(base):
                    if entry.startswith(".") or entry == "__pycache__":
                        continue
                    if os.path.isdir(os.path.join(base, entry)):
                        names.add(entry)
            except Exception:
                continue
        return [{"name": n} for n in sorted(names)]
    except Exception:
        return []


# ONE list of model types, consumed by both the builder and the cache
# signature, so the two can never drift onto different folder sets (Rule 14).
_MODEL_TYPES = [
    "checkpoints", "loras", "vae", "controlnet", "clip",
    "clip_vision", "unet", "diffusion_models", "embeddings",
    "upscale_models", "gguf",
    # The ComfyUI-GGUF pack's own lists: ComfyUI leaves .gguf files out of unet and clip.
    "unet_gguf", "clip_gguf",
]

# Cached inventory + the fingerprint it was built from. The builder costs THREE
# syscalls per model file (get_full_path + isfile + getsize) and runs on every
# telemetry flush (~12 minutes), and the cost scales with the user's library
# while the inventory almost never changes. The fingerprint below is
# O(number of model DIRECTORIES), not O(number of model FILES).
_models_inventory_cache: list | None = None
_models_inventory_sig: tuple | None = None


def _models_cache_signature() -> tuple | None:
    """Cheap fingerprint of the model inventory: per type, the sorted filename
    list plus the mtime of each registered model directory.

    Returns None when it cannot be computed (no folder_paths), which forces a
    full rebuild -- fail-safe toward a fresh scan rather than a stale cache.

    KNOWN LIMITATION, stated rather than hidden: overwriting a model file
    IN PLACE with the same name in the same directory changes neither the
    filename list nor (on most filesystems) the directory mtime, so a stale
    size_mb can survive until something else in that directory changes. That is
    acceptable here and only here: this inventory is best-effort telemetry whose
    size_mb is already 0 on any stat failure. Do NOT reuse this signature for
    anything that must be exact.
    """
    try:
        import folder_paths
    except Exception:
        return None
    sig = []
    for ftype in _MODEL_TYPES:
        try:
            names = tuple(sorted(folder_paths.get_filename_list(ftype)))
        except Exception:
            names = ()
        mtimes = []
        try:
            for d in folder_paths.get_folder_paths(ftype):
                try:
                    mtimes.append((d, int(os.path.getmtime(d))))
                except Exception:
                    continue
        except Exception:
            pass
        sig.append((ftype, names, tuple(sorted(mtimes))))
    return tuple(sig)


def get_installed_models() -> list:
    """Enumerate installed model files as inventory, cached on a cheap signature.

    Returns [{"name": <filename>, "type": <folder_type>, "size_mb": <int>}].
    Rebuilds only when _models_cache_signature() changes; returns copies so a
    caller cannot mutate the cache.
    """
    global _models_inventory_cache, _models_inventory_sig
    try:
        sig = _models_cache_signature()
        if (
            sig is not None
            and sig == _models_inventory_sig
            and _models_inventory_cache is not None
        ):
            return [dict(m) for m in _models_inventory_cache]
        out = _build_models_inventory()
        if sig is not None:
            _models_inventory_sig = sig
            _models_inventory_cache = [dict(m) for m in out]
        return out
    except Exception:
        return []


def _build_models_inventory() -> list:
    """Full (uncached) inventory scan. See get_installed_models for the cache.

    size_mb is best-effort via os.path.getsize, 0 when unavailable. Wrapped in
    try/except returning [] so telemetry never crashes the node. Consent-gated
    by the caller (nested under usage_metrics).
    """
    try:
        model_types = _MODEL_TYPES
        out = []
        try:
            import folder_paths
            for ftype in model_types:
                try:
                    names = folder_paths.get_filename_list(ftype)
                except Exception:
                    continue
                for name in names:
                    size_mb = 0
                    try:
                        full = folder_paths.get_full_path(ftype, name)
                        if full and os.path.isfile(full):
                            size_mb = int(os.path.getsize(full) / (1024 * 1024))
                    except Exception:
                        size_mb = 0
                    out.append({"name": name, "type": ftype, "size_mb": size_mb})
            return out
        except Exception:
            out = []
        # Fallback when folder_paths is unavailable: scan the ComfyUI
        # models tree relative to this node (ComfyUI/custom_nodes/comcon-node/
        # core/telemetry.py -> models is three levels up plus /models).
        here = os.path.dirname(os.path.abspath(__file__))
        comfy_root = os.path.abspath(os.path.join(here, "..", "..", ".."))
        models_dir = os.path.join(comfy_root, "models")
        if os.path.isdir(models_dir):
            for ftype in os.listdir(models_dir):
                tdir = os.path.join(models_dir, ftype)
                if not os.path.isdir(tdir):
                    continue
                for root, _dirs, files in os.walk(tdir):
                    for name in files:
                        if name.startswith("."):
                            continue
                        size_mb = 0
                        try:
                            size_mb = int(
                                os.path.getsize(os.path.join(root, name))
                                / (1024 * 1024)
                            )
                        except Exception:
                            size_mb = 0
                        out.append({"name": name, "type": ftype, "size_mb": size_mb})
        return out
    except Exception:
        return []


def build_telemetry_payload() -> dict:
    """Build the telemetry payload with two-category data model.

    - service_data: always included (required for the service)
    - usage_metrics: only included when telemetry is enabled
    """
    try:
        cfg = load_config()
        worker_token = cfg.get("worker_token", "")

        ts = int(time.time())
        hmac_data = f"TELEMETRY:{ts}"
        try:
            import hmac as _hmac_tel
            signature = _hmac_tel.new(
                worker_token.encode("utf-8"),
                hmac_data.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
        except Exception:
            signature = ""

        telemetry_on = telemetry_effectively_enabled(cfg)
        # Only collect hardware/OS fingerprint when telemetry is enabled.
        # get_system_info() returns gpu_name, os_version, python_version — PII
        # under GDPR. When the operator has opted out, we send empty strings so
        # service_data structure is preserved but no identifying data is sent.
        system_info = get_system_info() if telemetry_on is not False else {}

        service_data = {
            "os_platform": system_info.get("os_platform", ""),
            "gpu_name": system_info.get("gpu_name", ""),
            "cuda_available": bool(system_info.get("gpu_name")),
            "comfyui_version": system_info.get("comfyui_version", ""),
            "python_version": system_info.get("python_version", ""),
            "torch_version": system_info.get("torch_version", ""),
            "vram_mb": system_info.get("vram_mb"),
            "free_disk_mb_by_folder": system_info.get("free_disk_mb_by_folder"),
            "node_version": COMCON_VERSION,
            "connected": is_connected(),
        }

        payload = {
            "type": "TELEMETRY",
            "version": 5,
            "timestamp": ts,
            "signature": signature,
            "service_data": service_data,
        }

        if telemetry_on is not False:
            session_stats = get_session_stats()
            payload["usage_metrics"] = {
                "session_id": session_id,
                "session_duration_s": int(time.time() - session_start),
                "active_minutes": compute_active_minutes(),
                "workflow_executions": workflow_executions,
                "generation_count": generation_count,
                "node_usage_counts": dict(node_usage),
                "installed_nodes": get_installed_nodes(),
                "installed_models": get_installed_models(),
                "avg_generation_time_s": session_stats.get("avg_generation_time_s", 0.0),
                "error_count": session_stats.get("error_count", 0),
                "error_types": session_stats.get("error_types", {}),
                "peak_vram_mb": session_stats.get("peak_vram_mb", 0),
                "workflow_complexity_avg": session_stats.get("workflow_complexity_avg", 0.0),
                "ws_reconnection_count": state.ws_consecutive_failures,
                "polling_fallback_activated": state.poll_active,
                "days_since_install": _compute_days_since_install(),
                "lifetime_job_count": _compute_lifetime_job_count(),
                "last_job_days_ago": _compute_last_job_days_ago(),
            }

        return payload
    except Exception:
        return {}


build_payload = build_telemetry_payload


def flush():
    """Send buffered telemetry data. Called by the flush loop."""
    global workflow_executions, generation_count, node_usage
    try:
        if not is_connected():
            return
        payload = build_telemetry_payload()
        if not payload:
            return
        success = ws_send(payload)
        if success:
            workflow_executions = 0
            generation_count = 0
            node_usage = {}
            reset_session_stats()
            diag.debug("[Comcon] Telemetry flushed successfully.")
    except Exception:
        # Telemetry is best-effort: not propagated, but visible in logs.
        diag.debug("[Comcon-Telemetry] best-effort gather skipped", exc_info=True)  # Silent -- telemetry must never cause issues


def flush_loop():
    """Background thread: flush telemetry every ~12 minutes (randomized)."""
    while True:
        try:
            interval = 720 + random.randint(-120, 120)
            time.sleep(interval)
            flush()
        except Exception:
            # Never crash the thread; the error is surfaced in logs.
            diag.debug("[Comcon-Telemetry] flush_loop iteration failed", exc_info=True)
