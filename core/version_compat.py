# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""
ComfyUI Version Detection and Capability Layer

Synchronous -- matches the existing comcon-node threading model.

VERSION: ONE master, read in-process
-----------------------------------------------------------------------
comcon-node runs INSIDE the ComfyUI process, so the version is the
``comfyui_version.__version__`` ComfyUI itself imported -- no HTTP, no timing.
Fallbacks, in order: the ``comfyui_version.py`` file next to ComfyUI's main.py
(located by walking up from this package), then ``system.comfyui_version`` from
/system_stats. A /system_stats probe alone would fail whenever it ran before
ComfyUI's HTTP server was bound.

CAPABILITIES ARE NEVER VERSION-GATED
------------------------------------
Real-time progress and previews are not inferred from a version "generation"
(the job monitor always uses ComfyUI's /ws with a /history fallback).
Capabilities are feature-detected in-process; an inconclusive probe assumes the
modern path, and a warning is emitted only when a probe positively finds the API
missing.

Job readiness is NOT a version question either: whether ComfyUI can take a job
is answered live by core.comfy_ready, never by a cached detection.

Cache: a result is cached (30 min TTL) only once /system_stats answered; a
partial result (server not bound yet) is re-probed on the next call.
"""


import json
import logging
import os
import threading
import time
import urllib.request
import urllib.error
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

diag = logging.getLogger("comcon_node")


def _readiness():
    """The readiness gate (core.comfy_ready) and port master (core.utils), or
    (None, None) when this module is loaded STANDALONE -- the diagnostics CLI and
    tests/test_comfyui_version_compat.py load it by path without the package.
    Importing comfy_ready at module top would make every standalone load fail
    with ImportError, so standalone probes /system_stats on default port 8188."""
    try:
        from . import comfy_ready as _cr
        from .utils import get_comfyui_port as _gcp
        return _cr, _gcp
    except ImportError:
        return None, None


class ComfyUIGeneration(Enum):
    """Major ComfyUI version generations."""
    UNKNOWN = "unknown"
    LEGACY = "0.1.x"       # Pre-versioning, very old
    EARLY = "0.2.x"        # Early versioning, /system_stats exists
    STABLE = "0.3.x"       # Stable, most users, pre-V3 node schema
    MODERN = "0.4.x+"      # Current, V3 node schema support


@dataclass
class VersionInfo:
    """Detected ComfyUI version information."""
    generation: ComfyUIGeneration
    version_string: Optional[str] = None        # e.g. "0.3.10"
    python_version: Optional[str] = None
    os_info: Optional[str] = None
    device_name: Optional[str] = None           # GPU name from /system_stats
    device_type: Optional[str] = None           # "cuda", "mps", "cpu"
    vram_total_mb: int = 0
    vram_free_mb: int = 0
    has_frontend_version: bool = False
    frontend_version: Optional[str] = None
    raw_system_stats: Optional[dict] = None
    detected_at: float = field(default_factory=time.time)

    @property
    def supports_modern_ws(self) -> bool:
        """Whether ComfyUI's /ws progress events are available (feature probe)."""
        return _probe_ws_progress() is not False

    @property
    def supports_preview(self) -> bool:
        """Whether latent previews during generation are available (feature probe)."""
        return _probe_preview() is not False

    @property
    def supports_system_stats(self) -> bool:
        """Whether /system_stats answered during detection."""
        return self.raw_system_stats is not None

    @property
    def is_job_capable(self) -> bool:
        """Kept for API compatibility. Job readiness is decided live by
        core.comfy_ready, never by version, so this is always True."""
        return True

    def to_dict(self) -> dict:
        """Serialize for transmission to backend."""
        return {
            "generation": self.generation.value,
            "version_string": self.version_string,
            "python_version": self.python_version,
            "os": self.os_info,
            "device_name": self.device_name,
            "device_type": self.device_type,
            "vram_total_mb": self.vram_total_mb,
            "vram_free_mb": self.vram_free_mb,
            "has_frontend_version": self.has_frontend_version,
            "frontend_version": self.frontend_version,
        }


@dataclass
class FeatureSupport:
    """What features are available for this ComfyUI version."""
    job_execution: bool = True
    websocket_progress: bool = True
    image_preview: bool = True
    detailed_telemetry: bool = True
    warnings: list = field(default_factory=list)
    blockers: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "job_execution": self.job_execution,
            "websocket_progress": self.websocket_progress,
            "image_preview": self.image_preview,
            "detailed_telemetry": self.detailed_telemetry,
        }


# ---------------------------------------------------------------------------
# Version Detection (synchronous, thread-safe)
# ---------------------------------------------------------------------------

# Cache TTL: 30 minutes — allows detecting version upgrades without hammering
_CACHE_TTL = 30 * 60

_cached_version: Optional[VersionInfo] = None
_cached_features: Optional[FeatureSupport] = None
_cache_lock = threading.Lock()


def detect_version(
    comfyui_port: Optional[int] = None,
    force_refresh: bool = False,
) -> VersionInfo:
    """
    Detect ComfyUI version. Thread-safe, cached with TTL.

    Args:
        comfyui_port: Port ComfyUI is running on.
        force_refresh: If True, bypass cache.

    Returns:
        VersionInfo with detected version details.
    """
    global _cached_version

    with _cache_lock:
        if (
            not force_refresh
            and _cached_version is not None
            and (time.time() - _cached_version.detected_at) < _CACHE_TTL
        ):
            return _cached_version

    # The port comes from the ONE port master, never a hardcoded
    # 8188 (a Desktop install on 8000 would re-probe a dead port). A
    # non-forced call only touches the network once the readiness gate has
    # latched; before that the in-process version is returned without HTTP.
    _cr, _gcp = _readiness()
    if comfyui_port is None:
        comfyui_port = _gcp() if _gcp is not None else 8188
    probe_http = force_refresh or _cr is None or _cr.has_served(comfyui_port)

    # Detect outside lock (HTTP calls are slow)
    version = _do_detect(comfyui_port, probe_http=probe_http)

    global _cached_features
    with _cache_lock:
        # Cache only a COMPLETE result (the server answered). A partial result
        # -- taken before ComfyUI bound its port -- is returned but not cached,
        # so the next caller re-probes instead of inheriting it for 30 minutes.
        if version.raw_system_stats is not None:
            _cached_version = version
        else:
            _cached_version = None
        _cached_features = None

    return version


def get_feature_support(version: Optional[VersionInfo] = None) -> FeatureSupport:
    """
    Determine feature support for a given or cached version.
    """
    global _cached_features

    if version is None:
        with _cache_lock:
            version = _cached_version

    if version is None:
        # Never detected: capabilities are not version-gated, so detection
        # state does not change them. Feature-probe exactly as for a detected one.
        version = VersionInfo(generation=ComfyUIGeneration.UNKNOWN)

    with _cache_lock:
        if _cached_features is not None and version is _cached_version:
            return _cached_features

    features = _compute_features(version)

    with _cache_lock:
        if version is _cached_version:
            _cached_features = features

    return features


def invalidate_cache() -> None:
    """Force re-detection on next call. Call after known ComfyUI restart."""
    global _cached_version, _cached_features
    with _cache_lock:
        _cached_version = None
        _cached_features = None


# ---------------------------------------------------------------------------
# Internal detection logic
# ---------------------------------------------------------------------------


def _do_detect(port: int, probe_http: bool = True) -> VersionInfo:
    """Resolve the version from the ONE in-process master; enrich from /system_stats."""
    local_version = _read_version_in_process() or _read_version_file()

    stats = _query_system_stats(f"http://127.0.0.1:{port}") if probe_http else None
    if stats is None:
        # ComfyUI's HTTP server is not answering (typically: still importing
        # custom nodes). The version is still known in-process.
        return VersionInfo(
            generation=(
                _generation_from_version_string(local_version)
                if local_version else ComfyUIGeneration.UNKNOWN
            ),
            version_string=local_version,
            detected_at=time.time(),
        )

    # The in-process value is the master; /system_stats only fills a gap.
    version_string = local_version or stats.version_string
    stats.version_string = version_string
    if version_string:
        stats.generation = _generation_from_version_string(version_string)
    return stats


def _read_version_in_process() -> Optional[str]:
    """The version ComfyUI itself imported. comcon-node runs in-process."""
    try:
        import comfyui_version as mod   # the module ComfyUI itself imported (sys.modules first)
        v = getattr(mod, "__version__", None)
        if not v:
            return None
        return str(v).strip() or None
    except Exception as exc:
        diag.debug("[Comcon-Version] in-process comfyui_version unavailable: %s", exc)
        return None


def _find_comfyui_root(start: Optional[str] = None) -> Optional[str]:
    """Walk up from this package to the directory holding ComfyUI's main.py."""
    here = start or os.path.dirname(os.path.abspath(__file__))
    for _ in range(6):
        if os.path.isfile(os.path.join(here, "comfyui_version.py")):
            return here
        parent = os.path.dirname(here)
        if parent == here:
            break
        here = parent
    return None


def _read_version_file(start: Optional[str] = None) -> Optional[str]:
    """Read comfyui_version.py from ComfyUI's root (fallback to the in-process read)."""
    try:
        root = _find_comfyui_root(start)
        if root is None:
            # custom_nodes is often a symlink into another tree; resolve it.
            real = os.path.realpath(start or os.path.dirname(os.path.abspath(__file__)))
            if real != (start or os.path.dirname(os.path.abspath(__file__))):
                root = _find_comfyui_root(real)
        if root is None:
            return None
        with open(os.path.join(root, "comfyui_version.py"), "r", encoding="utf-8") as f:
            for line in f:
                if line.strip().startswith("__version__"):
                    return line.split("=", 1)[1].strip().strip('"').strip("'") or None
    except Exception as exc:
        diag.debug("[Comcon-Version] Failed to read comfyui_version.py: %s", exc)
    return None


def _query_system_stats(base_url: str) -> Optional[VersionInfo]:
    """Query /system_stats and parse version info."""
    try:
        req = urllib.request.Request(
            f"{base_url}/system_stats",
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8"))
            return _parse_system_stats(data)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            # Very old version — /system_stats doesn't exist
            return VersionInfo(
                generation=ComfyUIGeneration.LEGACY,
                detected_at=time.time(),
            )
        diag.debug("[Comcon-Version] /system_stats HTTP %d", exc.code)
        return None
    except Exception as exc:
        diag.debug("[Comcon-Version] /system_stats error: %s", exc)
        return None


def _parse_system_stats(data: dict) -> VersionInfo:
    """Parse /system_stats response into VersionInfo."""
    system = data.get("system", {})
    devices = data.get("devices", [])

    python_version = system.get("python_version")
    os_info = system.get("os")

    # Device info
    device_name = None
    device_type = None
    vram_total = 0
    vram_free = 0
    if devices:
        dev = devices[0]
        device_name = dev.get("name", "")
        device_type = dev.get("type", "")
        vram_total = dev.get("vram_total", 0)
        vram_free = dev.get("vram_free", 0)
        # Convert bytes to MB
        if vram_total > 1_000_000:
            vram_total = round(vram_total / (1024 * 1024))
        if vram_free > 1_000_000:
            vram_free = round(vram_free / (1024 * 1024))

    # Determine generation from response structure
    has_frontend_version = "required_frontend_version" in data
    frontend_version = data.get("required_frontend_version")
    comfyui_version = system.get("comfyui_version")

    if has_frontend_version:
        generation = ComfyUIGeneration.MODERN
        version_string = comfyui_version or frontend_version
    elif comfyui_version:
        generation = ComfyUIGeneration.STABLE
        version_string = comfyui_version
    elif python_version:
        # Has system_stats but no version — early 0.2.x or 0.3.x
        generation = ComfyUIGeneration.EARLY
        version_string = None
    else:
        generation = ComfyUIGeneration.EARLY
        version_string = None

    return VersionInfo(
        generation=generation,
        version_string=version_string,
        python_version=python_version,
        os_info=os_info,
        device_name=device_name,
        device_type=device_type,
        vram_total_mb=vram_total,
        vram_free_mb=vram_free,
        has_frontend_version=has_frontend_version,
        frontend_version=frontend_version,
        raw_system_stats=data,
        detected_at=time.time(),
    )


def _probe_object_info(base_url: str) -> bool:
    """Check if /object_info responds — confirms ComfyUI is running."""
    try:
        req = urllib.request.Request(f"{base_url}/object_info", method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except Exception as exc:
        diag.debug("[Comcon-Version] /object_info probe failed: %s", exc)
        return False


def _generation_from_version_string(version: str) -> ComfyUIGeneration:
    """Determine generation from a version string like '0.3.10'."""
    try:
        parts = version.strip().lstrip("vV").split(".")
        major = int(parts[0])
        minor = int(parts[1]) if len(parts) > 1 else 0

        if major == 0 and minor <= 1:
            return ComfyUIGeneration.LEGACY
        if major == 0 and minor == 2:
            return ComfyUIGeneration.EARLY
        if major == 0 and minor == 3:
            return ComfyUIGeneration.STABLE
        if major == 0 and minor >= 4:
            return ComfyUIGeneration.MODERN
        if major >= 1:
            return ComfyUIGeneration.MODERN
    except (ValueError, IndexError) as exc:
        diag.debug("[Comcon-Version] Could not parse version string %r: %s", version, exc)
    # Unparseable (e.g. a git describe string): assume the modern path.
    return ComfyUIGeneration.MODERN


def _probe_ws_progress() -> Optional[bool]:
    """Does this ComfyUI emit /ws progress events? None = cannot tell here.

    Feature probe, not a version check: the event channel is
    PromptServer.send_sync, which every ComfyUI that serves /ws has.
    """
    try:
        from server import PromptServer  # ComfyUI; absent outside the process
    except Exception:
        return None
    return callable(getattr(PromptServer, "send_sync", None))


def _probe_preview() -> Optional[bool]:
    """Does this ComfyUI produce latent previews? None = cannot tell here."""
    try:
        import importlib.util as _iu
        from server import PromptServer  # noqa: F401 -- only inside ComfyUI
    except Exception:
        return None
    try:
        return _iu.find_spec("latent_preview") is not None
    except Exception as exc:
        diag.debug("[Comcon-Version] preview probe inconclusive: %s", exc)
        return None


def _compute_features(version: VersionInfo) -> FeatureSupport:
    """Feature support from live probes. The version is never consulted.

    An inconclusive probe (None) assumes the modern path; a warning is emitted
    only when a probe POSITIVELY finds the API missing, and it says what Comcon
    actually does instead -- never "update ComfyUI to <old version>".
    """
    warnings = []
    ws_probe = _probe_ws_progress()
    preview_probe = _probe_preview()

    if ws_probe is False:
        warnings.append(
            "This ComfyUI does not expose live progress events; Comcon will "
            "track jobs through ComfyUI's history instead (progress updates at "
            "completion)."
        )
    if preview_probe is False:
        warnings.append(
            "This ComfyUI has no latent-preview module; images will appear when "
            "each job finishes rather than while it renders."
        )

    return FeatureSupport(
        job_execution=True,
        websocket_progress=ws_probe is not False,
        image_preview=preview_probe is not False,
        detailed_telemetry=version.raw_system_stats is not None,
        warnings=warnings,
        blockers=[],
    )
