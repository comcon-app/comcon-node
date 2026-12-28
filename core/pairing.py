# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""THE pairing secret of the Comcon panel (node 2.3.89, Comfy registry review of 2.3.88; 2.3.90 SIMPLE LINK).

2.3.90: the sign-in IS the pairing. A sign-in the Comcon server confirmed for THIS worker (its account owns the
worker, or claims a never-linked one; another account gets the server's 409) leaves a short single-use LINK cookie;
the panel's "Link and open dashboard" click turns it into the session (finish_link). The terminal code is only the
fallback for a NEVER-linked worker signed in from a browser that is not on this computer (code_required): it is
made after the confirmed sign-in and typed before the Link click, never at start.

Every PAGE and TOKEN_PAGE route (core/route_policy.py) answers only a browser that holds a pairing session; the
header and peer checks in front of it stay as CSRF protection, they are not the secret (a program on this machine,
or any client of a published container port, can send any header).

THE CODE
  * 8 characters from an alphabet without look-alikes, made with `secrets`, single use, valid CODE_TTL_S.
  * Written ONLY to the terminal ComfyUI was started from, through the ORIGINAL file descriptor, and to an owner-only
    file in the data dir. NEVER through print / logging: ComfyUI wraps sys.stdout / sys.stderr and serves the last 300
    lines WITHOUT a login at /internal/logs, /internal/logs/raw and the WS log stream, on the same port.
  * The console words are the catalog entry PAIRING_CODE (core/console_messages.py); without that entry only the
    file is written.
  * Wrong tries: one try per TRY_GAP_S (a faster one waits and does not count); WRONG_LIMIT wrong tries -> a new code
    (the old one stops), at most REISSUE_LIMIT new codes per start, then only a restart helps. The count is per
    ComfyUI, not per caller (every client of a container arrives from the same gateway), and only requests that
    passed the PAGE checks reach it (the PAIR route policy), so a web page on another site never counts.

THE SESSION
  * 32 random bytes in an HttpOnly, SameSite=Strict cookie on /comcon/, named with ComfyUI's port (cookies are not
    port-isolated: another local server on another port gets it, but it is useless there).
  * The node keeps only sha256(token) with the port, in an owner-only file, so a paired browser stays paired across
    restarts until Sign out (unpair deletes it here); at most MAX_SESSIONS (the least recently used dropped).
STANDALONE of the turn: stdlib only.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
import time
from typing import Any, Optional

from .state import diag

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no I, O, 0, 1
CODE_LEN = 8
CODE_TTL_S = 600.0
TRY_GAP_S = 1.0
WRONG_LIMIT = 5
REISSUE_LIMIT = 3
SESSION_TOUCH_S = 3600.0
MAX_SESSIONS = 20
COOKIE_PATH = "/comcon/"
COOKIE_MAX_AGE_S = 400 * 86400        # a session lasts until Sign out (400 days = the browsers' cookie cap)
LINK_TTL_S = 600.0
CODE_FILE = "comcon-pairing-code.txt"
SESSIONS_FILE = "comcon_pair_sessions.json"
CONSOLE_MSG_ID = "PAIRING_CODE"

_lock = threading.Lock()
_code: Optional[str] = None
_code_expires = 0.0
_wrong = 0
_reissues = 0
_locked = False
_last_wrong_at = -1e18
_sessions: Optional[dict] = None   # sha256 hex -> {"port": int, "last": float}
_issued = False
_links: dict = {}                  # sha256(link token) -> expiry; memory only, single use


def _now() -> float:
    return time.time()


def _port() -> int:
    from .utils import get_comfyui_port
    return int(get_comfyui_port())


def _data_dir() -> str:
    from . import config
    return config.get_data_dir()


def cookie_name(port: Optional[int] = None) -> str:
    return "comcon_pair_%d" % (_port() if port is None else int(port))


def link_cookie_name(port: Optional[int] = None) -> str:
    return "comcon_link_%d" % (_port() if port is None else int(port))


def _pretty(code: str) -> str:
    return "%s-%s" % (code[:4], code[4:])


def _normalise(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = "".join(ch for ch in value.upper() if ch not in " -\t")
    return text if len(text) == CODE_LEN else None


# --- writing the code (never through ComfyUI's log) ---------------------------------------------------------------
def _line(pretty: str) -> Optional[str]:
    """The approved console words (V-261 catalog), or None while they are not approved."""
    try:
        from . import console_messages as cm
        if CONSOLE_MSG_ID not in cm.CATALOG:
            return None
        return cm.render(CONSOLE_MSG_ID, code=pretty)
    except Exception:
        diag.exception("[Comcon] pairing console line could not be rendered")
        return None


def _raw_write(data: bytes) -> None:
    """The ORIGINAL stdout file descriptor: ComfyUI's log wrapper sits on sys.stdout, never on sys.__stdout__."""
    stream = sys.__stdout__
    if stream is None:
        return
    os.write(stream.fileno(), data)


def _write_private(path: str, text: str) -> None:
    tmp = "%s.%d.tmp" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _emit(code: str) -> None:
    pretty = _pretty(code)
    try:
        os.makedirs(_data_dir(), exist_ok=True)
        _write_private(os.path.join(_data_dir(), CODE_FILE), pretty + "\n")
    except OSError:
        diag.exception("[Comcon] the pairing code file could not be written")
    line = _line(pretty)
    if line:
        try:
            _raw_write((line + "\n").encode("utf-8"))
        except (OSError, ValueError):
            diag.warning("[Comcon] the pairing code could not be written to the terminal (no terminal?)")
    # never the code itself in a log record
    diag.info("[Comcon] a new pairing code was issued (terminal and %s)", CODE_FILE)


def _drop_code_file() -> None:
    try:
        os.remove(os.path.join(_data_dir(), CODE_FILE))
    except FileNotFoundError:
        pass
    except OSError:
        diag.warning("[Comcon] the used pairing code file could not be removed", exc_info=True)


def _new_code_locked() -> str:
    global _code, _code_expires, _wrong, _issued
    _issued = True
    _code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))
    _code_expires = _now() + CODE_TTL_S
    _wrong = 0
    _emit(_code)
    return _code


def new_code() -> str:
    """A fresh code (2.3.90: only through start_link(needs_code=True), and the tests)."""
    with _lock:
        return _new_code_locked()


def _renew_locked() -> bool:
    """A replacement code after too many wrong tries or an expired one; False when the per-start cap is used up."""
    global _reissues, _locked, _code
    if _reissues >= REISSUE_LIMIT:
        _locked, _code = True, None
        _drop_code_file()
        return False
    _reissues += 1
    _new_code_locked()
    return True


# --- pairing ------------------------------------------------------------------------------------------------------
def try_pair(value: Any) -> "tuple[Optional[str], str]":
    """(session token, "ok") or (None, why): why in wrong / wait / expired / renewed / locked / no_code."""
    global _code, _wrong, _last_wrong_at
    with _lock:
        now = _now()
        if _locked:
            return None, "locked"
        if now - _last_wrong_at < TRY_GAP_S:
            return None, "wait"
        if _code is None:
            return None, "no_code"
        if now > _code_expires:
            return (None, "expired") if _renew_locked() else (None, "locked")
        given = _normalise(value)
        if given is None or not hmac.compare_digest(given.encode("ascii", "replace"), _code.encode("ascii")):
            _wrong += 1
            _last_wrong_at = now
            if _wrong >= WRONG_LIMIT:
                return (None, "renewed") if _renew_locked() else (None, "locked")
            return None, "wrong"
        _code = None                       # single use
        _drop_code_file()
        token = _issue_session_locked(now)
    diag.info("[Comcon] a browser was paired")
    return token, "ok"


def _issue_session_locked(now: float) -> str:
    token = secrets.token_urlsafe(32)
    sessions = _load_locked()
    sessions[_hash(token)] = {"port": _port(), "last": now}
    while len(sessions) > MAX_SESSIONS:
        sessions.pop(min(sessions, key=lambda k: sessions[k].get("last", 0)))
    _save_locked()
    return token


# --- 2.3.90: the sign-in is the pairing ---------------------------------------------------------------------------
def code_required(request: Any, cfg: dict) -> bool:
    """True only for a NEVER-linked worker (no worker_id yet) signed in from a browser that is not on this computer
    and holds no session: whoever on the LAN got there first could otherwise link it to their own account. Read
    BEFORE the sign-in registers the worker; the code then sits between the confirmed sign-in and the Link click
    ("step 2.5"). Never raises (asks for the code on error)."""
    try:
        if has_session(request) or cfg.get("worker_id"):
            return False
        from .local_origin import is_loopback_peer
        return not is_loopback_peer(request)
    except Exception:
        diag.warning("[Comcon] first-link check failed; asking for the code", exc_info=True)
        return True


def start_link(resp: Any, needs_code: bool = False, relink: bool = False) -> None:
    """Only after a sign-in the Comcon server CONFIRMED for this worker: a single-use link cookie (LINK_TTL_S).
    needs_code: the Link click works only once this browser also paired with the terminal code (made now)."""
    token = secrets.token_urlsafe(32)
    with _lock:
        now = _now()
        for k in [k for k, rec in _links.items() if rec[0] < now]:
            _links.pop(k, None)
        _links[_hash(token)] = (now + LINK_TTL_S, bool(needs_code), bool(relink))
        if needs_code and not _locked and (_code is None or now > _code_expires):
            _new_code_locked()
    resp.set_cookie(link_cookie_name(), token, path=COOKIE_PATH, httponly=True, samesite="Strict",
                    max_age=int(LINK_TTL_S))


def _link_of(request: Any) -> Optional[str]:
    cookies = getattr(request, "cookies", None) or {}
    value = cookies.get(link_cookie_name())
    return value if isinstance(value, str) and 20 <= len(value) <= 200 else None


def has_link(request: Any) -> bool:
    return _link_rec(request) is not None


def _link_rec(request: Any) -> "Optional[tuple]":
    token = _link_of(request)
    if token is None:
        return None
    with _lock:
        rec = _links.get(_hash(token))
        return rec if rec is not None and rec[0] >= _now() else None


def link_is_relink(request: Any) -> bool:
    """The waiting link is for a machine that was linked before this sign-in (the panel says it is linked)."""
    rec = _link_rec(request)
    return bool(rec is not None and rec[2])


def link_needs_code(request: Any) -> bool:
    """A confirmed sign-in waits, but this browser must type the terminal code before the Link click."""
    rec = _link_rec(request)
    return bool(rec is not None and rec[1] and not has_session(request))


def finish_link(request: Any) -> Optional[str]:
    """The "Link and open dashboard" click: consumes the link cookie, returns the new session token (or None)."""
    token = _link_of(request)
    if token is None or link_needs_code(request):
        return None
    with _lock:
        now = _now()
        rec = _links.pop(_hash(token), None)
        if rec is None or rec[0] < now:
            return None
        session = _issue_session_locked(now)
    diag.info("[Comcon] a browser was linked")
    return session


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "surrogateescape")).hexdigest()


def _sessions_path() -> str:
    return os.path.join(_data_dir(), SESSIONS_FILE)


def _load_locked() -> dict:
    global _sessions
    if _sessions is None:
        try:
            with open(_sessions_path(), "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            _sessions = {k: v for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}
        except FileNotFoundError:
            _sessions = {}
        except (OSError, ValueError):
            diag.exception("[Comcon] pairing sessions unreadable; every browser must pair again")
            _sessions = {}
    return _sessions


def _save_locked() -> None:
    try:
        os.makedirs(_data_dir(), exist_ok=True)
        _write_private(_sessions_path(), json.dumps(_sessions or {}))
    except OSError:
        diag.exception("[Comcon] pairing sessions could not be saved")


def _token_of(request: Any) -> Optional[str]:
    cookies = getattr(request, "cookies", None) or {}
    value = cookies.get(cookie_name())
    return value if isinstance(value, str) and 20 <= len(value) <= 200 else None


def has_session(request: Any) -> bool:
    """THE check: this browser holds a live session made for THIS ComfyUI's port. Never raises."""
    try:
        token = _token_of(request)
        if token is None:
            return False
        key = _hash(token)
        with _lock:
            sessions = _load_locked()
            rec = next((v for k, v in sessions.items() if hmac.compare_digest(k, key)), None)
            if rec is None or int(rec.get("port", -1)) != _port():
                return False
            now = _now()
            if now - float(rec.get("last", 0)) > SESSION_TOUCH_S:
                rec["last"] = now
                _save_locked()
        return True
    except Exception:
        diag.warning("[Comcon] pairing check failed; refusing", exc_info=True)
        return False


def clear_sessions() -> None:
    """Every browser signs in again: a confirmed sign-in for ANOTHER account, or a full logout of the worker."""
    global _sessions
    with _lock:
        _sessions = {}
        _links.clear()
        _save_locked()


def unpair(request: Any) -> None:
    """Sign out: this browser's session AND a link still waiting for its click (2.3.90: not linked = signed out)."""
    link = _link_of(request)
    if link is not None:
        with _lock:
            _links.pop(_hash(link), None)
    token = _token_of(request)
    if token is None:
        return
    with _lock:
        if _load_locked().pop(_hash(token), None) is not None:
            _save_locked()


def set_cookie(resp: Any, token: str) -> None:
    resp.set_cookie(cookie_name(), token, path=COOKIE_PATH, httponly=True, samesite="Strict",
                    max_age=COOKIE_MAX_AGE_S)


def public_state(request: Any = None, linked: bool = False, connected: bool = False,
                 relogin: bool = False, accepted: bool = False, detail: str = "", email: str = "") -> dict:
    """All a page without a session may learn: whether this worker is linked and connected to comcon.run, whether the
    server answered it and why not (``detail``, a fixed code word), whether it asks for a new sign-in, and this
    browser's OWN step -- paired, a confirmed sign-in waiting for its Link click, the code asked for. Issues nothing.
    The e-mail goes only to the browser that just signed in (it holds the link cookie and needs no code)."""
    state = {"linked": bool(linked), "connected": bool(connected), "paired": False, "link": False, "code": False,
             "relink": False, "relogin": bool(relogin), "accepted": bool(accepted), "detail": str(detail or "")}
    if request is None:
        return state
    state.update(paired=has_session(request), link=has_link(request), code=link_needs_code(request),
                 relink=link_is_relink(request))
    if email and state["link"] and not state["code"]:
        state["email"] = email
    return state


# --- tests --------------------------------------------------------------------------------------------------------
def current_code_for_tests() -> Optional[str]:
    with _lock:
        if not _issued:
            _new_code_locked()
        return _code


def _forget_memory_for_tests() -> None:
    global _sessions
    with _lock:
        _sessions = None


def _reset_for_tests() -> None:
    global _code, _code_expires, _wrong, _reissues, _locked, _last_wrong_at, _sessions, _issued
    with _lock:
        _links.clear()
        _code, _code_expires, _wrong, _reissues, _locked, _last_wrong_at, _sessions = None, 0.0, 0, 0, False, -1e18, None
        _issued = False
