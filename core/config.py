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
    "load_config_status",
    "save_config_field",
    "save_config_fields",
    "write_config_at",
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


# A concurrent atomic write can make a simultaneous read fail transiently -- a
# Windows sharing violation (OSError) while the replace is in flight.
#
# CONFIG STATUS (2.3.105): a read has FOUR outcomes, and a writer must never treat
# them alike. `ok` = parsed. `missing` = no file (first run). `locked` = a file is
# there but could not be opened/read (antivirus, backup, the supervisor): it is very
# likely INTACT, so nothing may be written over it and nothing healed. `corrupt` =
# it was read but is not a JSON object (torn after a power cut, zero length): the
# same-generation `.bak` can restore it. Before, all but `ok` collapsed into {} and
# the next one-key save rewrote the file with only that key, erasing worker_token,
# worker_id and the account.
CONFIG_OK = "ok"
CONFIG_MISSING = "missing"
CONFIG_LOCKED = "locked"
CONFIG_CORRUPT = "corrupt"

_CONFIG_READ_ATTEMPTS = 3
_CONFIG_READ_RETRY_DELAY_S = 0.05
# A WRITER waits longer for a lock to clear (it runs off the event loop).
_CONFIG_WRITER_ATTEMPTS = 5
_CONFIG_WRITER_RETRY_DELAY_S = 0.1
_CONFIG_REPLACE_ATTEMPTS = 5
_CONFIG_REPLACE_RETRY_DELAY_S = 0.1


def _backup_path(path: "str | None" = None) -> str:
    return (path or CONFIG_PATH) + ".bak"


def _read_config_state(path: str, attempts: int = _CONFIG_READ_ATTEMPTS,
                       delay: float = _CONFIG_READ_RETRY_DELAY_S):
    """Read+parse one config file with a bounded retry. Returns (dict | None, status).

    A `_moved_to` breadcrumb reads as `missing` (definitive, no retry). A file that is
    not a JSON object is `corrupt` (definitive, no retry). A parse failure is retried
    (a reader that caught a half-written file) and ends `corrupt`; an OSError on a file
    that exists is retried and ends `locked`.
    """
    kind = CONFIG_CORRUPT
    last_exc = None
    for attempt in range(attempts):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.loads(f.read())
            if not isinstance(data, dict):
                return None, CONFIG_CORRUPT
            if "_moved_to" in data:
                return None, CONFIG_MISSING
            return data, CONFIG_OK
        except FileNotFoundError:
            return None, CONFIG_MISSING
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            kind, last_exc = CONFIG_CORRUPT, exc
        except OSError as exc:
            kind, last_exc = CONFIG_LOCKED, exc
        if attempt < attempts - 1:
            time.sleep(delay)
    diag.error("[Comcon] Config at %s is %s after %d attempts: %s", path, kind, attempts, last_exc)
    return None, kind


def _read_config_path(path: str):
    """The parsed dict, or None for a breadcrumb / non-dict / unreadable / unparseable file."""
    data, status = _read_config_state(path)
    return data if status == CONFIG_OK else None


def _heal_from_backup():
    """Restore the primary config from its same-generation `.bak`. Returns the restored
    dict, or None when there is no usable backup. Takes the config lock (re-entrant)."""
    with _config_lock:
        data, status = _read_config_state(CONFIG_PATH, 1, 0)
        if status == CONFIG_OK:
            return data                     # another thread healed it first
        bak, bak_status = _read_config_state(_backup_path(), 1, 0)
        if bak_status != CONFIG_OK:
            return None
        diag.warning("[Comcon] comcon_config.json was damaged; restored it from comcon_config.json.bak")
        if not _write_atomic(CONFIG_PATH, bak):
            diag.error("[Comcon] Could not write the restored config; using the backup content for now")
        return bak


def load_config_status(writer: bool = False):
    """(config dict, status). THE config read: `load_config()` is its dict half.

    The legacy node-dir file is consulted ONLY when the primary is missing; a primary
    that exists but is locked or corrupt never falls back to the stale legacy file.
    A corrupt primary with a valid `.bak` is restored first, so readers and writers see
    the same content. `writer=True` waits longer for a lock to clear.
    """
    attempts = _CONFIG_WRITER_ATTEMPTS if writer else _CONFIG_READ_ATTEMPTS
    delay = _CONFIG_WRITER_RETRY_DELAY_S if writer else _CONFIG_READ_RETRY_DELAY_S
    if os.path.isfile(CONFIG_PATH):
        data, status = _read_config_state(CONFIG_PATH, attempts, delay)
        if status == CONFIG_OK:
            return data, CONFIG_OK
        if status == CONFIG_CORRUPT:
            healed = _heal_from_backup()
            if healed is not None:
                return healed, CONFIG_OK
            return {}, CONFIG_CORRUPT
        if status == CONFIG_LOCKED:
            return {}, CONFIG_LOCKED
        # missing (a breadcrumb, or it vanished): fall through to the legacy path
    if os.path.isfile(_OLD_CONFIG_PATH):
        data, status = _read_config_state(_OLD_CONFIG_PATH, attempts, delay)
        if status == CONFIG_OK:
            diag.debug("[Comcon] Loaded config from legacy path %s", _OLD_CONFIG_PATH)
            return data, CONFIG_OK
        if status in (CONFIG_LOCKED, CONFIG_CORRUPT):
            return {}, status
    diag.warning("[Comcon] comcon_config.json not found")
    return {}, CONFIG_MISSING


def load_config() -> dict:
    """Load comcon_config.json (AppData first; the node-dir file only when AppData has none).

    Plain readers get the dict only. Code that CREATES or DEFAULTS an identity field must
    use load_config_status() and act only on `ok` or `missing`.
    """
    return load_config_status()[0]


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
        cfg, status = load_config_status(writer=True)
        if status != CONFIG_OK or not any(k in cfg for k in RETIRED_FIELDS):
            return
        for k in RETIRED_FIELDS:
            cfg.pop(k, None)
        if not _write_config(cfg):
            return
    diag.info("[Comcon] removed retired fields from comcon_config.json")


def save_config_fields(fields: dict) -> bool:
    """Merge `fields` into comcon_config.json: ONE read and ONE write (atomic, fsynced, backed up).

    Returns False -- and writes NOTHING -- when the file is locked, or corrupt with no usable
    backup: a save over a file we could not read would erase the worker's identity. Callers
    that must not pretend (sign-out) check the result.
    """
    with _config_lock:
        cfg, status = load_config_status(writer=True)
        if status not in (CONFIG_OK, CONFIG_MISSING):
            diag.error(
                "[Comcon] Settings NOT saved: comcon_config.json is %s. Close any program using the file, "
                "or link this ComfyUI again if it stays damaged.", status)
            return False
        cfg = dict(cfg)
        cfg.update(fields)
        return _write_config(cfg)


def save_config_field(key: str, value: str) -> bool:
    """Write a single key to comcon_config.json (see save_config_fields). Returns whether it was saved."""
    return save_config_fields({key: value})


def _fsync_dir(path: str) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        diag.debug("[Comcon] Could not fsync the config directory: %s", exc)


def _write_atomic(path: str, cfg: dict) -> bool:
    """tmp file (0600) -> flush + fsync -> os.replace (retried: Windows refuses while another
    process holds the target open) -> fsync the directory. False on failure (logged)."""
    tmp_path = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open_private(tmp_path) as f:
            json.dump(cfg, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(_CONFIG_REPLACE_ATTEMPTS):
            try:
                os.replace(tmp_path, path)
                break
            except OSError:
                if attempt == _CONFIG_REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(_CONFIG_REPLACE_RETRY_DELAY_S)
        if os.name != 'nt':
            try:
                os.chmod(path, 0o600)
            except OSError as chmod_exc:
                diag.debug("[Comcon] Could not set config file permissions: %s", chmod_exc)
        _fsync_dir(path)
        return True
    except OSError as exc:
        diag.error("[Comcon] Could not write config %s: %s", path, exc)
        try:
            os.unlink(tmp_path)
        except OSError as unlink_exc:
            diag.debug("[Comcon] Could not remove temp config file after write failure: %s", unlink_exc)
        return False


def write_config_at(path: str, cfg: dict) -> bool:
    """THE writer of a comcon_config.json at `path`: the file, then the SAME content as `.bak`
    (same generation, so a heal can never roll anything back). When the backup cannot be
    written it is deleted: a stale generation is never left to heal from."""
    if not _write_atomic(path, cfg):
        return False
    bak = _backup_path(path)
    if not _write_atomic(bak, cfg):
        try:
            os.unlink(bak)
        except FileNotFoundError:
            pass
        except OSError as exc:
            diag.warning("[Comcon] Could not remove a stale config backup %s: %s", bak, exc)
    return True


def _write_config(cfg: dict) -> bool:
    """The writer of comcon_config.json at the AppData location (caller holds _config_lock)."""
    return write_config_at(CONFIG_PATH, cfg)
