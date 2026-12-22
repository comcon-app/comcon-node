# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""Remove what comcon-node leaves outside its own folder.

    python uninstall.py               remove the login entry, turn the setting off,
                                      stop the Comcon helper, sign this machine out
    python uninstall.py --remove-data also move the Comcon data folder to the trash

Then delete the comcon-node folder from custom_nodes and restart ComfyUI. Run
it with ComfyUI stopped, from the node folder, with any Python 3.10+
(Windows portable: scripts\\uninstall.bat finds python_embeded).
"""
from __future__ import annotations

import json
import os
import re
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
# Importing core.config must not create a default comcon_config.json: the
# uninstaller would leave behind a file it made itself.
os.environ["COMCON_UNINSTALL"] = "1"

_PID_FILE = "comcon_supervisor.pid"
_SIGNED_OUT = "paste-your-token-here"   # what FORCE_LOGOUT writes (core.config PLACEHOLDER_TOKENS)


def _say(text: str) -> None:
    print("[Comcon] " + text)


def _runtime(name: str):
    """A stand-alone runtime/ module, by path (they never import the package)."""
    import importlib.util as _ilu
    spec = _ilu.spec_from_file_location("_comcon_uninstall_" + name,
                                        os.path.join(_HERE, "runtime", name + ".py"))
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _config_path(data_dir: str) -> str:
    return os.path.join(data_dir, "comcon_config.json")


def _read_config(data_dir: str) -> "dict | None":
    try:
        with open(_config_path(data_dir), encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        return None
    return cfg if isinstance(cfg, dict) else None


def _write_config(data_dir: str, **fields) -> bool:
    path = _config_path(data_dir)
    cfg = _read_config(data_dir)
    if cfg is None:
        return False
    cfg.update(fields)
    # the node's ONE writer: fsync'd, and the same-generation .bak follows (a stale .bak must
    # never bring the signed-out worker_token back)
    from core.config import write_config_at
    return write_config_at(path, cfg)


def _turn_off(data_dir: str) -> bool:
    """boot_autostart_enabled = false in comcon_config.json, so a later ComfyUI
    start with the node still present does not install the entry again."""
    return _write_config(data_dir, boot_autostart_enabled=False)


def _cmdline(pid: int) -> str:
    if sys.platform.startswith("linux"):
        with open("/proc/%d/cmdline" % pid, "rb") as fh:
            return fh.read().decode("utf-8", "replace")      # NUL-separated: exact args
    if os.name == "nt":
        # UTF-8 out, so a non-ASCII profile folder (any language) compares correctly.
        argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                "(Get-CimInstance Win32_Process -Filter 'ProcessId=%d').CommandLine" % pid]
    else:
        argv = ["ps", "-o", "command=", "-p", str(pid)]
    return _runtime("app_control")._run_hidden(argv, timeout=20.0).strip()


def _data_dir_arg(cl: str) -> "str | None":
    """The value after --data-dir: exact from NUL-separated args; else a quoted
    value, or the text up to the next ' --' flag / the end (a macOS data dir has a
    space; the supervisor's line ends with it, the viewer's has flags after it)."""
    if "\0" in cl:
        args = [a for a in cl.split("\0") if a]
        return args[args.index("--data-dir") + 1] if "--data-dir" in args[:-1] else None
    i = cl.find("--data-dir ")
    if i < 0:
        return None
    rest = cl[i + len("--data-dir "):].lstrip()
    if rest.startswith('"'):
        return rest[1:].split('"', 1)[0]
    return rest.split(" --", 1)[0].strip()


def _same_dir(a: "str | None", b: str) -> bool:
    return bool(a) and os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def stop_helper(data_dir: str, kill=None, cmdline=None, wait_s: float = 5.0) -> bool:
    """Stop the supervisor of THIS data dir, never by name: the pid in its pid
    file, only when the supervisor's own verdict proves it is that process
    (lock held / recorded start time matches) AND its command line runs
    supervisor.py for this data dir. ComfyUI is a separate process and keeps
    running. True when a helper was stopped."""
    sup = _runtime("supervisor")
    pid_path = os.path.join(data_dir, _PID_FILE)
    running, _why = sup.supervisor_running(pid_path)
    if not running:
        return False
    try:
        pid = sup._read_pid_file(pid_path)[0]
    except (OSError, ValueError, IndexError):
        return False
    if not pid or pid == os.getpid():
        return False
    try:
        cl = (cmdline or _cmdline)(pid)
    except Exception:
        return False
    if "supervisor.py" not in cl or not _same_dir(_data_dir_arg(cl), data_dir):
        return False
    import signal
    try:
        (kill or os.kill)(pid, signal.SIGTERM)   # Windows: TerminateProcess
    except OSError:
        return None
    deadline = time.time() + wait_s
    while time.time() < deadline and sup._pid_alive(pid):
        time.sleep(0.2)
    if sup._pid_alive(pid):
        return None                               # asked, still there: say nothing false
    _stop_viewer(data_dir, pid, kill, cmdline)
    return True


def _stop_viewer(data_dir: str, supervisor_pid: int, kill=None, cmdline=None) -> bool:
    """The read-only auto-start window of THAT supervisor (its lock names both pids),
    so it does not stay open for 10 minutes after the helper is gone. Same identity
    rule: the recorded pid, and a command line running boot_console.py --view for
    this data dir."""
    try:
        lk = _runtime("boot_console").read_lock(data_dir)
        vp = int(lk.get("viewer_pid") or 0)
        if not vp or int(lk.get("supervisor_pid") or 0) != supervisor_pid or vp == os.getpid():
            return False
        cl = (cmdline or _cmdline)(vp)
    except Exception:
        return False
    if "boot_console.py" not in cl or "--view" not in cl or not _same_dir(_data_dir_arg(cl), data_dir):
        return False
    import signal
    try:
        (kill or os.kill)(vp, signal.SIGTERM)
    except OSError:
        return False
    return True


def _node_version() -> str:
    try:
        with open(os.path.join(_HERE, "core", "state.py"), encoding="utf-8") as fh:
            m = re.search(r'^COMCON_VERSION = "([^"]+)"', fh.read(), re.M)
        return m.group(1) if m else "unknown"
    except OSError:
        return "unknown"


def _no_redirects():
    """An opener that never follows a redirect: the worker token / JWT go only to
    the server address in the config, never to wherever a 30x points."""
    import urllib.request

    class _Refuse(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    return urllib.request.build_opener(_Refuse).open


def _post(url: str, headers: dict, body: dict, opener=None) -> dict:
    import urllib.request
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers=dict(headers, **{
                                     "Content-Type": "application/json",
                                     "User-Agent": "ComconNode/%s" % _node_version()}))
    with (opener or _no_redirects())(req, timeout=15) as resp:
        out = json.loads(resp.read() or b"{}")
    if not isinstance(out, dict):
        raise ValueError("server reply is not an object")
    return out


def sign_out(data_dir: str, opener=None) -> str:
    """Sign this install's worker out on the server, then clear the local token.

    Uses the existing routes: mint a JWT with the worker token, then POST
    /api/workers/logout with the worker token ONLY. machine_id is left out on
    purpose: it is bound to the hardware, so every ComfyUI install on this box
    shares it, and the server resolves machine_id first -- it would detach
    another install's worker. Returns "signed_out", "already" or "offline"."""
    import urllib.error
    from core.config import is_placeholder_token, resolve_server_url
    cfg = _read_config(data_dir) or {}
    token = str(cfg.get("worker_token") or "").strip()
    if is_placeholder_token(token):
        return "already"
    base = resolve_server_url(cfg)
    outcome = "offline"
    if base:
        base = base.replace("wss://", "https://").replace("ws://", "http://")
        jwt = ""
        try:
            jwt = str(_post(base + "/api/worker/auth/mint-jwt", {"X-Worker-Token": token}, {},
                            opener).get("jwt") or "")
        except urllib.error.HTTPError as exc:
            # The server refuses the token (revoked / unknown): nothing to sign out.
            if exc.code in (401, 403, 404):
                outcome = "already"
        except (OSError, ValueError):
            pass
        if jwt:
            # The token is valid and owned, so ANY logout failure means the worker may
            # still be on the account: say "finish in the dashboard", never "already".
            try:
                _post(base + "/api/workers/logout", {"Authorization": "Bearer " + jwt},
                      {"worker_token": token}, opener)
                outcome = "signed_out"
            except (OSError, ValueError):
                pass
    _write_config(data_dir, worker_token=_SIGNED_OUT)
    return outcome


def _trash(path: str) -> bool:
    try:
        from send2trash import send2trash
    except ImportError:
        return False
    try:
        send2trash(path)
    except OSError as exc:            # e.g. a file still open on Windows
        sys.stderr.write("[Comcon] trash failed: %s\n" % exc)
        return False
    return True


def _step(fn, failed):
    try:
        return fn()
    except Exception as exc:
        sys.stderr.write("[Comcon] uninstall step failed: %s: %s\n" % (type(exc).__name__, exc))
        return failed


def main(argv: list) -> int:
    from core import boot_autostart
    from core.config import get_data_dir
    data_dir = get_data_dir()
    # Each step runs even when an earlier one fails, and prints its line only for
    # what really happened (a failure goes to stderr, never a false line).
    was = _step(boot_autostart.installed_anywhere, False)
    if _step(lambda: boot_autostart.uninstall(data_dir), False):
        _say("Removed the login entry that starts ComfyUI after a reboot." if was
             else "No login entry was installed.")
    if _step(lambda: _turn_off(data_dir), False):
        _say('Turned off "Start ComfyUI again after a reboot" for this machine.')
    helper = _step(lambda: stop_helper(data_dir), None)
    if helper is not None:
        _say("Stopped the Comcon helper process." if helper
             else "The Comcon helper process was not running.")
    out = _step(lambda: sign_out(data_dir), None)
    if out:
        _say({"signed_out": "Signed this machine out of Comcon and removed it from your workers.",
              "already": "This machine was already signed out of Comcon.",
              "offline": "Could not reach comcon.run, so this machine was signed out here only. "
                         "To finish, remove it in the dashboard (Settings > Workers)."}[out])
    if "--remove-data" in argv:
        if os.path.isdir(data_dir):
            if _trash(data_dir):
                _say("Moved %s to the trash." % data_dir)
            else:
                _say("Could not move %s to the trash. Delete it yourself if you want "
                     "it gone." % data_dir)
    else:
        _say("Your Comcon settings are kept in %s. To remove them too, run: "
             "python uninstall.py --remove-data" % data_dir)
    _say("Now delete the comcon-node folder from custom_nodes and restart ComfyUI.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
