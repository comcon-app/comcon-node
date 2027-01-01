# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""WORKER_HELLO handshake + GPU detection + ComfyUI node-registry sync.

Public functions:
- detect_gpu(comfyui_url, max_attempts=5, delay=2.0) -> str
    Query ComfyUI /system_stats and return a normalised GPU name.
- build_and_send_hello(worker_token, comfyui_url, os_label) -> None
    Detect GPU + ComfyUI version then send the signed WORKER_HELLO frame.
    Schedules retries with longer delays if GPU detection fails initially.
- sync_object_info(worker_token, server_url) -> None
    POST the ComfyUI /object_info node registry to /api/worker/sync-registry.

These run as one-shot tracked threads spawned from websocket._on_open.

NODE-1 sub-commit 3 of 5: extracted from transport.py (lines ~106–301).
"""

from __future__ import annotations

import gzip
import json
import threading
import re
import time
import urllib.request
import urllib.error

from ..core.state import diag, COMCON_VERSION, ws_send
from ..core.config import load_config, save_config_field
from ..core.utils import get_comfyui_port, build_os_name, build_cpu_model, get_total_ram_mb
from ..core import state
from ..core.worker_headers import worker_auth_headers
from ..core import version_compat
from ..core import comfy_ready
from ..core.comfy_http import api_path, comfy_url

# How long the first WORKER_HELLO waits for ComfyUI to answer before it is sent
# without GPU/version and completed later (the WS must not wait on other nodes).
_HELLO_READY_GRACE_S = 10.0

# Strictly increasing whole-second HELLO timestamps for this process.
_last_hello_ts = 0
_hello_ts_lock = threading.Lock()
_HELLO_TS_BACKSTEP_S = 2.0


def _next_hello_ts(now_fn=None, sleeper=None) -> int:
    """A HELLO timestamp strictly greater than the previous one -- when possible.

    Sleeps at most ~1 s (never post-dates, so the value stays inside the backend
    freshness window). If the wall clock has stepped BACKWARDS by
    more than _HELLO_TS_BACKSTEP_S (e.g. a dual-boot UTC/local skew corrected
    right after boot), the current time is accepted and the sequence restarts
    from it. Waiting out the step would block every HELLO for its whole size
    (reproduced: 10801 s); a rare nonce collision costs one 1013 reconnect."""
    global _last_hello_ts
    now_fn = now_fn or time.time
    sleeper = sleeper or time.sleep
    with _hello_ts_lock:
        now = now_fn()
        ts = int(now)
        if ts <= _last_hello_ts and (_last_hello_ts - now) <= _HELLO_TS_BACKSTEP_S:
            sleeper(min(1.0, max(0.05, (_last_hello_ts + 1) - now)))
            now = now_fn()
            ts = int(now)
        _last_hello_ts = ts
        return ts


__all__ = [
    "detect_gpu",
    "build_and_send_hello",
    "sync_object_info",
    "learn_worker_id_from_ack",
]


# ---------------------------------------------------------------------------
# Learn the server-assigned workers.id from HELLO_ACK
# ---------------------------------------------------------------------------


def learn_worker_id_from_ack(message) -> None:
    """Persist the server-assigned workers.id carried in a HELLO_ACK frame.

    The control-WS URL is per-worker (``/api/worker/live/{worker_id}``) so a
    sticky reverse proxy can pin the connection to one backend process. On a
    cold start the node does not yet know its server-side id, so it bootstraps
    with its machine_id; the server replies in HELLO_ACK with the canonical
    workers.id, which we persist here for the next reconnect to address the
    correct sticky URL. Non-HELLO_ACK frames and frames without a worker_id are
    ignored so this is safe to call on every inbound message.

    worker_id is a routing identifier, not a credential, so persisting it to
    comcon_config.json is fine (a refresh_token or JWT must never be persisted).
    """
    try:
        data = json.loads(message) if isinstance(message, (str, bytes, bytearray)) else message
    except (ValueError, TypeError) as exc:
        diag.debug("[Comcon] learn_worker_id_from_ack: non-JSON frame ignored: %s", exc)
        return
    if not isinstance(data, dict) or data.get("type") != "HELLO_ACK":
        return
    wid = data.get("worker_id")
    if not wid or not isinstance(wid, str):
        return
    try:
        current = load_config().get("worker_id", "")
    except Exception as exc:
        diag.debug("[Comcon] learn_worker_id_from_ack: could not read current config: %s", exc)
        current = ""
    if wid != current:
        try:
            save_config_field("worker_id", wid)
            diag.info(
                "[Comcon] Learned server-assigned worker_id=%s (persisted for sticky control-WS URL).",
                wid,
            )
        except Exception as exc:
            diag.warning("[Comcon] Could not persist learned worker_id: %s", exc)


# ---------------------------------------------------------------------------
# GPU detection
# ---------------------------------------------------------------------------


def detect_gpu(comfyui_url: str, max_attempts: int = 5, delay: float = 2.0) -> str:
    """Query ComfyUI /system_stats for GPU name. Retries for startup."""
    import re as _re
    for _attempt in range(max_attempts):
        try:
            _resp = urllib.request.urlopen(comfyui_url + api_path("/system_stats"), timeout=5)
            stats = json.loads(_resp.read())
            devices = stats.get("devices", [])
            if devices:
                _dev = devices[0]
                _raw = _dev.get("name", "")
                _dev_type = _dev.get("type", "")
                if _dev_type == "mps":
                    try:
                        import subprocess as _sp
                        _out = _sp.check_output(
                            ["sysctl", "-n", "machdep.cpu.brand_string"],
                            timeout=2, text=True
                        ).strip()
                        return _out.replace("Apple ", "") if "Apple" in _out else _out
                    except Exception as exc:
                        diag.debug("[Comcon] macOS sysctl CPU brand detection failed: %s", exc)
                        return "Apple Silicon"
                else:
                    _g = _re.sub(r"^cuda:\d+\s*", "", _raw)
                    # torch allocator decoration: " : cudaMallocAsync", " : native", ...
                    _g = _re.sub(r"\s*:\s*[A-Za-z][A-Za-z0-9_]*\s*$", "", _g)
                    for _sfx in [" (Device: 0)", " (device 0)"]:
                        _g = _g.replace(_sfx, "")
                    _g = _re.sub(r"^NVIDIA\s+GeForce\s+", "", _g)
                    _g = _re.sub(r"^NVIDIA\s+", "", _g)
                    _g = _re.sub(r"^AMD\s+Radeon\s+", "", _g)
                    _g = _re.sub(r"^AMD\s+", "", _g)
                    _g = _re.sub(r"^Intel\s+Arc\s+", "Arc ", _g)
                    return _g.strip()
        except Exception as exc:
            diag.debug("[Comcon] GPU detection from %s (attempt %d/%d): %s", comfyui_url, _attempt + 1, max_attempts, exc)
        if _attempt < max_attempts - 1:
            time.sleep(delay)
    return ""


def detect_gpu_set(comfyui_url: str) -> list:
    """Return the SORTED set of GPU device names on this box (may be empty).

    A fingerprint signal, NOT display
    copy -- `detect_gpu` above stays the single master for the human-facing
    hostname label and is untouched.

    Two deliberate differences from `detect_gpu`, both about STABILITY rather
    than looks:

      * ALL devices, not `devices[0]`. A dual-GPU rig previously fingerprinted
        identically to a single-GPU one, which is exactly the hardware a farmer
        is most likely to own.
      * SORTED, and the `cuda:<n>` index prefix stripped, so the value cannot
        change just because the driver enumerated the cards in a different order
        between boots. The rest of the name is left RAW: the cosmetic
        normalisation `detect_gpu` applies is presentation policy, and if that
        ever changes it must not silently re-key every fingerprint.

    Never raises and never retries: this rides the HELLO path, an absent value
    only lowers the fingerprint's confidence, and a worker coming online must
    not wait on it.
    """
    import re as _re
    try:
        _resp = urllib.request.urlopen(comfyui_url + api_path("/system_stats"), timeout=5)
        stats = json.loads(_resp.read())
        names = []
        for _dev in (stats.get("devices") or []):
            raw = (_dev.get("name") or "").strip()
            if not raw:
                continue
            names.append(_re.sub(r"^cuda:\d+\s*", "", raw).strip())
        return sorted(set(n for n in names if n))
    except Exception as exc:
        diag.debug("[Comcon] GPU set detection from %s failed: %s", comfyui_url, exc)
        return []


# ---------------------------------------------------------------------------
# WORKER_HELLO frame builder + sender (with GPU retry)
# ---------------------------------------------------------------------------


def worker_hostname_for(os_label: str, gpu: str) -> str:
    """THE worker identity string ("<os> - <gpu>", or the OS alone before a GPU is known) the backend reads
    as X-Worker-Hostname / the HELLO hostname. One rule for the WS hello and the poll transport."""
    return f"{os_label} - {gpu}" if gpu else os_label


def resolve_worker_hostname(os_label: str, should_abort=None) -> str:
    """The poll transport never runs the WS hello, which was the only place
    state.worker_hostname was set -- so a forced-poll worker could neither claim jobs nor sync its registry.
    This resolves it the hello's way: wait on the SAME readiness gate, detect the GPU, the same rule."""
    ready = comfy_ready.wait_until_serving(comfy_ready.STARTUP_READY_WAIT_S, should_abort=should_abort)
    gpu = detect_gpu(f"http://127.0.0.1:{get_comfyui_port()}") if ready else ""
    state.worker_hostname = worker_hostname_for(os_label, gpu)
    diag.info("[Comcon] Worker identity resolved for the poll transport: %s", state.worker_hostname)
    return state.worker_hostname


def _app_control_field():
    try:
        from ..core import app_control_report as _acr
        from ..core.config import get_data_dir as _gdd
        return _acr.hello_field(_gdd())
    except Exception as exc:
        diag.debug("[Comcon] app_control HELLO field skipped: %s", exc)
        return None


def _console_facts_field():
    try:
        from ..core import console_facts as _cf
        from ..core.config import get_data_dir as _gdd
        from ..core.proc_info import pid_definitely_alive as _alive
        return _cf.hello_field(_gdd(), _alive)
    except Exception as exc:
        diag.debug("[Comcon] console_facts HELLO field skipped: %s", exc)
        return None


def _model_allowlist_field() -> list:
    """Digests of the shipped model allowlist.json entries.
    [] on any error (then the backend sends this worker no download)."""
    try:
        from ..power_tools.node_allowlist import shipped_entry_digests
        return shipped_entry_digests()
    except Exception as exc:
        diag.warning("[Comcon] model_allowlist HELLO field skipped: %s", exc)
        return []


def build_and_send_hello(worker_token: str, comfyui_url: str, os_label: str) -> None:
    """Detect GPU + ComfyUI version, then send WORKER_HELLO (completed once ComfyUI serves)."""
    import platform as _platform
    import sys as _sys

    # This thread belongs to ONE control connection. A reconnect
    # bumps state.ws_generation and starts its own hello thread; this one must
    # then stop, not send a stale second HELLO into the new connection.
    _gen = getattr(state, "ws_generation", 0)

    def _superseded() -> bool:
        return getattr(state, "ws_generation", 0) != _gen

    def _send_hello(hostname_str, comfyui_ver=None, gpu_name=None):
        """Build and send a WORKER_HELLO with the given hostname and metadata."""
        # The backend's replay defence keys on (worker, whole-second
        # timestamp); two HELLOs in one second would be closed 1013.
        _ts = _next_hello_ts()
        _sig = ""
        try:
            import hmac as _hmac2
            import hashlib as _hashlib2
            _sig = _hmac2.new(
                worker_token.encode(), f"WORKER_HELLO:{_ts}".encode(),
                _hashlib2.sha256,
            ).hexdigest()
        except Exception as exc:
            diag.error(
                "[Comcon] HMAC signing failed — cannot send authenticated WORKER_HELLO. "
                "Check worker_token in config. Error: %s", exc
            )
            return
        _machine_id = ""
        try:
            if state.local_db is not None:
                _machine_id = state.local_db.get_machine_id()
        except Exception as exc:
            diag.debug("[Comcon] Could not retrieve machine_id for WORKER_HELLO: %s", exc)
        payload = {
            "type": "WORKER_HELLO",
            "comfyui_url": comfyui_url,
            "hostname": hostname_str,
            "version": COMCON_VERSION,
            "timestamp": _ts,
            "signature": _sig,
            "machine_id": _machine_id,
            # Duplicate-launch fence: per-ComfyUI-process boot nonce
            # (set once at node bootstrap in __init__.py). Stable across
            # control-WS reconnects, changes on a real ComfyUI restart. The
            # backend uses it to tell a control-WS flap (don't requeue the
            # still-running job) from a genuine restart. getattr guard so an
            # older bootstrap that never set it degrades to "" (legacy path).
            "launch_id": getattr(state, "launch_id", "") or "",
            "os_name": build_os_name(),
            "gpu_name": gpu_name or "",
            "python_version": _sys.version.split()[0],
            # Additive hardware telemetry (display-only).
            "cpu_model": build_cpu_model(),
            "ram_total_mb": get_total_ram_mb(),
            # Always present, so a manual (re)start sends None and the backend
            # clears the label.
            "autostarted_at": getattr(state, "autostarted_at", None),
            # Windows Smart App Control state + any
            # blocked DLLs, or None. Always present, so a HELLO with None clears
            # the dashboard note (same per-launch semantics as autostarted_at).
            "app_control": _app_control_field(),
            # Visible surface + supervisor age.
            "console_facts": _console_facts_field(),
            # Which curated models this
            # node can download (power_tools.node_allowlist.entry_digest per
            # shipped entry). Always present; [] = none.
            "model_allowlist": _model_allowlist_field(),
        }
        if comfyui_ver:
            payload["comfyui_version"] = comfyui_ver
        # Only when the install is torn.
        if getattr(state, "partial_update", False):
            payload["partial_update"] = True
        ws_send(payload)

    # Everything below reads ComfyUI's /system_stats, which only answers once
    # ComfyUI has finished importing ALL custom nodes and bound its port.
    # comcon-node connects long before that on a slow/cold start, and a fixed
    # retry window would expire and report "version unknown" and no GPU. Wait
    # briefly on the ONE readiness gate; if ComfyUI is still loading, send the
    # HELLO now (the connection must not wait on other custom nodes) and
    # complete it from a full wait below.
    # Never pin a port read before ComfyUI binds -- the gate re-derives it
    # from the SSOT (bound port, else ComfyUI's configured --port) each round.
    _ready = comfy_ready.wait_until_serving(_HELLO_READY_GRACE_S, should_abort=_superseded)
    if _superseded():
        return
    _port = get_comfyui_port()
    comfyui_url = f"http://127.0.0.1:{_port}"

    def _detect_all():
        gpu = detect_gpu(comfyui_url) if _ready else ""
        ver = None
        try:
            vi = version_compat.detect_version(_port, force_refresh=True)
            ver = vi.to_dict()
            if vi.version_string:
                diag.debug("[Comcon] ComfyUI version: %s", vi.version_string)
            else:
                diag.debug("[Comcon] ComfyUI version not resolvable yet")
            if _ready:
                for _w in version_compat.get_feature_support(vi).warnings:
                    diag.warning("[Comcon] %s", _w)
        except Exception as _exc:
            diag.debug("[Comcon] Version detection failed: %s", _exc)
        return gpu, ver

    _gpu, _comfyui_version = _detect_all()
    _full = worker_hostname_for(os_label, _gpu)
    state.worker_hostname = _full
    if _gpu:
        diag.debug("[Comcon] Detected GPU: %s -> hostname: %s", _gpu, _full)
    elif _ready:
        diag.debug("[Comcon] Could not detect GPU from %s/system_stats", comfyui_url)
    else:
        diag.debug(
            "[Comcon] ComfyUI is still loading its custom nodes; this worker's "
            "GPU and details will be filled in as soon as ComfyUI starts serving."
        )

    # Send initial WORKER_HELLO
    _send_hello(_full, _comfyui_version, gpu_name=_gpu or "")

    if _ready:
        return

    # ComfyUI was still loading: wait on the same gate (no fixed retry budget
    # -- a cold boot can take minutes), then re-detect and re-send ONE hello.
    _ready = comfy_ready.wait_until_serving(
        comfy_ready.STARTUP_READY_WAIT_S, should_abort=_superseded,
    )
    if _superseded():
        diag.debug("[Comcon] Hello completion dropped: a newer connection owns the HELLO")
        return
    # The port is final once ComfyUI serves -- re-derive port AND URL.
    _port = get_comfyui_port()
    comfyui_url = f"http://127.0.0.1:{_port}"
    if not _ready:
        diag.warning(
            "[Comcon] ComfyUI never started serving on port %s; worker details "
            "remain incomplete until the next reconnect.", _port,
        )
        return
    _gpu, _comfyui_version = _detect_all()
    _updated = worker_hostname_for(os_label, _gpu)
    if _gpu:
        diag.debug("[Comcon] Detected GPU: %s -> hostname: %s", _gpu, _updated)
    else:
        diag.debug("[Comcon] Could not detect GPU from %s/system_stats", comfyui_url)
    state.worker_hostname = _updated
    _send_hello(_updated, _comfyui_version, gpu_name=_gpu or "")


# ---------------------------------------------------------------------------
# ComfyUI node registry sync
# ---------------------------------------------------------------------------

# Node-side skip-unchanged guard: last hash successfully POSTed to backend.
# Reset to None on process restart; None forces the first sync to always POST.
# The periodic daemon bypasses this by passing force=True every 6 h, so a
# silently evicted backend cache cannot become a permanent skip.
_last_info_hash: str | None = None
# Digest of the last POSTed checkpoint->architecture
# map. A replaced checkpoint file keeps its NAME (so /object_info and info_hash
# are unchanged) but may change architecture -- the skip guard compares both.
_last_arch_digest: str | None = None

# Wall-clock of the last sync that completed without error (POSTed OR skipped as
# unchanged). 0.0 means "never synced in this process", which must always sync.
_last_sync_ok_at: float = 0.0

# Reconnect GET-cooldown.
#
# The skip-unchanged guard below skips only the POST -- by the time it runs, the
# /object_info GET has ALREADY happened, because the hash is computed FROM the
# fetched payload. And a sync thread is spawned on EVERY WS connect
# (websocket.py), so every tunnel blip / backend rolling restart would re-run a
# full /object_info build. That build is served by ComfyUI's OWN event loop
# (server.py `get_object_info` iterates NODE_CLASS_MAPPINGS calling INPUT_TYPES()
# synchronously inside an async handler), so each one occupies the very loop that
# also serves the user's UI.
#
# MUST STAY BELOW the periodic resync floor (_REGISTRY_SYNC_BASE_S -
# _REGISTRY_SYNC_JITTER_S == 600 s) or this cooldown would start suppressing the
# periodic resync daemon itself, which is the thing that actually keeps the
# backend's registry fresh. Pinned by test_reconnect_cooldown_below_resync_floor.
_RECONNECT_GET_COOLDOWN_S = 300.0

#: Set once a server read the plain node list after refusing the gzip one.
_plain_registry_only = False


def _post_registry(url: str, payload: bytes, headers: dict) -> None:
    """POST the node list gzip-compressed (about 5 MB uncompressed; the server inflates ``X-Compressed: gzip``).
    A server that cannot read it answers 400/415/422 and gets the plain body."""
    global _plain_registry_only

    def send(data: bytes, extra: dict) -> None:
        req = urllib.request.Request(url, data=data, headers={**headers, **extra}, method="POST")
        with urllib.request.urlopen(req, timeout=15):
            pass

    if not _plain_registry_only:
        try:
            send(gzip.compress(payload, 6), {"X-Compressed": "gzip"})
            return
        except urllib.error.HTTPError as exc:
            if exc.code not in (400, 415, 422):
                raise
    send(payload, {})
    _plain_registry_only = True

# Absolute-path scrub regexes.
# Windows: any string that starts with a drive letter + backslash (C:\, D:\, etc.)
# Unix: any string that starts with /home/, /root/, or /Users/ (username-bearing roots)
_WIN_ABS_RE = re.compile(r"[A-Za-z]:[\\\/]")
_UNIX_ABS_RE = re.compile(r"/(home|root|Users)/")


def _scrub_paths(obj: object) -> object:
    """Recursively strip absolute filesystem paths from object_info values.

    Replaces Windows drive-letter paths (C:\\...) and Unix home-directory
    paths (/home/..., /root/..., /Users/...) with '[path]'. Relative model
    names (e.g. 'checkpoints/v1-5.safetensors') are left intact.
    """
    if isinstance(obj, str):
        if _WIN_ABS_RE.match(obj) or _UNIX_ABS_RE.match(obj):
            return "[path]"
        return obj
    if isinstance(obj, list):
        return [_scrub_paths(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _scrub_paths(v) for k, v in obj.items()}
    return obj


_UPLOAD_FLAGS = ("image_upload", "audio_upload", "video_upload")


def _without_upload_lists(obj: object) -> object:
    """An input spec whose options carry an upload flag (LoadImage and friends) lists the files in ComfyUI's INPUT
    folder: that list is emptied (2.3.89, the user's own file names never leave the machine). Both combo formats:
    [[files...], {"image_upload": true}] and ["COMBO", {"options": [files...], "image_upload": true}]."""
    if isinstance(obj, dict):
        return {k: _without_upload_lists(v) for k, v in obj.items()}
    if isinstance(obj, list):
        if len(obj) >= 2 and isinstance(obj[1], dict) and any(obj[1].get(f) is True for f in _UPLOAD_FLAGS):
            opts = dict(obj[1])
            if isinstance(opts.get("options"), list):
                opts["options"] = []
            first = [] if isinstance(obj[0], list) else obj[0]
            return [first, opts] + list(obj[2:])
        return [_without_upload_lists(x) for x in obj]
    return obj


def scrub_object_info(obj: object) -> object:
    """THE scrub of the node registry before it is sent: absolute paths out, input-folder file names out."""
    return _without_upload_lists(_scrub_paths(obj))


def _canonicalize_for_hash(obj: object) -> object:
    """Return a copy of object_info with volatile widget `default` values dropped.

    The skip-unchanged guard must hash the registry SCHEMA (node types, input
    names, input types, combo option lists), not per-read cosmetic defaults.
    Several custom nodes regenerate a widget default on every INPUT_TYPES call,
    so /object_info is non-deterministic across reads: e.g. OllamaVision /
    OllamaGenerateAdvance / OllamaOptionsV2 `seed.default` (fresh random int)
    and "Cache Node" `*_suffix.default` (fresh `NNNN_cache` string). Without
    this projection sha256(json.dumps(..., sort_keys=True)) differs every
    ~12 min, the guard never matches, and the full multi-MB registry is
    re-POSTed forever.

    A widget's `default` is never part of schema identity. Combo option lists
    (model/checkpoint lists) live in the FIRST list element, not under
    `default`, so they are preserved -- a genuine model add still changes the
    hash and re-syncs. The 6 h force-push covers the negligible case of a
    node whose ONLY change between reads is a (non-volatile) default value.

    Hashing-only projection: the POSTed `object_info` payload is unchanged.
    """
    if isinstance(obj, dict):
        return {k: _canonicalize_for_hash(v) for k, v in obj.items() if k != "default"}
    if isinstance(obj, list):
        return [_canonicalize_for_hash(x) for x in obj]
    return obj


def _registry_info_hash(scrubbed_object_info: object) -> str:
    """sha256 over the canonical (schema-only) projection of scrubbed object_info.

    Stable across reads that differ only in volatile widget defaults, so the
    node-side skip-unchanged guard and the backend's write-skip (which trusts
    this hash) both stop churning on an unchanged registry.
    """
    import hashlib as _hl
    canon_json = json.dumps(_canonicalize_for_hash(scrubbed_object_info), sort_keys=True)
    return _hl.sha256(canon_json.encode()).hexdigest()


def sync_object_info(
    worker_token: str,
    server_url: str,
    *,
    force: bool = False,
) -> tuple[str | None, bool]:
    """Sync ComfyUI node registry to the backend.

    Absolute filesystem paths are stripped before hashing and POST.
    Returns (info_hash, success).  When force=False and the scrubbed hash
    matches the last successfully posted hash, the POST is skipped and
    (info_hash, True) is returned (no-op success).  success=False means the
    POST was attempted but failed.  Called both by the one-shot startup thread
    and by the periodic _registry_resync_loop daemon.
    """
    global _last_info_hash, _last_sync_ok_at, _last_arch_digest

    # Reconnect GET-cooldown. Placed BEFORE the hostname wait and the GET so a
    # reconnect storm costs nothing at all -- not the 30 s hostname wait, not the
    # 2 s settle, not the /object_info build on ComfyUI's event loop.
    #
    # force=True (the 6 h heartbeat) bypasses this unconditionally, and a
    # process that has never synced (_last_sync_ok_at == 0.0) always proceeds, so
    # neither the first sync nor the freshness heartbeat can be suppressed.
    if not force and _last_sync_ok_at > 0.0:
        _age = time.time() - _last_sync_ok_at
        if 0.0 <= _age < _RECONNECT_GET_COOLDOWN_S:
            diag.debug(
                "[Comcon] Registry sync skipped: synced %.0fs ago (<%.0fs cooldown); "
                "not re-fetching /object_info on reconnect",
                _age, _RECONNECT_GET_COOLDOWN_S,
            )
            return (_last_info_hash, True)

    # Wait for WORKER_HELLO to resolve hostname
    for _hw in range(30):
        if state.worker_hostname:
            break
        time.sleep(1)
    else:
        diag.warning("[Comcon] Registry sync skipped: hostname never resolved")
        return (None, False)

    # Wait on the ONE readiness gate instead of a fixed guess -- on a cold
    # boot a fixed wait can give up before ComfyUI binds its port, leaving the
    # backend registry stale.
    if not comfy_ready.wait_until_serving(comfy_ready.STARTUP_READY_WAIT_S):
        diag.warning("[Comcon] Registry sync skipped: ComfyUI is not serving")
        return (None, False)
    for _attempt in range(3):
        try:
            port = get_comfyui_port()
            url = comfy_url("/object_info", port)
            with urllib.request.urlopen(url, timeout=30) as resp:
                oi = json.loads(resp.read().decode("utf-8"))

            # Strip absolute filesystem paths BEFORE hashing
            # and BEFORE POST so machine-identifying paths never reach the server.
            oi = scrub_object_info(oi)

            # Hash the schema-only projection (volatile widget defaults dropped)
            # so an unchanged registry produces a stable hash across reads. See
            # _canonicalize_for_hash / test_registry_hash_stability.py.
            info_hash = _registry_info_hash(oi)

            # Each checkpoint's architecture
            # read from its safetensors HEADER (never a pickle, never the model),
            # cached per file; keyed by the same names /object_info lists. None =
            # not inside ComfyUI -> the field is omitted (backend: name fallback).
            from ..core.checkpoint_arch import installed_checkpoint_architectures
            archs = installed_checkpoint_architectures()
            arch_digest = (json.dumps(archs, sort_keys=True) if archs is not None else "")

            # Node-side skip-unchanged guard (force bypasses every 6 h).
            if not force and info_hash == _last_info_hash and arch_digest == _last_arch_digest:
                diag.debug(
                    "[Comcon] Registry unchanged (hash=%s...), skipping POST",
                    info_hash[:8],
                )
                _last_sync_ok_at = time.time()
                return (info_hash, True)

            body = {
                "object_info": oi,
                "extensions": {},
                "info_hash": info_hash,
            }
            if archs is not None:
                body["checkpoint_architectures"] = archs
            payload = json.dumps(body).encode("utf-8")
            cfg = load_config()
            sync_url = cfg.get("server_url", "").rstrip("/") + "/api/worker/sync-registry"
            _headers = worker_auth_headers(cfg.get("worker_token", ""), {"Content-Type": "application/json"})
            _post_registry(sync_url, payload, _headers)
            diag.debug("[Comcon] Synced node registry: %d node types", len(oi))
            _last_info_hash = info_hash
            _last_arch_digest = arch_digest
            _last_sync_ok_at = time.time()
            return (info_hash, True)
        except urllib.error.HTTPError as exc:
            # AUTH-FIX-3J follow-up: fast-fail on Cloudflare 403. Worker 1's IP
            # gets a temporary "bad reputation" flag from accumulated burst
            # patterns (pre-AUTH-FIX-3I dedup). Retrying 3× in the same minute
            # reinforces the flag — return immediately so the IP can heal.
            if exc.code == 403:
                diag.warning("[Comcon] sync-registry 403 from CF -- skipping retries (IP reputation will heal faster without them)")
                return (None, False)
            if _attempt < 2:
                diag.debug("[Comcon] Sync registry attempt %d failed: %s - retrying in 10s", _attempt + 1, exc)
                time.sleep(10)
            else:
                diag.warning("[Comcon] Failed to sync node registry: %s", exc)
        except Exception as exc:
            if _attempt < 2:
                diag.debug("[Comcon] Sync registry attempt %d failed: %s - retrying in 10s", _attempt + 1, exc)
                time.sleep(10)
            else:
                diag.warning("[Comcon] Failed to sync node registry: %s", exc)
    return (None, False)
