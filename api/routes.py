# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""Comcon local /comcon/* aiohttp endpoints.

Registers the node's HTTP routes on ComfyUI's built-in aiohttp server: status
and sign-in for the panel, workflow and canvas sync from the ComfyUI tab, the
signed image and media routes, and the local pages. Who may call each route is
decided by core/route_policy.py.

Map of this file:
  module level      HTTP helpers, worker registration after sign-in, the worker
                    JWT mint
  register_routes() every handler is a closure registered from the policy table:
    workflow sync       workflow-push, workflow-pull
    relayed commands    open-comfy-tab, tab-status, load/clear-workflow,
                        set-close-after-render, probe-freshness, probe-result
    page commands       pending-command, command-claim, command-ack
    panel               status, auth login/register/logout, oauth start/callback,
                        sync-ready, reconnect, telemetry-preview,
                        pair, pair/state, link, unpair
    ComfyUI itself      left as ComfyUI sets it (2.3.89: no origin-check or CSP patch)
"""

import asyncio
import json
import logging
import os
import re
import socket
import threading
import time
import urllib.request
import urllib.error
from typing import Optional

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
# An OLDER comcon_sync.js that polls beside a current one: {"web_version", "at"}. It must not pass for the
# tab above, and does not get to draw (_current_page_should_run). _current_pull_at: the current one's last pull.
_older_page: dict | None = None
_current_pull_at: float = 0.0
_DRAWING_COMMANDS = ("load_workflow", "probe_freshness_hash")
OTHER_PAGE_SEEN_S: float = 15.0   # several polls; the poll clock is not slowed down in a background tab
# The window that tab is drawn in (X-Comcon-Page-View on the same pull), as tab-status `page_view`.
_tab_page_view: dict | None = None
_PAGE_VIEW_RE = re.compile(r"(\d{1,5})x(\d{1,5})@(\d{1,2}(?:\.\d{1,2})?) (visible|hidden) (canvas|page)")


def _page_view_of(raw) -> dict | None:
    m = _PAGE_VIEW_RE.fullmatch(raw or "")
    return m and {"width": int(m[1]), "height": int(m[2]), "scale": float(m[3]),
                  "visible": m[4] == "visible", "nodes_drawn_by": m[5]}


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
_page_versions: dict = {}   # page_id -> the script version it polls with ("" from pages before 2.3.111)
# Longer than a throttled background page stays quiet (~60 s clamp + margin),
# the same bound the editor uses (useEditorLoad TAB_SILENT_LIMIT_S).
CLAIM_TAKEOVER_SILENT_S: float = 75.0
_PAGE_SEEN_MAX = 32


def _reset_command_claim() -> None:
    """A new command was queued: nobody has claimed it yet."""
    global _command_claim
    _command_claim = None


def _current_page_should_run(page_id: str, now: float) -> bool:
    """A page left open over an update still runs the old script, and would draw the editor's picture with it.
    True when `page_id` is such a page while a page with THIS node's script is open too: that one runs the command."""
    if _page_versions.get(page_id) == COMCON_VERSION:
        return False
    return any(v == COMCON_VERSION and now - _page_last_seen.get(p, 0.0) <= OTHER_PAGE_SEEN_S
               for p, v in _page_versions.items())


from ..core.state import (
    diag,
    COMCON_VERSION,
    ConnectionState,
    # local_db accessed via state.local_db (deferred init, see __init__.py)
    is_connected,
    ws_send,
)
from ..core.config import (
    CONFIG_MISSING, CONFIG_OK, INSECURE_SERVER_MESSAGE, is_placeholder_token, load_config,
    load_config_status, resolve_server_url, save_config_field, save_config_fields,
    server_url_is_secure,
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
from ..core.worker_headers import worker_auth_headers
from ..core.redact import redact
# The ONE way the node opens a browser.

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
# True after the server said, in so many words, that this worker must sign in again (a 4008 close with the reason
# reauth_required, or a mint 401 with worker_reauth_required: the password was changed). The panel then shows its
# sign-in card. Never set by a network error, a timeout or a 5xx. A sign-in or a good mint clears it.
_relogin_required: bool = False
# Counts sign-ins and "sign in again" words. A mint reads it before it asks the server and throws the answer away when
# it changed meanwhile: that answer is about the sign-in before. The lock makes the check and the store one step.
_signin_epoch: int = 0
_signin_lock = threading.Lock()
# One-shot guard so the startup stale-credential migration runs once.
_stale_credentials_cleared: bool = False


class _EditorFrameSender:
    """2.3.105 (critic F2): sends the editor's WORKFLOW_CHANGED / GRAPH_SNAPSHOT frames from ONE thread.

    ws_send serialises up to tens of MB of JSON, takes ws_send_lock (a tunnel thread can hold it for a
    whole large frame) and writes a blocking socket: none of that may run on ComfyUI's aiohttp loop.
    One thread keeps the frames in order across pushes; one waiting slot per kind (newest wins) bounds
    the memory a slow socket can pin. WORKFLOW_CHANGED always goes before its GRAPH_SNAPSHOT."""

    def __init__(self, send):
        self._send = send
        self._cv = threading.Condition()
        self._wf = None
        self._snap = None
        self._thread = None
        self._busy = False

    def submit(self, wf_frame, snap_frame) -> None:
        if wf_frame is None and snap_frame is None:
            return
        with self._cv:
            if wf_frame is not None:
                self._wf = wf_frame
            if snap_frame is not None:
                self._snap = snap_frame
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="comcon-editor-sender", daemon=True)
                self._thread.start()
            self._cv.notify()

    def _run(self) -> None:
        while True:
            with self._cv:
                while self._wf is None and self._snap is None:
                    self._cv.wait()
                wf, snap, self._wf, self._snap = self._wf, self._snap, None, None
                self._busy = True
            for frame in (wf, snap):
                if frame is None:
                    continue
                try:
                    self._send(frame)
                except Exception as exc:
                    diag.warning("[Comcon] editor frame %s not sent: %s", frame.get("type"), exc)
            with self._cv:
                self._busy = False
                self._cv.notify_all()

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until nothing is waiting or being sent (tests; shutdown). False on timeout."""
        deadline = time.time() + timeout
        with self._cv:
            while self._wf is not None or self._snap is not None or self._busy:
                left = deadline - time.time()
                if left <= 0:
                    return False
                self._cv.wait(left)
        return True


_editor_sender = _EditorFrameSender(lambda frame: ws_send(frame))


def _register_worker_after_login(server_url: str, jwt: Optional[str] = None) -> Optional[str]:
    """
    Register or update this worker to the logged-in user's account.

    Called after successful login. Uses the JWT to authenticate and provide
    machine_id, worker_token, hostname, and other metadata to the backend.

    Interactive callers pass the fresh login-response JWT directly so
    first-time registration works before any workers row exists. A caller with
    no JWT (a re-registration not driven by an interactive login) mints one on
    demand from the durable worker_token instead of reading a stored JWT.

    No silent failures: all errors are logged explicitly. Returns "ok" when the server accepted this worker for
    the account, "taken" on its 409 (another account owns it), else None.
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
            jwt = _mint_single_flight()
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
        return "ok"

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
        return "taken" if exc.code == 409 else None

    except Exception as exc:
        diag.error("[Comcon] Worker registration error: %s", exc)
    return None


LINK_TAKEN_MESSAGE = "This ComfyUI is linked to another Comcon account."


def _ensure_machine_token() -> "str | None":
    """The machine's worker_token, created on first setup. None when the config could not be read
    (locked or damaged) or the new token could not be saved: a NEW identity is only ever made
    over a file that is `ok` or `missing`, never over one we merely failed to read."""
    cfg, status = load_config_status(writer=True)
    if status not in (CONFIG_OK, CONFIG_MISSING):
        diag.error("[Comcon] Not creating a machine identity: comcon_config.json is %s", status)
        return None
    worker_token = cfg.get("worker_token", "")
    if is_placeholder_token(worker_token):
        import secrets as _secrets
        worker_token = _secrets.token_urlsafe(32)
        if not save_config_field("worker_token", worker_token):        # machine identity only, not the account
            return None
        diag.info("[Comcon] Generated new machine identity token (first-time setup)")
    return worker_token


async def _confirm_sign_in_for_this_worker(server_url: str, jwt: str, email: str, tier: str) -> Optional[str]:
    """THE sign-in-is-the-link step (node 2.3.90, core/pairing.py): the server must accept THIS worker for the
    signed-in account (it answers 409 when another account owns it). Nothing of the sign-in (e-mail, tier, JWT) is
    kept unless it did: "ok", "taken" or None (could not confirm). Login, register and the OAuth callback all
    come here."""
    if not jwt:
        return None
    loop = asyncio.get_event_loop()
    # Disk work (read, fsync'd save, backup) runs off ComfyUI's event loop.
    worker_token = await loop.run_in_executor(None, _ensure_machine_token)
    if worker_token is None:
        return None                       # config locked/damaged: never mint a new identity over it
    outcome = await loop.run_in_executor(None, _register_worker_after_login, server_url, jwt)
    if outcome != "ok":
        return outcome
    old_email = (await loop.run_in_executor(None, load_config)).get("user_email") or ""
    old_email = old_email.strip().lower()
    if email and old_email and old_email != email.strip().lower():
        from ..core import pairing
        pairing.clear_sessions()           # another account now owns this worker: old browsers sign in again
    fields = {"user_tier": tier}
    if email:
        fields["user_email"] = email
    if not await loop.run_in_executor(None, save_config_fields, fields):
        diag.warning("[Comcon] Signed in, but the account details could not be saved to comcon_config.json")
    _seed_worker_jwt_cache(jwt)          # memory only; the refresh_token is never kept
    _ensure_result_sync_started(worker_token)
    # the WS reconnects with the (possibly new) worker_token
    with state.ws_lock:
        old_ws = state.ws_instance
    if old_ws:
        try:
            state.close_ws(old_ws)
        except Exception as exc:
            diag.debug("[Comcon] Could not close existing WS after sign-in -- will reconnect: %s", exc)
    # 2.3.115: the panel reads "connecting" from this moment, not the last sign-in's answer
    state.accepted_generation = -1
    state.signed_out_here = False
    state.set_connection_detail("connecting")
    state.connection_state = ConnectionState.ACTIVE
    state.ws_consecutive_failures = 0
    state.wake_event.set()
    return "ok"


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
    its full life and every `/api/auth/worker-token` call (open-dashboard) would get a 403.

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
    global _mint_disabled_until_relogin, _mint_disabled_warned, _status_mint_retry_after, _relogin_required
    global _signin_epoch
    with _signin_lock:
        _signin_epoch += 1
        _relogin_required = False
        _mint_disabled_until_relogin = False
        _mint_disabled_warned = False
        _status_mint_retry_after = 0.0      # a fresh login ends the status back-off


def end_sign_in() -> None:
    """Signed out, here (Sign out) or by the server (forced logout): drop the minted JWT, mint no more until the next
    sign-in, and count it, so a mint already in flight throws its answer away."""
    global _worker_jwt_cache, _worker_jwt_expires_at, _mint_disabled_until_relogin, _signin_epoch
    with _signin_lock:
        _signin_epoch += 1
        _worker_jwt_cache = None
        _worker_jwt_expires_at = 0.0
        _mint_disabled_until_relogin = True


def require_relogin() -> None:
    """The server closed the control link with "sign in again": the kept worker JWT is no longer a sign-in.

    Drops it, so /comcon/status stops answering logged_in from the cache (up to 24 h) and the panel offers the
    sign-in. Minting is NOT disabled here: the next status poll asks the server, which refuses (terminal 401) while
    the worker is locked, or mints once it is free again. The worker_token stays, as on logout."""
    global _worker_jwt_cache, _worker_jwt_expires_at, _relogin_required, _signin_epoch
    with _signin_lock:
        _signin_epoch += 1
        _worker_jwt_cache = None
        _worker_jwt_expires_at = 0.0
        _relogin_required = True


# The polling fallback has no control link to hear the 4008 on; its job poll is refused with this 401 instead.
REAUTH_REFUSAL = "worker_reauth_required"
_RELOGIN_CHECK_EVERY_S = 30.0
_relogin_check_after: float = 0.0


def check_relogin() -> None:
    """The job poll was refused with REAUTH_REFUSAL: ask the server once more with a mint, and believe that answer.

    The refusal alone is not enough. The server reads it through a 30 s cache per process, so just after a new sign-in
    the poll can still be refused; the mint reads the live flag. A refused mint drops the kept JWT and shows the
    sign-in card (_mint_worker_jwt); a good one, a timeout or a 5xx changes nothing. At most one check per 30 s."""
    global _relogin_check_after
    now = time.monotonic()
    if _mint_disabled_until_relogin or now < _relogin_check_after:
        return
    if not _mint_lock.acquire(timeout=_MINT_WAIT_S):
        return
    try:
        _relogin_check_after = now + _RELOGIN_CHECK_EVERY_S
        _mint_worker_jwt(ask_server=True)
    finally:
        _mint_lock.release()


# 2.3.105 (critic F2): ONE mint at a time, and never on ComfyUI's event loop. The mint is a blocking
# urlopen (8 s timeout); it used to run inside the async status handler, and a transient failure was not
# cached, so every panel poll could freeze ComfyUI for up to 8 s.
_mint_lock = threading.Lock()
_MINT_WAIT_S = 9.0                      # the register path waits for an in-flight mint at most this long
_STATUS_MINT_BACKOFF_S = 30.0           # the STATUS caller does not retry a failed mint sooner
_status_mint_retry_after: float = 0.0


def _cached_jwt(headroom_s: float = 300.0) -> Optional[str]:
    if _worker_jwt_cache and time.time() < (_worker_jwt_expires_at - headroom_s):
        return _worker_jwt_cache
    return None


def _jwt_still_valid() -> bool:
    """A minted JWT is cached and not expired (the answer while a mint is in flight or backing off)."""
    return bool(_worker_jwt_cache) and time.time() < _worker_jwt_expires_at


def _mint_single_flight(blocking: bool = True) -> Optional[str]:
    """Single-flight wrapper over _mint_worker_jwt (see its docstring for the mint rules).

    blocking=True (register, sign-in paths, always in an executor): wait for a mint already in flight
    and use its result. blocking=False (the status poll): when one is in flight, answer from the cache
    at once instead of queueing another 8 s thread."""
    if _mint_disabled_until_relogin:
        return None
    hit = _cached_jwt()
    if hit:
        return hit
    if blocking:
        got = _mint_lock.acquire(timeout=_MINT_WAIT_S)
    else:
        got = _mint_lock.acquire(blocking=False)
    if not got:
        return _worker_jwt_cache if _jwt_still_valid() else None
    try:
        hit = _cached_jwt()             # a mint that finished while we waited
        if hit:
            return hit
        return _mint_worker_jwt()
    finally:
        _mint_lock.release()


def _status_logged_in() -> bool:
    """`logged_in` for /comcon/status. Runs in an executor. Never queues a second mint, and after a
    failed mint does not try again for _STATUS_MINT_BACKOFF_S (login, a good mint or re-link end it).
    False once minting is disabled until re-login, so a logout always reads as a logout."""
    global _status_mint_retry_after
    if _mint_disabled_until_relogin:
        return False
    if time.time() < _status_mint_retry_after or _mint_lock.locked():
        return _jwt_still_valid()
    epoch = _signin_epoch
    if _mint_single_flight(blocking=False):
        return True
    if _mint_disabled_until_relogin:
        return False
    if epoch == _signin_epoch:          # no pause for an answer thrown away: the next poll asks for this sign-in
        _status_mint_retry_after = time.time() + _STATUS_MINT_BACKOFF_S
    return _jwt_still_valid()


def _mint_worker_jwt(ask_server: bool = False) -> Optional[str]:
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

    ask_server=True skips the cached JWT (check_relogin). An answer that a new
    sign-in or a "sign in again" overtook is thrown away (_signin_epoch).
    """
    global _worker_jwt_cache, _worker_jwt_expires_at, _status_mint_retry_after
    global _mint_disabled_until_relogin, _mint_disabled_warned, _relogin_required

    # Terminal stop: a prior mint definitively failed, wait for interactive re-login.
    if _mint_disabled_until_relogin:
        return None

    # Serve the cached JWT while it still has at least 5 minutes of headroom.
    now = time.time()
    if not ask_server and _worker_jwt_cache and now < (_worker_jwt_expires_at - 300):
        return _worker_jwt_cache

    cfg = load_config()
    worker_token = cfg.get("worker_token", "").strip()
    server_url = cfg.get("server_url", "").strip()
    if not worker_token or not server_url or not server_url_is_secure(server_url):
        return None

    http_url = server_url.replace("wss://", "https://").replace("ws://", "http://")
    epoch = _signin_epoch
    try:
        req = urllib.request.Request(
            f"{http_url}/api/worker/auth/mint-jwt",
            data=b"",
            headers=worker_auth_headers(worker_token, {"Content-Type": "application/json"}),
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as resp_mint:
            mint_data = json.loads(resp_mint.read())
        new_jwt = mint_data.get("jwt", "")
        if not new_jwt:
            return None
        with _signin_lock:
            if epoch != _signin_epoch:
                diag.debug("[Comcon] mint-jwt answer thrown away: the sign-in changed while it ran.")
                return None
            _worker_jwt_cache = new_jwt
            _worker_jwt_expires_at = _jwt_exp_epoch(new_jwt)
            _status_mint_retry_after = 0.0          # a good mint ends the status back-off
            _relogin_required = False               # the server takes this worker again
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
                with _signin_lock:
                    if epoch != _signin_epoch:
                        diag.debug("[Comcon] mint-jwt refusal thrown away: the sign-in changed while it ran.")
                        return None
                    _mint_disabled_until_relogin = True
                    if REAUTH_REFUSAL in detail:
                        _relogin_required = True
                        _worker_jwt_cache = None        # the kept JWT is no sign-in any more
                        _worker_jwt_expires_at = 0.0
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


# workflow-push shape and size limits (2.3.103). The caller is the node's own tab script, but the route has no sign-in
# session, so its input is checked like any untrusted body: types, sizes, nothing else is stored or forwarded.
_PUSH_MAX_BODY_BYTES = 64 * 1024 * 1024
_PUSH_MAX_STR = 48 * 1024 * 1024
_PUSH_ID_MAX = 256
_PUSH_STR_FIELDS = ("png_base64", "png_data_url")
_PUSH_ID_FIELDS = ("workflow_id", "freshness_hash")
_PUSH_NUM_FIELDS = ("canvas_width", "canvas_height", "ds_scale", "ds_offset_x", "ds_offset_y",
                    "capture_factor", "capture_factor_asked")


def _validate_push(data) -> str:
    """"" when `data` (the parsed workflow-push body) is acceptable, else the reason. Missing or null fields are fine
    (older script builds omit some); a present field of the wrong type or size is not."""
    if not isinstance(data, dict):
        return "body is not an object"
    wf = data.get("workflow_json")
    if wf is not None and not isinstance(wf, (str, dict, list)):
        return "workflow_json has the wrong type"
    if isinstance(wf, str) and len(wf) > _PUSH_MAX_STR:
        return "workflow_json is too large"
    for k in _PUSH_STR_FIELDS:
        v = data.get(k)
        if v is not None and (not isinstance(v, str) or len(v) > _PUSH_MAX_STR):
            return k + " is not a bounded string"
    for k in _PUSH_ID_FIELDS:
        v = data.get(k)
        if v is not None and (not isinstance(v, str) or len(v) > _PUSH_ID_MAX):
            return k + " is not a short string"
    for k in _PUSH_NUM_FIELDS:
        v = data.get(k)
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))):
            return k + " is not a number"
    return ""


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
        if (getattr(request, "content_length", None) or 0) > _PUSH_MAX_BODY_BYTES:
            return _aio_web.Response(status=413, text="Push too large")
        try:
            data = await request.json()
        except Exception:
            return _aio_web.Response(status=400, text="Invalid JSON")
        bad = _validate_push(data)
        if bad:
            diag.warning("[Comcon] workflow-push refused: %s", bad)
            return _aio_web.Response(status=400, text="Invalid push: " + bad)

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
        # Low-res snapshot telemetry: who captured, the
        # factor asked, and why the high-res factors failed. Logged by the
        # backend's EDITOR_SNAPSHOT_LOW_RES line only.
        capture_reason = str(data.get("capture_reason", "") or "")[:32]
        capture_factor_asked = data.get("capture_factor_asked", 0) or 0
        capture_note = str(data.get("capture_note", "") or "")[:200]

        _wf_frame = _snap_frame = None
        if workflow_json:
            # Lock write to current_workflow_cache (threading.Lock, not
            # asyncio.Lock — the write is a synchronous attribute assignment).
            with state._workflow_cache_lock:
                state.current_workflow_cache = workflow_json
            _wf_frame = {"type": "WORKFLOW_CHANGED", "workflow_json": workflow_json}

        if png_base64 or png_data_url:
            _snap_frame = {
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
                "capture_reason": capture_reason,  # telemetry
                "capture_factor_asked": capture_factor_asked,  # telemetry
                "capture_note": capture_note,  # telemetry
            }

        # The sockets writes (up to tens of MB of JSON, behind ws_send_lock) run on ONE sender thread, never
        # on ComfyUI's event loop; a newer push replaces an older one still waiting (latest wins, in order).
        _editor_sender.submit(_wf_frame, _snap_frame)

        return _aio_web.Response(text="ok")

    async def _handle_workflow_pull(request):
        """comcon_sync.js polls here to get queued LOAD_WORKFLOW / EMBED_MODE commands.

        The embedded iframe polls with ?embed=1 and reads from the embed queue.
        The standalone page polls without it and reads from the regular queue.
        This prevents the standalone page from consuming embed-only commands.
        """
        global _tab_web_version, _tab_page_view, _older_page, _current_pull_at
        _wv = (request.headers.get("X-Comcon-Web-Version") or "").strip()
        if _wv and len(_wv) <= 32 and all(c.isalnum() or c in ".-" for c in _wv):
            now = time.time()
            if _wv == COMCON_VERSION:
                _current_pull_at = now
            if _wv != COMCON_VERSION and now - _current_pull_at <= OTHER_PAGE_SEEN_S:
                _older_page = {"web_version": _wv, "at": now}
            else:
                _tab_web_version = _wv
                _tab_page_view = _page_view_of(request.headers.get("X-Comcon-Page-View"))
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

    async def _handle_clip_still(request):
        """GET /comcon/still?filename=&subfolder=&type=output|input|temp -- a small WEBP of a clip
        (jobs/clip_still.py), with the film's own size in x-comcon-source-size. 404 no such film,
        422 none could be made."""
        from ..jobs import clip_still
        kind = request.query.get("type") or "output"
        film = None
        if kind in ("output", "input", "temp"):
            try:
                import folder_paths
                root = getattr(folder_paths, f"get_{kind}_directory")()
                film = clip_still.find_clip(root, request.query.get("filename", ""),
                                            request.query.get("subfolder", ""))
            except Exception as exc:  # noqa: BLE001
                diag.warning("[Comcon] still: no %s folder: %s", kind, exc)
        if film is None:
            return _aio_web.Response(status=404)
        made = await asyncio.get_running_loop().run_in_executor(clip_still.POOL, clip_still.make_still, film)
        if made is None:
            return _aio_web.Response(status=422)
        data, (width, height) = made
        return _aio_web.Response(body=data, content_type="image/webp",
                                 headers={"x-comcon-source-size": f"{width}x{height}"})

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
                                           "page_view": _tab_page_view,
                                           "load_result": _last_load_result or {}})
        ago = time.time() - _last_comfy_sync
        return _aio_web.json_response({
            "tab_open": ago < 300,
            "last_sync_ago": round(ago),
            "load_pending": load_pending,
            # Which comcon_sync.js the tab runs (None = a tab too old to report it).
            "web_version": _tab_web_version,
            "page_view": _tab_page_view,
            # An older page open beside it (null = none).
            "older_page_version": (_older_page["web_version"] if _older_page
                                   and time.time() - _older_page["at"] <= OTHER_PAGE_SEEN_S else None),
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
            _page_versions[page_id] = str(request.query.get("v") or "")[:32]
            if len(_page_last_seen) > _PAGE_SEEN_MAX:
                for old in sorted(_page_last_seen, key=_page_last_seen.get)[: len(_page_last_seen) - _PAGE_SEEN_MAX]:
                    _page_last_seen.pop(old, None)
                    _page_versions.pop(old, None)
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
        # Pages from before the claim step send no page id and run whatever they are given.
        if (_pending_command is not None and not page_id
                and _pending_command.get("type") in _DRAWING_COMMANDS and _current_page_should_run("", time.time())):
            return _aio_web.json_response({"type": "none", "boot": _NODE_BOOT_ID})
        if _pending_command is not None:
            return _aio_web.json_response({**_pending_command, "boot": _NODE_BOOT_ID})
        # The version lets a page left open over an update renew itself (web/tab_refresh.js).
        return _aio_web.json_response({"type": "none", "boot": _NODE_BOOT_ID, "node_version": COMCON_VERSION})

    async def _handle_command_claim(request):
        """POST /comcon/command-claim -- a ComfyUI page asks to RUN the pending
        command. Body {"cmd_id": int, "page_id": str} -> {"claimed": bool,
        "reason": str}.

        With two ComfyUI pages open on this node, both would run the same
        command, so claims are arbitrated. The first claim for a cmd_id wins; the same
        page re-claiming gets True again; any other page gets False and skips
        it - unless the holder has not polled for CLAIM_TAKEOVER_SILENT_S (it
        was closed or reloaded mid-command), then the claim moves to the asker.
        Only the CURRENT pending command can be claimed. A page with an older script
        does not get a load or a probe while a page with this node's script is open.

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
        mine = held is not None and held.get("cmd_id") == cmd_id and held.get("page_id") == page_id
        if (not mine and _pending_command.get("type") in _DRAWING_COMMANDS
                and _current_page_should_run(page_id, now)):
            return _aio_web.json_response({"claimed": False, "reason": "newer_page_open"})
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
                # How many nodes the picture of this load holds; fewer than `drawn` = a picture that lacks nodes.
                in_picture = body.get("in_picture")
                if type(in_picture) is int and in_picture >= 0:
                    _last_load_result["in_picture"] = in_picture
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
        _loop = asyncio.get_running_loop()
        try:
            _jwt_valid = await asyncio.wait_for(_loop.run_in_executor(None, _status_logged_in), 3.0)
        except asyncio.TimeoutError:
            _jwt_valid = _jwt_still_valid()      # the mint keeps running in its thread; the panel is not held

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
            "accepted": state.is_accepted(),
            # WHY the control link is (not) up, read
            # from the one authority the WS loop writes -- so the panel can say
            # "refused: clock off" / "removed from account" / "backend
            # unreachable, retrying" instead of an unexplained red dot.
            "connection_state": state.connection_state.value,
            "connection_detail": state.connection_detail,
            "connection_detail_since": state.connection_detail_since,
            "logged_in": _jwt_valid,
            "relogin_required": _relogin_required,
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

    def _linked_answer(outcome: Optional[str], body: dict, needs_code: bool = False, relink: bool = False):
        """The JSON answer of a sign-in: the link cookie only on the server's yes."""
        from ..core import pairing
        if outcome == "taken":
            return _aio_web.json_response({"error": LINK_TAKEN_MESSAGE}, status=409)
        if outcome != "ok":
            return _aio_web.json_response({"error": "Sign-in failed. Please try again."}, status=502)
        resp = _aio_web.json_response(dict(body, ok=True, link=True, code=needs_code, relink=relink))
        pairing.start_link(resp, needs_code, relink)
        return resp


    async def _handle_auth_login(request):
        """POST /comcon/auth/login -- proxy login to Comcon cloud; the link only on the server's yes (2.3.90)."""
        from ..core import pairing
        needs_code = pairing.code_required(request, load_config())   # before the sign-in registers the worker
        relink = bool(load_config().get("worker_id"))                  # this machine was linked before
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

            outcome = await _confirm_sign_in_for_this_worker(
                server_url, resp_data.get("jwt", ""), email, resp_data.get("tier", "free"))
            return _linked_answer(outcome, {"tier": resp_data.get("tier", "free"), "email": email}, needs_code,
                                  relink)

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
        from ..core import pairing
        needs_code = pairing.code_required(request, load_config())   # before the sign-in registers the worker
        relink = bool(load_config().get("worker_id"))                  # this machine was linked before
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

            outcome = await _confirm_sign_in_for_this_worker(
                server_url, resp_data.get("jwt", ""), email, resp_data.get("tier", "free"))
            return _linked_answer(outcome, {"tier": resp_data.get("tier", "free"), "email": email}, needs_code,
                                  relink)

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

        try:
            import base64 as _b64
            payload_b64 = jwt_token.split('.')[1]
            payload_b64 += '=' * (4 - len(payload_b64) % 4)
            payload = json.loads(_b64.urlsafe_b64decode(payload_b64))
            email, tier = payload.get("email", ""), payload.get("tier", "free")
        except Exception:
            email, tier = "", "free"
        from ..core import pairing
        needs_code = pairing.code_required(request, cfg)        # before the sign-in registers the worker
        relink = bool(cfg.get("worker_id"))                      # this machine was linked before
        outcome = await _confirm_sign_in_for_this_worker(server_url, jwt_token, email, tier)
        if outcome == "taken":
            return _oauth_result_page(False, LINK_TAKEN_MESSAGE)
        if outcome != "ok":
            return _oauth_result_page(False, "Sign-in failed. Please try again.")
        diag.info("[Comcon] OAuth callback: login complete for account %s", redact(email))
        resp = _oauth_result_page(True, f"Signed in as {email}" if email else "Signed in successfully")
        pairing.start_link(resp, needs_code, relink)
        return resp

    async def _handle_pair(request):
        """POST /comcon/pair {"code"} -- pairing itself (core/pairing.py). The answer is one fixed word per state,
        never anything about the code."""
        from ..core import pairing
        try:
            body = await request.json()
        except Exception:
            return _aio_web.json_response({"error": "Invalid JSON"}, status=400)
        token, why = pairing.try_pair(body.get("code") if isinstance(body, dict) else None)
        if token is None:
            return _aio_web.json_response({"error": why}, status=429 if why in ("wait", "locked") else 403)
        resp = _aio_web.json_response({"ok": True})
        pairing.set_cookie(resp, token)
        return resp

    async def _handle_pair_state(request):
        """GET /comcon/pair/state -- booleans only (core/pairing.public_state): is this worker linked, and this
        browser's own step. Never a session, an e-mail or any account detail: no session without a sign-in."""
        from ..core import pairing
        cfg = load_config()
        # linked = registered AND signed in (Sign out and a dashboard removal both clear the sign-in, as in 2.3.88);
        # only the boolean leaves this handler
        linked = bool(cfg.get("worker_id") and cfg.get("user_email")) and not is_placeholder_token(
            cfg.get("worker_token", ""))
        return _aio_web.json_response(pairing.public_state(request, linked, is_connected(), linked and _relogin_required,
                                                           accepted=state.is_accepted(), detail=state.connection_detail,
                                                           email=cfg.get("user_email", "")))

    async def _handle_link(request):
        """POST /comcon/link -- the "Link and open dashboard" click: the link cookie a CONFIRMED sign-in left becomes this
        browser's session (core/pairing.finish_link)."""
        from ..core import pairing
        token = pairing.finish_link(request)
        if token is None:
            return _aio_web.json_response({"error": "no_link"}, status=403)
        resp = _aio_web.json_response({"ok": True})
        pairing.set_cookie(resp, token)
        resp.del_cookie(pairing.link_cookie_name(), path=pairing.COOKIE_PATH)
        return resp

    async def _handle_unpair(request):
        from ..core import pairing
        pairing.unpair(request)
        resp = _aio_web.json_response({"ok": True})
        resp.del_cookie(pairing.cookie_name(), path=pairing.COOKIE_PATH)
        resp.del_cookie(pairing.link_cookie_name(), path=pairing.COOKIE_PATH)
        return resp

    async def _handle_auth_logout(request):
        """POST /comcon/auth/logout -- clear cloud credentials from config."""
        # Logout wipes credentials: PAGE policy (core/route_policy) -- only the
        # ComfyUI page on this machine reaches this handler.
        # worker_token is NOT cleared on logout — it's the machine's stable
        # identity, not the user's session. Resetting it on every logout caused
        # duplicate worker rows in the backend (AUTH-FIX-3F bug A).
        # One fsync'd write off the event loop; a refused save (config locked or damaged) must not
        # be answered as "logged out" while the e-mail is still on disk.
        _saved = await asyncio.get_event_loop().run_in_executor(
            None, save_config_fields, {"user_email": "", "user_tier": "free", "jwt": ""})
        # drop the in-memory JWT and disable minting until interactive
        # re-login. Without this, the next status poll would mint a fresh JWT
        # from the still-valid worker_token and silently undo the logout. The
        # counter makes a mint already in flight throw its answer away.
        end_sign_in()

        # Close the WS connection so the worker goes offline immediately.
        state.signed_out_here = True
        state.set_connection_detail("not_configured")
        # Set DISABLED so ws_loop doesn't reconnect with the placeholder token.
        state.connection_state = ConnectionState.DISABLED
        with state.ws_lock:
            old_ws = state.ws_instance
        if old_ws:
            try:
                state.close_ws(old_ws)
            except Exception as exc:
                diag.debug("[Comcon] Could not close existing WS during logout -- ignoring: %s", exc)

        from ..core import pairing
        pairing.clear_sessions()               # the account left this worker: every browser signs in again
        if not _saved:
            return _aio_web.json_response(
                {"ok": False, "error": "Signed out here, but comcon_config.json could not be updated. "
                                       "Close any program using the file, restart ComfyUI and sign out again."}, status=500)
        return _aio_web.json_response({"ok": True})

    async def _handle_sync_token(request):
        """GET /comcon/sync-token -- the ComfyUI page asks once for the tab-sync proof (core/sync_token.py). Page checks
        only (the table row): the same bar the sync calls had before 2.3.103, now the secret is what they need."""
        from ..core import sync_token
        return _aio_web.json_response({"token": sync_token.token()}, headers={"Cache-Control": "no-store"})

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

    # 2.3.89 (Comfy registry review): ComfyUI's own origin check and Content-Security-Policy are left exactly as
    # ComfyUI sets them -- nothing frames ComfyUI any more, and every /comcon/ route runs its own policy.
    diag.debug("[Comcon] All /comcon/* routes registered successfully")

    # No background JWT refresh machinery: the worker JWT is minted on demand
    # from the durable worker_token and held in memory only. Clear any
    # browser-class refresh_token and stale persisted JWT left by older versions.
    _clear_stale_persisted_credentials()
    # 2.3.89: cloud_token was saved after sign-in and never read; an old saved one is removed.
    from ..core.config import drop_retired_fields as _drop_retired_fields
    _drop_retired_fields()

    return True

