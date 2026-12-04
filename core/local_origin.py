"""Is this request the ComfyUI page in the worker's own browser?

Several /comcon/* routes exist only for the Comcon JS inside the ComfyUI page
(comcon_panel.js, comcon_sync.js). The page has no cloud_token, and ComfyUI may
listen on the LAN (--listen 0.0.0.0), sit behind a reverse proxy, or run in
Docker with a remapped port. Two levels, one module, every caller:

TOKEN level -- is_token_page(): may this caller receive a one-time dashboard
  login URL? Needs POSITIVE browser proof (Sec-Fetch-Site: same-origin), a
  loopback peer, a loopback Host on the node's port, no forwarding headers
  (X-Forwarded-*, Forwarded, X-Real-IP, Via) and not the Comcon tunnel. A
  reverse proxy on the worker (loopback peer, Host rewritten to loopback) with a
  plain curl behind it therefore gets the plain URL, not the token.

PAGE level -- is_page(): may this caller refresh the "a ComfyUI tab is open"
  clock, read/ACK editor commands, and use the workflow sync channel? Needs the
  browser same-origin proof (Sec-Fetch-Site: same-origin, or -- when a plain-
  HTTP LAN-IP page sends no fetch metadata -- a Referer from the Host's own
  origin; an Origin, when sent, equal to the Host), no forwarding headers, not
  the tunnel, AND
  a peer that is an address of THIS machine (loopback, 0.0.0.0, the worker's
  own LAN IP -- is_local_addr) or, inside a container, a private bridge peer
  (docker -p 9000:8188 shows the bridge gateway as the peer).

Threat model: other machines and web pages. A web page in any browser cannot
forge Sec-Fetch-Site / Origin / Host, so both levels stop cross-site pages. A
non-browser client CAN send any header, so against another machine the peer
rule is what holds -- except inside Docker, where the host and the LAN are the
same bridge peer (documented residual; there the owner's cloud_token routes
remain the boundary). A process on the worker itself is out of scope.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
import threading
import time
from functools import lru_cache
from typing import Any, Callable, Mapping, Optional

diag = logging.getLogger("comcon_node")

_LOOPBACK_PEERS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
_LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})
_FORWARDING_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
                       "forwarded", "x-real-ip", "via")


def _header(headers: Mapping[str, Any], name: str) -> Optional[str]:
    for k, v in headers.items():
        if isinstance(k, str) and k.lower() == name.lower():
            return v if isinstance(v, str) else None
    return None


# The Host header is parsed ONCE, strictly, into
# (name, int port). The old lenient split returned port -1 for "127.0.0.1:x@
# evil.com" and the page level ignored the port, while oauth/start built the
# node-SIGNED return_to from the raw Host -- whose URL hostname is evil.com.
# Anything that is not exactly  name[:port]  or  [v6][:port]  is refused.
_HOST_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
_PORT_RE = re.compile(r"[0-9]{1,5}")


def parse_host(raw: Optional[str]) -> Optional[tuple[str, int]]:
    """The ONE Host parser: (lower-case name, int port 1-65535) or None.
    No userinfo, path, query, fragment, backslash, whitespace, or unbracketed
    IPv6; a missing port means 80 (plain HTTP, as ComfyUI serves)."""
    if not isinstance(raw, str) or not raw or raw != raw.strip() or not raw.isascii():
        return None
    if any(c in raw for c in "@/\\?#% \t\r\n"):
        return None
    host = raw.lower()
    if host.startswith("["):
        close = host.find("]")
        if close == -1:
            return None
        name, rest = host[1:close], host[close + 1:]
        try:
            if ipaddress.ip_address(name).version != 6:
                return None
        except ValueError:
            return None
        if rest and not rest.startswith(":"):
            return None
        port_s = rest[1:] if rest else None
    else:
        name, sep, port_s = host.partition(":")
        if sep and not port_s:
            return None
        if not sep:
            port_s = None
        if not _HOST_NAME_RE.fullmatch(name):
            return None
    if port_s is None:
        return name, 80
    if not _PORT_RE.fullmatch(port_s):
        return None
    port = int(port_s)
    return (name, port) if 1 <= port <= 65535 else None


def http_origin(origin: tuple[str, int]) -> str:
    """Rebuild http://name:port from a parse_host() result (never raw Host)."""
    name, port = origin
    return f"http://[{name}]:{port}" if ":" in name else f"http://{name}:{port}"


def _same_origin_referer(headers: Mapping[str, Any], host: str) -> bool:
    ref = _header(headers, "Referer")
    if not ref:
        return False
    try:
        from urllib.parse import urlsplit
        p = urlsplit(ref)
    except ValueError:
        return False
    return p.scheme in ("http", "https") and p.netloc.lower() == host.lower()


def _refused_by_headers(headers: Mapping[str, Any], *, require_fetch_metadata: bool = True,
                        allow_user_navigation: bool = False) -> bool:
    """Common refusals: proxied, tunnelled, or not a browser same-origin request.

    Browsers send Sec-Fetch-* only to potentially-trustworthy origins (https,
    localhost/127.0.0.1). A page opened over plain HTTP at a LAN IP sends none
    (verified live with Chromium), so the PAGE level also accepts -- only when
    fetch metadata is ABSENT -- a Referer whose origin is the Host itself: the
    page's own fetch carries it by default, and a web page cannot forge one for
    another origin (it can only suppress it, which is refused). The TOKEN level
    always requires Sec-Fetch-Site: same-origin."""
    from . import state
    lowered = {k.lower() for k in headers.keys() if isinstance(k, str)}
    if any(h in lowered for h in _FORWARDING_HEADERS):
        return True
    if state.TUNNEL_ORIGIN_HEADER.lower() in lowered:
        return True
    host = _header(headers, "Host")
    if not host or parse_host(host) is None:
        return True
    site = _header(headers, "Sec-Fetch-Site")
    if site is not None:
        # "none" = a navigation the USER started (typed URL, bookmark): a web
        # page can never produce it. Only the PAGE level accepts it.
        allowed_sites = {"same-origin", "none"} if allow_user_navigation else {"same-origin"}
        if site.lower() not in allowed_sites:
            return True
    elif require_fetch_metadata or not _same_origin_referer(headers, host):
        return True
    origin = _header(headers, "Origin")
    if origin is not None and origin.lower() not in {f"http://{host.lower()}", f"https://{host.lower()}"}:
        return True
    return False


# --- this machine's addresses --------------------------------------------------
# Read from the interfaces, not by trying to bind(): with net.ipv4.ip_nonlocal_bind
# a bind to ANY address succeeds, which would make every peer "local".
# ONE path -- the background refresher is the
# only reader of the interfaces; the request path reads the snapshot only.
_ADDR_TTL_S = 30.0
_ADDR_EMPTY_TTL_S = 5.0  # an empty read (e.g. psutil hiccup) is retried after 5 s, not 30
_addr_lock = threading.Lock()
_addr_cache: tuple[float, Optional[frozenset[str]]] = (0.0, None)


def _read_interface_addrs() -> set[str]:
    addrs: set[str] = set()
    try:  # ComfyUI depends on psutil: the portable source (Windows included)
        import psutil  # type: ignore
        for entries in psutil.net_if_addrs().values():
            for e in entries:
                if getattr(e, "family", None) in (socket.AF_INET, socket.AF_INET6) and e.address:
                    addrs.add(e.address.split("%", 1)[0])
        if addrs:
            return addrs
    except Exception:
        diag.debug("[Comcon] psutil interface read unavailable; falling back", exc_info=True)
    try:  # Linux without psutil: the kernel's LOCAL routes + IPv6 table
        with open("/proc/net/fib_trie", "r", encoding="utf-8", errors="replace") as f:
            prev = ""
            for line in f:
                if "/32 host LOCAL" in line and prev:
                    addrs.add(prev)
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "|--":
                    prev = parts[1]
        with open("/proc/net/if_inet6", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                h = line.split()[0]
                addrs.add(str(ipaddress.IPv6Address(int(h, 16))))
    except OSError:
        pass
    try:  # last resort: what the hostname resolves to
        for info in socket.getaddrinfo(socket.gethostname(), None):
            addrs.add(info[4][0].split("%", 1)[0])
    except OSError:
        pass
    return addrs


def refresh_interface_snapshot() -> Optional[frozenset[str]]:
    """Read the interfaces once and publish the snapshot. On a failed read the
    previous snapshot is kept. The ONLY reader of the interfaces."""
    global _addr_cache
    try:
        fresh = frozenset(_read_interface_addrs())
    except Exception:
        diag.warning("[Comcon] interface refresh failed; keeping the previous snapshot", exc_info=True)
        return _addr_cache[1]
    with _addr_lock:
        _addr_cache = (time.monotonic(), fresh)
    return fresh


def _next_refresh_delay(interval_s: float) -> float:
    snap = _addr_cache[1]
    return interval_s if snap else min(interval_s, _ADDR_EMPTY_TTL_S)


def is_local_addr(ip: str) -> bool:
    """True if `ip` is an address of this machine: loopback/unspecified, or held
    by one of its interfaces per the background snapshot (refresh_interface_snapshot)."""
    try:
        addr = ipaddress.ip_address(ip.strip().strip("[]").split("%", 1)[0])
    except (ValueError, AttributeError):
        return False
    if getattr(addr, "ipv4_mapped", None):
        addr = addr.ipv4_mapped
    if addr.is_loopback or addr.is_unspecified:
        return True
    # The request path reads the SNAPSHOT only;
    # the interfaces are read by the background refresher (never psutil here).
    snap = _addr_cache[1]
    return snap is not None and str(addr) in snap


_refresher_lock = threading.Lock()
_refresher_stop: Optional[Callable[[], None]] = None


def start_interface_refresher(interval_s: float = _ADDR_TTL_S) -> Callable[[], None]:
    """Read the interfaces now (at registration, not on a request) and then
    every `interval_s` -- after an empty read every _ADDR_EMPTY_TTL_S -- on one
    daemon thread. Idempotent: a second call returns the running refresher's
    stop(). stop() ends the thread; a later call starts a new one."""
    global _refresher_stop
    with _refresher_lock:
        if _refresher_stop is not None:
            return _refresher_stop
        stop_evt = threading.Event()
        refresh_interface_snapshot()

        def loop():
            while not stop_evt.wait(_next_refresh_delay(interval_s)):
                refresh_interface_snapshot()

        thread = threading.Thread(target=loop, name="comcon-iface-refresh", daemon=True)

        def stop() -> None:
            global _refresher_stop
            stop_evt.set()
            thread.join(timeout=5)
            with _refresher_lock:
                if _refresher_stop is stop:
                    _refresher_stop = None

        stop.thread = thread  # type: ignore[attr-defined]  # tests inspect it
        _refresher_stop = stop
        thread.start()
        return stop


# --- containers ----------------------------------------------------------------

# A docker HOST's own mountinfo mentions
# /var/lib/containerd (overlay lowerdir) and /var/lib/docker/containers/<id>/
# mounts/shm (running containers) -- substring tokens false-positive there, and
# a false "in a container" would admit the LAN router as "the gateway". The
# precise signal: INSIDE a container, /etc/hostname | /etc/hosts |
# /etc/resolv.conf are bind mounts whose source lives in a runtime's per-
# container directory. On a host they are plain files, never mounts.
_CONTAINER_BIND_TARGETS = frozenset({"/etc/hostname", "/etc/hosts", "/etc/resolv.conf"})
_CONTAINER_BIND_SOURCES = ("/containers/", "/sandboxes/", "/pods/", "/overlay-containers/")
_CGROUP_V1_TOKENS = ("/docker/", "/kubepods", "/libpod-", "/lxc/")


def _in_container_from(*, cgroup: str, mountinfo: str) -> bool:
    """Pure decision from /proc/1/cgroup and /proc/self/mountinfo text."""
    if any(t in cgroup for t in _CGROUP_V1_TOKENS):
        return True
    for line in mountinfo.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[4] in _CONTAINER_BIND_TARGETS \
                and any(t in parts[3] for t in _CONTAINER_BIND_SOURCES):
            return True
    return False


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()  # read ONCE
    except OSError:
        return ""


@lru_cache(maxsize=1)
def in_container() -> bool:
    if os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv"):
        return True
    return _in_container_from(cgroup=_read_text("/proc/1/cgroup"), mountinfo=_read_text("/proc/self/mountinfo"))


def is_loopback_peer(request: Any) -> bool:
    """The TCP peer is this computer's loopback (core/pairing.code_required: a browser on this computer)."""
    return (getattr(request, "remote", None) or "") in _LOOPBACK_PEERS


def is_token_request(request: Any, port: int) -> bool:
    """TOKEN level (see module doc)."""
    try:
        headers = getattr(request, "headers", None) or {}
        if _refused_by_headers(headers):
            return False
        if (getattr(request, "remote", None) or "") not in _LOOPBACK_PEERS:
            return False
        name, host_port = parse_host(_header(headers, "Host"))  # validated in _refused_by_headers
        return name in _LOOPBACK_HOSTNAMES and host_port == port
    except Exception:
        diag.warning("[Comcon] token-page check could not parse the request; refusing", exc_info=True)
        return False


def is_page_request(
    request: Any,
    port: int,
    *,
    is_local_addr: Callable[[str], bool] = is_local_addr,
) -> bool:
    """PAGE level (see module doc). The Host PORT is free (a remapped Docker
    port is still the page); the Host NAME must be this machine."""
    try:
        headers = getattr(request, "headers", None) or {}
        if _refused_by_headers(headers, require_fetch_metadata=False, allow_user_navigation=True):
            return False
        parsed = parse_host(_header(headers, "Host"))
        if parsed is None:
            return False
        name = parsed[0]
        local = is_local_addr
        if name not in ("localhost", "::1"):
            try:
                host_ip = ipaddress.ip_address(name)
            except ValueError:
                return False  # a DNS name: rebinding (evil.example -> 127.0.0.1)
            if host_ip.is_unspecified:
                return False  # 0.0.0.0 / :: is not a page origin (browsers block it too)
            if not local(name):
                return False
        peer = (getattr(request, "remote", None) or "").strip()
        if not peer:
            return False
        return bool(local(peer))
    except Exception:
        diag.warning("[Comcon] page check could not parse the request; refusing", exc_info=True)
        return False


def is_token_page(request: Any) -> bool:
    """is_token_request against the node's ComfyUI port (the port SSOT)."""
    from .utils import get_comfyui_port
    return is_token_request(request, get_comfyui_port())


def is_page(request: Any) -> bool:
    """is_page_request against the node's ComfyUI port (the port SSOT)."""
    from .utils import get_comfyui_port
    return is_page_request(request, get_comfyui_port())
