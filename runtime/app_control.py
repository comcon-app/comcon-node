# SPDX-License-Identifier: GPL-3.0-or-later
"""Windows Application Control (Smart App Control) block detection + boot net-wait.

STDLIB ONLY: supervisor.py
loads this file with _load_sibling (it cannot import the comcon_node package),
and the node imports it as `comcon_node.app_control`. ONE parser for both sides.

Why: Smart App Control in enforce mode can refuse torch's DLLs (`OSError:
[WinError 4551] An Application Control policy has blocked this file`) at boot
when its cached reputation verdict has expired and the cloud re-check cannot be
made because the network is not up yet; a later retry loads fine. Custom nodes
hit it too ("Bad Image" 0xc0e90002 dialog). Without detection the worker would
show offline with no reason.

What this module does, and nothing more:
  * find_blocks(text, scope): read captured output, return the blocked files.
  * read_sac_state(): read-only registry probe of the SAC policy state.
  * the fatal-block record file the supervisor writes and the node consumes.
  * wait_for_network(): bounded wait for outbound reachability (boot only).
Nothing here sends anything anywhere; the node reports through WORKER_HELLO.
"""
from __future__ import annotations

import json
import os
import re
import socket
import time

KIND = "windows_app_control_block"
SCOPE_COMFYUI = "comfyui"          # fatal: ComfyUI itself could not start
SCOPE_CUSTOM_NODE = "custom_node"  # non-fatal: one custom node did not load
RECORD_FILE = "comcon_app_control.json"
MAX_BLOCKS = 10
SCAN_TAIL_BYTES = 64 * 1024

# The three known signatures. Case-insensitive; matched per line.
_MARKER_RE = re.compile(
    r"WinError 4551|An Application Control policy has blocked this file|0xc0e90002",
    re.IGNORECASE,
)
# A Windows (or POSIX, for tests) path to a loadable binary, optionally quoted.
_PATH_RE = re.compile(
    r"""(?P<path>(?:[A-Za-z]:[\\/]|\\\\|/)[^"'<>|\r\n]*?\.(?:dll|pyd|exe|so))(?=["'\s:,)]|$)""",
    re.IGNORECASE,
)
_BARE_RE = re.compile(r"""(?P<path>[\w.\-]+\.(?:dll|pyd))\b""", re.IGNORECASE)


def _utc_iso(now: "float | None" = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if now is None else now))


def _path_in(line: str) -> "str | None":
    m = _PATH_RE.search(line)
    if m:
        return m.group("path").strip()
    m = _BARE_RE.search(line)
    return m.group("path") if m else None


def _basename(path: str) -> str:
    return re.split(r"[\\/]", path)[-1] or path


def find_blocks(text: str, scope: str, now: "float | None" = None) -> list:
    """Every Application Control block in `text`, one entry per blocked file.

    The file is taken from the matching line, else from the nearest neighbouring
    line (torch prints `Error loading "...shm.dll"` on the same line; a traceback
    may put it one line away). A match with no recoverable file still counts
    (file "unknown") -- the block is the fact, the name is a detail."""
    if not text or not _MARKER_RE.search(text):
        return []
    lines = text.splitlines()
    seen: dict = {}
    order: list = []
    for i, line in enumerate(lines):
        if not _MARKER_RE.search(line):
            continue
        path = _path_in(line)
        if path is None:
            for j in (i - 1, i + 1, i - 2, i + 2):
                if 0 <= j < len(lines):
                    path = _path_in(lines[j])
                    if path:
                        break
        name = _basename(path) if path else "unknown"
        key = name.lower()
        if key in seen:
            continue
        seen[key] = {"kind": KIND, "scope": scope, "file": name,
                     "path": path or "", "first_seen": _utc_iso(now)}
        order.append(key)
        if len(order) >= MAX_BLOCKS:
            break
    return [seen[k] for k in order]


def read_tail(path: str, start_offset: int = 0, max_bytes: int = SCAN_TAIL_BYTES) -> str:
    """The last max_bytes of `path` written at/after start_offset. '' on error."""
    try:
        size = os.path.getsize(path)
        start = int(start_offset or 0)
        if start > size:  # rotated since the offset was taken
            start = 0
        start = max(start, size - max_bytes, 0)
        with open(path, "rb") as fh:
            fh.seek(start)
            return fh.read().decode("utf-8", "replace")
    except (OSError, ValueError, TypeError):
        return ""


# ---------------------------------------------------------------------------
# SAC state (read-only)
# ---------------------------------------------------------------------------

SAC_KEY = r"SYSTEM\CurrentControlSet\Control\CI\Policy"
SAC_VALUE = "VerifiedAndReputablePolicyState"
_SAC_STATES = {0: "off", 1: "on", 2: "evaluation"}


def _winreg_reader(key: str, value: str):
    import winreg  # Windows only; ImportError elsewhere -> None upstream
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as h:
        return winreg.QueryValueEx(h, value)[0]


def read_sac_state(reader=None, os_name: "str | None" = None) -> "str | None":
    """"on" (1 = enforce), "off" (0), "evaluation" (2), or None when unknown /
    not Windows. Read-only; never raises."""
    if (os_name or os.name) != "nt":
        return None
    try:
        raw = (reader or _winreg_reader)(SAC_KEY, SAC_VALUE)
        return _SAC_STATES.get(int(raw))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Fatal-block record: supervisor writes, node consumes (per launch)
# ---------------------------------------------------------------------------

def record_path(data_dir: str) -> str:
    return os.path.join(data_dir, RECORD_FILE)


def write_fatal_blocks(data_dir: str, blocks: list) -> bool:
    """Merge `blocks` into the record, keeping each file's FIRST first_seen."""
    if not blocks:
        return False
    path = record_path(data_dir)
    by_key: dict = {}
    for b in read_record(data_dir) + list(blocks):
        by_key.setdefault(str(b.get("file", "")).lower(), b)
    merged = list(by_key.values())[:MAX_BLOCKS]
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "blocks": merged}, fh)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def read_record(data_dir: str) -> list:
    try:
        with open(record_path(data_dir), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        blocks = data.get("blocks") if isinstance(data, dict) else None
        return [b for b in blocks if isinstance(b, dict)] if isinstance(blocks, list) else []
    except (OSError, ValueError):
        return []


def consume_record(data_dir: str) -> list:
    """Read and delete the record: a fatal block belongs to the launches that
    failed BEFORE this one, so it is reported for this launch only."""
    blocks = read_record(data_dir)
    try:
        os.unlink(record_path(data_dir))
    except OSError:
        pass
    return blocks


# ---------------------------------------------------------------------------
# Boot net-wait
# ---------------------------------------------------------------------------

BOOT_NET_WAIT_MAX_S = 90.0
BOOT_NET_POLL_S = 3.0
BOOT_NET_WAIT_ENV = "COMCON_BOOT_NET_WAIT_S"   # override (0 = skip); tests set 0
DEFAULT_SERVER_URL = "https://comcon.run"
# The Defender cloud endpoint SAC's reputation re-check needs.
MICROSOFT_PROBE = ("wdcp.microsoft.com", 443)


def boot_net_wait_budget() -> float:
    raw = os.environ.get(BOOT_NET_WAIT_ENV)
    if raw is None or raw == "":
        return BOOT_NET_WAIT_MAX_S
    try:
        return max(0.0, min(float(raw), BOOT_NET_WAIT_MAX_S))
    except ValueError:
        return BOOT_NET_WAIT_MAX_S


def server_target(data_dir: str) -> tuple:
    """(host, port) of the Comcon server the node uses (comcon_config.json
    server_url), defaulting to comcon.run:443."""
    url = DEFAULT_SERVER_URL
    try:
        with open(os.path.join(data_dir, "comcon_config.json"), "r", encoding="utf-8") as fh:
            url = str(json.load(fh).get("server_url") or url)
    except (OSError, ValueError, AttributeError):
        pass
    from urllib.parse import urlsplit
    try:
        u = urlsplit(url if "://" in url else "https://" + url)
        host = u.hostname or "comcon.run"
        port = u.port or (80 if u.scheme == "http" else 443)
    except ValueError:
        host, port = "comcon.run", 443
    return host, port


def _resolve_bounded(host: str, port: int, timeout: float) -> list:
    """getaddrinfo with a HARD time bound. socket's timeout does not cover name
    resolution, and a boot-time resolver with no network can block far longer
    than our budget; resolve on a daemon thread and give up after `timeout`
    (a stuck lookup thread is abandoned, it never holds the supervisor)."""
    import threading
    box: dict = {}

    def _run():
        try:
            box["addrs"] = socket.getaddrinfo(host, int(port), 0, socket.SOCK_STREAM)
        except (OSError, ValueError) as exc:
            box["err"] = exc

    t = threading.Thread(target=_run, name="comcon-netwait-dns", daemon=True)
    t.start()
    t.join(timeout)
    return box.get("addrs") or []


def tcp_reachable(host: str, port: int, timeout: float = 3.0) -> bool:
    """One bounded TCP connect (no bytes sent): DNS <= timeout, then at most two
    addresses <= timeout each."""
    for family, stype, proto, _cn, addr in _resolve_bounded(host, port, timeout)[:2]:
        try:
            with socket.socket(family, stype, proto) as s:
                s.settimeout(timeout)
                s.connect(addr)
                return True
        except (OSError, ValueError):
            continue
    return False


def wait_for_network(targets: list, max_wait_s: float = BOOT_NET_WAIT_MAX_S,
                     poll_s: float = BOOT_NET_POLL_S, probe=None, sleep=None,
                     clock=None) -> tuple:
    """Poll until ANY target answers a TCP connect, at most max_wait_s.
    Returns (reachable, waited_s, target_or_None). Never raises."""
    probe = probe or tcp_reachable
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    t0 = clock()
    first_round = True
    while True:
        for host, port in targets:
            try:
                ok = bool(probe(host, port))
            except Exception:  # an injected probe failing = this target unreachable
                ok = False
            if ok:
                return True, clock() - t0, (host, port)
            if not first_round and clock() - t0 >= max_wait_s:
                break  # budget spent mid-round: do not start another probe
        first_round = False  # every target gets at least one probe
        waited = clock() - t0
        if waited >= max_wait_s:
            return False, waited, None
        sleep(min(poll_s, max(0.0, max_wait_s - waited)))


# ---------------------------------------------------------------------------
# No modal "Bad Image" dialog in a ComfyUI we start
# ---------------------------------------------------------------------------
# When SAC refuses a DLL, Windows shows the kernel's hard-error dialog
# ("python.exe - Bad Image") and LoadLibrary does not return until someone
# clicks it, so ComfyUI's main thread would hang with the worker "offline".
# With these error mode bits LoadLibrary fails at once instead (Python: ImportError/OSError
# [WinError 4551]), ComfyUI skips the module as it does any failed import, and
# the custom-node scanner above reports it. The error mode is inherited by every
# process we start (unless CREATE_DEFAULT_ERROR_MODE is passed; we never pass
# it), so setting it in the supervisor before Popen covers the ComfyUI child and
# its own children; the node sets it in the ComfyUI process too, which covers a
# ComfyUI-Manager restart (os.execv) and custom nodes imported after us.
SEM_FAILCRITICALERRORS = 0x0001
SEM_NOGPFAULTERRORBOX = 0x0002
SEM_NOOPENFILEERRORBOX = 0x8000
HARD_ERROR_MODE = SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX
CREATE_DEFAULT_ERROR_MODE = 0x04000000  # a creation flag that would DROP the inheritance


def suppress_hard_error_dialogs(kernel32=None, os_name: "str | None" = None) -> "int | None":
    """OR HARD_ERROR_MODE into this process's error mode (Windows only).

    Returns the mode now in effect, or None (not Windows / the call failed).
    SetErrorMode returns the PREVIOUS mode, so it is called twice to keep any
    bit already set. Never raises."""
    if (os_name or os.name) != "nt":
        return None
    try:
        if kernel32 is None:
            import ctypes
            kernel32 = ctypes.windll.kernel32
        prev = int(kernel32.SetErrorMode(HARD_ERROR_MODE))
        mode = prev | HARD_ERROR_MODE
        kernel32.SetErrorMode(mode)
        return mode
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Display paths (ONE implementation; app_control_report re-exports it)
# ---------------------------------------------------------------------------
# CodeIntegrity events name the file by its NT device path
# (\Device\HarddiskVolume3\Users\...); a root is a drive path (C:\Users\...).
_DEVICE_RE = re.compile(r"^\\Device\\HarddiskVolume\d+(?=\\)", re.IGNORECASE)


def install_roots(cwd: str, python_exe: str) -> list:
    """The ComfyUI install (cwd) and the Python environment's parent
    (Easy-Install keeps python_embeded next to ComfyUI)."""
    roots = []
    env_parent = ""
    if python_exe:
        exe = python_exe if re.match(r"^(?:[A-Za-z]:[\\/]|[\\/])", python_exe) else os.path.abspath(python_exe)
        # two components up, on either separator (the supervisor may read a
        # Windows path recorded by the node)
        env_parent = re.sub(r"[\\/][^\\/]*[\\/][^\\/]*$", "", exe)
    for r in (cwd, env_parent):
        if r and r not in roots:
            roots.append(r)
    return roots


def display_path(path: str, roots: list) -> str:
    """`path` relative to one of `roots`, or "" when it lies outside them (then
    only the file name is reported: nothing about the user's disk layout)."""
    if not path:
        return ""
    p = path.replace("\\", "/")
    dev = _DEVICE_RE.match(path)
    for root in roots or []:
        r = root.replace("\\", "/").rstrip("/") + "/"
        if dev and len(r) > 2 and r[1] == ":":
            r = r[2:]  # C:/Users/... -> /Users/... to meet the device tail
            tail = p[dev.end():]
            if len(r) > 1 and tail.lower().startswith(r.lower()):
                return tail[len(r):].replace("/", "\\")
            continue
        if len(r) > 1 and p.lower().startswith(r.lower()):
            return path[len(r):]
    return ""


# ---------------------------------------------------------------------------
# Evidence for a ComfyUI that is alive but never serves
# ---------------------------------------------------------------------------
# Read-only, Windows only, best-effort, never raises. Used by the supervisor's
# not-serving watchdog; the output is ordinary block dicts for
# write_fatal_blocks, so the SAME record the node reports in WORKER_HELLO.
CI_LOG = "Microsoft-Windows-CodeIntegrity/Operational"
CI_EVENT_IDS = (3077, 3118)
CI_MAX_EVENTS = 10
_CI_LOAD_RE = re.compile(r"attempted to load (?P<path>.+?\.(?:dll|pyd|exe|so)) that did not",
                         re.IGNORECASE)
_CI_FILE_RE = re.compile(r"^\s*File\s*Name:\s*(?P<path>\S.*?\.(?:dll|pyd|exe|so))\s*$",
                         re.IGNORECASE | re.MULTILINE)
_CI_PROC_RE = re.compile(r"a process \((?P<proc>[^)]+)\) attempted to load", re.IGNORECASE)
# /f:xml carries the event data under NON-localised field names, so it parses on
# any Windows display language (the /f:text description is localised; the text
# regexes above remain only as a fallback for an English text rendering).
_CI_XML_EVENT_RE = re.compile(r"<Event[\s>].*?</Event>", re.IGNORECASE | re.DOTALL)
_CI_XML_DATA_RE = re.compile(
    r"""<Data\s+Name\s*=\s*['"](?P<name>[^'"]+)['"]\s*>(?P<value>[^<]*)</Data>""", re.IGNORECASE)
BAD_IMAGE_TITLE_SUFFIX = "- Bad Image"
# The hard-error dialog's title is localised ("<exe> - Bad Image" in English);
# its body carries the NTSTATUS, which is not. 0xc0e90002 = the code-integrity
# refusal SAC raises, 0xc000012f = STATUS_INVALID_IMAGE_NOT_MZ / bad image.
BAD_IMAGE_STATUS_CODES = ("0xc0e90002", "0xc000012f")
_EXE_TITLE_RE = re.compile(r"\.exe\s+-\s+\S", re.IGNORECASE)


def _ci_query_argv(since_s: float) -> list:
    ms = max(1000, int(since_s * 1000))
    ids = " or ".join("EventID=%d" % i for i in CI_EVENT_IDS)
    return ["wevtutil", "qe", CI_LOG,
            "/q:*[System[(%s) and TimeCreated[timediff(@SystemTime) <= %d]]]" % (ids, ms),
            "/f:xml", "/rd:true", "/c:%d" % CI_MAX_EVENTS]


def _ci_events(text: str) -> list:
    """[(file_path, process_path_or_"")] from wevtutil output: XML first (any
    locale), else the English text rendering."""
    import html as _html
    out = []
    for ev in _CI_XML_EVENT_RE.findall(text or ""):
        data = {m.group("name").strip().lower(): _html.unescape(m.group("value")).strip()
                for m in _CI_XML_DATA_RE.finditer(ev)}
        f = data.get("file name") or data.get("filename") or ""
        if f:
            out.append((f, data.get("process name") or data.get("processname") or ""))
    if out:
        return out
    procs = [m.group("proc").strip() for m in _CI_PROC_RE.finditer(text or "")]
    for i, m in enumerate(_CI_LOAD_RE.finditer(text or "")):
        out.append((m.group("path").strip(), procs[i] if i < len(procs) else ""))
    for m in _CI_FILE_RE.finditer(text or ""):
        out.append((m.group("path").strip(), ""))
    return out


def _concerns_install(path: str, proc: str, roots: list) -> bool:
    """A CodeIntegrity refusal is ComfyUI's only when the refused file, or the
    process that tried to load it, lies inside the ComfyUI install / its Python
    environment. Anything else is some other program on the PC."""
    return bool(display_path(path, roots) or (proc and display_path(proc, roots)))


def _run_hidden(argv: list, timeout: float = 10.0) -> str:
    import subprocess
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW: no console flash
    out = subprocess.run(argv, capture_output=True, timeout=timeout, check=False, **kw)
    return (out.stdout or b"").decode("utf-8", "replace")


def codeintegrity_blocked_paths(since_s: float, run=None, os_name: "str | None" = None,
                                roots: "list | None" = None) -> list:
    """Files CodeIntegrity refused in the last `since_s` seconds (events 3077 /
    3118), newest first, de-duplicated. With `roots`, only refusals that
    concern that install (_concerns_install). [] off Windows or on any failure."""
    if (os_name or os.name) != "nt":
        return []
    try:
        text = (run or _run_hidden)(_ci_query_argv(since_s))
    except Exception:
        return []
    out, seen = [], set()
    for p, proc in _ci_events(text or ""):
        if roots is not None and not _concerns_install(p, proc, roots):
            continue
        if p.lower() not in seen:
            seen.add(p.lower())
            out.append(p)
    return out[:CI_MAX_EVENTS]


def bad_image_dialog_texts(user32=None, os_name: "str | None" = None) -> list:
    """The text of every visible top-level "<exe> - Bad Image" window (title
    plus its child controls, which carry the file path and the 0xc0e90002
    status). [] off Windows or on any failure. Read-only: it never clicks."""
    if (os_name or os.name) != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes
        if user32 is None:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
        proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _text(h) -> str:
            n = int(user32.GetWindowTextLengthW(h))
            if n <= 0:
                return ""
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(h, buf, n + 1)
            return buf.value

        found = []

        def _top(h, _lp):
            try:
                if user32.IsWindowVisible(h):
                    title = _text(h)
                    english = title.rstrip().endswith(BAD_IMAGE_TITLE_SUFFIX)
                    # any other display language: an "<exe> - <title>" window
                    # whose body carries a bad-image NTSTATUS
                    if english or _EXE_TITLE_RE.search(title):
                        parts = [title]

                        def _child(c, _lp2):
                            t = _text(c)
                            if t:
                                parts.append(t)
                            return True
                        user32.EnumChildWindows(h, proto(_child), 0)
                        body = "\n".join(parts)
                        if english or any(c in body.lower() for c in BAD_IMAGE_STATUS_CODES):
                            found.append(body)
            except Exception:
                pass
            return True

        user32.EnumWindows(proto(_top), 0)
        return found
    except Exception:
        return []


def not_serving_evidence(since_s: float, now: "float | None" = None,
                         ci_run=None, user32=None, os_name: "str | None" = None,
                         roots: "list | None" = None) -> list:
    """Block dicts for a ComfyUI that is alive but not serving.

    A visible "Bad Image" dialog is what is holding ComfyUI up, so its file is a
    `comfyui`-scope (startup-blocking) block. A CodeIntegrity refusal with no
    dialog did not stop the process (the import failed and ComfyUI went on), so
    it is a `custom_node`-scope block. Paths stay RAW, exactly like the exit
    scan's: the record is local, and its consumer (app_control_report) turns
    them into display paths; anything sent from here goes through
    with_display_paths first."""
    blocks, seen = [], set()

    def _add(path: str, scope: str) -> None:
        name = _basename(path) if path else "unknown"
        if name.lower() in seen or len(blocks) >= MAX_BLOCKS:
            return
        seen.add(name.lower())
        blocks.append({"kind": KIND, "scope": scope, "file": name,
                       "path": path or "", "first_seen": _utc_iso(now)})

    for text in bad_image_dialog_texts(user32=user32, os_name=os_name):
        # the dialog belongs to the process named in its title ("python.exe -
        # ..."); another program's bad-image dialog is not ComfyUI's
        m = re.match(r"^\s*([^\r\n]*?\.exe)\s+-", text or "", re.IGNORECASE)
        if m and not _basename(m.group(1)).lower().startswith("python"):
            continue
        dialog = find_blocks(text, SCOPE_COMFYUI, now=now)
        for b in dialog or [{"path": ""}]:
            _add(b.get("path", ""), SCOPE_COMFYUI)
    for path in codeintegrity_blocked_paths(since_s, run=ci_run, os_name=os_name, roots=roots):
        _add(path, SCOPE_CUSTOM_NODE)
    return blocks


def with_display_paths(blocks: list, roots: list) -> list:
    """Copies of `blocks` whose path is a display path (never the user's raw
    disk layout): what may leave the machine."""
    return [dict(b, path=display_path(str(b.get("path", "")), roots)) for b in blocks or []]
