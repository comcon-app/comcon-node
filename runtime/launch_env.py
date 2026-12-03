# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""
comcon-node/runtime/launch_env.py
=================================
The ONE rule for a ComfyUI launch environment's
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


# --- 2.3.89: the relaunch environment is an ALLOW list (Comfy registry review; OPS security read §3) -----------------
# comcon_supervisor.json used to copy the whole environment minus a deny list, which kept e.g. AWS_ACCESS_KEY_ID or a
# DATABASE_URL with a password on disk. Now ONLY these names come back on a relaunch (the supervisor overlays them on
# its own environment, so the OS basics are always there): exact names, then name prefixes. A name that still looks
# like a secret is dropped even when allowed, and a proxy URL that carries a user name / password is dropped.
ENV_SNAPSHOT_ALLOW = (
    # OS + shell
    "PATH", "PATHEXT", "HOME", "USER", "USERNAME", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TZ", "TMP", "TEMP",
    "TMPDIR", "DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "SYSTEMROOT", "WINDIR", "COMSPEC",
    "SYSTEMDRIVE", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "HOMEDRIVE", "HOMEPATH", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "PUBLIC", "ALLUSERSPROFILE",
    "COMPUTERNAME", "LD_LIBRARY_PATH", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    # Python / environments
    "VIRTUAL_ENV",
    # caches the user pointed elsewhere
    "TRANSFORMERS_CACHE",
    # Comcon's own dev opt-in (must survive a relaunch)
    "COMCON_ALLOW_INSECURE_SERVER",
)
ENV_SNAPSHOT_ALLOW_PREFIXES = (
    "LC_", "XDG_", "PYTHON", "CONDA", "CUDA", "NVIDIA_", "HIP_", "ROCM", "ROCR_", "HSA_", "PYTORCH_", "TORCH",
    "HF_", "HUGGINGFACE_HUB_", "XFORMERS", "OMP_", "MKL_", "KMP_", "DYLD_", "COMFYUI_",
)
_SECRET_WORDS = ("token", "secret", "password", "passwd", "api_key", "apikey", "auth", "credential", "private",
                 "_key", "_pass")


def _env_name_allowed(name: str) -> bool:
    if name not in ENV_SNAPSHOT_ALLOW and not name.upper().startswith(ENV_SNAPSHOT_ALLOW_PREFIXES):
        return False
    lower = name.lower()
    return not any(w in lower for w in _SECRET_WORDS)


def snapshot_env(environ) -> dict:
    """THE relaunch environment written to comcon_supervisor.json: allow-listed names only (ENV_SNAPSHOT_ALLOW +
    ENV_SNAPSHOT_ALLOW_PREFIXES), never a secret-looking name, never a proxy URL with credentials, never ComfyUI's
    own allocator entry."""
    out = {}
    for name, value in dict(environ).items():
        if not _env_name_allowed(name):
            continue
        if name.lower().endswith("_proxy") and "@" in str(value):
            continue
        out[name] = value
    return strip_comfy_alloc_entry(out)
