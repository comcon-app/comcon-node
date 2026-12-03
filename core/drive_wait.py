# SPDX-License-Identifier: GPL-3.0-or-later
"""THE detector of "a custom-node folder or
a model root this ComfyUI uses is not there" (a drive not mounted yet).

Seen after a power outage: the NTFS drive holding the custom nodes and
models failed to mount; ComfyUI started with only comcon-node and nobody was told.
Now:
  * a start WAITS (bounded, COMCON_BOOT_DRIVE_WAIT_S, default 180 s) for paths that
    were present at the last good start -- never for a path that was already gone,
    so a drive the user really removed never blocks a start; after the bound it
    starts anyway and forgets the still-missing paths (one wait per loss, not one
    per start);
  * whatever is missing at start is reported once (one console line, the HELLO
    `missing_paths` fact the dashboard and the registry guard read).

"Missing" = a symlink in <ComfyUI>/custom_nodes whose target does not exist, or an
extra_model_paths.yaml `base_path` that does not exist. Windows junctions are not
symlinks to os.path.islink and are not detected (rare in practice); a path on a hung
network mount can block one os.path.exists, as ComfyUI's own import would.

STANDALONE: stdlib only (supervisor.py and prestartup load it by file path).
"""
from __future__ import annotations

import json
import os
import time

WAIT_ENV = "COMCON_BOOT_DRIVE_WAIT_S"     # 0 = never wait; tests set 0
DEFAULT_WAIT_S = 180
POLL_S = 5.0
KNOWN_FILE = "comcon_known_paths.json"


def wait_budget(env=None) -> int:
    env = os.environ if env is None else env
    try:
        return max(0, int(env.get(WAIT_ENV, DEFAULT_WAIT_S)))
    except (TypeError, ValueError):
        return DEFAULT_WAIT_S


def comfy_dir_from_main(main_path: str, cwd: str = None) -> "str | None":
    """ComfyUI's folder = the folder of its main.py (as launched, relative to cwd)."""
    if not main_path:
        return None
    p = main_path if os.path.isabs(main_path) else os.path.join(cwd or os.getcwd(), main_path)
    return os.path.dirname(os.path.realpath(p))


def _yaml_base_paths(yaml_path: str) -> list:
    """`base_path:` values of an extra_model_paths.yaml (stdlib, no YAML parser)."""
    out = []
    try:
        with open(yaml_path, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return out
    for line in lines:
        s = line.split("#", 1)[0].strip()
        if not s.startswith("base_path:"):
            continue
        v = s[len("base_path:"):].strip().strip('"').strip("'")
        if not v:
            continue
        v = os.path.expanduser(os.path.expandvars(v))
        if not os.path.isabs(v):
            v = os.path.join(os.path.dirname(os.path.abspath(yaml_path)), v)
        out.append(os.path.normpath(v))
    return out


def scan(comfy_dir: str, extra_yamls=()) -> dict:
    """{"links": {link: target_exists}, "roots": {root: exists}, "complete": bool}
    for this ComfyUI. complete=False: the custom_nodes folder could not be read (or
    there is no ComfyUI folder) -- an unknown, never "nothing is there" (fable)."""
    links, roots = {}, {}
    if not comfy_dir or not os.path.isdir(comfy_dir):
        return {"links": links, "roots": roots, "complete": False}
    cn = os.path.join(comfy_dir, "custom_nodes")
    complete = True
    try:
        names = sorted(os.listdir(cn))
    except OSError:
        names, complete = [], False
    for n in names:
        p = os.path.join(cn, n)
        if os.path.islink(p):
            links[p] = os.path.exists(p)          # follows the link
    for y in [os.path.join(comfy_dir, "extra_model_paths.yaml")] + list(extra_yamls or ()):
        for r in _yaml_base_paths(y):
            roots[r] = os.path.isdir(r)
    return {"links": links, "roots": roots, "complete": complete}


def missing(s: dict) -> dict:
    """{"custom_nodes": N, "roots": [...]} of what is missing now (any path)."""
    gone_links = [p for p, ok in s.get("links", {}).items() if not ok]
    gone_roots = [r for r, ok in s.get("roots", {}).items() if not ok]
    return {"custom_nodes": len(gone_links), "roots": gone_roots,
            "folders": sorted({_target_root(p) for p in gone_links} | set(gone_roots))}


def _target_root(link: str) -> str:
    """A short, honest name for where a dangling link points (its target's folder)."""
    try:
        t = os.readlink(link)
    except OSError:
        return link
    if not os.path.isabs(t):                       # a relative link: where it really points
        t = os.path.join(os.path.dirname(link), t)
    return os.path.dirname(os.path.normpath(t))


def _known_path(data_dir: str) -> str:
    return os.path.join(data_dir, KNOWN_FILE)


def read_known(data_dir: str) -> dict:
    try:
        with open(_known_path(data_dir), "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return {"links": list(d.get("links") or []), "roots": list(d.get("roots") or [])}
    except (OSError, ValueError, AttributeError):
        return {"links": [], "roots": []}


def record_present(data_dir: str, s: dict) -> None:
    """Remember what is present NOW (the next start waits only for these)."""
    d = {"links": sorted(p for p, ok in s.get("links", {}).items() if ok),
         "roots": sorted(r for r, ok in s.get("roots", {}).items() if ok)}
    try:
        tmp = _known_path(data_dir) + ".%d.tmp" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
        os.replace(tmp, _known_path(data_dir))
    except OSError:
        pass


def known_missing(data_dir: str, s: dict) -> list:
    """Paths that were present at the last good start and are missing now."""
    k = read_known(data_dir)
    return ([p for p in k["links"] if s["links"].get(p) is False]
            + [r for r in k["roots"] if s["roots"].get(r) is False])


def wait(data_dir: str, comfy_dir: str, budget_s: int, say=lambda *a, **k: None,
         sleep=time.sleep, clock=time.monotonic, extra_yamls=()) -> dict:
    """Wait (bounded) for the known-good paths to come back, then record what is
    present and return what is still missing (missing() shape). Never raises."""
    try:
        s = scan(comfy_dir, extra_yamls)
        km = known_missing(data_dir, s)
        if km and budget_s > 0:
            where = sorted({_target_root(p) if p in s["links"] else p for p in km})[0]
            say(max(1, round(budget_s / 60.0)), where)
            end = clock() + budget_s
            while km and clock() < end:
                sleep(POLL_S)
                s = scan(comfy_dir, extra_yamls)
                km = known_missing(data_dir, s)
        if s.get("complete"):                # an unreadable scan never wipes the record
            record_present(data_dir, s)      # a timed-out loss is forgotten: one wait
        return missing(s)
    except Exception:
        return {"custom_nodes": 0, "roots": [], "folders": []}


def hello_fact(comfy_dir: str, extra_yamls=()) -> "dict | None":
    """The HELLO app_control `missing_paths` value, or None when nothing is missing."""
    try:
        m = missing(scan(comfy_dir, extra_yamls))
    except Exception:
        return None
    if not m["custom_nodes"] and not m["roots"]:
        return None
    return {"custom_nodes": m["custom_nodes"], "roots": [_without_home(f) for f in m["folders"][:10]]}


def _without_home(path) -> str:
    """`path` with the user's home folder shown as "~" (2.3.89: the OS user name never leaves the machine in
    WORKER_HELLO; the rest of a missing folder stays, the dashboard note names it)."""
    text = str(path)
    home = os.path.expanduser("~")
    if home and home not in ("~", os.sep):
        norm = os.path.normcase
        if norm(text) == norm(home):
            return "~"
        if norm(text).startswith(norm(home.rstrip("\\/")) + os.sep):
            return "~" + text[len(home.rstrip("\\/")):]
    return text


def prestartup_check(data_dir: str, main_path: str, cli_args=None, say=lambda *a, **k: None,
                     sleep=time.sleep, env=None, clock=time.monotonic) -> dict:
    """The user-launch path (prestartup, before custom nodes import): wait for the
    known-good paths, then ONE summary line when custom nodes are still missing.
    say(msg_id, **fields) prints a catalog line (ownership._say_console)."""
    comfy = comfy_dir_from_main(main_path)
    extra = [p for grp in (getattr(cli_args, "extra_model_paths_config", None) or []) for p in (grp or [])]
    m = wait(data_dir, comfy, wait_budget(env),
             say=lambda minutes, path: say("DRIVE_WAIT", minutes=minutes, path=path),
             sleep=sleep, clock=clock, extra_yamls=extra)
    if m.get("custom_nodes"):
        say("DRIVE_MISSING_SUMMARY", count=m["custom_nodes"], path=", ".join(m.get("folders") or [])[:300])
    return m
