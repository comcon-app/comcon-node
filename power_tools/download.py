"""
comcon-node/power_tools/download.py
===================================
Authorized model download executor (SECURITY-CRITICAL).

download(name, url, sha256, folder_type, size_bytes) fetches ONE approved model
file and places it, fail closed, inside the containment zone. Order of
operations (each step refuses before the next one runs):

  1. Frame rules: sha256 is 64 hex (the server-approved digest), size_bytes a
     positive int, name a bare .safetensors/.gguf file name, url https on
     exactly huggingface.co with no credentials and no port
     (power_tools.node_allowlist rules).
  2. Node-shipped allowlist: (name, url, sha256, size_bytes, folder_type) must
     EXACTLY equal an entry of comcon-node/power_tools/allowlist.json.
  3. Containment resolve (power_tools.containment); a symlinked destination or
     .part is refused (no escape through a link).
  4. Already installed (the destination, else ComfyUI's own folder_paths lookup
     across every folder of the type, extra_model_paths.yaml included): same
     sha256 -> done without a download; different -> refused (never clobbered
     or shadowed by a second copy).
  5. Resume: an existing "<name>.part" is continued with a Range request; a 206
     must cover exactly the remaining bytes, a 200 restarts from 0.
  6. Free-disk pre-check for the remaining bytes (refuse, never evict).
  7. Fetch over http.client: socket timeout READ_TIMEOUT_S on connect and on
     every read, no credentials/cookies/proxy headers, redirects followed only
     to https on node_allowlist.REDIRECT_HOST_SUFFIXES (at most MAX_REDIRECTS).
     Content-Length must equal the remaining bytes; the stream is aborted
     the moment more than size_bytes arrive.
  8. Streaming sha256; flush + fsync; the on-disk .part must be exactly
     size_bytes (and, after a resume, re-hash to the approved digest); then a
     NO-CLOBBER move into the final name ONLY on a hash match (hard link /
     rename that refuses an existing file). A mismatch or an oversize stream
     deletes the .part; a network failure mid-stream, or the total deadline,
     keeps it for the next resume (the failure frame says kept_partial).

Concurrency: one download per (folder_type, name) per
process (a second one is refused "already being downloaded"), and the command
runner ignores a duplicate command_id while the first still runs.

The backend's check_download_allowed decides first (approve-the-hash, the
model_sources master, the size ceiling); this module re-enforces everything it
can on the worker, so a compromised backend can only ever ask for a file
shipped in allowlist.json.
"""

from __future__ import annotations

import hashlib
import http.client
import logging
import os
import re
import ssl
import threading
import time
from typing import Callable, Optional
from urllib.parse import urljoin, urlsplit

try:  # package import (normal runtime)
    from .disk import free_disk_by_folder
    from .containment import installed_model_path, resolve_model_write_path, ContainmentError
    from .progress import ProgressReporter
    from . import node_allowlist as _nal
except ImportError:  # pragma: no cover - direct script execution
    from disk import free_disk_by_folder
    from containment import installed_model_path, resolve_model_write_path, ContainmentError
    from progress import ProgressReporter
    import node_allowlist as _nal

diag = logging.getLogger("comcon_node.power_tools.download")

_CHUNK = 1024 * 1024                 # 1 MiB streaming chunk
_SAFETY_MARGIN_MB = 512             # required free headroom beyond the file size
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

READ_TIMEOUT_S = 30                  # socket timeout: connect and every read
# Total wall-clock budget for one fetch = max(TOTAL_DEADLINE_FLOOR_S,
# remaining bytes / MIN_THROUGHPUT_BPS). A source that trickles just fast enough
# to beat READ_TIMEOUT_S on every read can no longer hold a thread forever.
TOTAL_DEADLINE_FLOOR_S = 600
MIN_THROUGHPUT_BPS = 256 * 1024
MAX_REDIRECTS = 5
_REDIRECT_CODES = (301, 302, 303, 307, 308)
_USER_AGENT = "comcon-node"
_CONTENT_RANGE_RE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")


class DownloadError(Exception):
    """A download started but could not be completed safely (hash mismatch,
    size mismatch, network or disk error mid-stream)."""


class DownloadDenied(DownloadError):
    """A download was REFUSED before any byte was fetched or written: a frame
    rule, the node allowlist, containment, an existing different file, a
    disallowed redirect, or insufficient disk. Nothing is evicted."""


class DownloadInterrupted(DownloadError):
    """A download stopped mid-stream (network cut, short stream, the total
    deadline) with its .part KEPT, so the next attempt resumes from it. The
    failure frame carries kept_partial=True so the card does not say
    "nothing was saved"."""

    status_flags = {"kept_partial": True}


# (folder_type, lower-cased name) of every download running in this
# process. Guarded by _active_lock.
_active_lock = threading.Lock()
_active_names: set = set()


def _normalize_sha256(value: object) -> Optional[str]:
    """Return the lowercase 64-hex digest, or None when value is not one."""
    if not isinstance(value, str):
        return None
    v = value.strip().lower()
    return v if _SHA256_RE.match(v) else None


def _preflight_disk(folder_type: str, total_bytes: int,
                    disk_probe: Callable[[], dict], safety_margin_mb: int) -> None:
    """Refuse (never evict) when free space cannot cover the bytes plus a margin.

    A full or unknown disk is a hard refusal; nothing is deleted.
    """
    try:
        free_map = disk_probe() or {}
    except Exception as exc:
        raise DownloadDenied("could not read free disk space (%s)" % (type(exc).__name__,))
    free_mb = free_map.get(folder_type)
    if free_mb is None:
        raise DownloadDenied(
            "free disk space unknown for %s; refusing (nothing deleted)" % (folder_type,))
    required_mb = (max(0, total_bytes) // (1024 * 1024)) + 1 + safety_margin_mb
    if free_mb < required_mb:
        raise DownloadDenied(
            "not enough disk for %s: need %d MB, have %d MB (nothing deleted)"
            % (folder_type, required_mb, free_mb))


def _emit(reporter, done: int, total: int) -> None:
    """Emit one progress frame, capped below 100 so finish() owns the terminal."""
    if reporter is None:
        return
    percent = max(0.0, min(99.0, (done / total) * 100.0)) if total else None
    try:
        reporter.update(percent=percent, phase="download",
                        bytes_done=done, bytes_total=total)
    except Exception:
        diag.warning("[Comcon] download progress emit failed", exc_info=True)


def _finish(reporter, message: str, already_present: bool = False) -> None:
    if reporter is None:
        return
    try:
        # The identical-file short-circuit says so in a structured
        # field; the backend never parses the message.
        reporter.finish(phase="done", message=message,
                        flags={"already_present": True} if already_present else None)
    except Exception:
        diag.warning("[Comcon] download finish frame failed", exc_info=True)


def _remove(path) -> None:
    """Remove a .part file. NEVER removes anything else."""
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except Exception:
        diag.warning("[Comcon] could not remove partial %s", path, exc_info=True)


def _close(obj) -> None:
    closer = getattr(obj, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:
            diag.warning("[Comcon] download connection close failed", exc_info=True)


def _hash_file(path, chunk_size: int, beat: Optional[Callable[[int], None]] = None) -> str:
    """sha256 of a file; beat(bytes_hashed) after each chunk (the reporter
    throttles, so a large file sends a heartbeat frame every ~0.5 s)."""
    h = hashlib.sha256()
    n = 0
    with open(path, "rb") as fh:
        while True:
            b = fh.read(chunk_size)
            if not b:
                break
            h.update(b)
            n += len(b)
            if beat is not None:
                beat(n)
    return h.hexdigest()


def _default_connect(host: str, port: Optional[int], timeout: float):
    """An https connection with certificate + hostname verification."""
    return http.client.HTTPSConnection(
        host, port or 443, timeout=timeout, context=ssl.create_default_context())


def _header_int(resp, name: str) -> Optional[int]:
    raw = resp.getheader(name)
    if raw is None:
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _open(url: str, offset: int, connect: Callable, timeout: float):
    """GET url (with Range from offset), following only allowed redirects.

    Returns (conn, resp) for the first non-redirect response. Sends only
    Host / User-Agent / Accept-Encoding: identity / Range: never credentials.
    """
    current = url
    for _hop in range(MAX_REDIRECTS + 1):
        parts = urlsplit(current)
        conn = connect(parts.hostname, parts.port, timeout)
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        headers = {"User-Agent": _USER_AGENT, "Accept-Encoding": "identity"}
        if offset > 0:
            headers["Range"] = "bytes=%d-" % offset
        try:
            conn.request("GET", target, headers=headers)
            resp = conn.getresponse()
        except Exception as exc:
            _close(conn)
            raise DownloadError("could not reach the model host (%s)" % (type(exc).__name__,))
        if resp.status not in _REDIRECT_CODES:
            return conn, resp
        location = resp.getheader("Location")
        _close(resp)
        _close(conn)
        if not location:
            raise DownloadError("model host redirected without a location")
        nxt = urljoin(current, location)
        reason = _nal.redirect_url_violation(nxt)
        if reason:
            diag.warning("[Comcon] download redirect refused (%s): %s",
                         reason, urlsplit(nxt).hostname)
            raise DownloadDenied("model host redirected somewhere not allowed (%s)" % (reason,))
        current = nxt
    raise DownloadError("too many redirects from the model host")


def total_deadline_s(remaining_bytes: int) -> float:
    """The wall-clock budget for fetching remaining_bytes, at least
    TOTAL_DEADLINE_FLOOR_S, else the time MIN_THROUGHPUT_BPS would take. Past it
    the fetch stops with a DownloadError and the .part is kept for a resume."""
    return max(float(TOTAL_DEADLINE_FLOOR_S),
               float(max(0, remaining_bytes)) / float(MIN_THROUGHPUT_BPS))


def _claim_name(folder_type: str, name: str) -> tuple:
    """One download per (folder_type, name) per process, case-folded
    (Windows and macOS file systems are case-insensitive). Raises DownloadDenied
    when another download of the same file is running."""
    key = (str(folder_type), str(name).lower())
    with _active_lock:
        if key in _active_names:
            raise DownloadDenied(
                "%s is already being downloaded on this computer" % (name,))
        _active_names.add(key)
    return key


def _release_name(key: tuple) -> None:
    with _active_lock:
        _active_names.discard(key)


def download(
    name: str,
    url: str,
    sha256: object,
    folder_type: str,
    size_bytes: object,
    *,
    reporter: Optional[ProgressReporter] = None,
    connect: Optional[Callable] = None,
    disk_probe: Optional[Callable[[], dict]] = None,
    path_resolver: Optional[Callable] = None,
    installed_lookup: Optional[Callable] = None,
    allowlist: Optional[tuple] = None,
    chunk_size: int = _CHUNK,
    safety_margin_mb: int = _SAFETY_MARGIN_MB,
    timeout_s: float = READ_TIMEOUT_S,
    clock: Callable[[], float] = time.monotonic,
    deadline_s: Optional[float] = None,
) -> dict:
    """Download one approved model file into the containment zone (fail closed).

    Returns {"ok": True, "path", "sha256", "bytes"} (plus "already_present": True
    when an identical file was already in place). Raises DownloadDenied on a
    refusal and DownloadError on a mid-stream failure. connect, disk_probe,
    path_resolver, allowlist, clock and deadline_s are injectable for tests.
    """
    connect = connect or _default_connect
    disk_probe = disk_probe or free_disk_by_folder
    path_resolver = path_resolver or resolve_model_write_path
    installed_lookup = installed_lookup or installed_model_path

    # 1. Frame rules.
    approved = _normalize_sha256(sha256)
    if approved is None:
        raise DownloadDenied("unauthorized: missing or invalid approved sha256")
    if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes <= 0:
        raise DownloadDenied("unauthorized: missing or invalid approved size")
    reason = _nal.model_name_violation(name) or _nal.source_url_violation(url)
    if reason:
        raise DownloadDenied("refused by the download rules (%s)" % (reason,))

    # 2. Node-shipped allowlist: exact match on all five fields.
    entries = allowlist if allowlist is not None else _nal.load_node_allowlist()
    if _nal.find_entry(entries, name=name, url=url, sha256=approved,
                       size_bytes=size_bytes, folder_type=folder_type) is None:
        raise DownloadDenied("not in this comcon-node's model allowlist")

    # Everything from here on touches the destination and its .part,
    # so at most one download of this file runs at a time.
    key = _claim_name(folder_type, name)
    try:
        return _download_claimed(
            name, url, approved, folder_type, size_bytes,
            reporter=reporter, connect=connect, disk_probe=disk_probe,
            path_resolver=path_resolver, installed_lookup=installed_lookup,
            chunk_size=chunk_size,
            safety_margin_mb=safety_margin_mb, timeout_s=timeout_s,
            clock=clock, deadline_s=deadline_s,
        )
    except DownloadError:
        raise
    except OSError as exc:
        # An unexpected disk error must not put a local path
        # into the transcript (str(OSError) carries the filename).
        diag.warning("[Comcon] download of %s failed on disk", name, exc_info=True)
        raise DownloadError("could not write %s (%s)"
                            % (name, exc.strerror or type(exc).__name__))
    finally:
        _release_name(key)


def _download_claimed(
    name, url, approved, folder_type, size_bytes, *, reporter, connect,
    disk_probe, path_resolver, installed_lookup, chunk_size, safety_margin_mb, timeout_s,
    clock, deadline_s,
) -> dict:
    # 3. Containment, no link escape.
    try:
        dest = path_resolver(folder_type, name)
    except ContainmentError as exc:
        diag.warning("[Comcon] download containment refused %s: %s", name, exc)
        raise DownloadDenied("refused by the model folder check")
    if dest.name != name:
        # A case-insensitive file system resolved to an existing file
        # whose name differs only in letter case. Refused (never clobbered).
        raise DownloadDenied(
            "a file named %s already exists (different letter case); "
            "not overwriting it" % (dest.name,))
    if os.path.islink(dest.parent / name):
        raise DownloadDenied("destination is a link; refusing")
    part = dest.with_name(dest.name + ".part")
    if os.path.islink(part):
        raise DownloadDenied("partial file is a link; refusing")

    def beat(done_hashed: int, percent: Optional[float]) -> None:
        # Hashing a large file sends no bytes-flowing frames; tell the backend
        # the command is alive (its silence deadline) without claiming progress.
        if reporter is None:
            return
        try:
            reporter.update(percent=percent, phase="verifying",
                            message="checking the file's fingerprint")
        except Exception:
            diag.warning("[Comcon] download heartbeat emit failed", exc_info=True)

    # 4. Already installed: identical -> done, different -> never clobber.
    # The destination first, then ComfyUI's own lookup across every folder it
    # registered for the type (extra_model_paths.yaml included): a same-named file in another folder is
    # never shadowed by a second copy.
    existing = dest if os.path.lexists(dest) else None
    if existing is None:
        try:
            found = installed_lookup(folder_type, name)
        except ContainmentError as exc:
            diag.warning("[Comcon] installed-model lookup failed for %s: %s", name, exc)
            found = None
        existing = found
    if existing is not None:
        if not os.path.isfile(existing):
            raise DownloadDenied("%s exists and is not a file; not overwriting" % (name,))
        if os.path.getsize(existing) == size_bytes and \
                _hash_file(existing, chunk_size, beat=lambda n: beat(n, 0)) == approved:
            diag.info("[Comcon] download skipped, identical file present: %s", existing)
            _finish(reporter, "%s is already installed" % (name,), already_present=True)
            return {"ok": True, "path": str(existing), "sha256": approved,
                    "bytes": size_bytes, "already_present": True}
        raise DownloadDenied(
            "a different %s already exists; not overwriting it" % (name,))

    # 5. Resume state from an existing .part.
    hasher = hashlib.sha256()
    offset = 0
    resumed = False
    if os.path.lexists(part):
        if not os.path.isfile(part):
            raise DownloadDenied("partial file is not a regular file; refusing")
        have = os.path.getsize(part)
        if have > size_bytes:
            _remove(part)                     # cannot be a prefix: start over
        elif have == size_bytes:
            if _hash_file(part, chunk_size, beat=lambda n: beat(n, 99)) == approved:
                return _place(part, dest, name, approved, size_bytes, reporter)
            _remove(part)
        else:
            with open(part, "rb") as fh:
                while True:
                    b = fh.read(chunk_size)
                    if not b:
                        break
                    hasher.update(b)
                    beat(0, 0)
            offset = have
            resumed = True

    # 6. Free disk for what is left (never evicts).
    _preflight_disk(folder_type, size_bytes - offset, disk_probe, safety_margin_mb)

    # 7. Fetch.
    started = clock()
    budget = deadline_s if deadline_s is not None else total_deadline_s(size_bytes - offset)
    conn, resp = _open(url, offset, connect, timeout_s)
    try:
        status = resp.status
        if offset > 0 and status == 206:
            m = _CONTENT_RANGE_RE.match(str(resp.getheader("Content-Range") or "").strip())
            if not m or (int(m.group(1)), int(m.group(2)), int(m.group(3))) != (
                    offset, size_bytes - 1, size_bytes):
                raise DownloadError("model host resumed at the wrong position")
        elif status == 200:
            if offset > 0:
                diag.info("[Comcon] download resume answered 200; restarting from 0")
                hasher = hashlib.sha256()
                offset = 0
                resumed = False
                _preflight_disk(folder_type, size_bytes, disk_probe, safety_margin_mb)
        else:
            raise DownloadError("model host answered HTTP %d" % (status,))
        remaining = size_bytes - offset
        length = _header_int(resp, "Content-Length")
        if length != remaining:
            raise DownloadError(
                "model host size does not match the approved size "
                "(expected %d bytes, host declared %s)"
                % (remaining, "none" if length is None else length))

        flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0) \
            | getattr(os, "O_NOFOLLOW", 0)
        flags |= os.O_APPEND if offset > 0 else os.O_TRUNC
        try:
            fd = os.open(part, flags, 0o644)
        except OSError as exc:
            raise DownloadError("could not write the partial file (%s)"
                                % (exc.strerror or type(exc).__name__,))
        done = offset
        with os.fdopen(fd, "wb") as fh:
            try:
                while True:
                    if clock() - started > budget:
                        fh.flush()
                        raise DownloadInterrupted(
                            "download took longer than %d minutes at %d of %d bytes"
                            % (int(budget // 60), done, size_bytes))
                    chunk = resp.read(chunk_size)
                    if not chunk:
                        break
                    done += len(chunk)
                    if done > size_bytes:
                        fh.close()
                        _remove(part)
                        raise DownloadError(
                            "model host sent more than the approved size; aborted")
                    fh.write(chunk)              # ENOSPC aborts; we never evict
                    hasher.update(chunk)
                    _emit(reporter, done, size_bytes)
                fh.flush()
                os.fsync(fh.fileno())
            except DownloadError:
                raise
            except (OSError, http.client.HTTPException) as exc:
                # Network or disk failure mid-stream: keep the .part for resume.
                raise DownloadInterrupted(
                    "download interrupted at %d of %d bytes (%s)"
                    % (done, size_bytes, type(exc).__name__))
    finally:
        _close(resp)
        _close(conn)

    if done != size_bytes:
        raise DownloadInterrupted(
            "download interrupted at %d of %d bytes" % (done, size_bytes))

    # 8. Verify the hash BEFORE the file gets its real name.
    actual = hasher.hexdigest()
    if actual != approved:
        _remove(part)
        diag.warning("[Comcon] download sha256 mismatch for %s: got %s", name, actual)
        raise DownloadError("sha256 mismatch for %s; the download was discarded" % (name,))
    # The hash above is over the bytes this call streamed (plus the
    # prefix it read back on a resume). Before the file gets its real name, the
    # bytes ON DISK must be exactly size_bytes long and, on a resume (where the
    # prefix and the appended tail met on disk), hash to the approved digest.
    if os.path.getsize(part) != size_bytes:
        _remove(part)
        raise DownloadError(
            "the downloaded file has the wrong size on disk; it was discarded")
    if resumed and _hash_file(part, chunk_size, beat=lambda n: beat(n, 99)) != approved:
        _remove(part)
        raise DownloadError(
            "sha256 mismatch on disk for %s; the download was discarded" % (name,))
    return _place(part, dest, name, approved, size_bytes, reporter)


def _no_clobber_move(part, dest) -> None:
    """Give the verified .part its final name WITHOUT replacing a file
    that appeared there meanwhile (raises FileExistsError then).

    POSIX: os.link (fails with EEXIST, atomic) then unlink the .part; a file
    system without hard links falls back to an existence check + os.rename (a
    narrow window, logged). Windows: os.rename already refuses an existing
    destination."""
    if os.name == "nt":
        os.rename(part, dest)
        return
    try:
        os.link(part, dest)
    except FileExistsError:
        raise
    except OSError:
        diag.warning("[Comcon] hard link unavailable for %s; using rename", dest,
                     exc_info=True)
        if os.path.lexists(dest):
            raise FileExistsError(dest)
        os.rename(part, dest)
        return
    _remove(part)


def _place(part, dest, name: str, sha: str, size: int, reporter) -> dict:
    """No-clobber move of a verified .part to its final name (+ dir fsync)."""
    try:
        _no_clobber_move(part, dest)
    except FileExistsError:
        raise DownloadDenied(
            "a file named %s appeared while downloading; not overwriting it" % (name,))
    except OSError as exc:
        diag.warning("[Comcon] could not place %s", dest, exc_info=True)
        raise DownloadError("could not place %s (%s)"
                            % (name, exc.strerror or type(exc).__name__))
    if hasattr(os, "O_DIRECTORY"):
        try:
            dfd = os.open(dest.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            diag.warning("[Comcon] directory fsync failed for %s", dest.parent, exc_info=True)
    _finish(reporter, "downloaded %s" % (name,))
    diag.info("[Comcon] download OK %s -> %s (%d bytes)", name, dest, size)
    return {"ok": True, "path": str(dest), "sha256": sha, "bytes": size}
