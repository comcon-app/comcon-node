# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""
Comcon HTTP/WS tunnel for ComfyUI.

Handles forwarding HTTP requests and WebSocket frames between
the Comcon cloud server and the local ComfyUI instance.
"""

import base64
import contextlib
import json
import logging
import re
import urllib.request
import urllib.error

from ..core.state import (
    diag, ALLOWED_PATH_RE, BLOCKED_PATH_RE, TUNNEL_ORIGIN_HEADER, TUNNEL_ORIGIN_SECRET,
    tunnel_path_denied,
)
from ..core.comfy_http import api_path
from ..core.backends import get_httpx_module, HTTP_BACKEND
from ..core.utils import get_comfyui_port


def is_path_allowed(path: str) -> bool:
    """Return True only if the path passes the allowlist and blocklist (any method; see is_request_allowed)."""
    if BLOCKED_PATH_RE.search(path) or tunnel_path_denied(path):
        return False
    return bool(ALLOWED_PATH_RE.match(path))


def is_request_allowed(method: str, path: str) -> bool:
    """THE tunnel check (2.3.89): the path passes is_path_allowed AND the method is the one the exact list
    (state.TUNNEL_EXACT) or, for a relayed /comcon/ command, the one route table gives it."""
    import re as _re
    from ..core import state as _state
    from ..core.route_policy import route_for_path
    if not isinstance(path, str) or not is_path_allowed(path):
        return False
    # 2.3.91: no control character anywhere (a CR / LF in the query of the /view row, which takes any query).
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in path):
        return False
    method = str(method or "").upper()
    if path.startswith("/comcon/"):
        route = route_for_path(path.split("?", 1)[0])
        return route is not None and route.method == method
    rel = path[1:]
    return any(method in methods and _re.match(pattern, rel) for methods, pattern in _state.TUNNEL_EXACT)


# The local-ComfyUI fetch budget is the BACKEND's (its
# one master, config.TUNNEL_HTTP_TIMEOUT_SECONDS, minus a margin), carried as
# `timeout_s` in the HTTP_REQUEST frame so the node always answers before the
# backend's await gives up. 25 s is only the fallback when the frame does not
# carry it; the clamp stops a malformed value pinning a pool thread.
DEFAULT_TUNNEL_TIMEOUT_S = 25.0
MIN_TUNNEL_TIMEOUT_S = 1.0
MAX_TUNNEL_TIMEOUT_S = 600.0


def coerce_tunnel_timeout_s(raw: object) -> float:
    """Frame `timeout_s` -> a float budget in [MIN, MAX]; default when absent/bad."""
    if raw is None or isinstance(raw, bool):
        return DEFAULT_TUNNEL_TIMEOUT_S
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TUNNEL_TIMEOUT_S
    if val != val or val in (float("inf"), float("-inf")):  # NaN / inf
        return DEFAULT_TUNNEL_TIMEOUT_S
    return max(MIN_TUNNEL_TIMEOUT_S, min(MAX_TUNNEL_TIMEOUT_S, val))


#: 2.3.89 (OPS security read §2): the largest answer the tunnel relays (a full-res video fits); a bigger one is a
#: 502 and the read stops at the cap, so a runaway local answer can not fill the node's memory.
TUNNEL_MAX_RESPONSE_BYTES = 512 * 1024 * 1024


class _TooLarge(Exception):
    pass


def _read_capped(chunks, cap: int = TUNNEL_MAX_RESPONSE_BYTES) -> bytes:
    out = bytearray()
    for chunk in chunks:
        out += chunk
        if len(out) > cap:
            raise _TooLarge()
    return bytes(out)


#: 2.3.105 (critic F3): an answer above this many bytes is STREAMED to the backend in parts instead of
#: being read whole (the whole-file read plus its base64 copies cost 3-5x the file in ComfyUI's RAM).
STREAM_MIN_BYTES = 8 * 1024 * 1024
_TOO_LARGE_DETAIL = "The file is too large to send through the tunnel."


def offer_raw_chunk(offer) -> int:
    """Raw bytes per part for a server chunk offer: a multiple of 3, so every part is complete base64
    (no inner padding) and the parts joined equal the base64 of the whole body."""
    return (int(offer["part_bytes"]) // 4) * 3


def offer_budget(offer) -> "int | None":
    """The largest decoded body the server's offer can carry (max_parts parts), or None without an offer.
    The backend refuses more (TUNNEL_CHUNK_MAX_PARTS x PART_BYTES of base64), so reading more is waste."""
    if not offer:
        return None
    return offer_raw_chunk(offer) * int(offer["max_parts"])


def too_large_response() -> dict:
    """The honest 413 for an answer the tunnel cannot carry (same body tunnel_response_frames sends)."""
    return {"status": 413, "headers": {"content-type": "application/json"},
            "body": base64.b64encode(json.dumps({"detail": _TOO_LARGE_DETAIL}).encode()).decode("ascii")}


class StreamLengthError(Exception):
    """The local answer did not match its Content-Length (short or long)."""


class StreamedResponse:
    """A large local answer that is sent in parts without ever being held whole.

    `parts()` yields (seq, base64 text) with exactly `raw_chunk` raw bytes per part (the last may be
    shorter); `total` is known up front from Content-Length. The generator closes the local connection
    in a finally, so an abandoned or failed transfer never leaks a connection or a pool thread."""

    def __init__(self, content_length: int, raw_chunk: int, source, closer):
        self.content_length = content_length
        self.raw_chunk = raw_chunk
        self.total = -(-content_length // raw_chunk)
        self._source = source
        self._closer = closer
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._closer()

    def parts(self):
        buf = bytearray()
        got = 0
        seq = 0
        try:
            for piece in self._source:
                got += len(piece)
                if got > self.content_length:
                    raise StreamLengthError("longer than its Content-Length (%d)" % self.content_length)
                buf += piece
                while len(buf) >= self.raw_chunk:
                    yield seq, base64.b64encode(bytes(buf[:self.raw_chunk])).decode("ascii")
                    del buf[:self.raw_chunk]
                    seq += 1
            if got != self.content_length:
                raise StreamLengthError("%d of %d bytes" % (got, self.content_length))
            if buf:
                yield seq, base64.b64encode(bytes(buf)).decode("ascii")
        finally:
            self.close()


def _plan(method: str, status: int, headers, offer):
    """How to carry one local answer: ("stream", content_length) | ("too_large", None) | ("buffer", cap).

    Only an answer with a real body and a trustworthy Content-Length may stream: never HEAD / 204 / 304 /
    1xx, and never one with a Content-Encoding (the client library decodes it, so the bytes read would
    not match the length). An over-budget length is refused without reading the body."""
    budget = offer_budget(offer)
    cap = TUNNEL_MAX_RESPONSE_BYTES if budget is None else min(TUNNEL_MAX_RESPONSE_BYTES, budget)
    if budget is None or str(method).upper() == "HEAD" or status in (204, 304) or status < 200:
        return "buffer", cap
    enc = str(headers.get("content-encoding", "")).strip().lower()
    try:
        length = int(headers.get("content-length", ""))
    except (TypeError, ValueError):
        return "buffer", cap
    if length < 0 or (enc and enc != "identity"):
        return "buffer", cap
    if length > budget:
        return "too_large", None
    if length > STREAM_MIN_BYTES:
        return "stream", length
    return "buffer", cap


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """2.3.89: the tunnel answers with the redirect itself; it never follows one (to any host)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_VIEW = re.compile(r"/view(\?|\Z)")
_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect)


def make_http_request(method: str, path: str, headers: dict, body_b64: str,
                      timeout_s: object = None, offer: "dict | None" = None) -> dict:
    """
    Forward an HTTP_REQUEST to the local ComfyUI instance.
    Returns a dict suitable for sending back as HTTP_RESPONSE.

    timeout_s: the backend-supplied budget from the frame (see
    coerce_tunnel_timeout_s); None -> DEFAULT_TUNNEL_TIMEOUT_S.

    offer: the server's chunk offer ({part_bytes, max_parts}), SNAPSHOT by the caller at the start of
    the transfer. With an offer, an over-budget answer is refused (413) without reading it, and a large
    answer with a Content-Length comes back as {"status", "headers", "stream": StreamedResponse}
    instead of a "body" (see _plan). No offer: today's behaviour.
    """
    budget = coerce_tunnel_timeout_s(timeout_s)
    port = get_comfyui_port()
    # The service sends /view without /api and older nodes need it that way, so the address changes only here.
    url = f"http://127.0.0.1:{port}{api_path(path) if _VIEW.match(path) else path}"

    body_bytes = base64.b64decode(body_b64) if body_b64 else b""

    # Strip hop-by-hop headers before forwarding.
    # "origin" is included because ComfyUI 0.20.1 origin_only_middleware
    # returns 403 when Origin != Host (browser sends comcon.run; Host is 127.0.0.1).
    #
    # Credential and client-IP headers are stripped BEFORE forwarding into
    # local ComfyUI. Untrusted third-party custom-node middleware (the local
    # ComfyUI process) should never see the user's backend JWT, session
    # cookies, or X-Forwarded-* metadata that identifies the caller. The
    # tunnel has no node-side auth by design - the backend control-WS gate is
    # the only check, so headers MUST NOT smuggle credentials into the
    # worker's local custom-node surface.
    hop_by_hop = {
        "connection", "keep-alive", "transfer-encoding", "te",
        "trailer", "upgrade", "proxy-authorization", "proxy-authenticate",
        "host", "origin",
        # credentials + client-IP metadata.
        "authorization", "cookie", "cookie2",
        "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
        "x-forwarded-port", "x-forwarded-ssl",
        "x-real-ip", "cf-connecting-ip",
        "true-client-ip", "forwarded",
    }
    # The tunnel-origin mark is set HERE only, for
    # the node's own /comcon/* routes; any copy arriving in the frame is dropped
    # and the mark is never sent on a ComfyUI path.
    # Threat model: it stops OTHER MACHINES (the ComfyUI port may be
    # on the LAN) and WEB PAGES in any browser from triggering node commands
    # that have a side effect on the worker. It does NOT isolate the node from
    # other custom nodes: they run in the same ComfyUI process and can read the
    # secret from memory (and the node's config from disk) -- that code is
    # already fully trusted by being loaded.
    hop_by_hop.add(TUNNEL_ORIGIN_HEADER.lower())
    # Browser fetch-metadata never crosses the
    # tunnel, so a tunnelled request can never pose as the local ComfyUI page
    # (core/local_origin requires Sec-Fetch-Site: same-origin).
    hop_by_hop.update({"sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest", "sec-fetch-user"})
    safe_headers = {k: v for k, v in headers.items() if k.lower() not in hop_by_hop}
    if path.startswith("/comcon/"):
        safe_headers[TUNNEL_ORIGIN_HEADER] = TUNNEL_ORIGIN_SECRET

    _httpx = get_httpx_module()
    if HTTP_BACKEND == "httpx" and _httpx is not None:
        stack = contextlib.ExitStack()
        try:
            client = stack.enter_context(_httpx.Client(timeout=budget, follow_redirects=False))
            resp = stack.enter_context(client.stream(method, url, headers=safe_headers, content=body_bytes,
                                                     follow_redirects=False))
            resp_headers = dict(resp.headers)
            how, arg = _plan(method, resp.status_code, {k.lower(): v for k, v in resp_headers.items()}, offer)
            if how == "too_large":
                diag.warning("[Comcon] tunnel answer of %s bytes is over the server's limit; not read: %s %s",
                             resp_headers.get("content-length") or resp_headers.get("Content-Length"), method,
                             path.split("?", 1)[0])
                return too_large_response()
            if how == "stream":
                owner = stack.pop_all()          # the generator now owns the connection
                return {"status": resp.status_code, "headers": resp_headers,
                        "stream": StreamedResponse(arg, offer_raw_chunk(offer), resp.iter_bytes(), owner.close)}
            content = _read_capped(resp.iter_bytes(), arg)
            return {
                "status": resp.status_code,
                "headers": resp_headers,
                "body": base64.b64encode(content).decode("ascii"),
            }
        except _TooLarge:
            diag.warning("[Comcon] tunnel answer over the limit refused: %s %s", method, path.split("?", 1)[0])
            return too_large_response() if offer else {"status": 502, "headers": {}, "body": ""}
        except Exception as exc:
            diag.warning("[Comcon] httpx tunnel error: %s", exc)
            return {"status": 502, "headers": {}, "body": ""}
        finally:
            stack.close()

    # urllib fallback
    stack = contextlib.ExitStack()
    try:
        req = urllib.request.Request(
            url,
            data=body_bytes if body_bytes else None,
            headers=safe_headers,
            method=method,
        )
        resp = stack.enter_context(_NO_REDIRECT_OPENER.open(req, timeout=budget))
        resp_headers = dict(resp.headers)
        how, arg = _plan(method, resp.status, {k.lower(): v for k, v in resp_headers.items()}, offer)
        if how == "too_large":
            diag.warning("[Comcon] tunnel answer is over the server's limit; not read: %s %s", method,
                         path.split("?", 1)[0])
            return too_large_response()
        if how == "stream":
            owner = stack.pop_all()              # the generator now owns the connection
            return {"status": resp.status, "headers": resp_headers,
                    "stream": StreamedResponse(arg, offer_raw_chunk(offer), iter(lambda: resp.read(1 << 20), b""),
                                               owner.close)}
        resp_body = resp.read(arg + 1)
        if len(resp_body) > arg:
            raise _TooLarge()
        return {
            "status": resp.status,
            "headers": resp_headers,
            "body": base64.b64encode(resp_body).decode("ascii"),
        }
    except _TooLarge:
        diag.warning("[Comcon] tunnel answer over the limit refused: %s %s", method, path.split("?", 1)[0])
        return too_large_response() if offer else {"status": 502, "headers": {}, "body": ""}
    except urllib.error.HTTPError as exc:
        body = exc.read(TUNNEL_MAX_RESPONSE_BYTES) if exc.fp else b""
        return {
            "status": exc.code,
            "headers": dict(exc.headers) if exc.headers else {},
            "body": base64.b64encode(body).decode("ascii"),
        }
    except Exception as exc:
        diag.warning("[Comcon] urllib tunnel error: %s", exc)
        return {"status": 502, "headers": {}, "body": ""}
    finally:
        stack.close()
