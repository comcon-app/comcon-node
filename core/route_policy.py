"""The ONE route-policy table for comcon-node's /comcon/* routes.

Every /comcon/* route the node serves is declared HERE, with exactly one
policy, and is registered ONLY by api/routes.register_routes looping over this
table through `enforce(...)`. A route that is not in this table does not exist
(gates: comcon-node/tests/test_route_policy.py + the D30 detector
scripts/check_node_tunnel_commands.py, which also requires the TUNNEL set to
equal the backend's relayed commands, NODE_TUNNEL_COMMAND_PATHS).

Why: ComfyUI may listen on the LAN (--listen 0.0.0.0), sit behind a proxy, or
run in Docker, so auth must not be decided one handler at a time (a no-auth
set, a private-IP bypass, ad-hoc checks): that allows LAN takeovers such as the
one-time dashboard login, auth/login + register re-pointing the worker to
another account, or open command routes.

Policies (the verifier for each is `allows()` below):
  TUNNEL       a command the backend relays over the owner-authenticated control
               WS: only requests carrying the node's per-process tunnel-origin
               secret (set solely by connection/tunnel.make_http_request).
  PAGE, TOKEN_PAGE  first a paired browser (core/pairing cookie), else 401; the
               header and peer checks below are CSRF protection, not the secret.
  PAIR         the ComfyUI page without a session (page checks only): the sign-in, the pairing, the Link click
               and the tab's own sync calls (web/comcon_sync.js).
  PAGE         the ComfyUI page in this machine's own browser
               (core/local_origin.is_page: browser same-origin proof, rebinding-
               safe Host, peer = this machine or the container's gateway).
  TOKEN_PAGE   (no route since 2.3.90: Open dashboard is a plain link) PAGE to enter; the handler may mint a one-time dashboard login
               ONLY if request["comcon_token_ok"] (core/local_origin
               .is_token_page, set here) -- otherwise it serves the plain URL.
  OAUTH_FLOW   the OAuth return to this node: only with the single-use flow
               cookie that oauth/start set in this browser (login-CSRF guard).
  SIGNED       from this machine only (loopback or one of its own addresses), and
               the request carries its own per-request HMAC token, verified by
               the handler (tier-1 image serve, point-to-point media staging).
  PUBLIC       harmless, no PII, no side effect (CORS preflights only).

Callers: comcon_sync.js -> status,
workflow-push/pull, pending-command, command-ack, command-claim, sync-ready;
comcon_panel.js ->
status, pair, pair/state, link, unpair, auth/login|register|logout, reconnect,
oauth/{p}/start; the backend relay -> the 7 TUNNEL commands (backend/core/
node_tunnel_commands.py); the dashboard (cross-origin, own tok) -> image,
oauth/callback.
"""
from __future__ import annotations

import hmac
import logging
import secrets
import threading
import time
from enum import Enum
from typing import Any, Callable, NamedTuple, Optional

diag = logging.getLogger("comcon_node")


class Policy(str, Enum):
    TUNNEL = "TUNNEL"
    PAGE = "PAGE"
    TOKEN_PAGE = "TOKEN_PAGE"
    OAUTH_FLOW = "OAUTH_FLOW"
    SIGNED = "SIGNED"
    PUBLIC = "PUBLIC"
    PAIR = "PAIR"


class Route(NamedTuple):
    method: str
    path: str
    policy: Policy
    handler: str  # name of the handler defined in api/routes.register_routes


ROUTES: tuple[Route, ...] = (
    # --- relayed by the backend (D30: backend/core/node_tunnel_commands.py) ---
    Route("GET", "/comcon/tab-status", Policy.TUNNEL, "_handle_tab_status"),
    Route("POST", "/comcon/load-workflow", Policy.TUNNEL, "_handle_load_workflow"),
    Route("POST", "/comcon/clear-workflow", Policy.TUNNEL, "_handle_clear_workflow"),
    Route("POST", "/comcon/set-close-after-render", Policy.TUNNEL, "_handle_set_close_after_render"),
    Route("POST", "/comcon/probe-freshness", Policy.TUNNEL, "_handle_probe_freshness"),
    Route("GET", "/comcon/probe-result", Policy.TUNNEL, "_handle_probe_result"),
    Route("POST", "/comcon/open-comfy-tab", Policy.TUNNEL, "_handle_open_comfy_tab"),
    Route("GET", "/comcon/job-preview", Policy.TUNNEL, "_handle_job_preview"),
    # --- the ComfyUI page (comcon_sync.js / comcon_panel.js) ---
    Route("GET", "/comcon/status", Policy.PAGE, "_handle_status"),
    # the ComfyUI tab's own extension (web/comcon_sync.js): page checks only, no session -- it must keep working
    # with no user step (the dashboard editor reaches the tab through these), exactly as in 2.3.88
    Route("POST", "/comcon/workflow-push", Policy.PAIR, "_handle_workflow_push"),
    Route("GET", "/comcon/workflow-pull", Policy.PAIR, "_handle_workflow_pull"),
    Route("GET", "/comcon/pending-command", Policy.PAIR, "_handle_pending_command"),
    Route("POST", "/comcon/command-ack", Policy.PAIR, "_handle_command_ack"),
    Route("POST", "/comcon/command-claim", Policy.PAIR, "_handle_command_claim"),
    Route("GET", "/comcon/sync-ready", Policy.PAIR, "_handle_sync_ready"),
    Route("POST", "/comcon/auth/login", Policy.PAIR, "_handle_auth_login"),
    Route("POST", "/comcon/auth/register", Policy.PAIR, "_handle_auth_register"),
    Route("POST", "/comcon/auth/logout", Policy.PAGE, "_handle_auth_logout"),
    Route("POST", "/comcon/reconnect", Policy.PAGE, "_handle_reconnect"),
    Route("GET", "/comcon/oauth/{provider}/start", Policy.PAIR, "_handle_oauth_start"),
    Route("GET", "/comcon/telemetry-preview", Policy.PAGE, "_handle_telemetry_preview"),
    # 2.3.90: no open-dashboard route -- the panel's Open dashboard is a plain comcon.run link (no token handoff)
    # --- pairing (core/pairing.py): the only routes an UNPAIRED page may use (2.3.90: plus the sign-in above,
    # which links only on the server's yes, and the Link click) ---
    Route("POST", "/comcon/pair", Policy.PAIR, "_handle_pair"),
    Route("GET", "/comcon/pair/state", Policy.PAIR, "_handle_pair_state"),
    Route("POST", "/comcon/link", Policy.PAIR, "_handle_link"),
    Route("POST", "/comcon/unpair", Policy.PAIR, "_handle_unpair"),   # 2.3.90: also drops an unclicked link
    # --- the OAuth popup returning from comcon.run ---
    # The flow nonce is IN the path (inside the return_to the backend echoes;
    # HMAC-signed only when a worker_token exists) AND in this browser's
    # cookie; both must match, and the cookie is cleared with the answer.
    Route("GET", "/comcon/f/{flow}/oauth/callback", Policy.OAUTH_FLOW, "_handle_oauth_callback"),
    # The workflow / projects / run / upload-image routes do not exist: nothing
    # calls them.
    # --- own per-request HMAC token (verified by the handler) ---
    Route("GET", "/comcon/image", Policy.SIGNED, "_handle_comcon_image"),
    Route("POST", "/comcon/upload-media", Policy.SIGNED, "_handle_upload_media"),
    # --- harmless ---
    Route("OPTIONS", "/comcon/image", Policy.PUBLIC, "_handle_comcon_image_options"),
    Route("OPTIONS", "/comcon/upload-media", Policy.PUBLIC, "_handle_upload_media_options"),
)


def route_for_path(path: str) -> "Route | None":
    """The table row of `path` (a /comcon/ path has exactly one method)."""
    return next((r for r in ROUTES if r.path == path), None)


def policy_for(method: str, path: str) -> Policy | None:
    for r in ROUTES:
        if r.method == method.upper() and r.path == path:
            return r.policy
    return None


# --- OAUTH_FLOW: single-use flow nonces set by oauth/start ---------------------

OAUTH_FLOW_COOKIE = "comcon_oauth_flow"
OAUTH_FLOW_TTL_S = 600.0
_flow_lock = threading.Lock()
_open_flows: dict[str, float] = {}


def new_flow_id() -> str:
    """A fresh flow id for return_to. It is NOT
    accepted by the callback until activate_oauth_flow() -- oauth/start calls
    that only after the backend accepted the start, so a failed start leaves
    nothing live."""
    return secrets.token_urlsafe(32)


def activate_oauth_flow(nonce: str, now: Callable[[], float] = time.time) -> None:
    """Make `nonce` a live single-use nonce for one OAuth round trip (set as an
    HttpOnly, SameSite=Lax cookie by oauth/start; the browser sends it back on
    the top-level redirect to oauth/callback, a LAN host or a foreign link
    cannot)."""
    t = now()
    with _flow_lock:
        for k in [k for k, exp in _open_flows.items() if exp < t]:
            del _open_flows[k]
        _open_flows[nonce] = t + OAUTH_FLOW_TTL_S


def consume_oauth_flow(nonce: str | None, now: Callable[[], float] = time.time) -> bool:
    if not nonce or not isinstance(nonce, str):
        return False
    t = now()
    with _flow_lock:
        match = None
        for k in _open_flows:
            if hmac.compare_digest(k.encode("utf-8", "surrogateescape"), nonce.encode("utf-8", "surrogateescape")):
                match = k
                break
        if match is None:
            return False
        exp = _open_flows.pop(match)
    return exp >= t


# --- the verifier -------------------------------------------------------------

PAIRING_REQUIRED = "pairing_required"
FORBIDDEN = "forbidden"


def check(policy: Policy, request: Any) -> Optional[str]:
    """THE check (the ONE place that decides who may call a route): None when `request` satisfies `policy`, else
    the refusal: PAIRING_REQUIRED (a PAGE / TOKEN_PAGE caller without a pairing session -- the secret comes first,
    so such a caller learns nothing else) or FORBIDDEN. Never raises."""
    from . import local_origin, open_tab, pairing
    try:
        if policy is Policy.PUBLIC:
            return None
        if policy is Policy.SIGNED:
            # This machine only (loopback or one of its own addresses); the
            # handler then verifies its own per-request HMAC token.
            return None if local_origin.is_local_addr(getattr(request, "remote", None) or "") else FORBIDDEN
        if policy is Policy.TUNNEL:
            return None if open_tab.is_tunnel_origin(request.headers) else FORBIDDEN
        if policy in (Policy.PAGE, Policy.TOKEN_PAGE) and not pairing.has_session(request):
            return PAIRING_REQUIRED
        if policy in (Policy.PAGE, Policy.TOKEN_PAGE, Policy.PAIR):
            # the browser same-origin proof: CSRF protection, not the secret
            return None if local_origin.is_page(request) else FORBIDDEN
        if policy is Policy.OAUTH_FLOW:
            # The cookie must be THIS callback's
            # nonce (the path segment), then it is consumed.
            cookies = getattr(request, "cookies", None) or {}
            got = cookies.get(OAUTH_FLOW_COOKIE)
            flow = (getattr(request, "match_info", None) or {}).get("flow")
            if not got or not flow or not hmac.compare_digest(
                    got.encode("utf-8", "surrogateescape"), flow.encode("utf-8", "surrogateescape")):
                return FORBIDDEN
            return None if consume_oauth_flow(got) else FORBIDDEN
    except Exception:
        diag.warning("[Comcon] route policy %s could not evaluate the request; refusing", policy, exc_info=True)
        return FORBIDDEN
    return FORBIDDEN


def allows(policy: Policy, request: Any) -> bool:
    """True if `request` satisfies `policy` (the yes/no view of check()). Never raises."""
    return check(policy, request) is None


# A LAN scan must not flood the log -- one
# WARNING per peer per minute, the rest at DEBUG.
_REFUSAL_LOG_INTERVAL_S = 60.0
_last_refusal_log: dict[str, float] = {}
_refusal_log_lock = threading.Lock()


def _peer(request) -> str:
    """The ONE place the node reads the TCP peer (for logging / rate limits;
    handlers read request["comcon_peer"])."""
    return str(getattr(request, "remote", None))


_NAV_REFUSED_HTML = (
    "<!doctype html><meta charset=utf-8><title>Comcon</title>"
    "<body style=\"font-family:system-ui,sans-serif;max-width:32rem;margin:3rem auto;padding:0 1rem\">"
    "<h1 style=\"font-size:1.25rem\">This page can only be opened from ComfyUI on the worker itself</h1>"
    "<p>Open ComfyUI in the browser on the worker at <b>http://localhost:8188</b> (or its network "
    "address, not a hostname) and start again from the Comcon panel.</p>"
    "<p>You can close this window.</p></body>"
)


def _log_refusal(request, policy: Policy) -> None:
    peer = _peer(request)
    now = time.monotonic()
    with _refusal_log_lock:
        last = _last_refusal_log.get(peer)
        loud = last is None or now - last >= _REFUSAL_LOG_INTERVAL_S
        if loud:
            if len(_last_refusal_log) > 1024:
                _last_refusal_log.clear()
            _last_refusal_log[peer] = now
    (diag.warning if loud else diag.debug)(
        "[Comcon] %s %s refused by policy %s (peer %s)%s", request.method, request.path, policy.value, peer,
        "" if not loud else " -- further refusals from this peer for 60 s are logged at DEBUG")


def warn_if_container() -> None:
    """A published container port makes every caller, the host's browser
    included, arrive from the bridge gateway, which is not this machine."""
    from . import local_origin
    if local_origin.in_container():
        diag.warning(
            "[Comcon] Running in a container: the Comcon panel only answers a browser whose address is this "
            "container itself (for example with host networking). Job execution is unaffected.")

def enforce(route: Route, handler: Callable, *, json_response: Callable,
            html_response: Callable | None = None):
    """Wrap `handler` so it only runs when `route.policy` allows the request.
    The ONE enforcement point for every /comcon/* route, and the ONLY reader of the peer and the Host header outside
    core/local_origin: handlers get request["comcon_peer"] and, on page routes,
    the strictly parsed request["comcon_page_origin"] = (name, int port).
    The page check reads only the interface SNAPSHOT (refreshed in the
    background by local_origin.start_interface_refresher), so it runs inline."""
    policy = route.policy

    async def _enforced(request):
        from . import local_origin
        refused = check(policy, request)
        if refused is not None:
            status = 401 if refused == PAIRING_REQUIRED else 403
            if refused == FORBIDDEN:
                _log_refusal(request, policy)
            query = getattr(getattr(request, "rel_url", None), "query", None) or {}
            if html_response is not None and query.get("nav") == "1":
                # A refused top-level navigation (the OAuth popup) gets a
                # readable page, not raw JSON.
                return html_response(_NAV_REFUSED_HTML, status=status)
            if refused == PAIRING_REQUIRED:
                return json_response({"error": PAIRING_REQUIRED}, status=401)
            return json_response({"error": FORBIDDEN, "policy": policy.value}, status=403)
        request["comcon_peer"] = _peer(request)
        if policy in (Policy.PAGE, Policy.TOKEN_PAGE, Policy.PAIR):
            request["comcon_page_origin"] = local_origin.parse_host(request.headers.get("Host"))
        if policy is Policy.TOKEN_PAGE:
            request["comcon_token_ok"] = local_origin.is_token_page(request)
        resp = await handler(request)
        if policy is Policy.OAUTH_FLOW and resp is not None and hasattr(resp, "del_cookie"):
            # The nonce is single-use; drop its cookie with the answer.
            resp.del_cookie(OAUTH_FLOW_COOKIE, path=f"/comcon/f/{request.match_info['flow']}")
        return resp

    _enforced.__name__ = f"enforced_{route.handler}"
    _enforced.__wrapped__ = handler  # type: ignore[attr-defined]  # tests reach the raw handler
    _enforced.comcon_policy = policy  # type: ignore[attr-defined]
    return _enforced
