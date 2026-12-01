# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""Comcon local /comcon/* aiohttp endpoints.

Registers the node's HTTP routes on ComfyUI's built-in aiohttp server: status
and sign-in for the panel, workflow and canvas sync from the ComfyUI tab, the
signed image and media routes, and the local pages. Who may call each route is
decided by core/route_policy.py.

Map of this file:
  module level      HTTP helpers, worker registration after sign-in, the worker
                    JWT mint, the signed image / upload token checks, path safety
  register_routes() every handler is a closure registered from the policy table:
    workflow sync       workflow-push, workflow-pull
    relayed commands    open-comfy-tab, tab-status, load/clear-workflow,
                        set-close-after-render, probe-freshness, probe-result
    page commands       pending-command, command-claim, command-ack
    panel               status, auth login/register/logout, oauth start/callback,
                        sync-ready, reconnect, telemetry-preview, open-dashboard,
                        iframe-url
    signed media        upload-media, image (+ their OPTIONS)
    ComfyUI patches     origin check skipped for GET/HEAD (the dashboard embeds
                        ComfyUI), CSP frame-ancestors for the dashboard origin
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import socket
import time
import urllib.request
import urllib.error
from typing import Optional
from urllib.parse import urlsplit

# ---------------------------------------------------------------------------
# Sync HTTP helpers — called via run_in_executor from async handlers so
# urllib blocking calls never touch the aiohttp event loop directly.
# ---------------------------------------------------------------------------

# One text for every refusal: the server does not say whether the password was wrong or
# the email is not verified yet, so this tells nobody whether an account exists.
SIGN_IN_REFUSED_MESSAGE = (
    "Incorrect email or password. Just signed up? Open the link in your email first, then sign in.")


def _urlopen_json_with_dns_retry(req: "urllib.request.Request", timeout: int) -> dict:
    """urlopen(req) -> parsed JSON dict, retrying ONCE on a transient DNS failure.

    A momentary resolver hiccup on the Windows worker (getaddrinfo failed)
    surfaces as urllib.error.URLError whose .reason is a socket.gaierror. We
    retry that case exactly once after a short sleep, because the name almost
    always resolves from a warm cache on the immediately-following attempt.

    HTTPError IS-A URLError but its .reason is never a gaierror, so every
    4xx/5xx and every non-DNS URLError (ConnectionRefused, read timeout, etc.)
    re-raises UNCHANGED -- preserving the caller contract (callers branch on
    HTTPError.code). A wall-clock deadline caps the second attempt so a worst
    case cannot double the caller's timeout budget.
    """
    deadline = time.monotonic() + timeout
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.URLError as e:
        if isinstance(e, urllib.error.HTTPError) or not isinstance(
            getattr(e, "reason", None), socket.gaierror
        ):
            raise
        diag.warning(
            "[Comcon] DNS resolve failed for %s; retrying once.", req.full_url
        )
        time.sleep(0.2)
        remaining = max(1.0, deadline - time.monotonic())
        with urllib.request.urlopen(req, timeout=remaining) as resp:
            return json.loads(resp.read())


def _sync_http_get(url: str, headers: Optional[dict] = None, timeout: int = 10) -> dict:
    """Synchronous HTTP GET → parsed JSON dict. Raises urllib.error.HTTPError on failure."""
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    return _urlopen_json_with_dns_retry(req, timeout)


def _sync_http_post(
    url: str,
    payload: bytes = b"",
    headers: Optional[dict] = None,
    timeout: int = 15,
) -> dict:
    """Synchronous HTTP POST → parsed JSON dict. Raises urllib.error.HTTPError on failure."""
    req = urllib.request.Request(url, data=payload, headers=headers or {}, method="POST")
    return _urlopen_json_with_dns_retry(req, timeout)


# ---------------------------------------------------------------------------
# Editor command pipeline state
#
# comcon-node runs per-worker, so module-level singletons are the correct
# scope here — each worker process owns exactly one ComfyUI tab.
#   _last_comfy_sync   epoch seconds, refreshed on every comcon_sync.js request
#                      (pending-command poll + workflow-push). Used by
#                      /comcon/tab-status to decide whether the tab is open.
#   _pending_command   the single queued command awaiting comcon_sync.js, e.g.
#                      {"type": "load_workflow", "workflow": {...}} or
#                      {"type": "clear_workflow"}. None when nothing pending.
#   _command_set_at    epoch seconds when _pending_command was set — used to
#                      expire a stale command that comcon_sync.js never ACKed.
#   _command_id_seq    monotonically increasing integer — each new command gets
#                      a unique cmd_id so ACKs from in-flight old commands can
#                      be detected and ignored.
# ---------------------------------------------------------------------------
# None = no comcon_sync.js request seen since boot, so /comcon/tab-status
# reports NO tab. Never seed this with the boot time: that would report a tab on
# a machine with none, and editor/load would queue a command nothing picks up.
# A real tab is seen within about a second -- comcon_sync.js polls once
# immediately on page load.
_last_comfy_sync: float | None = None
# The comcon_sync.js version the tab last reported on its pull
# (X-Comcon-Web-Version); None until a tab that sends it has polled.
_tab_web_version: str | None = None
_pending_command: dict | None = None
_command_set_at: float = 0.0
_command_id_seq: int = 0
# last hash-only freshness probe result reported by comcon_sync.js via
# command-ack; read back by the backend over tunnel_http. Shape:
# {"cmd_id": int, "freshness_hash": str, "at": float}. None until the first
# probe ACK arrives.
_last_probe_result: dict | None = None
# The last load_workflow result the tab reported in its ACK -- {"cmd_id", "drawn", "undrawn", "error", "at"} -- served
# as tab-status `load_result` so the editor shows the node's own count. Only an
# API-format load reports it; None until the first.
_last_load_result: dict | None = None
_LOAD_RESULT_ERRORS = (None, "conversion_failed", "none_drawn")
# This node PROCESS's id, sent with every
# pending-command answer. _command_id_seq restarts at 1 when the node restarts,
# so comcon_sync.js keys "already ran cmd_id N" on (boot, cmd_id).
_NODE_BOOT_ID: str = os.urandom(6).hex()
# Which ComfyUI page is running the pending command
# ({"cmd_id", "page_id", "at"}); None until a page claims it. Reset whenever a
# new command is queued. _page_last_seen: page_id -> time of its last
# pending-command poll (bounded), so a claim held by a page that went silent
# (closed / reloaded mid-command) can be taken over.
_command_claim: dict | None = None
_page_last_seen: dict = {}
# Longer than a throttled background page stays quiet (~60 s clamp + margin),
# the same bound the editor uses (useEditorLoad TAB_SILENT_LIMIT_S).
CLAIM_TAKEOVER_SILENT_S: float = 75.0
_PAGE_SEEN_MAX = 32


def _reset_command_claim() -> None:
    """A new command was queued: nobody has claimed it yet."""
    global _command_claim
    _command_claim = None


from ..core.state import (
    diag,
    COMCON_VERSION,
    ConnectionState,
    # local_db accessed via state.local_db (deferred init, see __init__.py)
    is_connected,
    ws_send,
)
from ..core.config import (
    INSECURE_SERVER_MESSAGE, is_placeholder_token, load_config, resolve_server_url,
    save_config_field, server_url_is_secure,
)
# The ONE gpu-name scrubber. Top-level import
# is deliberate -- an inline `from ..connection.handshake import ...` inside the
# register function would be unreachable under the tests' extract-and-exec
# harness, and handshake never imports api/, so there is no cycle.
from ..connection.handshake import detect_gpu
from ..core.utils import (
    get_comfyui_port,
    get_tier,
    get_cloud_email,
    get_all_pending_loads,
    get_all_pending_embeds,
    build_os_name,
    build_cpu_model,
    get_total_ram_mb,
)
from ..core import state
from ..core.redact import redact
# The ONE way the node opens a browser.
from ..core.open_tab import open_url_in_gui_browser as _open_url_in_browser

from ..core import telemetry

# User-Agent for all outbound HTTP requests to the Comcon backend.
# Cloudflare's Bot Fight Mode blocks the default "Python-urllib/3.x" UA (error 1010).
_COMCON_UA = f"ComconNode/{COMCON_VERSION}"

# Record module load time so the mint-on-demand path can apply a
# 60-second cold-start grace window. A backend-startup race can produce a
# transient 401 before the auth service is ready; we must not trip the
# re-login disable flag in that window.
_startup_time: float = time.time()

# In-memory worker-JWT state.
# The worker no longer persists a browser-class refresh_token and no longer
# persists its JWT to disk. The JWT is minted on demand from the durable
# worker_token (POST /api/worker/auth/mint-jwt) and cached here, in memory
# only, for the lifetime of the process. It dies on ComfyUI restart by design.
_worker_jwt_cache: Optional[str] = None
_worker_jwt_expires_at: float = 0.0
# Set True only after a terminal mint 401 (worker_reauth_required /
# worker_token_revoked / worker_token_unknown). Stops the mint loop until an
# interactive re-login clears it. Prevents any 401 retry storm.
_mint_disabled_until_relogin: bool = False
_mint_disabled_warned: bool = False
# One-shot guard so the startup stale-credential migration runs once.
_stale_credentials_cleared: bool = False


def _register_worker_after_login(server_url: str, jwt: Optional[str] = None) -> None:
    """
    Register or update this worker to the logged-in user's account.

    Called after successful login. Uses the JWT to authenticate and provide
    machine_id, worker_token, hostname, and other metadata to the backend.

    Interactive callers pass the fresh login-response JWT directly so
    first-time registration works before any workers row exists. A caller with
    no JWT (a re-registration not driven by an interactive login) mints one on
    demand from the durable worker_token instead of reading a stored JWT.

    No silent failures: all errors are logged explicitly.
    """
    try:
        # Get machine_id from local DB
        machine_id = ""
        if state.local_db is not None:
            machine_id = state.local_db.get_machine_id()

        if not machine_id:
            diag.warning("[Comcon] Cannot register worker: no machine_id available")
            return

        cfg = load_config()
        worker_token = cfg.get("worker_token", "")

        if not worker_token:
            diag.warning("[Comcon] Cannot register worker: no worker_token in config")
            return

        # mint a fresh in-memory JWT when no interactive JWT was supplied.
        if not jwt:
            jwt = _mint_worker_jwt()
        if not jwt:
            diag.warning("[Comcon] Cannot register worker: no JWT available (mint failed).")
            return

        # Gather metadata about this worker
        import sys as _sys

        os_name = build_os_name()
        python_version = _sys.version.split()[0]
        # Additive hardware telemetry (display-only).
        cpu_model = build_cpu_model()
        ram_total_mb = get_total_ram_mb()

        # Get GPU name from ComfyUI (non-blocking attempt).
        #
        # Route through detect_gpu(), the ONE scrubber that strips the torch
        # device decorations ("cuda:0 " prefix, " : cudaMallocAsync" suffix,
        # vendor prefixes); reading /system_stats raw would store the
        # decorated name as the worker's gpu_name. max_attempts=1 keeps this
        # non-blocking: the handler runs inside the panel-login request.
        gpu_name = ""
        try:
            gpu_name = detect_gpu(
                "http://127.0.0.1:%d" % get_comfyui_port(), max_attempts=1,
            )
        except Exception as exc:
            diag.debug("[Comcon] GPU detection for worker registration failed (best-effort): %s", exc)

        # The abuse-key signals. Both
        # best-effort; an empty value maps to LOW confidence server-side and is
        # NEVER penalised, so a probe failure costs the user nothing.
        hardware_id = ""
        try:
            if state.local_db is not None:
                hardware_id = state.local_db.get_hardware_id()
        except Exception as exc:
            diag.debug("[Comcon] hardware_id for registration failed (best-effort): %s", exc)

        gpu_models = []
        try:
            from ..connection.handshake import detect_gpu_set
            gpu_models = detect_gpu_set("http://127.0.0.1:%d" % get_comfyui_port())
        except Exception as exc:
            diag.debug("[Comcon] GPU set for registration failed (best-effort): %s", exc)

        # Get ComfyUI version (non-blocking attempt)
        comfyui_version = None
        try:
            from ..core import version_compat
            port = get_comfyui_port()
            vi = version_compat.detect_version(port)
            if vi:
                comfyui_version = vi.to_dict()
        except Exception as exc:
            diag.debug("[Comcon] Version detection for worker registration failed (best-effort): %s", exc)

        # Build registration request
        register_url = server_url.rstrip("/") + "/api/workers/register"
        register_body = {
            "machine_id": machine_id,
            "worker_token": worker_token,
            "hostname": state.worker_hostname or "",
            "os_name": os_name,
            "gpu_name": gpu_name,
            "python_version": python_version,
            "cpu_model": cpu_model,
            "ram_total_mb": ram_total_mb,
            "comcon_node_version": COMCON_VERSION,
            # ANTICHEAT-FINGERPRINT: abuse-key signals (NOT display).
            "hardware_id": hardware_id,
            "gpu_models": gpu_models,
        }
        if comfyui_version:
            # Backend model expects a string, not a dict
            if isinstance(comfyui_version, dict):
                register_body["comfyui_version"] = comfyui_version.get("version_string", "")
            else:
                register_body["comfyui_version"] = str(comfyui_version)

        payload = json.dumps(register_body).encode("utf-8")
        req = urllib.request.Request(
            register_url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {jwt}",
                "User-Agent": _COMCON_UA,
            },
            method="POST",
        )

        with urllib.request.urlopen(req, timeout=15) as resp:
            result = json.loads(resp.read())
            diag.info(
                "[Comcon] Worker registered successfully (machine %s); response keys: %s",
                redact(machine_id), sorted(result) if isinstance(result, dict) else type(result).__name__,
            )

        # Persist the server-assigned worker_id NOW, not just log it. The
        # control-WS URL is per-worker (/api/worker/live/{worker_id}) and the WS
        # loop reads worker_id from config on every attempt; the worker_token
        # this registration ran under belongs to the row the response names.
        # A stale worker_id in config makes the WS dial the OLD row's URL with
        # the NEW row's token, which the backend's token<->worker binding
        # refuses with 403 -- and the only OTHER updater
        # (learn_worker_id_from_ack) needs a CONNECTED WS, so the node would
        # sit in a 5-minute 403 retry loop forever.
        #
        # Composition with HELLO adoption: this write makes the FIRST connect
        # succeed (URL matches the token). If the backend's HELLO identity
        # resolution then re-adopts an original row for this hostname, it
        # migrates the token onto that row and answers HELLO_ACK with the
        # canonical id, which learn_worker_id_from_ack persists over this one --
        # same field, same save_config_field write path, server answer wins.
        # A config-write failure is logged, never raised: registration itself
        # succeeded, and the pre-fix behaviour (stale id, heal via ACK if a
        # connect ever succeeds) is the worst case we degrade to.
        _new_wid = result.get("worker_id") if isinstance(result, dict) else None
        if isinstance(_new_wid, str) and _new_wid:
            try:
                if cfg.get("worker_id", "") != _new_wid:
                    save_config_field("worker_id", _new_wid)
                    diag.info(
                        "[Comcon] Persisted registered worker_id=%s (control-WS "
                        "URL now matches this registration's token).", _new_wid,
                    )
            except Exception as exc:
                diag.warning(
                    "[Comcon] Could not persist registered worker_id: %s", exc,
                )

    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        try:
            err_json = json.loads(err_body)
            msg = err_json.get("detail", "Registration failed")
        except Exception:
            msg = "Registration failed"
        diag.error(
            "[Comcon] Worker registration failed (code=%d): %s",
            exc.code, msg,
        )

    except Exception as exc:
        diag.error("[Comcon] Worker registration error: %s", exc)


async def _register_worker_after_login_async(server_url: str, jwt: str) -> None:
    """Non-blocking wrapper for _register_worker_after_login. Use inside async handlers."""
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, _register_worker_after_login, server_url, jwt)


def _ensure_result_sync_started(worker_token: str) -> None:
    """Start the result-sync queue after an interactive login or registration.

    P1-6: the queue is otherwise only started at ComfyUI startup, and only when
    a worker_token already exists at that moment. On first-time setup there is
    no token at startup, so job results completed after the very first login sat
    in the local DB unsynced until the next full ComfyUI restart. start_sync_queue
    is idempotent (it no-ops when the thread is already alive) and refreshes the
    token, so calling it on every login is safe.
    """
    if is_placeholder_token(worker_token):
        return
    try:
        from ..jobs.sync import start_sync_queue
        start_sync_queue(worker_token)
        diag.info("[Comcon] Result sync queue started after login.")
    except Exception as exc:
        diag.warning("[Comcon] Could not start result sync queue after login: %s", exc)


def _jwt_exp_epoch(token: str) -> float:
    """Return the JWT 'exp' claim as epoch seconds, or 0.0 on any parse failure."""
    try:
        import base64 as _b64e, json as _jsone
        part = token.split(".")[1]
        part += "=" * (4 - len(part) % 4)
        payload = _jsone.loads(_b64e.urlsafe_b64decode(part))
        return float(payload.get("exp", 0))
    except Exception:
        return 0.0


def _seed_worker_jwt_cache(jwt: str) -> None:
    """Re-enable mint-on-demand after an interactive login / OAuth.

    This function does NOT populate `_worker_jwt_cache`; the name is kept only
    so the login / register / oauth call sites stay stable.

    WHY. A browser login JWT is unbound, while `/api/worker/auth/mint-jwt` is
    the ONLY path that stamps a `worker_id` claim, and `/api/auth/worker-token`
    requires that claim -- so a cached login JWT is a credential the backend
    must refuse by design. Because `_mint_worker_jwt` short-circuits on the
    cache while it has 5 minutes of headroom, caching one would be served for
    its full life, every `/comcon/iframe-url` would get a 403, and the panel
    would show "Comcon servers are unreachable".

    SSOT. `_worker_jwt_cache` has exactly ONE writer -- `_mint_worker_jwt`,
    the bound-mint path -- so the cache is a pure mirror of the single minted
    credential source instead of a slot two different credential classes could
    write. The disable-clear stays here because that IS this function's real
    purpose: an interactive login is exactly the re-login that lifts a prior
    terminal-401 disable, and nothing else can lift it.

    No consumer needs the login JWT in this cache: worker registration takes the
    JWT as a direct argument (`_register_worker_after_login(server_url, jwt)`)
    and only falls back to minting when none was supplied, and `/comcon/status`
    derives `logged_in` from `_mint_worker_jwt()`, which is MORE honest reading a
    real mint than reading a credential the backend would reject.
    """
    global _mint_disabled_until_relogin, _mint_disabled_warned
    _mint_disabled_until_relogin = False
    _mint_disabled_warned = False


def _mint_worker_jwt() -> Optional[str]:
    """Mint a short-lived worker JWT on demand from the durable worker_token.

    The worker does not persist a refresh_token or perform browser-class
    token refresh. It mints a fresh in-memory JWT via POST /api/worker/auth/mint-jwt
    (X-Worker-Token) whenever one is needed.

    Returns the cached JWT while it has comfortable headroom, else mints a new
    one. The minted JWT is cached in a module-level variable only; it is never
    written to comcon_config.json.

    On a terminal 401 (detail containing worker_reauth_required /
    worker_token_revoked / worker_token_unknown) it sets
    _mint_disabled_until_relogin, logs exactly ONE warning, and returns None
    without retrying, so a dead credential can never produce a 401 storm. A
    401 within the 60s cold-start grace window, and any transient error
    (5xx / network), return None to retry next cycle without disabling.
    """
    global _worker_jwt_cache, _worker_jwt_expires_at
    global _mint_disabled_until_relogin, _mint_disabled_warned

    # Terminal stop: a prior mint definitively failed, wait for interactive re-login.
    if _mint_disabled_until_relogin:
        return None

    # Serve the cached JWT while it still has at least 5 minutes of headroom.
    now = time.time()
    if _worker_jwt_cache and now < (_worker_jwt_expires_at - 300):
        return _worker_jwt_cache

    cfg = load_config()
    worker_token = cfg.get("worker_token", "").strip()
    server_url = cfg.get("server_url", "").strip()
    if not worker_token or not server_url or not server_url_is_secure(server_url):
        return None

    http_url = server_url.replace("wss://", "https://").replace("ws://", "http://")
    try:
        req = urllib.request.Request(
            f"{http_url}/api/worker/auth/mint-jwt",
            data=b"",
            headers={
                "Content-Type": "application/json",
                "X-Worker-Token": worker_token,
                "User-Agent": _COMCON_UA,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as resp_mint:
            mint_data = json.loads(resp_mint.read())
        new_jwt = mint_data.get("jwt", "")
        if not new_jwt:
            return None
        _worker_jwt_cache = new_jwt
        _worker_jwt_expires_at = _jwt_exp_epoch(new_jwt)
        diag.debug("[Comcon] Worker JWT minted on demand.")
        return new_jwt
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            # Cold-start grace: a 401 within 60s of module load is likely a
            # backend-startup race, treat as transient and do NOT disable minting.
            if time.time() - _startup_time < 60:
                diag.warning(
                    "[Comcon] mint-jwt 401 within startup grace window "
                    "(%.0fs since start) -- treating as transient, will retry.",
                    time.time() - _startup_time,
                )
                return None
            detail = ""
            try:
                err_body = exc.read()
                detail = err_body.decode("utf-8", errors="replace") if err_body else ""
            except Exception:
                pass  # unreadable body -> treat as generic 401
            _TERMINAL_MINT_SIGNALS = (
                "worker_reauth_required", "worker_token_revoked", "worker_token_unknown",
            )
            if any(sig in detail for sig in _TERMINAL_MINT_SIGNALS):
                # Definitive rejection -- stop minting until interactive re-login.
                _mint_disabled_until_relogin = True
                if not _mint_disabled_warned:
                    _mint_disabled_warned = True
                    diag.warning(
                        "[Comcon] mint-jwt rejected (terminal): %s. Worker JWT "
                        "minting disabled until interactive re-login.",
                        detail.strip() or "401",
                    )
                return None
            # Generic 401 without a terminal signal -- transient, retry later.
            diag.warning(
                "[Comcon] mint-jwt 401 without terminal signal -- will retry."
            )
            return None
        # Transient error (5xx, network) -- do not give up, retry next cycle.
        diag.debug("[Comcon] mint-jwt HTTP %s -- will retry.", exc.code)
        return None
    except Exception as mint_err:
        diag.debug("[Comcon] mint-jwt failed (transient): %s", mint_err)
        return None


def _clear_stale_persisted_credentials() -> None:
    """One-time migration: drop any stale persisted refresh_token / jwt.

    An older install persisted a browser-class refresh_token and the worker
    JWT in comcon_config.json. The worker no longer persists either:
    the JWT is minted on demand from the durable worker_token and cached in
    memory only. This clears the stale values exactly once on startup, writing
    only the empty-string clear (the single refresh_token write the no-persist
    contract permits) and never a non-empty value back. The worker_token is
    left untouched (durable machine identity, never reset on logout).
    """
    global _stale_credentials_cleared
    if _stale_credentials_cleared:
        return
    _stale_credentials_cleared = True
    try:
        cfg = load_config()
        if cfg.get("refresh_token", ""):
            save_config_field("refresh_token", "")
            diag.info("[Comcon] Path 3 migration: cleared stale persisted refresh_token.")
        if cfg.get("jwt", ""):
            save_config_field("jwt", "")
            diag.info("[Comcon] Path 3 migration: cleared stale persisted JWT (now in-memory only).")
    except Exception as exc:
        diag.warning("[Comcon] Path 3 stale-credential clear failed (non-fatal): %s", exc)


# ---------------------------------------------------------------------------
# Local image serving - offline HMAC verify,
# path-safety, and ACAO derivation for GET /comcon/image.
#
# REPLICA. The canonical copy lives in backend/core/models.py
# (compute_local_image_sig / verify_local_image_token / resolve_safe_image_path /
# derive_allowed_origin). The node cannot import the backend, so these are kept
# byte-equivalent in behavior. The orchestrator MINTS the token with worker_token;
# the node VERIFIES it offline with its own in-memory worker_token - no DB, no network.
# The scope binds the exact file, so a token for image A cannot read image B; exp
# bounds replay. tests/test_local_image_token.py pins this shared contract.
#
# worker_id rides in the request query (it is part of the signed scope, so it cannot
# be forged: changing it breaks the signature). The node does not persist its backend
# worker_id, so it reconstructs the scope from the supplied value.
# ---------------------------------------------------------------------------

_IMAGE_CONTENT_TYPES = {
    ".png": "image/png",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}
_DEFAULT_ALLOWED_ORIGIN = "https://comcon.run"


def _local_image_token_scope(worker_id, type_, subfolder, filename, exp):
    return f"{worker_id}|{type_}|{subfolder}|{filename}|{exp}"


def _compute_local_image_sig(worker_token, worker_id, type_, subfolder, filename, exp):
    msg = _local_image_token_scope(worker_id, type_, subfolder, filename, exp)
    raw = hmac.new(
        worker_token.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _verify_local_image_token(tok, worker_token, worker_id, type_, subfolder, filename, now=None):
    """Constant-time verify of ``{exp}.{sig}`` against the recomputed scope sig + expiry."""
    if now is None:
        now = int(time.time())
    if not worker_token or not isinstance(tok, str) or "." not in tok:
        return False
    exp_str, _, sig = tok.partition(".")
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp <= now:
        return False
    expected = _compute_local_image_sig(
        worker_token, worker_id, type_, subfolder, filename, exp
    )
    return hmac.compare_digest(expected, sig)


# ---------------------------------------------------------------------------
# Offline verify of the LOCAL UPLOAD TOKEN the backend mints in
# backend/core/media_staging.py (mint_local_upload_token). Byte-equivalent to the
# backend compute_local_upload_sig / verify_local_upload_token so the node can
# authorize a point-to-point media upload with NO DB and NO network call.
#
# The signed scope binds (worker_id, user_id, content_type, exp). content_type is
# a SECURITY BOUNDARY inside the message, not a side field: a token minted for
# image/png cannot be replayed to stage a video/mp4, and vice versa. Keyed on the
# in-memory worker_token, exactly like the image-serve token above.
# ---------------------------------------------------------------------------

def _local_upload_token_scope(worker_id, user_id, content_type, exp):
    return f"{worker_id}|{user_id}|{content_type}|{exp}"


def _compute_local_upload_sig(worker_token, worker_id, user_id, content_type, exp):
    msg = _local_upload_token_scope(worker_id, user_id, content_type, exp)
    raw = hmac.new(
        worker_token.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _verify_local_upload_token(tok, worker_token, worker_id, user_id, content_type, now=None):
    """Constant-time verify of ``{exp}.{sig}`` for a scoped upload token. Fail-closed."""
    if now is None:
        now = int(time.time())
    if not worker_token or not isinstance(tok, str) or "." not in tok:
        return False
    exp_str, _, sig = tok.partition(".")
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp <= now:
        return False
    expected = _compute_local_upload_sig(
        worker_token, worker_id, user_id, content_type, exp
    )
    return hmac.compare_digest(expected, sig)


# content_type -> canonical extension for staged uploads.
# The destination extension is derived from the VERIFIED token content_type, never
# from the client filename, so a caller cannot smuggle a .mp4 under an image token.
_UPLOAD_ALLOWED_CONTENT_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
}

# Per-content-type byte cap. Images keep the legacy 50 MB; staged video gets a
# larger but still bounded cap (point-to-point, never through Comcon).
_UPLOAD_MAX_BYTES = {
    "image/png": 50 * 1024 * 1024,
    "image/jpeg": 50 * 1024 * 1024,
    "image/webp": 50 * 1024 * 1024,
    "image/gif": 50 * 1024 * 1024,
    "video/mp4": 200 * 1024 * 1024,
    "video/webm": 200 * 1024 * 1024,
}


def _check_media_magic(data, content_type):
    """Best-effort magic-byte check that the leading bytes match content_type.

    Defense in depth on top of the token's content_type binding. Returns True when
    the bytes are consistent with the claimed type, False on a definite mismatch.
    """
    if not data:
        return False
    if content_type == "image/png":
        return data[:4] == b"\x89PNG"
    if content_type == "image/jpeg":
        return data[:3] == b"\xff\xd8\xff"
    if content_type == "image/gif":
        return data[:4] == b"GIF8"
    if content_type == "image/webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if content_type == "video/mp4":
        return data[4:8] == b"ftyp"
    if content_type == "video/webm":
        return data[:4] == b"\x1a\x45\xdf\xa3"
    return False


def _resolve_safe_image_path(base_dir, subfolder, filename):
    """Resolve base_dir/subfolder/filename, refusing any path that escapes base_dir."""
    fn = filename or ""
    if not fn or "/" in fn or "\\" in fn or ".." in fn:
        return None
    name = os.path.basename(fn)
    if not name or name in (".", ".."):
        return None
    raw_sub = (subfolder or "").replace("\\", "/").strip()
    if raw_sub.startswith("/"):
        return None
    segments = [s for s in raw_sub.split("/") if s != ""]
    for seg in segments:
        if seg in (".", "..") or os.path.basename(seg) != seg:
            return None
    base_real = os.path.realpath(base_dir)
    candidate = os.path.realpath(os.path.join(base_real, *segments, name))
    try:
        if os.path.commonpath([candidate, base_real]) != base_real:
            return None
    except ValueError:
        return None
    return candidate


def _derive_allowed_origin(server_url, default=_DEFAULT_ALLOWED_ORIGIN):
    """scheme://host[:port] of the dashboard, derived from server_url. NEVER hardcoded.

    Mirrors the CSP frame-ancestors hook: ws(s) -> http(s), strip path.
    """
    raw = (server_url or "").strip()
    if not raw:
        return default
    raw = raw.replace("wss://", "https://").replace("ws://", "http://")
    parts = urlsplit(raw)
    if parts.scheme and parts.netloc:
        return f"{parts.scheme}://{parts.netloc}"
    return default


def register_routes():
    """Register all /comcon/* routes on ComfyUI's aiohttp app. Returns True on success."""
    try:
        from aiohttp import web as _aio_web
        from server import PromptServer as _PromptServer
    except Exception as exc:
        diag.warning("[Comcon] Could not register aiohttp routes: %s", exc)
        return False

    # Who may call each /comcon/* route is decided in ONE place -- the policy
    # table core/route_policy.ROUTES, enforced by route_policy.enforce() at
    # registration (bottom of this function).

    async def _handle_workflow_push(request):
        """comcon_sync.js POSTs workflow JSON and/or PNG here."""
        # Any comcon_sync.js POST also proves the ComfyUI tab is alive — refresh
        # the tab-open timestamp read by /comcon/tab-status. `time` is imported
        # at module scope; the local import here keeps this line self-contained.
        import time as _time
        global _last_comfy_sync
        # PAGE policy (core/route_policy) -- only the ComfyUI page on this
        # machine reaches this, so it IS "a tab".
        _last_comfy_sync = _time.time()
        try:
            data = await request.json()
        except Exception:
            return _aio_web.Response(status=400, text="Invalid JSON")

        # The node position rides the monitor's step POST
        # (jobs/node_position.py), the ONE progress master, which works with no
        # ComfyUI tab open. A tab still running an old comcon_sync.js may keep
        # POSTing node_progress frames here: drop them, and keep them out of the
        # snapshot/workflow handling below.
        if data.get("type") == "node_progress":
            diag.debug("[Comcon] legacy browser node_progress frame dropped (2.3.39+)")
            return _aio_web.Response(text="ok")

        workflow_json = data.get("workflow_json", "")
        png_base64 = data.get("png_base64", "")
        png_data_url = data.get("png_data_url", "")
        canvas_width = data.get("canvas_width", 0)
        canvas_height = data.get("canvas_height", 0)
        ds_scale = data.get("ds_scale", 1.0)
        ds_offset_x = data.get("ds_offset_x", 0.0)
        ds_offset_y = data.get("ds_offset_y", 0.0)
        # Workflow identity binding. comcon_sync.js's captureAndPushPng sends
        # `workflow_id` (the project UUID the editor pinned via LOAD_WORKFLOW).
        # Forward it to the backend so the snapshot cache binds this PNG to its
        # workflow; if it were dropped here the backend would cache the PNG
        # with workflow_id="" and the editor's `?expect_workflow_id=` poll
        # would reject it as identity_mismatch.
        workflow_id = data.get("workflow_id", "") or ""
        # The djb2 workflow content hash is node-only (comcon_sync.js skip-unchanged guard) and is
        # NOT forwarded to the backend; nothing there reads it.
        # Additive persistent-cache freshness hash, forwarded with workflow_id;
        # older comcon_sync.js builds omit it (-> "").
        freshness_hash = data.get("freshness_hash", "") or ""
        # Telemetry, the resolution multiplier (1-6) comcon_sync.js
        # used for this capture. Forwarded for backend logging only;
        # not part of any public response contract.
        capture_factor = data.get("capture_factor", 1) or 1

        if workflow_json:
            # Lock write to current_workflow_cache (threading.Lock, not
            # asyncio.Lock — the write is a synchronous attribute assignment).
            with state._workflow_cache_lock:
                state.current_workflow_cache = workflow_json
            ws_send({"type": "WORKFLOW_CHANGED", "workflow_json": workflow_json})

        if png_base64 or png_data_url:
            ws_send({
                "type": "GRAPH_SNAPSHOT",
                "png_base64": png_base64,
                "png_data_url": png_data_url,
                "canvas_width": canvas_width,
                "canvas_height": canvas_height,
                "ds_scale": ds_scale,
                "ds_offset_x": ds_offset_x,
                "ds_offset_y": ds_offset_y,
                "workflow_id": workflow_id,  # see note above.
                "freshness_hash": freshness_hash,  # additive persistent-cache freshness hash
                "capture_factor": capture_factor,  # telemetry
            })

        return _aio_web.Response(text="ok")

    async def _handle_workflow_pull(request):
        """comcon_sync.js polls here to get queued LOAD_WORKFLOW / EMBED_MODE commands.

        The embedded iframe polls with ?embed=1 and reads from the embed queue.
        The standalone page polls without it and reads from the regular queue.
        This prevents the standalone page from consuming embed-only commands.
        """
        global _tab_web_version
        _wv = (request.headers.get("X-Comcon-Web-Version") or "").strip()
        if _wv and len(_wv) <= 32 and all(c.isalnum() or c in ".-" for c in _wv):
            _tab_web_version = _wv
        is_embed = request.query.get("embed") == "1"
        items = get_all_pending_embeds() if is_embed else get_all_pending_loads()
        no_cache_headers = {
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        }
        if not items:
            return _aio_web.json_response(
                {"type": "NONE", "commands": []},
                headers=no_cache_headers,
            )
        commands = []
        for pending in items:
            if isinstance(pending, dict):
                cmd_type = pending.pop("__type", "LOAD_WORKFLOW")
                commands.append({"type": cmd_type, **pending})
            else:
                commands.append({"type": "LOAD_WORKFLOW", "workflow_json": pending})
        # Backwards compat: also set top-level type from first command
        first = commands[0]
        return _aio_web.json_response(
            {**first, "commands": commands},
            headers=no_cache_headers,
        )

    # ------------------------------------------------------------------
    # Editor command pipeline
    #
    # comcon_sync.js runs as browser JS inside ComfyUI and cannot receive
    # push messages — so it POLLS /comcon/pending-command every tick. Comcon
    # queues a load/clear command here; comcon_sync.js applies it and ACKs.
    # ------------------------------------------------------------------

    async def _handle_open_comfy_tab(request):
        """POST /comcon/open-comfy-tab.

        Opens the node's own local ComfyUI URL in the worker's default browser
        so the graph editor gets its ComfyUI tab. Accepted ONLY from the node's
        own tunnel dispatcher (core/open_tab.is_tunnel_origin), i.e. a frame on
        the control WS the backend authenticated for the worker's owner -- a LAN
        host or a web page posting to the ComfyUI port gets 403. Never launches
        or relaunches ComfyUI; rate-limited and honest (core/open_tab.py).
        A tab that is already polling is left alone.
        """
        # TUNNEL policy (core/route_policy): only the node's own tunnel reaches this.
        from ..core import open_tab as _open_tab
        if _last_comfy_sync is not None and time.time() - _last_comfy_sync < 10:
            return _aio_web.json_response({"opened": False, "reason": "tab_open"})
        result = await asyncio.to_thread(_open_tab.open_comfy_tab)
        return _aio_web.json_response(result)

    async def _handle_job_preview(request):
        """GET /comcon/job-preview -- RUN-LATENCY G: the newest sampler preview of
        the running job named by the X-Comcon-Job-Id header (the backend relay
        sets it; the master path carries no query). 204 when there is none yet
        (job not sampling, finished, or ComfyUI sent no preview). The frame lives
        in RAM only (jobs/preview_frames.py) and is never cached downstream."""
        from ..jobs import preview_frames
        job_id = (request.headers.get("X-Comcon-Job-Id") or "").strip()
        frame = preview_frames.get(job_id) if job_id else None
        if frame is None:
            return _aio_web.Response(status=204, headers={"Cache-Control": "no-store"})
        mime, image = frame
        return _aio_web.Response(body=image, content_type=mime,
                                 headers={"Cache-Control": "no-store"})

    async def _handle_tab_status(request):
        """GET /comcon/tab-status -- is a ComfyUI tab actively polling us?

        The master is the time of the last comcon_sync.js request
        (_last_comfy_sync). The tab is considered open if that request was
        within the last 300 seconds (5 min) -- generous enough to survive
        heavy background-tab throttling while still reporting a closed tab
        after the browser is quit. Never seen since boot (None) is NOT open,
        and its `last_sync_ago` is null rather than a number of seconds.
        """
        # `load_pending` says whether
        # an un-ACKed, unexpired load_workflow is still queued here, so the
        # editor resuming after open-comfy-tab can tell "still queued - wait for
        # it" from "gone (node restarted / expired / ACKed) - post it again".
        load_pending = (
            _pending_command is not None
            and _pending_command.get("type") == "load_workflow"
            and time.time() - _command_set_at <= 180
        )
        if _last_comfy_sync is None:
            return _aio_web.json_response({"tab_open": False, "last_sync_ago": None,
                                           "load_pending": load_pending,
                                           "web_version": _tab_web_version,
                                           "load_result": _last_load_result or {}})
        ago = time.time() - _last_comfy_sync
        return _aio_web.json_response({
            "tab_open": ago < 300,
            "last_sync_ago": round(ago),
            "load_pending": load_pending,
            # Which comcon_sync.js the tab runs (None = a tab too old to report it).
            "web_version": _tab_web_version,
            # The last load's drawn / undrawn /
            # error by cmd_id ({} = none reported; the editor uses its registry).
            "load_result": _last_load_result or {},
        })

    async def _handle_load_workflow(request):
        """POST /comcon/load-workflow -- queue a load_workflow command.

        Body: {"workflow": {...}}. comcon_sync.js picks it up on its next poll.

        BUG-4 race fix: each command is stamped with a unique cmd_id. The ACK
        handler only clears _pending_command when the ACK's cmd_id matches the
        current command's id. This prevents a stale ACK from a slow in-flight
        load from clearing a freshly-queued command for a different workflow.
        """
        global _pending_command, _command_set_at, _command_id_seq
        try:
            body = await request.json()
        except Exception:
            return _aio_web.json_response({"error": "Invalid JSON"}, status=400)
        _command_id_seq += 1
        _pending_command = {
            "type": "load_workflow",
            "workflow": body.get("workflow"),
            # Identity binding, the editor's project UUID
            # is forwarded into the LOAD_WORKFLOW command so comcon_sync.js
            # can echo it in every subsequent GRAPH_SNAPSHOT capture.
            # Optional; empty string when older backend doesn't send it.
            "workflow_id": (body.get("workflow_id") or "") if isinstance(body, dict) else "",
            # Workflow display name. comcon_sync.js uses it
            # to label the dedicated ComfyUI tab as "Comcon: <name>.json".
            "workflow_name": (body.get("workflow_name") or "") if isinstance(body, dict) else "",
            "cmd_id": _command_id_seq,
        }
        _command_set_at = time.time()
        _reset_command_claim()
        # The cmd_id lets the editor match the
        # tab-status load_result to THIS load (same answer as probe-freshness).
        return _aio_web.json_response({"ok": True, "cmd_id": _command_id_seq})

    async def _handle_clear_workflow(request):
        """POST /comcon/clear-workflow -- queue a clear_workflow or close_managed_tab command.

        When the body includes ``close_managed_tab: true`` (sent by the
        backend's editor_clear endpoint), the command type is upgraded to
        ``close_managed_tab`` so comcon_sync.js calls closeComconManagedTab()
        ("editor-clear" reason) in addition to / instead of the plain canvas clear.

        The HTTP response is returned immediately — do not block on the close
        completing.  The close is best-effort; if it fails, comcon_sync.js logs a
        warning and the tab may remain open.
        """
        global _pending_command, _command_set_at, _command_id_seq
        try:
            body = await request.json()
        except Exception:
            body = {}
        _command_id_seq += 1
        if body.get("close_managed_tab"):
            _pending_command = {"type": "close_managed_tab", "cmd_id": _command_id_seq}
        else:
            _pending_command = {"type": "clear_workflow", "cmd_id": _command_id_seq}
        _command_set_at = time.time()
        _reset_command_claim()
        return _aio_web.json_response({"ok": True})

    async def _handle_set_close_after_render(request):
        """POST /comcon/set-close-after-render -- tell comcon_sync.js to close the
        managed tab after the next execution_success event.

        Queued by the backend when the user dispatches a run from the
        editor with close_after_render=true.  comcon_sync.js picks up the
        set_close_after_render command on its next pending-command poll and sets
        _pendingCloseAfterRender = true.  The execution_success listener then calls
        closeComconManagedTab("render-complete") once the queue drains.
        """
        global _pending_command, _command_set_at, _command_id_seq
        try:
            body = await request.json()
        except Exception:
            body = {}
        enabled = body.get("enabled", True)
        _command_id_seq += 1
        _pending_command = {
            "type": "set_close_after_render",
            "enabled": bool(enabled),
            "cmd_id": _command_id_seq,
        }
        _command_set_at = time.time()
        _reset_command_claim()
        return _aio_web.json_response({"ok": True})

    async def _handle_probe_freshness(request):
        """POST /comcon/probe-freshness -- queue a hash-only freshness probe.

        Mirrors _handle_load_workflow but carries NO workflow payload. The
        browser (comcon_sync.js) picks up the probe_freshness_hash command on
        its next pending-command poll, computes the LIVE freshness hash, and
        ACKs it back WITHOUT capturing or pushing a PNG. The backend reads the
        stashed result via GET /comcon/probe-result. This is the cheap primitive
        that lets the editor verify a cached image is still fresh without a full
        20-30s capture.
        """
        global _pending_command, _command_set_at, _command_id_seq
        _command_id_seq += 1
        _pending_command = {
            "type": "probe_freshness_hash",
            "cmd_id": _command_id_seq,
        }
        _command_set_at = time.time()
        _reset_command_claim()
        return _aio_web.json_response({"ok": True, "cmd_id": _command_id_seq})

    async def _handle_probe_result(request):
        """GET /comcon/probe-result -- return the last hash-only probe result.

        Returns the stashed {"cmd_id", "freshness_hash", "at"} dict reported by
        comcon_sync.js via command-ack, or an empty object when no probe has
        been ACKed yet. The backend matches cmd_id to know the result is fresh.
        """
        return _aio_web.json_response(_last_probe_result or {})

    async def _handle_pending_command(request):
        """GET /comcon/pending-command -- comcon_sync.js polls this every tick.

        Refreshes _last_comfy_sync (proves the tab is alive). Returns the
        queued command, or {"type": "none"} when nothing is pending. A command
        that has not been ACKed within 15 seconds is treated as stale and
        expired. The command is NOT cleared here — it is cleared on ACK so a
        single poll can't drop it before comcon_sync.js finishes applying it.
        """
        global _last_comfy_sync, _pending_command
        # PAGE policy (core/route_policy) -- only comcon_sync.js in the
        # ComfyUI page on this machine reaches this.
        _last_comfy_sync = time.time()
        # Which page polled (claim hand-over liveness).
        try:
            page_id = str((getattr(request, "query", None) or {}).get("page") or "")[:64]
        except Exception:
            page_id = ""
        if page_id:
            _page_last_seen[page_id] = _last_comfy_sync
            if len(_page_last_seen) > _PAGE_SEEN_MAX:
                for old in sorted(_page_last_seen, key=_page_last_seen.get)[: len(_page_last_seen) - _PAGE_SEEN_MAX]:
                    _page_last_seen.pop(old, None)
        # 180 s stale guard.
        # Chrome's intensive throttling can clamp the sync.js setInterval to
        # once per 60 s when the ComfyUI tab has been hidden ≥5 min. The
        # editor's load_workflow command must survive AT LEAST one throttled
        # poll cycle. 180 s gives 3× safety margin against Chrome's worst
        # case + ~20-30 s for the editor load+fit+capture+push round-trip
        # on a 453-node workflow. Frontend timeout extended to match (the
        # `TIMEOUT_MS` constant in `frontend/src/components/WorkflowEditorPanel/useEditorLoad.ts`).
        if _pending_command is not None and time.time() - _command_set_at > 180:
            _pending_command = None
        if _pending_command is not None:
            return _aio_web.json_response({**_pending_command, "boot": _NODE_BOOT_ID})
        return _aio_web.json_response({"type": "none", "boot": _NODE_BOOT_ID})

    async def _handle_command_claim(request):
        """POST /comcon/command-claim -- a ComfyUI page asks to RUN the pending
        command. Body {"cmd_id": int, "page_id": str} -> {"claimed": bool,
        "reason": str}.

        With two ComfyUI pages open on this node, both would run the same
        command, so claims are arbitrated. The first claim for a cmd_id wins; the same
        page re-claiming gets True again; any other page gets False and skips
        it - unless the holder has not polled for CLAIM_TAKEOVER_SILENT_S (it
        was closed or reloaded mid-command), then the claim moves to the asker.
        Only the CURRENT pending command can be claimed.

        {"cmd_id", "page_id", "release": true} (sent by the
        page's pagehide via navigator.sendBeacon) RELEASES that page's claim on
        that command, so another open page can run it at once instead of after
        CLAIM_TAKEOVER_SILENT_S. Only the holder can release its own claim.
        """
        global _command_claim
        try:
            body = await request.json()
        except Exception:
            body = None
        if not isinstance(body, dict):
            return _aio_web.json_response({"error": "Invalid JSON"}, status=400)
        cmd_id = body.get("cmd_id")
        page_id = str(body.get("page_id") or "")[:64]
        if not isinstance(cmd_id, int) or isinstance(cmd_id, bool) or not page_id:
            return _aio_web.json_response({"error": "cmd_id and page_id required"}, status=400)
        if body.get("release") is True:
            held = _command_claim
            if held is not None and held.get("cmd_id") == cmd_id and held.get("page_id") == page_id:
                _command_claim = None
                return _aio_web.json_response({"released": True})
            return _aio_web.json_response({"released": False})
        if _pending_command is None or _pending_command.get("cmd_id") != cmd_id:
            return _aio_web.json_response({"claimed": False, "reason": "not_pending"})
        now = time.time()
        held = _command_claim
        if held is None or held.get("cmd_id") != cmd_id or held.get("page_id") == page_id:
            _command_claim = {"cmd_id": cmd_id, "page_id": page_id, "at": now}
            return _aio_web.json_response({"claimed": True, "reason": "claimed"})
        holder_seen = max(_page_last_seen.get(held["page_id"], 0.0), held.get("at", 0.0))
        if now - holder_seen > CLAIM_TAKEOVER_SILENT_S:
            _command_claim = {"cmd_id": cmd_id, "page_id": page_id, "at": now}
            return _aio_web.json_response({"claimed": True, "reason": "takeover"})
        return _aio_web.json_response({"claimed": False, "reason": "claimed_by_other"})

    async def _handle_command_ack(request):
        """POST /comcon/command-ack -- comcon_sync.js confirms a command applied.

        BUG-4 race fix: the ACK body must include the cmd_id of the command being
        ACKed. If it doesn't match the current _pending_command, the ACK is stale
        (from a slow in-flight load that was superseded by a newer command) and is
        ignored. This prevents the stale ACK from clearing the newer command.
        """
        global _pending_command
        try:
            body = await request.json()
            ack_cmd_id = body.get("cmd_id")
            probe_hash = body.get("freshness_hash")
        except Exception:
            ack_cmd_id = None
            probe_hash = None

        if _pending_command is None:
            # Nothing to clear. Not an error: a duplicate or late ACK for an
            # already-completed command lands here.
            return _aio_web.json_response({"ok": True})

        # The clear is INSIDE the matched branch: an ACK carrying NO cmd_id --
        # or a body that failed to parse, which sets ack_cmd_id=None above --
        # must not clear a LIVE pending command. Only a positively-matched ACK
        # may clear.
        if ack_cmd_id is None or _pending_command.get("cmd_id") != ack_cmd_id:
            # DEBUG, not INFO/WARNING: this is the designed outcome of the
            # guard - a user switching workflows mid-render, so the page
            # finishes the older load after the newer one is queued - and the
            # newer command is correctly kept. Nothing to act on.
            import logging
            logging.getLogger("comcon_node.api").debug(
                "command-ack ignored: ack cmd_id=%s, current cmd_id=%s",
                ack_cmd_id, _pending_command.get("cmd_id"),
            )
            return _aio_web.json_response({"ok": True, "ignored": True})

        # Hash-only freshness probe: stash the reported live hash BEFORE
        # clearing so the backend can read it back via /comcon/probe-result.
        # Only fires for a probe_freshness_hash command carrying a hash --
        # load_workflow / clear ACKs (no freshness_hash) never populate it.
        if (
            _pending_command.get("type") == "probe_freshness_hash"
            and probe_hash is not None
        ):
            global _last_probe_result
            _last_probe_result = {
                "cmd_id": ack_cmd_id,
                "freshness_hash": probe_hash,
                "at": time.time(),
            }
        # An API-format load's own count, kept
        # only when well-formed (non-negative ints, a known error code).
        if _pending_command.get("type") == "load_workflow" and "drawn" in body:
            drawn, undrawn, err = body.get("drawn"), body.get("undrawn"), body.get("error")
            if (type(drawn) is int and type(undrawn) is int and drawn >= 0 and undrawn >= 0
                    and err in _LOAD_RESULT_ERRORS):
                global _last_load_result
                _last_load_result = {"cmd_id": ack_cmd_id, "drawn": drawn, "undrawn": undrawn,
                                     "error": err, "at": time.time()}
        _pending_command = None
        return _aio_web.json_response({"ok": True})

    def _boot_autostart_status() -> dict:
        try:
            from ..core import boot_autostart as _ba
            from ..core.config import get_data_dir as _gdd
            return _ba.status(load_config(), _gdd())
        except Exception:
            diag.exception("[Comcon] boot-autostart status failed")
            return {"enabled": False, "installed": False, "mechanism": None,
                    "will_start_after_reboot": False, "starts_at": None, "reason": "error"}

    def _reconcile_boot_hook() -> None:
        try:
            import sys as _sys_ba
            from ..core import boot_autostart as _ba
            from ..core.config import get_data_dir as _gdd
            from ..core.supervisor_link import read_supervisor_json as _rsj
            _dd = _gdd()
            _sv = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "runtime", "supervisor.py")
            _ba.ensure(load_config(), _rsj(_dd).get("launch_context") or "bare_python",
                       _sys_ba.executable, _sv, _dd)
        except Exception:
            diag.exception("[Comcon] boot-autostart reconcile failed")

    async def _handle_status(request):
        """GET /comcon/status -- returns tier, connection state, version, dashboard URL."""
        cfg = load_config()
        raw_url = cfg.get("server_url", "").strip()
        dashboard_url = ""
        if raw_url:
            from urllib.parse import urlparse
            http_url = raw_url.replace("wss://", "https://").replace("ws://", "http://")
            parsed = urlparse(http_url)
            if parsed.scheme and parsed.netloc:
                dashboard_url = f"{parsed.scheme}://{parsed.netloc}/dashboard"
        # /comcon/status has no auth gate (the panel reads it before login).
        # PAGE policy (core/route_policy): only the ComfyUI page on this
        # machine reads status, so the owner's email may be included.
        _is_local = True

        # the worker JWT is minted on demand
        # from the durable worker_token and held in memory only -- it is never
        # read from or written to comcon_config.json. "logged_in" therefore
        # means we currently hold (or can mint) a valid worker JWT.
        # _mint_worker_jwt serves a cached JWT when valid, mints a fresh one
        # when missing or expiring, preserves the 60s cold-start grace (a
        # startup-race 401 is transient and does not trip the re-login disable
        # flag), and returns None without retrying once a terminal 401 has
        # disabled minting until interactive re-login.
        _jwt_valid = bool(_mint_worker_jwt())

        # cloud_token and jwt intentionally omitted from response.
        # The sidebar only needs logged_in (bool) -- raw tokens must not be
        # served to any LAN device that can reach ComfyUI port 8188.
        # user_email is only returned to
        # local/private-IP callers. Any LAN device that can reach ComfyUI on
        # 0.0.0.0:8188 must not learn the operator's email address. The
        # _is_local check above is the authority.
        resp = {
            "tier": get_tier(),
            "connected": is_connected(),
            # WHY the control link is (not) up, read
            # from the one authority the WS loop writes -- so the panel can say
            # "refused: clock off" / "removed from account" / "backend
            # unreachable, retrying" instead of an unexplained red dot.
            "connection_state": state.connection_state.value,
            "connection_detail": state.connection_detail,
            "connection_detail_since": state.connection_detail_since,
            "logged_in": _jwt_valid,
            "version": COMCON_VERSION,
            "dashboard_url": dashboard_url,
        }
        if _is_local:
            resp["user_email"] = get_cloud_email()
        from ..core.config import telemetry_effectively_enabled
        resp["telemetry_enabled"] = telemetry_effectively_enabled(cfg)
        # "Starts automatically after reboot: yes/no" -- derived from the ONE
        # marker via boot_decision.
        resp["boot_autostart"] = _boot_autostart_status()
        # Set only when THIS ComfyUI was started by
        # boot recovery (ISO UTC) -- the panel shows "Auto-started after reboot".
        resp["autostarted_at"] = getattr(state, "autostarted_at", None)
        if state.update_available:
            resp["update_available"] = True
            resp["latest_version"] = state.latest_version
        return _aio_web.json_response(resp)

    async def _handle_upload_media(request):
        """POST /comcon/upload-media -- token-authed point-to-point media staging.

        Auth: offline HMAC verify of the backend-minted local upload token
        (_verify_local_upload_token) against the in-memory worker_token. NO DB, NO
        network. The token binds (worker_id, user_id, content_type, exp); content_type
        is a security boundary, so an image token cannot stage video.

        Write target: ComfyUI input dir ONLY, via basename sanitization plus the
        realpath-commonpath containment in _resolve_safe_image_path. The destination
        extension is derived from the VERIFIED content_type, never from the client
        filename, so the caller cannot smuggle a disallowed type. No body-supplied
        path is honored.
        """
        cfg = load_config()
        server_url = cfg.get("server_url", "").strip()
        worker_token = cfg.get("worker_token", "").strip()

        def _cors(resp):
            resp.headers["Access-Control-Allow-Origin"] = _derive_allowed_origin(server_url)
            resp.headers["Access-Control-Allow-Private-Network"] = "true"
            resp.headers["Vary"] = "Origin"
            return resp

        q = request.rel_url.query
        tok = q.get("tok", "")
        worker_id = q.get("worker_id", "")
        user_id = q.get("user_id", "")
        content_type = q.get("content_type", "")

        canonical_ext = _UPLOAD_ALLOWED_CONTENT_TYPES.get(content_type)
        if canonical_ext is None:
            diag.warning("[Comcon] upload-media rejected content_type=%r", content_type)
            return _cors(_aio_web.json_response(
                {"error": f"content_type '{content_type}' not allowed"}, status=415))

        if not _verify_local_upload_token(tok, worker_token, worker_id, user_id, content_type):
            diag.warning("[Comcon] upload-media 403 (bad/expired/scope tok) from %s", request.get("comcon_peer"))
            return _cors(_aio_web.Response(status=403, text="Forbidden: invalid upload token"))

        try:
            from folder_paths import get_input_directory
            input_dir = get_input_directory()
        except ImportError:
            input_dir = os.path.join(
                os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
                "input",
            )
        os.makedirs(input_dir, exist_ok=True)

        try:
            reader = await request.multipart()
            field = await reader.next()
            if field is None or field.name != "media":
                return _cors(_aio_web.json_response({"error": "Expected 'media' field"}, status=400))

            raw_name = os.path.basename(field.filename or "upload")
            stem = re.sub(r"[^\w.\-]", "_", os.path.splitext(raw_name)[0]) or "upload"
            filename = stem + canonical_ext

            dest = _resolve_safe_image_path(input_dir, "", filename)
            if dest is None:
                return _cors(_aio_web.json_response({"error": "Unsafe filename"}, status=400))

            max_bytes = _UPLOAD_MAX_BYTES.get(content_type, 50 * 1024 * 1024)
            written = 0
            first_chunk = True
            with open(dest, "wb") as fh:
                while True:
                    chunk = await field.read_chunk(65536)
                    if not chunk:
                        break
                    if first_chunk:
                        first_chunk = False
                        if not _check_media_magic(chunk, content_type):
                            fh.close()
                            os.remove(dest)
                            diag.warning("[Comcon] upload-media magic mismatch for %s", content_type)
                            return _cors(_aio_web.json_response(
                                {"error": "File content does not match the authorized type"},
                                status=415))
                    written += len(chunk)
                    if written > max_bytes:
                        fh.close()
                        os.remove(dest)
                        return _cors(_aio_web.json_response({"error": "File too large"}, status=413))
                    fh.write(chunk)

            diag.info("[Comcon] Staged media: %s (%d bytes, %s)", filename, written, content_type)
            return _cors(_aio_web.json_response({"filename": filename, "bytes": written}))
        except Exception as exc:
            diag.error("[Comcon] upload-media error: %s", exc)
            return _cors(_aio_web.json_response({"error": str(exc)}, status=500))

    async def _handle_upload_media_options(request):
        """OPTIONS /comcon/upload-media -- CORS/PNA preflight advertising POST."""
        cfg = load_config()
        server_url = cfg.get("server_url", "").strip()
        resp = _aio_web.Response(status=200)
        resp.headers["Access-Control-Allow-Origin"] = _derive_allowed_origin(server_url)
        resp.headers["Access-Control-Allow-Private-Network"] = "true"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
        resp.headers["Vary"] = "Origin"
        return resp

    async def _handle_auth_login(request):
        """POST /comcon/auth/login -- proxy login to Comcon cloud and persist token."""
        try:
            body = await request.json()
        except Exception:
            return _aio_web.json_response({"error": "Invalid JSON"}, status=400)

        email = (body.get("email") or "").strip()
        password = body.get("password") or ""

        if not email or not password:
            return _aio_web.json_response({"error": "email and password required"}, status=400)

        server_url = resolve_server_url(load_config(), save_default=True)
        if server_url is None:
            return _aio_web.json_response({"error": INSECURE_SERVER_MESSAGE}, status=400)

        login_url = f"{server_url}/api/auth/login"
        payload = json.dumps({"email": email, "password": password}).encode("utf-8")

        try:
            loop = asyncio.get_event_loop()
            resp_data = await loop.run_in_executor(
                None, _sync_http_post, login_url, payload,
                {"Content-Type": "application/json", "User-Agent": _COMCON_UA},
            )

            tier = resp_data.get("tier", "free")
            cloud_token = resp_data.get("cloud_token", "")
            jwt = resp_data.get("jwt", "")

            save_config_field("user_email", email)
            save_config_field("user_tier", tier)
            if cloud_token:
                save_config_field("cloud_token", cloud_token)
            # the login JWT is held in memory only and re-enables minting.
            # It is never written to comcon_config.json, and the browser-class
            # refresh_token is intentionally discarded (not persisted).
            if jwt:
                _seed_worker_jwt_cache(jwt)
            # Decision 4 (Option A): Reuse existing worker_token if this machine is already
            # registered. Only generate a new token on first-time setup (no existing token).
            # Rotating tokens on every login causes fragile reconnect races during backend restarts.
            existing_worker_token = load_config().get("worker_token", "")
            if not is_placeholder_token(existing_worker_token):
                unique_worker_token = existing_worker_token
                diag.info("[Comcon] Reusing existing machine identity token (stable across logins)")
            else:
                import secrets as _secrets
                unique_worker_token = _secrets.token_urlsafe(32)
                save_config_field("worker_token", unique_worker_token)
                diag.info("[Comcon] Generated new machine identity token (first-time setup)")

            # Ensure the result-sync queue is running now that we have a
            # valid token. On first-time setup no token existed at startup, so
            # the queue was never started and results would sit unsynced until
            # the next full restart.
            _ensure_result_sync_started(unique_worker_token)

            # After successful login with JWT, register this worker to the user's account.
            # Uses the unique worker_token just generated.
            if jwt:
                await _register_worker_after_login_async(server_url, jwt)

            # Force-close existing WS so it reconnects with the new worker_token.
            # Without this, the WS stays connected with the old/placeholder token
            # and the newly registered worker never appears online.
            with state.ws_lock:
                old_ws = state.ws_instance
            if old_ws:
                try:
                    old_ws.close()
                except Exception as exc:
                    diag.debug("[Comcon] Could not close existing WS during login -- will reconnect: %s", exc)

            # Wake the WS state machine — login provides valid credentials,
            # so transition from DISABLED/DORMANT to ACTIVE.
            state.connection_state = ConnectionState.ACTIVE
            state.ws_consecutive_failures = 0
            state.wake_event.set()

            return _aio_web.json_response({
                "ok": True,
                "tier": tier,
                "email": email,
                "has_cloud_token": bool(cloud_token),
            })

        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                return _aio_web.json_response({"error": SIGN_IN_REFUSED_MESSAGE}, status=401)
            elif exc.code == 404:
                return _aio_web.json_response({"error": "Server not found — check connection"}, status=404)
            elif exc.code >= 500:
                return _aio_web.json_response({"error": "Server error — try again in a moment"}, status=exc.code)
            else:
                return _aio_web.json_response({"error": f"Login failed ({exc.code})"}, status=exc.code)
        except Exception as exc:
            diag.error("[Comcon] auth/login error: %s", exc)
            return _aio_web.json_response({"error": "Could not reach Comcon server"}, status=503)

    async def _handle_auth_register(request):
        """POST /comcon/auth/register -- proxy registration to Comcon cloud and persist token."""
        try:
            body = await request.json()
        except Exception:
            return _aio_web.json_response({"error": "Invalid JSON"}, status=400)

        email = (body.get("email") or "").strip()
        password = body.get("password") or ""

        if not email or not password:
            return _aio_web.json_response({"error": "email and password required"}, status=400)

        server_url = resolve_server_url(load_config(), save_default=True)
        if server_url is None:
            return _aio_web.json_response({"error": INSECURE_SERVER_MESSAGE}, status=400)

        register_url = f"{server_url}/api/auth/register"
        payload = json.dumps({"email": email, "password": password}).encode("utf-8")

        try:
            loop = asyncio.get_event_loop()
            resp_data = await loop.run_in_executor(
                None, _sync_http_post, register_url, payload,
                {"Content-Type": "application/json", "User-Agent": _COMCON_UA},
            )

            # A new account gets a verification mail and no token: nothing is
            # stored and no machine is linked until the user verifies and logs in.
            if resp_data.get("status") == "verify_email_sent":
                return _aio_web.json_response({"ok": True, "verify_email": True, "email": email})

            tier = resp_data.get("tier", "free")
            cloud_token = resp_data.get("cloud_token", "")
            jwt = resp_data.get("jwt", "")

            save_config_field("user_email", email)
            save_config_field("user_tier", tier)
            if cloud_token:
                save_config_field("cloud_token", cloud_token)
            import secrets as _secrets
            unique_worker_token = _secrets.token_urlsafe(32)
            save_config_field("worker_token", unique_worker_token)
            # hold the registration JWT in memory only; never persist it.
            if jwt:
                _seed_worker_jwt_cache(jwt)

            # Start the result-sync queue now that a token exists (see the
            # login handler; first-time setup has no token at ComfyUI startup).
            _ensure_result_sync_started(unique_worker_token)

            # After successful registration with JWT, register this worker to the user's account.
            if jwt:
                await _register_worker_after_login_async(server_url, jwt)

            # Force-close existing WS so it reconnects with the new worker_token.
            with state.ws_lock:
                old_ws = state.ws_instance
            if old_ws:
                try:
                    old_ws.close()
                except Exception as exc:
                    diag.debug("[Comcon] Could not close existing WS during registration -- will reconnect: %s", exc)

            # Wake the WS state machine — registration provides valid credentials,
            # so transition from DISABLED/DORMANT to ACTIVE.
            state.connection_state = ConnectionState.ACTIVE
            state.ws_consecutive_failures = 0
            state.wake_event.set()

            return _aio_web.json_response({
                "ok": True,
                "tier": tier,
                "email": email,
            })

        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            try:
                err_json = json.loads(err_body)
                msg = err_json.get("detail", "Registration failed")
            except Exception:
                msg = "Registration failed"
            status = exc.code
            if status == 409:
                return _aio_web.json_response({"error": "Account already exists"}, status=409)
            return _aio_web.json_response({"error": msg}, status=status)
        except Exception as exc:
            diag.error("[Comcon] auth/register error: %s", exc)
            return _aio_web.json_response({"error": "Could not reach Comcon server"}, status=503)

    async def _handle_oauth_start(request):
        """GET /comcon/oauth/{provider}/start -- signed proxy to backend OAuth redirect.

        ?nav=1: called as the popup's own top-level navigation (the panel's
        path) -> answers a 302 to the provider; otherwise JSON {url}."""
        nav = request.rel_url.query.get("nav") == "1"
        provider = request.match_info.get("provider", "google")
        if provider not in ("google", "github"):
            return _aio_web.json_response({"error": "unsupported_provider"}, status=400)

        cfg = load_config()
        server_url = resolve_server_url(cfg, save_default=True)
        if server_url is None:
            return _aio_web.json_response({"error": INSECURE_SERVER_MESSAGE}, status=400)

        # worker_token may be empty on first-login (fresh install or post-DB-wipe).
        # In that case we skip signing — the backend accepts unsigned return_to
        # for loopback / RFC1918 / link-local hosts, which is the standard
        # desktop-app OAuth pattern. After the first OAuth completes the node
        # registers a worker_token and subsequent flows are signed.
        worker_token = cfg.get("worker_token", "")

        # Build the return_to URL pointing at THIS node's OAuth callback handler,
        # on the origin this page was loaded from. It is REBUILT from the Host that enforce() parsed strictly into
        # (name, int port) -- never the raw header, which could carry userinfo
        # ("127.0.0.1:x@evil.com") and move the URL's real hostname. PAGE policy
        # guarantees that name is this machine (localhost / ::1 / one of its
        # IPs -- never a DNS name, never 0.0.0.0).
        # The single-use flow nonce is IN the path; the backend redirects to
        # f"{return_to}/oauth/callback?code=", so the callback URL itself carries
        # the nonce, and the OAUTH_FLOW policy requires this browser's cookie to
        # equal it. return_to is HMAC-signed (rt) only when a worker_token exists;
        # on a first login it goes unsigned and the backend accepts it only for a
        # loopback / private host (and, signed or not, re-checks host and path).
        # The id is not accepted by the callback until the backend has
        # accepted the start (activate_oauth_flow below).
        from ..core import route_policy as _rp
        from ..core.local_origin import http_origin
        flow = _rp.new_flow_id()
        page_origin = request["comcon_page_origin"]
        return_to = f"{http_origin(page_origin)}/comcon/f/{flow}"

        import urllib.parse as _urllib_parse
        qs_params = {"return_to": return_to}
        headers = {"User-Agent": _COMCON_UA}
        if not is_placeholder_token(worker_token):
            # Signed flow: sign return_to with worker_token (the backend still
            # requires a private / loopback host and the /comcon/f/ path).
            from ..core.oauth_tokens import generate_rt_token
            rt_token = generate_rt_token(worker_token, provider, return_to)
            qs_params["rt"] = rt_token
            headers["Authorization"] = f"Bearer {worker_token}"
        # else: unsigned first-login — backend accepts loopback/RFC1918 only.

        qs = _urllib_parse.urlencode(qs_params)
        redirect_url = f"{server_url}/api/auth/oauth/{provider}/redirect?{qs}"

        loop = asyncio.get_event_loop()
        try:
            resp_data = await loop.run_in_executor(
                None, _sync_http_get, redirect_url, headers, 10,
            )
            url = resp_data.get("url", "")
            if not url:
                if nav:
                    return _oauth_result_page(False, "Sign-in could not start. Please try again.")
                return _aio_web.json_response({"error": "no_url_from_backend"}, status=502)
            # Bind the coming callback to THIS browser
            # (OAUTH_FLOW): single-use nonce, HttpOnly, SameSite=Lax (rides the
            # top-level redirect back), scoped to exactly this callback's path.
            # With ?nav=1 the panel opens THIS URL as a top-level popup, so
            # the cookie is first-party even when the panel is in a cross-site
            # iframe (where a fetch() could not set it) -- then 302 to the provider.
            _rp.activate_oauth_flow(flow)
            # A plain 302 Response (an HTTPFound instance is an exception
            # and must be raised, not returned).
            resp = (_aio_web.Response(status=302, headers={"Location": url}) if nav
                    else _aio_web.json_response({"url": url}))
            resp.set_cookie(_rp.OAUTH_FLOW_COOKIE, flow, max_age=int(_rp.OAUTH_FLOW_TTL_S),
                            path=f"/comcon/f/{flow}", httponly=True, samesite="Lax")
            return resp
        except urllib.error.HTTPError as exc:
            diag.warning("[Comcon] oauth-start backend error: %s %s", exc.code, provider)
            if nav:
                return _oauth_result_page(False, "Sign-in could not start. Please try again.")
            return _aio_web.json_response({"error": f"backend_error_{exc.code}"}, status=502)
        except Exception as exc:
            diag.warning("[Comcon] oauth-start fetch error: %s", exc)
            if nav:
                return _oauth_result_page(False, "Comcon servers are unreachable. Please try again.")
            return _aio_web.json_response({"error": "fetch_error"}, status=502)

    def _oauth_result_page(success: bool, message: str) -> _aio_web.Response:
        """Return a self-closing HTML page shown in the OAuth popup window."""
        if success:
            body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Comcon — Signed in</title>
<style>body{{font-family:system-ui,sans-serif;display:flex;align-items:center;
justify-content:center;height:100vh;margin:0;background:#111;color:#eee}}
.box{{text-align:center;padding:2rem}}.icon{{font-size:3rem}}</style></head>
<body><div class="box"><div class="icon">✅</div>
<h2>{message}</h2><p>This window will close automatically.</p></div>
<script>setTimeout(()=>window.close(),1500);</script></body></html>"""
        else:
            body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Comcon — Sign-in failed</title>
<style>body{{font-family:system-ui,sans-serif;display:flex;align-items:center;
justify-content:center;height:100vh;margin:0;background:#111;color:#eee}}
.box{{text-align:center;padding:2rem}}.icon{{font-size:3rem}}</style></head>
<body><div class="box"><div class="icon">❌</div>
<h2>{message}</h2><p>You may close this window.</p></div></body></html>"""
        return _aio_web.Response(text=body, content_type="text/html")

    async def _handle_oauth_callback(request):
        """GET /comcon/oauth/callback -- receive ?code= from backend after OAuth.

        This is the return_to endpoint that receives the one-time code from the
        backend after Google/GitHub OAuth completes. It exchanges the code for
        credentials, stores them, activates the WS connection, and returns a
        self-closing HTML page so the popup window can close automatically.
        """
        code = request.rel_url.query.get("code", "")
        error = request.rel_url.query.get("error", "")

        if error:
            diag.warning("[Comcon] OAuth callback received error: %s", error)
            return _oauth_result_page(False, "Sign-in failed. Please try again.")

        if not code:
            diag.warning("[Comcon] OAuth callback received no code or error param")
            return _oauth_result_page(False, "Sign-in failed: no code received.")

        cfg = load_config()
        server_url = resolve_server_url(cfg)
        if server_url is None:
            return _oauth_result_page(False, INSECURE_SERVER_MESSAGE)

        # Exchange one-time code for JWT + refresh_token via backend.
        # Backend expects JSON body (Pydantic OAuthExchangeRequest).
        exchange_url = f"{server_url}/api/auth/oauth/exchange"
        import json as _json
        exchange_payload = _json.dumps({"code": code}).encode("utf-8")
        exchange_headers = {
            "User-Agent": _COMCON_UA,
            "Content-Type": "application/json",
        }
        loop = asyncio.get_event_loop()
        try:
            resp_data = await loop.run_in_executor(
                None, _sync_http_post, exchange_url, exchange_payload, exchange_headers,
            )
        except urllib.error.HTTPError as exc:
            diag.error("[Comcon] OAuth exchange HTTP error: %s", exc.code)
            return _oauth_result_page(False, "Sign-in failed. Please try again.")
        except Exception as exc:
            diag.error("[Comcon] OAuth exchange error: %s", exc)
            return _oauth_result_page(False, "Sign-in failed. Please try again.")

        jwt_token = resp_data.get("jwt") or resp_data.get("access_token", "")
        if not jwt_token:
            diag.error("[Comcon] OAuth exchange returned no JWT: %s", list(resp_data.keys()))
            return _oauth_result_page(False, "Sign-in failed. Please try again.")

        # hold the OAuth JWT in memory only; the refresh_token is discarded.
        _seed_worker_jwt_cache(jwt_token)

        try:
            import base64 as _b64
            payload_b64 = jwt_token.split('.')[1]
            payload_b64 += '=' * (4 - len(payload_b64) % 4)
            payload = json.loads(_b64.urlsafe_b64decode(payload_b64))
            email = payload.get("email", "")
            tier = payload.get("tier", "free")
            if email:
                save_config_field("user_email", email)
            save_config_field("user_tier", tier)
        except Exception:
            email = ""

        # Reuse or generate worker_token (stable machine identity)
        existing_wt = cfg.get("worker_token", "")
        if not is_placeholder_token(existing_wt):
            diag.info("[Comcon] OAuth callback: reusing existing machine identity token")
        else:
            import secrets as _secrets
            existing_wt = _secrets.token_urlsafe(32)
            save_config_field("worker_token", existing_wt)
            diag.info("[Comcon] OAuth callback: generated new machine identity token")

        # Register worker in background (non-blocking)
        await loop.run_in_executor(None, _register_worker_after_login, server_url, jwt_token)

        # Wake the WS connection
        with state.ws_lock:
            old_ws = state.ws_instance
        if old_ws:
            try:
                old_ws.close()
            except Exception as exc:
                diag.debug("[Comcon] Could not close existing WS during OAuth callback: %s", exc)
        state.connection_state = ConnectionState.ACTIVE
        state.ws_consecutive_failures = 0
        state.wake_event.set()

        diag.info("[Comcon] OAuth callback: login complete for account %s", redact(email))
        return _oauth_result_page(True, f"Signed in as {email}" if email else "Signed in successfully")

    async def _handle_auth_logout(request):
        """POST /comcon/auth/logout -- clear cloud credentials from config."""
        global _worker_jwt_cache, _worker_jwt_expires_at, _mint_disabled_until_relogin
        # Logout wipes credentials: PAGE policy (core/route_policy) -- only the
        # ComfyUI page on this machine reaches this handler.
        save_config_field("cloud_token", "")
        # worker_token is NOT cleared on logout — it's the machine's stable
        # identity, not the user's session. Resetting it on every logout caused
        # duplicate worker rows in the backend (AUTH-FIX-3F bug A).
        save_config_field("user_email", "")
        save_config_field("user_tier", "free")
        save_config_field("jwt", "")
        # drop the in-memory JWT and disable minting until interactive
        # re-login. Without this, the next status poll would mint a fresh JWT
        # from the still-valid worker_token and silently undo the logout.
        _worker_jwt_cache = None
        _worker_jwt_expires_at = 0.0
        _mint_disabled_until_relogin = True

        # Close the WS connection so the worker goes offline immediately.
        # Set DISABLED so ws_loop doesn't reconnect with the placeholder token.
        state.connection_state = ConnectionState.DISABLED
        with state.ws_lock:
            old_ws = state.ws_instance
        if old_ws:
            try:
                old_ws.close()
            except Exception as exc:
                diag.debug("[Comcon] Could not close existing WS during logout -- ignoring: %s", exc)

        return _aio_web.json_response({"ok": True})

    async def _handle_sync_ready(request):
        """Called by comcon_sync.js when it finishes initializing."""
        state.sync_ready = True
        return _aio_web.json_response({"ok": True})

    async def _handle_reconnect(request):
        """POST /comcon/reconnect -- wake the WS state machine to attempt reconnection."""
        state.wake_event.set()
        state.connection_state = ConnectionState.ACTIVE
        state.ws_consecutive_failures = 0
        return _aio_web.json_response({"status": "reconnecting"})

    async def _handle_telemetry_preview(request):
        """GET /comcon/telemetry-preview -- preview what telemetry data would be sent."""
        payload = telemetry.build_payload()
        return _aio_web.json_response(payload)

    async def _handle_open_dashboard(request):
        """GET /comcon/open-dashboard -- open the Comcon dashboard, logged in, in
        this worker's browser.

        Only the ComfyUI page on this machine may call it (ComfyUI may listen
        on the LAN, and the one-time login URL redeems into a full dashboard
        session). The one-time URL goes ONLY to the local browser it opens; no
        HTTP response and no log line ever carries it.
        """
        # TOKEN_PAGE policy (core/route_policy): only the page reaches this, and
        # enforce() says whether it carried the proof a one-time login needs.
        token_ok = bool(request.get("comcon_token_ok"))
        cfg = load_config()
        if not token_ok:
            # The page, but without the positive loopback proof a one-time login
            # needs (e.g. Docker, LAN-IP view, behind a proxy): open the plain
            # dashboard; the user signs in there.
            plain = (cfg.get("server_url", "").strip() or "wss://comcon.run").replace("wss://", "https://").replace("ws://", "http://") + "/dashboard"
            opened = await asyncio.get_event_loop().run_in_executor(None, _open_url_in_browser, plain)
            return _aio_web.json_response({"status": "opened_plain" if opened else "no_browser"})
        server_url = cfg.get("server_url", "").strip()

        # mint a fresh in-memory JWT from the durable worker_token.
        loop = asyncio.get_event_loop()
        worker_jwt = await loop.run_in_executor(None, _mint_worker_jwt)

        if not worker_jwt or not server_url:
            # Not logged in (no mintable JWT) - open the login page (no token).
            fallback_url = server_url.replace("wss://", "https://").replace("ws://", "http://") if server_url else "https://comcon.run"
            opened = await loop.run_in_executor(None, _open_url_in_browser, fallback_url)
            return _aio_web.json_response({"status": "opened_login" if opened else "no_browser"})

        # Try to get a one-time token from backend
        http_url = server_url.replace("wss://", "https://").replace("ws://", "http://")
        try:
            data = await loop.run_in_executor(
                None, _sync_http_post, f"{http_url}/api/auth/worker-token", b"",
                {"Authorization": f"Bearer {worker_jwt}", "Content-Type": "application/json", "User-Agent": _COMCON_UA},
                8,
            )
            url = data.get("url", f"{http_url}/dashboard")
        except Exception as exc:
            diag.warning("[Comcon] Failed to get worker auth token for dashboard: %s", exc)
            url = http_url + "/dashboard"

        opened = await loop.run_in_executor(None, _open_url_in_browser, url)
        # Log without the query string: the one-time token must never reach a log.
        diag.info("[Comcon] open-dashboard: %s %s", "opened" if opened else "no browser for", url.split("?", 1)[0])
        return _aio_web.json_response({"status": "opened" if opened else "no_browser"})

    async def _handle_iframe_url(request):
        """GET /comcon/iframe-url — returns one-time authenticated dashboard URL for iframe src.

        Same auth flow as open-dashboard but does NOT open a browser.
        Falls back to bare dashboard URL on any failure.
        """
        cfg = load_config()
        server_url = cfg.get("server_url", "").strip()
        http_url = (
            server_url.replace("wss://", "https://").replace("ws://", "http://")
            if server_url else "https://comcon.run"
        )
        dashboard_url = http_url + "/dashboard"

        # The one-time URL below redeems into a full dashboard session. Only
        # the panel in the ComfyUI page on this machine gets it; anyone else
        # gets the plain (login) dashboard.
        # The token needs POSITIVE proof; without it the panel gets the plain
        # dashboard -- not a block, just no one-time login.
        if not request.get("comcon_token_ok"):  # set by route_policy.enforce (TOKEN_PAGE)
            diag.info("[Comcon] iframe-url: no loopback same-origin proof; serving the plain dashboard (peer %s)", request.get("comcon_peer"))
            return _aio_web.json_response({"url": dashboard_url, "fallback": True, "reason": "not_local"})

        # mint a fresh in-memory JWT from the durable worker_token.
        loop = asyncio.get_event_loop()
        worker_jwt = await loop.run_in_executor(None, _mint_worker_jwt)
        if not worker_jwt:
            return _aio_web.json_response(
                {"url": dashboard_url, "fallback": True, "reason": "no_jwt"}
            )

        try:
            data = await loop.run_in_executor(
                None, _sync_http_post, f"{http_url}/api/auth/worker-token", b"",
                {"Authorization": f"Bearer {worker_jwt}", "Content-Type": "application/json", "User-Agent": _COMCON_UA},
                5,
            )
            one_time_url = data.get("url")
            if one_time_url:
                return _aio_web.json_response({"url": one_time_url})
        except urllib.error.HTTPError as he:
            if he.code == 401:
                return _aio_web.json_response(
                    {"url": dashboard_url, "fallback": True, "reason": "jwt_expired"}
                )
            if he.code == 403:
                # The backend's token<->worker binding gate answers 403
                # (not 401) when the presented JWT is the wrong CLASS -- e.g.
                # unbound, or bound to a worker that is detached/rotated. Left
                # unhandled, the cached credential would pin the panel to
                # "Comcon servers are unreachable" for its whole life even
                # though a fresh mint would succeed immediately.
                #
                # So drop the cached credential and force exactly ONE re-mint.
                # This changes NOTHING about the backend gate -- it does not
                # relax it, retry past it, or fall back to an unbound token; a
                # re-minted JWT faces the identical check, and a worker that is
                # genuinely detached is refused again and degrades honestly. It
                # only stops a stale local credential from pinning the panel to
                # an error it can recover from by itself.
                global _worker_jwt_cache, _worker_jwt_expires_at
                diag.warning(
                    "[Comcon] iframe-url refused (403): dropping the cached "
                    "worker JWT and re-minting once (NODE-2313)"
                )
                _worker_jwt_cache = None
                _worker_jwt_expires_at = 0.0
                retry_jwt = await loop.run_in_executor(None, _mint_worker_jwt)
                if retry_jwt and retry_jwt != worker_jwt:
                    try:
                        data = await loop.run_in_executor(
                            None, _sync_http_post,
                            f"{http_url}/api/auth/worker-token", b"",
                            {"Authorization": f"Bearer {retry_jwt}",
                             "Content-Type": "application/json",
                             "User-Agent": _COMCON_UA},
                            5,
                        )
                        one_time_url = data.get("url")
                        if one_time_url:
                            return _aio_web.json_response({"url": one_time_url})
                    except Exception as retry_exc:
                        # The retry failing is not a silent condition.
                        diag.warning(
                            "[Comcon] iframe-url re-mint retry failed: %s",
                            retry_exc,
                        )
            else:
                diag.warning("[Comcon] iframe-url fetch HTTP %s", he.code)
        except Exception as exc:
            diag.warning("[Comcon] iframe-url fetch failed: %s", exc)

        return _aio_web.json_response(
            {"url": dashboard_url, "fallback": True, "reason": "fetch_error"}
        )

    def _apply_image_cors(response, server_url, is_options=False):
        """Set the CORS + Private-Network headers the dashboard fetch needs.

        ACAO is DERIVED from server_url (never hardcoded). PNA is future-proofing for
        Chrome's Private Network Access enforcement (loopback fetched from a public origin).
        """
        origin = _derive_allowed_origin(server_url)
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Private-Network"] = "true"
        response.headers["Vary"] = "Origin"
        response.headers["Cache-Control"] = "private, max-age=3600"
        if is_options:
            response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
        return response

    async def _handle_comcon_image(request):
        """GET /comcon/image - serve a worker output by HMAC-scoped `tok`.

        Policy SIGNED (core/route_policy.py): this machine only, with a valid token.

        Params: filename, subfolder, type (output|temp), tok, worker_id.
        Auth: offline HMAC verify against the in-memory worker_token (no DB, no network).
        Safety: path-safe read strictly inside the resolved output/temp dir.
        """
        import folder_paths  # ComfyUI-provided; resolves output/temp dirs cross-platform

        cfg = load_config()
        server_url = cfg.get("server_url", "").strip()
        worker_token = cfg.get("worker_token", "").strip()

        q = request.rel_url.query
        filename = q.get("filename", "")
        subfolder = q.get("subfolder", "")
        type_ = q.get("type", "output")
        tok = q.get("tok", "")
        worker_id = q.get("worker_id", "")

        if type_ not in ("output", "temp"):
            resp = _aio_web.Response(status=400)
            return _apply_image_cors(resp, server_url)

        # Offline HMAC verify: fail -> 403, no body.
        if not _verify_local_image_token(
            tok, worker_token, worker_id, type_, subfolder, filename
        ):
            diag.warning("[Comcon] /comcon/image 403 (bad/expired tok) from %s", request.get("comcon_peer"))
            resp = _aio_web.Response(status=403)
            return _apply_image_cors(resp, server_url)

        # Resolve base dir and path-safe candidate.
        if type_ == "output":
            base_dir = folder_paths.get_output_directory()
        else:
            base_dir = folder_paths.get_temp_directory()
        path = _resolve_safe_image_path(base_dir, subfolder, filename)
        if path is None:
            diag.warning("[Comcon] /comcon/image 403 (traversal) from %s", request.get("comcon_peer"))
            resp = _aio_web.Response(status=403)
            return _apply_image_cors(resp, server_url)

        if not os.path.isfile(path):
            resp = _aio_web.Response(status=404)
            return _apply_image_cors(resp, server_url)

        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except OSError as exc:
            diag.warning("[Comcon] /comcon/image read failed for %s: %s", path, exc)
            resp = _aio_web.Response(status=404)
            return _apply_image_cors(resp, server_url)

        ext = os.path.splitext(path)[1].lower()
        content_type = _IMAGE_CONTENT_TYPES.get(ext, "application/octet-stream")
        resp = _aio_web.Response(body=body, content_type=content_type)
        return _apply_image_cors(resp, server_url)

    async def _handle_comcon_image_options(request):
        """OPTIONS /comcon/image - CORS/PNA preflight."""
        cfg = load_config()
        server_url = cfg.get("server_url", "").strip()
        resp = _aio_web.Response(status=200)
        return _apply_image_cors(resp, server_url, is_options=True)

    # Register EVERY /comcon/* route from the ONE policy table, each wrapped
    # by the ONE enforcement point. No other registration of a /comcon path
    # may exist (tests/test_route_policy.py).
    from ..core import route_policy as _route_policy
    _route_policy.warn_if_container()
    # The interface list is read now and then
    # every 30 s in the background -- the page check only reads the snapshot.
    from ..core.local_origin import start_interface_refresher
    start_interface_refresher()
    _router = _PromptServer.instance.app.router
    _handlers = dict(locals())
    for _route in _route_policy.ROUTES:
        _handler = _handlers.get(_route.handler)
        if _handler is None:
            diag.critical("[Comcon] route table names missing handler %s for %s %s",
                            _route.handler, _route.method, _route.path)
            continue
        _router.add_route(
            _route.method, _route.path,
            _route_policy.enforce(
                _route, _handler, json_response=_aio_web.json_response,
                html_response=lambda text, status=200: _aio_web.Response(
                    text=text, status=status, content_type="text/html"),
            ),
        )

    # ------------------------------------------------------------------
    # Patch ComfyUI's origin_only_middleware for iframe embedding support.
    # ComfyUI blocks cross-origin requests on loopback addresses to prevent CSRF.
    # Comcon embeds ComfyUI in an iframe from a different origin, triggering this.
    # Fix: skip the origin check for safe methods (GET/HEAD) — standard CSRF practice.
    # State-changing methods (POST/PUT/DELETE/PATCH) keep the original check.
    # ------------------------------------------------------------------
    try:
        _app = _PromptServer.instance.app
        for _i, _mw in enumerate(_app.middlewares):
            _mw_name = getattr(_mw, '__qualname__', getattr(_mw, '__name__', ''))
            if 'origin_only_middleware' in _mw_name:
                _original_origin_mw = _mw

                @_aio_web.middleware
                async def _comcon_origin_patch(request, handler, _orig=_original_origin_mw):
                    # Bypass origin check only for Comcon's own /comcon/* paths on safe methods.
                    # All other ComfyUI paths (/history, /queue, /view, etc.) retain full origin
                    # validation — prevents cross-origin reads of ComfyUI API by third-party pages.
                    if request.path.startswith('/comcon/') and request.method in ('GET', 'HEAD', 'OPTIONS'):
                        if request.method == 'OPTIONS':
                            return _aio_web.Response()
                        return await handler(request)
                    return await _orig(request, handler)

                _app.middlewares[_i] = _comcon_origin_patch
                diag.debug("[Comcon] Patched origin_only_middleware -- GET/HEAD bypass for iframe embedding")
                break
    except Exception as _e:
        diag.warning(
            "[Comcon] Could not patch origin_only_middleware (ComfyUI version incompatibility?). "
            "The Comcon panel may not load in embedded mode. Job execution is unaffected. "
            "Error: %s", _e
        )

    try:
        # Patch ComfyUI's CSP header to allow iframe embedding from any origin.
        # ComfyUI's block_external_middleware sets a strict CSP with no frame-ancestors,
        # which blocks our React app from embedding ComfyUI in an iframe.
        # If this patch fails (e.g. ComfyUI changed its on_response_prepare API),
        # the Comcon panel may not load inside iframes but job execution is unaffected.
        async def _patch_csp(request, response):
            csp = response.headers.get('Content-Security-Policy', '')
            if not csp:
                return
            _cfg = load_config()
            _server = _cfg.get("server_url", "").strip().rstrip("/") or "https://comcon.run"
            # Always replace/inject frame-ancestors — ComfyUI may set an invalid
            # wildcard value like 'http://192.168.0.*:*' (not supported in
            # frame-ancestors per spec) which Chrome warns about and ignores,
            # meaning the Comcon dashboard origin is not whitelisted. Strip any
            # existing frame-ancestors directive and set our own valid value.
            import re as _re
            csp = _re.sub(r';\s*frame-ancestors[^;]*', '', csp).rstrip(';')
            csp = csp + f"; frame-ancestors {_server} 'self';"
            response.headers['Content-Security-Policy'] = csp

        # Tier-1: ensure CORS/PNA headers on /comcon/image even when the patched
        # origin_only_middleware short-circuits the OPTIONS preflight to an empty
        # Response (it returns before _handle_comcon_image_options runs). The GET
        # handler already sets these directly; this hook is the preflight safety net.
        async def _patch_image_cors(request, response):
            if request.path != "/comcon/image":
                return
            _cfg = load_config()
            _server = _cfg.get("server_url", "").strip()
            _origin = _derive_allowed_origin(_server)
            response.headers["Access-Control-Allow-Origin"] = _origin
            response.headers["Access-Control-Allow-Private-Network"] = "true"
            response.headers["Vary"] = "Origin"
            response.headers.setdefault("Cache-Control", "private, max-age=3600")
            if request.method == "OPTIONS":
                response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"

        if hasattr(_PromptServer.instance.app, 'on_response_prepare'):
            _PromptServer.instance.app.on_response_prepare.append(_patch_csp)
            _PromptServer.instance.app.on_response_prepare.append(_patch_image_cors)
            diag.debug("[Comcon] CSP frame-ancestors header injection applied successfully")
    except Exception as exc:
        diag.warning(
            "[Comcon] Could not inject CSP headers (ComfyUI version incompatibility?). "
            "The Comcon panel may not load in embedded mode. Job execution is unaffected. "
            "Error: %s", exc
        )

    diag.debug("[Comcon] All /comcon/* routes registered successfully")

    # No background JWT refresh machinery: the worker JWT is minted on demand
    # from the durable worker_token and held in memory only. Clear any
    # browser-class refresh_token and stale persisted JWT left by older versions.
    _clear_stale_persisted_credentials()

    return True

