# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""Comcon config file I/O — load/save + one-time data-dir migration.

Runs the data-dir migration (node-dir → AppData) at import time. Optional
dependency probes (websocket-client, httpx) live in core/backends.py; import them from there if you need WS_BACKEND /
HTTP_BACKEND or the lazy module accessors.
"""

import json
import os
import platform
import shutil
import time

from .state import diag, _config_lock


__all__ = [
    # Data dir
    "get_data_dir",
    "CONFIG_PATH",
    # Config I/O
    "load_config",
    "save_config_field",
]


# ---------------------------------------------------------------------------
# Data directory — platform AppData, survives reinstall/update
# ---------------------------------------------------------------------------
# NOTE: this file lives in comcon-node/core/, so the node root is two
# dirname() hops up from __file__.
_NODE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get_data_dir() -> str:
    """Return the platform-appropriate persistent data directory for Comcon.

    - Windows: %APPDATA%/Comcon/
    - macOS:   ~/Library/Application Support/Comcon/
    - Linux:   $XDG_CONFIG_HOME/Comcon/  (default ~/.config/Comcon/)

    The directory is created if it does not exist.
    """
    system = platform.system()
    if system == "Windows":
        base = os.environ.get("APPDATA", os.path.expanduser("~/AppData/Roaming"))
        data_dir = os.path.join(base, "Comcon")
    elif system == "Darwin":
        data_dir = os.path.join(os.path.expanduser("~"), "Library", "Application Support", "Comcon")
    else:
        # Linux / other Unix
        base = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
        data_dir = os.path.join(base, "Comcon")

    os.makedirs(data_dir, exist_ok=True)
    return data_dir


def _is_breadcrumb(path: str) -> bool:
    """Check if a JSON file is a migration breadcrumb (contains _moved_to key)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return isinstance(data, dict) and "_moved_to" in data
    except (OSError, json.JSONDecodeError, ValueError):
        return False


def _write_breadcrumb(old_path: str, new_path: str) -> None:
    """Leave a breadcrumb JSON at the old location pointing to the new one."""
    try:
        breadcrumb = {
            "_moved_to": new_path,
            "_notice": "Comcon data has moved to a persistent location. This file is safe to delete.",
        }
        with open(old_path, "w", encoding="utf-8") as f:
            json.dump(breadcrumb, f, indent=2)
    except OSError as exc:
        diag.debug("[Comcon] Could not write breadcrumb at %s: %s", old_path, exc)


def _migrate_data_dir() -> None:
    """One-time migration: copy config and DB from node dir to AppData.

    Rules:
    - NEVER overwrite existing files at the new location.
    - Skip breadcrumb files (files containing _moved_to key).
    - Copy DB WAL/SHM files alongside the main DB.
    - Leave breadcrumb JSON at old config location.
    """
    data_dir = get_data_dir()

    # --- Migrate config ---
    old_config = os.path.join(_NODE_DIR, "comcon_config.json")
    new_config = os.path.join(data_dir, "comcon_config.json")

    if os.path.isfile(old_config) and not _is_breadcrumb(old_config):
        if not os.path.isfile(new_config):
            try:
                shutil.copy2(old_config, new_config)
                diag.info("[Comcon] Migrated config to %s", new_config)
            except OSError as exc:
                diag.error("[Comcon] Failed to migrate config: %s", exc)
                return  # don't write breadcrumb if copy failed
        # Leave breadcrumb at old location (even if new already existed)
        _write_breadcrumb(old_config, new_config)

    # --- Migrate DB ---
    old_db = os.path.join(_NODE_DIR, "comcon_local.db")
    new_db = os.path.join(data_dir, "comcon_local.db")

    if os.path.isfile(old_db) and not os.path.isfile(new_db):
        try:
            shutil.copy2(old_db, new_db)
            # Also copy WAL and SHM files if they exist
            for suffix in ("-wal", "-shm"):
                old_extra = old_db + suffix
                if os.path.isfile(old_extra):
                    shutil.copy2(old_extra, new_db + suffix)
            diag.info("[Comcon] Migrated database to %s", new_db)
        except OSError as exc:
            diag.error("[Comcon] Failed to migrate database: %s", exc)


# A worker_token that means "not signed in": the default config's placeholder,
# older spellings of it, and empty. The one list (supervisor.py keeps a stand-alone
# twin, pinned equal by tests/test_nodepub_placeholder_token.py).
PLACEHOLDER_TOKENS = frozenset({"", "paste-your-token-here", "your-token-here", "placeholder"})


def is_placeholder_token(token) -> bool:
    """True when `token` is empty or a placeholder, i.e. this machine is not signed in."""
    return not token or token in PLACEHOLDER_TOKENS


DEFAULT_SERVER_URL = "https://comcon.run"
# server_url values that mean "not set": the default config's and older examples.
PLACEHOLDER_SERVER_URLS = frozenset({"", "https://your-comcon-server.com", "https://cloud.comcon.io"})
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# Shown by the panel (and logged) when server_url is not https.
INSECURE_SERVER_MESSAGE = (
    "Comcon needs a secure (https) server address. Check server_url in comcon_config.json."
)


def server_url_is_secure(url) -> bool:
    """https/wss, or http/ws to this machine (a local development server).

    COMCON_ALLOW_INSECURE_SERVER=1 also allows plain http to another host, for a
    development server on the LAN; never set it for comcon.run.
    """
    import urllib.parse
    parts = urllib.parse.urlsplit(str(url or "").strip())
    if parts.scheme in ("https", "wss") and parts.hostname:
        return True
    if parts.scheme in ("http", "ws") and parts.hostname:
        if parts.hostname in _LOCAL_HOSTS:
            return True
        return os.environ.get("COMCON_ALLOW_INSECURE_SERVER", "").strip() == "1"
    return False


def resolve_server_url(cfg: dict, save_default: bool = False):
    """The server base URL to call (no trailing slash), or None when it is not secure.

    A missing or placeholder server_url means the default (saved to the config when
    `save_default`, so the next start uses it too).
    """
    url = str(cfg.get("server_url") or "").strip().rstrip("/")
    if url in PLACEHOLDER_SERVER_URLS:
        if save_default:
            save_config_field("server_url", DEFAULT_SERVER_URL)
        return DEFAULT_SERVER_URL
    if not server_url_is_secure(url):
        diag.warning("[Comcon] server_url refused (not https): %s", url)
        return None
    return url


def open_private(path: str):
    """Open `path` for writing as a fresh file only this user can read.

    Created with mode 0600 from the first byte (POSIX), so a secret written into
    it is never world-readable, not even for the moment before a chmod. On
    Windows the per-user data folder already limits access.
    """
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    return os.fdopen(fd, "w", encoding="utf-8")


def _ensure_default_config() -> None:
    """Create a default config file at the AppData location for fresh installs.

    Only creates if no config exists at either old or new location.
    """
    data_dir = get_data_dir()
    new_config = os.path.join(data_dir, "comcon_config.json")
    old_config = os.path.join(_NODE_DIR, "comcon_config.json")

    # Don't create if config exists anywhere (including breadcrumbs — they mean migration happened)
    if os.path.isfile(new_config) or os.path.isfile(old_config):
        return

    default = {
        "server_url": "https://comcon.run",
        "worker_token": "paste-your-token-here",
        "user_email": "",
        "_notice": "Edit server_url and worker_token to connect to your Comcon server.",
    }
    try:
        with open_private(new_config) as f:
            json.dump(default, f, indent=2)
        diag.debug("[Comcon] Created default config at %s", new_config)
    except OSError as exc:
        diag.error("[Comcon] Could not create default config: %s", exc)


# Run migration at import time (before any threads start)
if os.environ.get("COMCON_DEBUG"):
    _debug_cfg = os.path.join(get_data_dir(), "comcon_config.json")
    diag.debug("[Comcon-DEBUG] PRE-MIGRATION: config exists=%s", os.path.isfile(_debug_cfg))
    if os.path.isfile(_debug_cfg):
        try:
            with open(_debug_cfg, "r") as _df:
                _dc = json.load(_df)
            diag.debug("[Comcon-DEBUG] PRE-MIGRATION: server_url=%s", _dc.get("server_url", "?"))
        except Exception as _de:
            diag.debug("[Comcon-DEBUG] PRE-MIGRATION: read error: %s", _de)

try:
    _migrate_data_dir()
except Exception as _migrate_err:
    diag.warning("[Comcon] Data dir migration failed -- %s. Using existing path.", _migrate_err)

if os.environ.get("COMCON_DEBUG"):
    _debug_cfg = os.path.join(get_data_dir(), "comcon_config.json")
    diag.debug("[Comcon-DEBUG] POST-MIGRATION: config exists=%s", os.path.isfile(_debug_cfg))
    if os.path.isfile(_debug_cfg):
        try:
            with open(_debug_cfg, "r") as _df:
                _dc = json.load(_df)
            diag.debug("[Comcon-DEBUG] POST-MIGRATION: server_url=%s", _dc.get("server_url", "?"))
        except Exception as _de:
            diag.debug("[Comcon-DEBUG] POST-MIGRATION: read error: %s", _de)
    _old_cfg_debug = os.path.join(_NODE_DIR, "comcon_config.json")
    diag.debug("[Comcon-DEBUG] OLD config exists=%s, _NODE_DIR=%s", os.path.isfile(_old_cfg_debug), _NODE_DIR)

# uninstall.py sets COMCON_UNINSTALL=1: it must not create the file it is removing.
if os.environ.get("COMCON_UNINSTALL") != "1":
    _ensure_default_config()

if os.environ.get("COMCON_DEBUG"):
    _debug_cfg = os.path.join(get_data_dir(), "comcon_config.json")
    diag.debug("[Comcon-DEBUG] POST-ENSURE: config exists=%s", os.path.isfile(_debug_cfg))
    if os.path.isfile(_debug_cfg):
        try:
            with open(_debug_cfg, "r") as _df:
                _dc = json.load(_df)
            diag.debug("[Comcon-DEBUG] POST-ENSURE: server_url=%s", _dc.get("server_url", "?"))
        except Exception as _de:
            diag.debug("[Comcon-DEBUG] POST-ENSURE: read error: %s", _de)


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

_OLD_CONFIG_PATH = os.path.join(_NODE_DIR, "comcon_config.json")
CONFIG_PATH = os.path.join(get_data_dir(), "comcon_config.json")


# A concurrent atomic write (save_config_field writes a .tmp then os.replace)
# can make a simultaneous read fail transiently - a Windows sharing violation
# (OSError) while the replace is in flight, or a JSONDecodeError if a reader ever
# catches a half-written file. Returning {} on the first blip would wrongly
# disable the node, so the read retries a few times before giving up.
_CONFIG_READ_ATTEMPTS = 3
_CONFIG_READ_RETRY_DELAY_S = 0.05


def _read_config_path(path: str):
    """Read+parse one config file with a small bounded retry.

    Returns the parsed dict, or None when the file is a breadcrumb (_moved_to),
    is not a dict, or stays unreadable/unparseable after all attempts. Only the
    transient OSError / JSONDecodeError cases are retried; a breadcrumb or
    non-dict is a definitive skip and returns immediately.
    """
    last_exc = None
    for attempt in range(_CONFIG_READ_ATTEMPTS):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.loads(f.read())
            if isinstance(data, dict) and "_moved_to" not in data:
                return data
            return None  # breadcrumb / non-dict: definitive skip, not retryable
        except (json.JSONDecodeError, OSError) as exc:
            last_exc = exc
            if attempt < _CONFIG_READ_ATTEMPTS - 1:
                time.sleep(_CONFIG_READ_RETRY_DELAY_S)
    diag.error("[Comcon] Failed to parse config at %s after %d attempts: %s",
                 path, _CONFIG_READ_ATTEMPTS, last_exc)
    return None


def load_config() -> dict:
    """Load comcon_config.json — checks AppData first, falls back to node dir.

    Skips breadcrumb files (files containing _moved_to key).
    """
    # Primary: AppData location
    if os.path.isfile(CONFIG_PATH):
        data = _read_config_path(CONFIG_PATH)
        if data is not None:
            return data

    # Fallback: old node directory location
    if os.path.isfile(_OLD_CONFIG_PATH):
        data = _read_config_path(_OLD_CONFIG_PATH)
        if data is not None:
            diag.debug("[Comcon] Loaded config from legacy path %s", _OLD_CONFIG_PATH)
            return data

    diag.warning("[Comcon] comcon_config.json not found")
    return {}


# The account's analytics consent as last received via TELEMETRY_CONFIG
# (connection/messages.py is its only writer). Absent = never received = OFF.
ACCOUNT_CONSENT_KEY = "telemetry_account_consent"


def telemetry_effectively_enabled(cfg: "dict | None" = None) -> bool:
    """THE effective telemetry state -- the one
    reader the sender (telemetry.build_telemetry_payload), the panel status and
    every in-RAM counter consult. Two persisted inputs: the account's analytics
    consent pushed by the backend as TELEMETRY_CONFIG (connection/messages.py,
    ACCOUNT_CONSENT_KEY) and the local config key ``telemetry_enabled``
    (api/routes.py). Off means nothing is counted, not just not sent
    (the opt-out gate precedes collection).

    Off by default: the
    account consent is the primary switch and the local flag the secondary one;
    BOTH must be true. The account consent is persisted under
    ACCOUNT_CONSENT_KEY by the TELEMETRY_CONFIG handler only, so a restart
    without a connection keeps the last known account value, and a node that
    has never received it is OFF (nothing counted pre-consent)."""
    if cfg is None:
        cfg = load_config()
    if cfg.get(ACCOUNT_CONSENT_KEY) is not True:
        return False
    return cfg.get("telemetry_enabled", cfg.get("telemetry", True)) is not False


#: fields no node version may keep (2.3.89: cloud_token was saved after sign-in and never read)
RETIRED_FIELDS = ("cloud_token",)


def drop_retired_fields() -> None:
    """Remove RETIRED_FIELDS from comcon_config.json (once per start; a no-op when none is there)."""
    with _config_lock:
        cfg = load_config()
        if not any(k in cfg for k in RETIRED_FIELDS):
            return
        for k in RETIRED_FIELDS:
            cfg.pop(k, None)
        _write_config(cfg)
    diag.info("[Comcon] removed retired fields from comcon_config.json")


def save_config_field(key: str, value: str) -> None:
    """Write a single key to comcon_config.json at AppData (thread-safe, atomic write)."""
    with _config_lock:
        cfg = load_config()
        cfg[key] = value
        _write_config(cfg)


def _write_config(cfg: dict) -> None:
    """The ONE writer of comcon_config.json (caller holds _config_lock)."""
    # Always write to the new AppData location
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    tmp_path = CONFIG_PATH + ".tmp"
    try:
        with open_private(tmp_path) as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp_path, CONFIG_PATH)
        if os.name != 'nt':
            try:
                os.chmod(CONFIG_PATH, 0o600)
            except OSError as chmod_exc:
                diag.debug("[Comcon] Could not set config file permissions: %s", chmod_exc)
    except OSError as exc:
        diag.error("[Comcon] Could not write config: %s", exc)
        try:
            os.unlink(tmp_path)
        except OSError as unlink_exc:
            diag.debug("[Comcon] Could not remove temp config file after write failure: %s", unlink_exc)
