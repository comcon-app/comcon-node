# SPDX-License-Identifier: GPL-3.0-or-later
"""THE per-boot secret of the
supervisor IPC port (127.0.0.1:17188).

The port is fixed and reachable by any local process. A test run on a worker
reached the LIVE supervisor through it and stopped the user's ComfyUI twice
(on 2026-11-06 and 2026-11-07).
Now the supervisor that BINDS the port writes a fresh random token to
<data_dir>/comcon_ipc.token and acts on a command only when it
carries that token (POSIX 0600; Windows: the per-user %APPDATA% ACL). Every real sender (ComfyUI's node, a launcher take-over, the
fleet-sync planned stop) reads it from the SAME real data dir; a test reads its
own temp data dir, so its command is refused and logged.

STANDALONE: stdlib only (supervisor.py and ownership.py load it by file path).
"""
from __future__ import annotations

import hmac
import os
import secrets
import time

TOKEN_FILE = "comcon_ipc.token"


def token_path(data_dir: str) -> str:
    return os.path.join(data_dir, TOKEN_FILE)


def write_new(data_dir: str, sleep=time.sleep, replace=os.replace) -> str:
    """A fresh token, written atomically (tmp + replace). Called by the supervisor
    right after it binds the IPC port, never before: a supervisor that never binds
    (a boot-recover that yields) must not replace the live one's.
    POSIX: mode 0600. Windows: mode bits are no-ops; the protection is the per-user
    %APPDATA% ACL. Windows can refuse the replace for a moment (AV / indexer / a
    reader holding the file, the same hazard write_supervisor_json retries): retry,
    then write in place, so the supervisor is never left without a token (fable)."""
    token = secrets.token_hex(32)
    os.makedirs(data_dir, exist_ok=True)
    path = token_path(data_dir)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, token.encode("ascii"))
    finally:
        os.close(fd)
    try:
        for attempt in range(4):
            try:
                replace(tmp, path)
                break
            except PermissionError:
                if attempt == 3:
                    with open(path, "w", encoding="ascii") as fh:   # in place, last resort
                        fh.write(token)
                    break
                sleep(0.1 * (attempt + 1))
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass                                    # replaced (gone) or already removed
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return token


def read(data_dir: str) -> "str | None":
    """The token of the supervisor that holds the port, or None (no supervisor yet,
    or a data dir that is not this install's -- a test's temp dir)."""
    try:
        with open(token_path(data_dir), "r", encoding="ascii") as fh:
            return fh.read().strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def matches(expected: "str | None", given) -> bool:
    """Constant-time; a missing token on either side never matches."""
    if not expected or not isinstance(given, str) or not given:
        return False
    return hmac.compare_digest(expected.encode("ascii", "replace"), given.encode("ascii", "replace"))
