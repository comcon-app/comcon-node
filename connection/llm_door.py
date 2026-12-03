# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""Comcon node-side LLM_REQUEST door -- the local-LLM LAN forwarder.

The backend shim (`backend/core/comi_llm_tunnel.py`) wraps an OpenAI-shaped
chat-completions call into an `LLM_REQUEST` WS frame and awaits the standard
`{status, headers, body(base64)}` tunnel reply. This module is the node-side
door that RECEIVES that forward and dials the user's LOCAL LLM (LM Studio,
vLLM, an authed Ollama proxy) -- the piece the backend cannot reach because the
user's model lives on their own LAN behind their own NAT.

This is a SIBLING of `tunnel.py`'s ComfyUI forwarder, not a modification of it.
`make_http_request` / `is_path_allowed` / the `_HTTP_TUNNEL_POOL` are not
touched by it -- the ComfyUI HTTP tunnel path is separate.

SECURITY POSTURE:

  * Redirects OFF, no urllib fallback. The backend contract declares
    `follow_redirects=False`; a captured LLM endpoint that 302-bounces to
    `169.254.169.254` (cloud metadata) must NOT be chased. `urllib.request.
    urlopen` follows redirects by default (fail-open), so this door NEVER uses
    the urllib fallback -- if httpx is unavailable the request FAILS (502-shaped)
    rather than silently dropping to a redirect-following opener. A 3xx from the
    endpoint is returned AS-IS; the node never dials the `Location`.

  * Host pinned + exact-match path. The forward goes ONLY to the config-pinned
    base URL (llm_host/llm_port delivered by COMI_LLM_CONFIG, else
    `LOCAL_LLM_BASE_URL`), never to a host/scheme from the request frame. The path must be
    EXACTLY one of `LLM_ALLOWED_PATHS` (string equality -- kills suffixes, query,
    fragment, backslash, CRLF, `//host`, `http://host`, `@host` userinfo). The
    URL is composed by PLAIN CONCAT onto the base only -- never `urljoin`, never an
    httpx `base_url` client with a client-supplied reference.

  * Inbound-credential strip + config-sourced key. The inbound frame headers are
    IGNORED entirely (the backend's `authorization`, cookies, and X-Forwarded-*
    client-IP metadata never reach a user-configurable LAN host). A fresh minimal
    header set is built; an OPTIONAL LLM API key is sourced from NODE CONFIG
    (`LOCAL_LLM_API_KEY`), never from the frame, and is sent only to the host of
    `LOCAL_LLM_BASE_URL` in the same config (default 127.0.0.1:1234), never to a
    host the backend delivered, so an authed LAN LLM still works.

  * Guarded reply. `stream: true` requests are rejected (400-shaped) -- an SSE
    chunked body would break the backend `_unwrap`'s `json.loads`. The reply body
    is size-capped (> ~8 MB → 502-shaped) so an unbounded body cannot tear the
    control WS. `content-encoding` / `content-length` / `transfer-encoding` are
    stripped from the reply headers (httpx auto-decompresses the body, so those
    would misdescribe it).

  * Real total deadline. httpx's timeout is per-operation, not total wall-clock;
    a trickling LLM (LM Studio does long silent prefill) could pin a thread for
    minutes. The dial runs on an inner thread bounded by a TOTAL wall-clock
    deadline measured from FRAME RECEIPT (passed in by the dispatcher). On
    deadline-exceeded → 504-shaped + logged reason; the dedicated small pool in
    `messages.py` bounds blast radius as a backstop.

  * Cancel. The backend sends `LLM_CANCEL {cmd_id, request_id}` when nobody
    waits for a request any more. The
    door then SHUTS the dial's socket (`socket.shutdown`): the local model sees
    the client disconnect and stops generating (LM Studio: "Client
    disconnected. Stopping generation") instead of finishing a reply nobody
    reads. The socket is
    recorded by a tracking wrapper around httpcore's network backend; without
    it (an httpx too old to expose the pool) a cancel still releases the
    waiter at once, logged, but cannot stop the model.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import re
import socket
import threading
import time
import urllib.parse

from ..core.state import diag
from ..core.backends import get_httpx_module, HTTP_BACKEND
from ..core.config import load_config
from .protocol import LLM_CANCEL_OUTCOMES


__all__ = [
    "LLM_ALLOWED_PATHS",
    "LLM_ALLOWED_METHODS",
    "LLM_TOTAL_DEADLINE_S",
    "LLM_MAX_REPLY_BYTES",
    "DEFAULT_LLM_BASE_URL",
    "is_llm_path_allowed",
    "is_llm_method_allowed",
    "make_llm_request",
    "begin_llm_request",
    "end_llm_request",
    "cancel_llm_request",
    "CANCEL_OUTCOME_CANCELLED",
    "CANCEL_OUTCOME_UNKNOWN",
]


# ---------------------------------------------------------------------------
# Policy constants
# ---------------------------------------------------------------------------

# Answered by the node itself, never forwarded: which models the local model
# server has loaded right now. GET only.
LLM_LOADED_PATH = "/llm/loaded"
LLM_LOADED_DEADLINE_S = 5.0     # the whole answer, over every source asked
LLM_RECHECK_DEADLINE_S = 2.0    # the re-read right before a guarded forward
LLM_LOADED_MAX_IDS = 50
LLM_MODEL_ID_MAX_CHARS = 200

# Frame header of a forward whose model must be loaded at this moment. Read here,
# never sent on (inbound headers are not copied).
REQUIRE_LOADED_HEADER = "x-comcon-require-loaded"

# EXACT-match path allowlist. String equality against these literals is the
# entire path policy: it inherently requires a leading "/" and rejects any suffix
# (`…completionsX`), query (`?`), fragment (`#`), backslash, CRLF, `//evil/…`,
# `http://evil/…`, and `/v1/chat/completions/../x`.
LLM_ALLOWED_PATHS = frozenset({
    "/v1/chat/completions",
    "/v1/models",
    "/v1/completions",
    LLM_LOADED_PATH,
})

# Embedding models answer no chat: never offered as the model to use.
_EMBEDDING_TYPES = frozenset({"embedding", "embeddings"})

# EXACT-match method allowlist. The backend contract only ever sends POST (chat /
# completions) or GET (/v1/models); anything else on the frame is rejected
# (405-shaped) so a malformed/hostile frame can't smuggle a PUT/DELETE/CONNECT
# or an arbitrary verb string to the pinned LAN host.
LLM_ALLOWED_METHODS = frozenset({"GET", "POST"})

# Config default -- LM Studio on localhost. User-overridable for a LAN LLM
# (config key LOCAL_LLM_BASE_URL). No auto-discovery.
DEFAULT_LLM_BASE_URL = "http://127.0.0.1:1234"

# Total wall-clock deadline for a single forward, measured from FRAME RECEIPT.
# Strictly < the backend's 90s LLM_TUNNEL_TIMEOUT so a timeout surfaces here as a
# clean 504 rather than an ambiguous backend await-timeout.
LLM_TOTAL_DEADLINE_S = 85.0

# Reply body cap. A chat completion is normally a few KB; 8 MB is generous. A
# larger body (compromised/hostile endpoint) is refused so it cannot tear the
# control WS by overflowing a single frame.
LLM_MAX_REPLY_BYTES = 8 * 1024 * 1024

# Reply headers that would MISDESCRIBE the body after httpx auto-decompresses it.
_STRIP_REPLY_HEADERS = frozenset({
    "content-encoding",
    "content-length",
    "transfer-encoding",
})


# ---------------------------------------------------------------------------
# Path policy
# ---------------------------------------------------------------------------

def is_llm_path_allowed(path) -> bool:
    """Return True only if `path` is EXACTLY one of the allowlisted LLM paths.

    This is deliberately string equality, not a prefix/regex match: a prefix
    match would admit `…completionsX`, a query string, a fragment, or a
    `/../` traversal. Non-str input is rejected.
    """
    return isinstance(path, str) and path in LLM_ALLOWED_PATHS


def is_llm_method_allowed(method) -> bool:
    """Return True only if `method` is EXACTLY GET or POST (case-sensitive).

    Case-sensitive exact match mirrors the path policy: the backend always sends
    canonical uppercase verbs, so a non-canonical or unexpected method is a
    malformed/hostile frame and is refused. Non-str input is rejected.
    """
    return isinstance(method, str) and method in LLM_ALLOWED_METHODS


# ---------------------------------------------------------------------------
# Config accessors -- the node config is the single master for the LLM base URL
# and the optional API key (SSOT; no backend state).
# ---------------------------------------------------------------------------

_LOOPBACK_LLM_HOSTS = ("127.0.0.1", "localhost", "::1")
_HOST_LABEL_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def plain_llm_host(value) -> "str | None":
    """`value` as a bare host name or IP address (lower case), else None: no
    scheme, port, path, query, fragment or user part."""
    if not isinstance(value, str) or not value or len(value) > 253:
        return None
    text = value[1:-1] if value.startswith("[") and value.endswith("]") and ":" in value else value
    if "%" in text:
        return None
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        pass
    labels = text.split(".")
    if text != value or not all(_HOST_LABEL_RE.fullmatch(label) for label in labels):
        return None
    # "127.1", "2130706433" or "0x7f.1" are addresses to the resolver, not names
    if re.fullmatch(r"[0-9]+|0[xX][0-9a-fA-F]*", labels[-1]):
        return None
    return text.lower()


#: never a model server, even when listed: cloud metadata services (AWS / GCP / Azure / Alibaba)
_METADATA_ADDRS = frozenset({"169.254.169.254", "fd00:ec2::254", "100.100.100.200"})


def _never_dial(addr: str) -> bool:
    """An address no model server may have: link-local (incl. cloud metadata), unspecified, multicast."""
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return True
    return ip.is_link_local or ip.is_unspecified or ip.is_multicast or str(ip) in _METADATA_ADDRS


def _dialable(host: str) -> bool:
    """`host` (plain) and every address it resolves to may be dialled. A name that does not resolve is not."""
    try:
        ipaddress.ip_address(host)
        return not _never_dial(host)
    except ValueError:
        pass
    try:
        addrs = {info[4][0] for info in socket.getaddrinfo(host, None)}
    except (OSError, UnicodeError):
        diag.error("[Comcon] LLM host %r does not resolve", host)
        return False
    return bool(addrs) and not any(_never_dial(a) for a in addrs)


def clean_allowed_hosts(rows) -> "tuple[list, list]":
    """(the plain hosts, in order and without repeats; the rows refused). The owner's list as the panel saves it."""
    good: list = []
    bad: list = []
    for row in rows if isinstance(rows, list) else []:
        text = row.strip() if isinstance(row, str) else ""
        host = plain_llm_host(text)
        if host is None or (_is_ip(host) and _never_dial(host)):
            bad.append(text if isinstance(row, str) else repr(row))
        elif host not in good:
            good.append(host)
    return good, bad


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def allowed_hosts_list(cfg: dict) -> list:
    return clean_allowed_hosts(cfg.get("llm_allowed_hosts"))[0]


def llm_host_allowed(host: str, cfg: dict) -> bool:
    """This computer, or a host the owner added in this machine's own config
    (``llm_allowed_hosts``, or the host of ``LOCAL_LLM_BASE_URL``)."""
    allowed = set(_LOOPBACK_LLM_HOSTS)
    rows = cfg.get("llm_allowed_hosts")
    if isinstance(rows, list):
        allowed.update(h for h in map(plain_llm_host, rows) if h)
    local = cfg.get("LOCAL_LLM_BASE_URL")
    if isinstance(local, str):
        try:
            own = plain_llm_host(urllib.parse.urlsplit(local.strip()).hostname)
        except ValueError:
            own = None
        if own:
            allowed.add(own)
    return host in allowed


#: 2.3.89: the answer for a model server this worker refuses (not plain / not on its list / link-local); the backend
#: names it to the user (backend/core/comi_llm_tunnel.LLM_HOST_REFUSED_STATUS, the same number)
LLM_HOST_REFUSED_STATUS = 421


def _configured_host_refused() -> bool:
    """A model server came from the server (llm_host) and this worker refuses it."""
    cfg = load_config()
    llm_host = cfg.get("llm_host")
    if not (isinstance(llm_host, str) and llm_host.strip() and cfg.get("llm_port") is not None):
        return False
    host = plain_llm_host(llm_host.strip())
    return host is None or not llm_host_allowed(host, cfg) or not _dialable(host)


def _resolve_llm_base_url():
    """Return the pinned LLM base URL (trailing slash stripped), or None.

    Prefers the delivered config (llm_host/llm_port from COMI_LLM_CONFIG
    frame) over the static LOCAL_LLM_BASE_URL default, so the user's saved
    preference drives the dial address. The scheme is validated to be http/https
    with a non-empty netloc at read time; an invalid value returns None so the
    caller fails closed (502-shaped) rather than dialing something malformed.
    """
    cfg = load_config()
    llm_host = cfg.get("llm_host")
    llm_port = cfg.get("llm_port")
    if isinstance(llm_host, str) and llm_host.strip() and llm_port is not None:
        try:
            port = int(llm_port)
        except (TypeError, ValueError):
            port = None
        host = plain_llm_host(llm_host.strip())
        if host is None or not llm_host_allowed(host, cfg) or not _dialable(host):
            diag.error("[Comcon] LLM host refused (not a host name or IP address allowed on "
                       "this computer): %r", llm_host)
            raw = None
        elif port and 1 <= port <= 65535:
            raw = "http://%s:%d" % ("[%s]" % host if ":" in host else host, port)
        else:
            raw = None
    else:
        raw = cfg.get("LOCAL_LLM_BASE_URL")
        if not isinstance(raw, str) or not raw.strip():
            raw = DEFAULT_LLM_BASE_URL
    if raw is None:
        return None
    raw = raw.strip()
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        diag.error(
            "[Comcon] LLM base URL invalid (scheme must be http/https, "
            "netloc required): %r", raw,
        )
        return None
    return raw.rstrip("/")


def _resolve_llm_api_key():
    """Return the optional LLM API key from NODE CONFIG, or None.

    Sourced from config (LOCAL_LLM_API_KEY) -- NEVER from the inbound frame -- so
    an authed LAN LLM (vLLM `--api-key`, an authed Ollama proxy) still works
    without the backend ever being able to inject a credential the operator did
    not configure.
    """
    cfg = load_config()
    key = cfg.get("LOCAL_LLM_API_KEY")
    if isinstance(key, str) and key.strip():
        return key.strip()
    return None


def _key_host_allowed(base_url) -> bool:
    """True only when the dial target is the host the user set on this machine.

    The dial address may come from the backend (COMI_LLM_CONFIG), so the key
    goes only to the scheme + host + port of LOCAL_LLM_BASE_URL in the local
    config, or of DEFAULT_LLM_BASE_URL when the user set none.
    """
    raw = load_config().get("LOCAL_LLM_BASE_URL")
    if not isinstance(raw, str) or not raw.strip():
        raw = DEFAULT_LLM_BASE_URL
    want = urllib.parse.urlsplit(raw.strip())
    got = urllib.parse.urlsplit(base_url or "")
    return (want.scheme, want.netloc.lower()) == (got.scheme, got.netloc.lower())


def _build_forward_headers(base_url=None) -> dict:
    """Build a FRESH minimal header set for the forward.

    Inbound frame headers are intentionally NOT copied -- that strips the
    backend's `authorization`, cookies, and X-Forwarded-* client-IP metadata by
    construction (a user-configurable LAN host must never see them). The only
    credential added is the config-sourced LLM key, and only for the host the
    user set (_key_host_allowed).
    """
    headers = {"content-type": "application/json", "accept": "application/json"}
    key = _resolve_llm_api_key()
    if key:
        if _key_host_allowed(base_url):
            headers["authorization"] = "Bearer %s" % key
        else:
            diag.warning(
                "[Comcon] LLM door: LOCAL_LLM_API_KEY not sent; %s is not the "
                "LOCAL_LLM_BASE_URL set in this machine's config", base_url,
            )
    return headers


# ---------------------------------------------------------------------------
# Reply shaping
# ---------------------------------------------------------------------------

def _shaped(status: int, detail: str) -> dict:
    """Build a `{status, headers, body(base64)}` reply carrying a JSON detail.

    Identical shape to make_http_request so the backend `_unwrap` reads it
    unchanged. The dispatcher wraps this into an HTTP_RESPONSE frame that echoes
    the request_id.
    """
    body = json.dumps({"detail": detail}).encode("utf-8")
    return {
        "status": status,
        "headers": {"content-type": "application/json"},
        "body": base64.b64encode(body).decode("ascii"),
    }


def _sanitize_reply_headers(resp_headers) -> dict:
    """Drop hop-by-hop / body-descriptor headers that would misdescribe the
    already-decompressed body (content-encoding/length, transfer-encoding)."""
    return {
        k: v for k, v in dict(resp_headers).items()
        if k.lower() not in _STRIP_REPLY_HEADERS
    }


def _body_requests_stream(body_bytes: bytes) -> bool:
    """True if the request body asks the model to stream (SSE) its response.

    A streamed reply is a chunked SSE body that would break the backend
    `_unwrap`'s single `json.loads`; such requests are rejected before any dial.
    A non-JSON or bodyless request (e.g. GET /v1/models) is not a stream.
    """
    if not body_bytes:
        return False
    try:
        parsed = json.loads(body_bytes)
    except (ValueError, TypeError):
        return False
    return isinstance(parsed, dict) and bool(parsed.get("stream"))


# ---------------------------------------------------------------------------
# In-flight registry + cancel
# ---------------------------------------------------------------------------

# The outcomes LLM_CANCEL_ACK reports (catalog master: protocol.LLM_CANCEL_OUTCOMES).
CANCEL_OUTCOME_CANCELLED = LLM_CANCEL_OUTCOMES[0]   # "cancelled": was in flight, aborted
CANCEL_OUTCOME_UNKNOWN = LLM_CANCEL_OUTCOMES[1]     # "unknown": not in flight (done / never seen)


def _shutdown_socket(sock) -> None:
    """Shut a dial socket both ways so the peer sees the disconnect now (a
    plain close() from another thread may not interrupt a blocked recv)."""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError as exc:
        # Already closed / never connected: nothing left to stop.
        diag.debug("[Comcon] LLM door cancel: socket already closed (%s)", exc)


class _Inflight:
    """One forward's cancel state: the sockets its dial opened, whether the
    backend cancelled it, and the event the waiter blocks on."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.cancelled = threading.Event()
        self.finished = threading.Event()
        self._sockets: list = []

    def add_socket(self, sock) -> None:
        with self._lock:
            self._sockets.append(sock)
            late = self.cancelled.is_set()
        if late:  # cancelled while the dial was connecting
            _shutdown_socket(sock)

    def begin_dial(self) -> threading.Event:
        """A fresh event for one dial: a forward may dial more than once (the
        loaded list, then the model). Already set when the cancel came first."""
        with self._lock:
            self.finished = threading.Event()
            if self.cancelled.is_set():
                self.finished.set()
            return self.finished

    def cancel(self) -> int:
        with self._lock:
            self.cancelled.set()
            finished = self.finished
            socks = list(self._sockets)
        for sock in socks:
            _shutdown_socket(sock)
        finished.set()
        return len(socks)


_INFLIGHT: "dict[str, _Inflight]" = {}
_INFLIGHT_LOCK = threading.Lock()


def begin_llm_request(request_id) -> "_Inflight | None":
    """Register `request_id` as in flight. The dispatcher calls this on the
    READ thread before the pool picks the forward up, so an LLM_CANCEL that
    arrives right behind its LLM_REQUEST always finds it. Idempotent."""
    if not isinstance(request_id, str) or not request_id:
        return None
    with _INFLIGHT_LOCK:
        inflight = _INFLIGHT.get(request_id)
        if inflight is None:
            inflight = _INFLIGHT[request_id] = _Inflight()
        return inflight


def end_llm_request(request_id) -> None:
    """Forget `request_id` (its reply is built). Idempotent."""
    if isinstance(request_id, str) and request_id:
        with _INFLIGHT_LOCK:
            _INFLIGHT.pop(request_id, None)


def cancel_llm_request(request_id) -> str:
    """LLM_CANCEL: abort the in-flight forward `request_id` -- shut its dial
    socket (the local model stops generating) and release its waiter at once.
    Returns CANCEL_OUTCOME_CANCELLED, or CANCEL_OUTCOME_UNKNOWN when nothing
    with that id is in flight (already answered, or never seen): a no-op the
    caller logs."""
    with _INFLIGHT_LOCK:
        inflight = _INFLIGHT.get(request_id) if isinstance(request_id, str) else None
    if inflight is None:
        return CANCEL_OUTCOME_UNKNOWN
    shut = inflight.cancel()
    diag.info("[Comcon] LLM door: request %s cancelled by the backend (%d socket(s) shut)",
              request_id, shut)
    return CANCEL_OUTCOME_CANCELLED


class _TrackingBackend:
    """httpcore network backend wrapper: records every socket the dial opens on
    its `_Inflight`, so a cancel can shut it. Everything else is the inner
    backend's, unchanged."""

    def __init__(self, inner, inflight: _Inflight) -> None:
        self._inner = inner
        self._inflight = inflight

    def _track(self, stream):
        try:
            sock = stream.get_extra_info("socket")
        except Exception as exc:
            diag.warning("[Comcon] LLM door: dial socket not readable for cancel (%s)", exc)
            sock = None
        if sock is not None:
            self._inflight.add_socket(sock)
        return stream

    def connect_tcp(self, *args, **kwargs):
        return self._track(self._inner.connect_tcp(*args, **kwargs))

    def connect_unix_socket(self, *args, **kwargs):
        return self._track(self._inner.connect_unix_socket(*args, **kwargs))

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _tracking_transport(httpx_mod, inflight: _Inflight):
    """An httpx transport whose sockets land on `inflight`, or None when this
    httpx does not expose its httpcore pool (logged: a cancel then releases the
    waiter but cannot stop the model)."""
    try:
        transport = httpx_mod.HTTPTransport()
        pool = getattr(transport, "_pool", None)
        inner = getattr(pool, "_network_backend", None)
        if inner is None:
            raise AttributeError("httpcore pool exposes no _network_backend")
        pool._network_backend = _TrackingBackend(inner, inflight)
        return transport
    except Exception as exc:
        diag.warning("[Comcon] LLM door: socket tracking unavailable (%s); an LLM_CANCEL "
                     "will release the request but cannot stop the local model", exc)
        return None


# ---------------------------------------------------------------------------
# The forwarder
# ---------------------------------------------------------------------------

def make_llm_request(method: str, path: str, headers: dict, body_b64: str,
                     *, deadline: "float | None" = None,
                     request_id: "str | None" = None) -> dict:
    """Forward an LLM_REQUEST to the pinned LOCAL LLM and return a
    `{status, headers, body(base64)}` reply dict (never raises).

    `deadline` is a `time.monotonic()` wall-clock instant measured from FRAME
    RECEIPT by the dispatcher; when omitted it defaults to now + the total
    deadline (used by direct/test callers). All failure modes return a shaped
    reply so the dispatcher always has a status/headers/body to echo back with
    the request_id. `request_id` makes the forward cancellable by LLM_CANCEL
    (a cancelled forward returns 499-shaped at once).
    """
    inflight = begin_llm_request(request_id) or _Inflight()
    try:
        reply = _make_llm_request(method, path, headers, body_b64, deadline, inflight)
        reply.pop("local_error", None)      # for _read_loaded only; never on the wire
        return reply
    finally:
        end_llm_request(request_id)


def _cancelled_reply() -> dict:
    return _no_answer(499, "LLM request cancelled by the backend")


def _no_answer(status: int, detail: str) -> dict:
    """_shaped, marked: this machine's own dial got no answer (not reached, timed
    out, cancelled), so asking the same address for another path cannot help."""
    return dict(_shaped(status, detail), local_error=True)


# ---------------------------------------------------------------------------
# Which models are loaded (answered by the node)
# ---------------------------------------------------------------------------

def _clean_ids(values) -> list:
    """Model ids are text from another program: short printable strings only."""
    out: list = []
    for v in values:
        if (isinstance(v, str) and 0 < len(v) <= LLM_MODEL_ID_MAX_CHARS
                and v.isprintable() and v.strip() and v not in out):
            out.append(v)
        if len(out) >= LLM_LOADED_MAX_IDS:
            break
    return out


def _rows(doc, key):
    """doc[key] as a list of objects, or None when the shape is another one."""
    rows = doc.get(key) if isinstance(doc, dict) else None
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return None
    return rows


def _lmstudio_loaded(doc):
    rows = _rows(doc, "data")
    if rows is None or not all("state" in r for r in rows):
        return None
    return [r.get("id") for r in rows
            if r.get("state") == "loaded" and r.get("type") not in _EMBEDDING_TYPES]


def _ollama_loaded(doc):
    rows = _rows(doc, "models")
    if rows is None:
        return None
    return [r.get("model") or r.get("name") for r in rows if not _is_bert(r)]


def _is_bert(row) -> bool:
    """Ollama names an embedding model by its family (bert, nomic-bert)."""
    details = row.get("details")
    return isinstance(details, dict) and "bert" in str(details.get("family") or "").lower()


def _listed(doc):
    rows = _rows(doc, "data")
    return None if rows is None else [r.get("id") for r in rows]


# Asked in this order; the first answer of the right shape wins. Only the first
# two say what is LOADED; "other" is a list to choose from.
_LOADED_SOURCES = (
    ("lmstudio", "/api/v0/models", _lmstudio_loaded),
    ("ollama", "/api/ps", _ollama_loaded),
    ("other", "/v1/models", _listed),
)


def _read_loaded(base_url, deadline, inflight: _Inflight, _httpx):
    """(server, ids, None), or (None, [], shaped error reply)."""
    for server, path, parse in _LOADED_SOURCES:
        reply = _dial_llm("GET", base_url, path, b"", deadline, inflight, _httpx)
        if reply.get("local_error"):     # not reached, timed out or cancelled: no other path helps
            return None, [], reply
        if reply["status"] >= 500:       # this server failed to say: not a reason to ask it another way
            return None, [], reply
        if reply["status"] != 200:
            continue
        try:
            ids = parse(json.loads(base64.b64decode(reply["body"])))
        except ValueError:
            continue
        if ids is not None:
            return server, _clean_ids(ids), None
    return None, [], _shaped(404, "no model list at this address")


def _loaded_reply(base_url, deadline, inflight: _Inflight, _httpx) -> dict:
    deadline = min(deadline, time.monotonic() + LLM_LOADED_DEADLINE_S)
    server, ids, error = _read_loaded(base_url, deadline, inflight, _httpx)
    if error is not None:
        return error
    doc = {"server": server, "loaded": ids}
    if server == "ollama":
        # Ollama unloads an idle model by itself and loads the asked one by design:
        # what it has on disk is part of the answer.
        tags = _dial_llm("GET", base_url, "/api/tags", b"", deadline, inflight, _httpx)
        try:
            have = _ollama_loaded(json.loads(base64.b64decode(tags["body"]))) if tags["status"] == 200 else None
        except ValueError:
            have = None
        doc["available"] = _clean_ids(have or [])
    body = json.dumps(doc).encode("utf-8")
    return {
        "status": 200,
        "headers": {"content-type": "application/json"},
        "body": base64.b64encode(body).decode("ascii"),
    }


def _requires_loaded(headers) -> bool:
    if not isinstance(headers, dict):
        return False
    return any(isinstance(k, str) and k.lower() == REQUIRE_LOADED_HEADER and v == "1"
               for k, v in headers.items())


def _refuse_unloaded(base_url, body_bytes, deadline, inflight: _Inflight, _httpx):
    """A 409-shaped reply when the request's model is not loaded now, else None.

    A server may load a model it only has on disk when asked for it; this keeps a
    forward from doing that on the user's machine. A server that does not state
    what is loaded ("other") is not second-guessed."""
    try:
        doc = json.loads(body_bytes)
    except (ValueError, TypeError):
        doc = None
    model = doc.get("model") if isinstance(doc, dict) else None
    recheck = min(deadline, time.monotonic() + LLM_RECHECK_DEADLINE_S)
    server, ids, error = _read_loaded(base_url, recheck, inflight, _httpx)
    if error is not None:
        return error
    if server != "other" and model not in ids:
        diag.warning("[Comcon] LLM door: model %.80r is not loaded; not sent", model)
        return _shaped(409, "model not loaded")
    return None


def _make_llm_request(method, path, headers, body_b64, deadline, inflight: _Inflight) -> dict:
    if deadline is None:
        deadline = time.monotonic() + LLM_TOTAL_DEADLINE_S

    # --- exact-match path pin (defense-in-depth; the dispatcher checks first) ---
    if not is_llm_path_allowed(path):
        diag.warning("[Comcon] LLM door refusing disallowed path: %r", path)
        return _shaped(403, "Path not allowed")

    # --- exact-match method pin (F-4; defense-in-depth, dispatcher checks first) ---
    if not is_llm_method_allowed(method):
        diag.warning("[Comcon] LLM door refusing disallowed method: %r", method)
        return _shaped(405, "Method not allowed")

    # --- httpx REQUIRED; no urllib fallback (urllib follows redirects) ---
    _httpx = get_httpx_module()
    if HTTP_BACKEND != "httpx" or _httpx is None:
        diag.warning(
            "[Comcon] LLM door: httpx unavailable -- refusing (no urllib "
            "fallback: urllib follows redirects, an SSRF fail-open)."
        )
        return _shaped(501 if path == LLM_LOADED_PATH else 502,
                       "httpx backend required for the LLM door")

    if _configured_host_refused():
        return _shaped(LLM_HOST_REFUSED_STATUS, "model server not allowed on this worker")
    base_url = _resolve_llm_base_url()
    if base_url is None:
        return _shaped(502, "LOCAL_LLM_BASE_URL is not a valid http/https URL")

    # F-1: decode INSIDE a guard. A malformed/incorrectly-padded body_b64 (or a
    # non-str) makes base64.b64decode raise binascii.Error (a ValueError) /
    # TypeError. Left unguarded that raise unwinds into the dispatcher's
    # _forward_llm except, which logs but sends NO frame -- the one reply shape
    # that never echoes request_id, so the backend future burns its full 90s.
    # A 400-shaped reply keeps every failure mode echo-able by the dispatcher.
    if body_b64:
        try:
            body_bytes = base64.b64decode(body_b64)
        except (ValueError, TypeError) as exc:
            diag.warning("[Comcon] LLM door: malformed base64 body for %s: %s", path, exc)
            return _shaped(400, "malformed base64 request body")
    else:
        body_bytes = b""

    # --- reject stream:true BEFORE dialing ---
    if _body_requests_stream(body_bytes):
        diag.warning(
            "[Comcon] LLM door refusing stream:true request to %s "
            "(SSE body breaks the tunnel unwrap).", path,
        )
        return _shaped(400, "streaming responses are not supported over the tunnel")

    if path == LLM_LOADED_PATH:
        if method != "GET":
            return _shaped(405, "Method not allowed")
        return _loaded_reply(base_url, deadline, inflight, _httpx)

    if _requires_loaded(headers):
        refusal = _refuse_unloaded(base_url, body_bytes, deadline, inflight, _httpx)
        if refusal is not None:
            return refusal

    return _dial_llm(method, base_url, path, body_bytes, deadline, inflight, _httpx)


def _dial_llm(method, base_url, path, body_bytes, deadline, inflight: _Inflight, _httpx) -> dict:
    """One dial of base_url + path, capped, no redirects, inside `deadline`."""
    _entry_monotonic = time.monotonic()
    # PLAIN CONCAT only -- never urljoin / never a client base_url. `path` is one
    # of this module's own literals (leading "/"), base has no trailing slash.
    url = base_url + path
    fwd_headers = _build_forward_headers(base_url)

    budget = deadline - time.monotonic()
    if budget <= 0:
        diag.warning("[Comcon] LLM door deadline already exceeded before dial (%s)", path)
        return _no_answer(504, "LLM request deadline exceeded before dial")

    if inflight.cancelled.is_set():
        diag.info("[Comcon] LLM door: %s cancelled before the dial; not dialing", path)
        return _cancelled_reply()

    # The dial runs on an inner thread so the TOTAL wall-clock deadline can be
    # enforced by the waiter even if a trickling endpoint keeps httpx's per-op
    # read timeout alive. httpx's own timeout=budget is the backstop that lets an
    # abandoned dial thread unwind and close its connection.
    holder: dict = {}
    done = inflight.begin_dial()   # set by the dial when it ends, or by a cancel
    transport = _tracking_transport(_httpx, inflight)
    client_kwargs = {"transport": transport} if transport is not None else {}

    def _dial() -> None:
        try:
            with _httpx.Client(
                follow_redirects=False,               # SSRF: never chase a 3xx
                timeout=_httpx.Timeout(budget),
                **client_kwargs,
            ) as client:
                with client.stream(
                    method=method,
                    url=url,
                    headers=fwd_headers,
                    content=body_bytes,
                ) as resp:
                    # Stream + cap so an oversized body is refused without ever
                    # buffering it whole. iter_bytes() auto-decompresses.
                    chunks = []
                    total = 0
                    too_large = False
                    for chunk in resp.iter_bytes():
                        if inflight.cancelled.is_set():
                            holder["result"] = _cancelled_reply()
                            return
                        # F-2: httpx's timeout is PER-OP, so an endpoint that
                        # trickles >=1 byte inside each read-timeout window keeps
                        # this daemon dial thread (and its socket) alive long past
                        # the total deadline the waiter already 504'd on -- up to
                        # LLM_MAX_CONCURRENCY immortal threads under a slow-loris
                        # peer. Bail the moment the total deadline passes;
                        # returning closes the stream + client and unwinds.
                        if time.monotonic() > deadline:
                            diag.warning(
                                "[Comcon] LLM door dial exceeded the total "
                                "deadline mid-stream for %s -- abandoning the "
                                "trickling body.", path,
                            )
                            holder["result"] = _no_answer(
                                504, "LLM reply exceeded the total deadline mid-stream"
                            )
                            return
                        total += len(chunk)
                        if total > LLM_MAX_REPLY_BYTES:
                            too_large = True
                            break
                        chunks.append(chunk)
                    if too_large:
                        diag.warning(
                            "[Comcon] LLM door reply exceeded %d-byte cap; refusing.",
                            LLM_MAX_REPLY_BYTES,
                        )
                        holder["result"] = _shaped(502, "local model reply body too large")
                        return
                    content = b"".join(chunks)
                    holder["result"] = {
                        "status": resp.status_code,
                        "headers": _sanitize_reply_headers(resp.headers),
                        "body": base64.b64encode(content).decode("ascii"),
                    }
        except Exception as exc:
            if inflight.cancelled.is_set():
                # Expected: the cancel shut this socket under the read.
                diag.info("[Comcon] LLM door dial for %s stopped by a cancel (%s)",
                          path, type(exc).__name__)
                holder["result"] = _cancelled_reply()
            else:
                diag.warning("[Comcon] LLM door dial error for %s: %s", path, exc)
                holder["result"] = _no_answer(502, "local model dial failed")
        finally:
            done.set()

    t = threading.Thread(target=_dial, daemon=True, name="comcon-llm-dial")
    t.start()

    wait_budget = deadline - time.monotonic()
    if wait_budget > 0 and done.wait(wait_budget) and inflight.cancelled.is_set():
        return _cancelled_reply()
    if wait_budget <= 0 or not done.is_set():
        diag.warning(
            "[Comcon] LLM door total deadline (~%.0fs budget) exceeded for %s -- "
            "returning 504 (dial thread will unwind via httpx timeout).",
            deadline - _entry_monotonic, path,
        )
        return _no_answer(504, "LLM request exceeded the total deadline")

    return holder.get("result") or _no_answer(502, "LLM door produced no result")
