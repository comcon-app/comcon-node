# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""
One thread at a time on the control socket's TLS object.

websocket-client reads the socket on one thread while other threads send on it, and its
send lock does not cover the reader. OpenSSL does not allow that: on Windows a large
upload arriving while video reads were going out broke the connection. The wrapper makes each TLS call without blocking, under one
lock, and waits for the network outside the lock, so neither side holds up the other.
"""

import selectors
import socket
import ssl
import threading
import time

# A wait is cut into slices so that a socket another thread closed is noticed.
_WAIT_SLICE_S = 0.5


class LockedTLSSocket:
    """An ``ssl.SSLSocket`` as websocket-client uses it, safe for a reader and writers."""

    def __init__(self, sock):
        self._sock = sock
        self._timeout = sock.gettimeout()
        self._lock = threading.Lock()
        # Set by shutdown and close: a sender waiting for room ends at once and writes nothing more, without
        # relying on the system to fail its next send.
        self._ended = False
        sock.settimeout(0)

    def __getattr__(self, name):
        return getattr(self._sock, name)

    def gettimeout(self):
        return self._timeout

    def settimeout(self, timeout):
        self._timeout = timeout

    def pending(self):
        with self._lock:
            return self._sock.pending()

    def recv(self, bufsize):
        return self._call(lambda: self._sock.recv(bufsize), selectors.EVENT_READ)

    def send(self, data):
        def write():
            if self._ended:
                raise ConnectionAbortedError("the connection was closed")
            return self._sock.send(data)

        try:
            return self._call(write, selectors.EVENT_WRITE)
        except OSError:
            # Half a frame may be on the wire. End it here, while the library still holds its frame lock:
            # the next writer (a sender in line, the reader's pong) would land inside it.
            self._ended = True
            raise

    def shutdown(self, how):
        with self._lock:
            self._ended = True
            self._sock.shutdown(how)

    def close(self):
        with self._lock:
            self._ended = True
            self._sock.close()

    def _call(self, operation, blocked_on):
        deadline = None if self._timeout is None else time.monotonic() + self._timeout
        while True:
            with self._lock:
                try:
                    return operation()
                except ssl.SSLWantReadError:
                    wanted = selectors.EVENT_READ
                except ssl.SSLWantWriteError:
                    wanted = selectors.EVENT_WRITE
                except BlockingIOError:
                    wanted = blocked_on
            wait = _WAIT_SLICE_S
            if deadline is not None:
                wait = min(wait, deadline - time.monotonic())
                if wait <= 0:
                    raise socket.timeout("timed out")
            self._wait(wanted, wait)

    def _wait(self, event, seconds):
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self._sock, event)
                selector.select(seconds)
        except (OSError, ValueError, KeyError):
            pass  # closed meanwhile: the next call on it says so


def protect(ws):
    """Wrap a connected ``WebSocketApp``'s TLS socket. Call it first in ``on_open``: the
    library hands that socket to its reader only after ``on_open`` returns."""
    core = getattr(ws, "sock", None)
    raw = getattr(core, "sock", None)
    if isinstance(raw, ssl.SSLSocket):
        core.sock = LockedTLSSocket(raw)
