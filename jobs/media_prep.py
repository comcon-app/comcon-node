# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""What the node does to files before a render (MV-1, node 2.3.107).

The backend may send two extra keys with a job: ``media_prep`` (a list of steps)
and ``length_rule``. Without them nothing here runs. The steps, in this order:

* ``copy``: a clip or sound that already sits on this PC goes into ComfyUI's
  input folder, where a loader can open it;
* ``extract_sound``: the sound of a video is written there as a wav;
* length: the sound the loader will open is measured, and the number that makes
  the render cover it is written into the workflow.

Every path goes through power_tools.containment (video_join._resolve, fail
closed) and nothing is ever downloaded. A step writes into the workflow itself:
pipeline.apply_node_overrides skips what it cannot place, and a skipped clip
would render the wrong file without a word. A failure is one fixed code of
connection/protocol.py MEDIA_PREP_ERROR_CODES. Contracts:
tests/fixtures/contracts/movie/media-prep.json and length.json.
"""
from __future__ import annotations

import json
import math
import os
import re
import urllib.parse
import urllib.request
import wave
from typing import Callable, Iterator, Optional

from ..connection.protocol import MEDIA_PREP_ERROR_CODES
from ..core.comfy_http import comfy_url
from ..core.state import diag
from ..power_tools.containment import resolve_media_path
from .video_join import MAX_CLIP_BYTES, _JoinError, _av_errors, _open_clip, _probe, _resolve, _safe_id

__all__ = [
    "RESULT_FIELDS", "MediaPrepError", "PrepCancelled",
    "run", "remove_created", "length_value", "clip_seconds", "result_facts",
]

# What a job's result may say about its preparation, each optional. The one list:
# the result POST (fetch.py), its re-send (sync.py) and the monitor all read it.
# For a job of any kind: ``logs`` = lines for the job's own log (a result ComfyUI refused to make);
# ``only_loaded`` = the run opened a file and made none.
RESULT_FIELDS = ("sound_s", "length_used", "clip_s", "memory_freed", "logs", "only_loaded")

_OPS = ("copy", "extract_sound")           # also their order
_COPY_CHUNK = 4 * 1024 * 1024
_CLIP_EXTS = (".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v")
_FOLDER_TAGS = (" [input]", " [output]", " [temp]")   # ComfyUI's annotated file names


class MediaPrepError(Exception):
    """One code of MEDIA_PREP_ERROR_CODES. ``wire`` is the job's error text."""

    def __init__(self, code: str, *numbers):
        self.code = code if code in MEDIA_PREP_ERROR_CODES else "unexpected_error"
        self.wire = ":".join(["media_prep", self.code, *(str(n) for n in numbers)])
        super().__init__(self.wire)


class PrepCancelled(Exception):
    """The job was cancelled while its files were being prepared."""


def _broken(why: str, *args) -> MediaPrepError:
    diag.warning("[Comcon] media prep refused: " + why, *args)
    return MediaPrepError("unexpected_error")


def _number(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def run(job_id: str, workflow: dict, media_prep, length_rule,
        is_cancelled: Callable[[], bool] = lambda: False,
        created: Optional[list] = None) -> "tuple[dict, dict]":
    """Do the steps. Returns the workflow to render (the one passed in is not
    changed) and the facts for the result. Raises MediaPrepError or PrepCancelled.
    ``created`` is filled, also when it raises, with what remove_created takes."""
    created = [] if created is None else created
    try:
        return _run(str(job_id), workflow, media_prep, length_rule, is_cancelled, created)
    except (MediaPrepError, PrepCancelled):
        raise
    except _JoinError as exc:
        raise MediaPrepError(exc.code)
    except ImportError as exc:
        diag.warning("[Comcon] media prep needs PyAV: %s", exc)
        raise MediaPrepError("av_missing")
    except Exception:
        diag.exception("[Comcon] media prep of job %s failed unexpectedly", job_id)
        raise MediaPrepError("unexpected_error")


def _run(job_id, workflow, media_prep, length_rule, is_cancelled, created):
    items = [] if media_prep is None else media_prep
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise _broken("media_prep is not a list of steps")
    out = dict(workflow)
    # All targets are checked before the first file is written.
    for item in items:
        if item.get("op") not in _OPS:
            raise _broken("unknown step %r", item.get("op"))
        if not item.get("input") or not isinstance(item.get("source"), dict):
            raise _broken("a step without an input or a source")
        _node(out, item.get("node_id"))
    if length_rule is not None:
        if not isinstance(length_rule, dict):
            raise _broken("length_rule is not an object")
        for key in ("node_id", "sound_node_id"):
            _node(out, length_rule.get(key))

    names: set = set()
    prepared: dict = {}                    # node id -> the input name a step filled
    for item in sorted(items, key=lambda i: _OPS.index(i["op"])):
        if is_cancelled():
            raise PrepCancelled()
        source = _resolve(item["source"])
        node_id, name = str(item["node_id"]), str(item["input"])
        ext = ".wav" if item["op"] == "extract_sound" else source.suffix.lower()
        if not re.fullmatch(r"(\.[a-z0-9]+)?", ext):    # "a.mp4 [output]" would read as another folder
            raise _broken("the file extension %r", ext)
        filename = "comcon_%s_%s%s" % (_safe_id(job_id), _safe_id(node_id), ext)
        if filename in names:              # a second file for the same node
            filename = "comcon_%s_%s_%s%s" % (_safe_id(job_id), _safe_id(node_id), _safe_id(name), ext)
        names.add(filename)
        _write_input(filename, _wav_writer(source, is_cancelled) if item["op"] == "extract_sound"
                     else _copy_writer(source, is_cancelled), created)
        _set_input(out, node_id, name, filename)
        prepared[node_id] = name
    if is_cancelled():
        raise PrepCancelled()
    facts = _apply_length(out, length_rule, prepared, is_cancelled) if length_rule is not None else {}
    return out, facts


# --- the workflow -------------------------------------------------------------
def _node(workflow: dict, node_id) -> dict:
    node = workflow.get(str(node_id))
    if not isinstance(node, dict):
        raise _broken("node %s is not in the workflow", node_id)
    return node


def _set_input(workflow: dict, node_id, name: str, value) -> None:
    node = dict(_node(workflow, node_id))
    node["inputs"] = {**(node.get("inputs") or {}), name: value}
    workflow[str(node_id)] = node


# --- files --------------------------------------------------------------------
def _open_no_link(path, flags):
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o666)


def _identity(path) -> tuple:
    st = os.lstat(path)
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _write_input(filename: str, write: Callable[[object], None], created: list) -> None:
    """Write one file of ComfyUI's input folder: complete, or not there at all.
    A file that was not there before is added to ``created``."""
    dest = resolve_media_path("input", "", filename)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    if os.path.islink(part):
        raise _broken("%s is a link", part)
    try:
        with open(part, "wb", opener=_open_no_link) as fh:
            write(fh)
        is_new = not os.path.lexists(dest)
        made = _identity(part)
        os.replace(part, dest)
        if is_new:
            created.append((dest, made))
    except BaseException:
        try:
            part.unlink()
        except OSError as exc:
            diag.debug("[Comcon] could not remove %s: %s", part, exc)
        raise


def remove_created(created: list) -> None:
    """Remove the files one job put in the input folder, when that job will not
    render. Only the exact files run() listed, and only while they are still the
    ones it wrote. Never raises."""
    for path, made in created:
        try:
            if _identity(path) == made:
                os.unlink(path)
            else:
                diag.info("[Comcon] %s changed since it was prepared; left in place", path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            diag.warning("[Comcon] could not remove the prepared file %s: %s", path, exc)
    created.clear()


def _copy_writer(source, is_cancelled):
    def write(fh) -> None:
        try:
            src = open(source, "rb")
        except FileNotFoundError:
            raise MediaPrepError("not_found")
        with src:
            if os.fstat(src.fileno()).st_size == 0:
                raise MediaPrepError("decode_failed")    # nothing in it to play
            while True:
                if is_cancelled():
                    raise PrepCancelled()
                block = src.read(_COPY_CHUNK)
                if not block:
                    return
                fh.write(block)
    return write


def _audio_frames(path, is_cancelled) -> Iterator:
    """The decoded audio frames of a sound or video file. A file that cannot be
    read is decode_failed, one without a sound track is no_sound."""
    try:
        with _open_clip(path) as c:
            if not c.streams.audio:
                raise MediaPrepError("no_sound")
            for frame in c.decode(c.streams.audio[0]):
                if is_cancelled():
                    raise PrepCancelled()
                yield frame
    except _av_errors() as exc:
        diag.warning("[Comcon] media prep cannot read %s: %s", path, exc)
        raise MediaPrepError("decode_failed")


def _wav_writer(source, is_cancelled):
    """16-bit wav at the source's own sample rate; more than two channels become stereo.
    No larger than a clip may be: a small compressed file can hold hours of sound."""
    def write(fh) -> None:
        import av
        out = resampler = None

        def push(frames) -> None:
            for f in frames:
                out.writeframesraw(f.to_ndarray().tobytes())
                if fh.tell() > MAX_CLIP_BYTES:
                    raise MediaPrepError("too_large")

        try:
            for frame in _audio_frames(source, is_cancelled):
                if resampler is None:
                    channels = 1 if frame.layout.nb_channels == 1 else 2
                    resampler = av.AudioResampler(
                        format="s16", layout="mono" if channels == 1 else "stereo", rate=frame.sample_rate)
                    out = wave.open(fh, "wb")
                    out.setnchannels(channels)
                    out.setsampwidth(2)
                    out.setframerate(frame.sample_rate)
                push(resampler.resample(frame))
            if resampler is None:          # a sound track with nothing in it
                raise MediaPrepError("no_sound")
            push(resampler.resample(None))
        finally:
            if out is not None:            # while the file is open: it writes the wav header's sizes
                out.close()
    return write


def _sound_seconds(path, is_cancelled) -> float:
    """The length of the sound in a file, counted from what decodes: a header's
    own duration is only an estimate for some formats."""
    seconds = sum(f.samples / f.sample_rate for f in _audio_frames(path, is_cancelled))
    if seconds <= 0:
        raise MediaPrepError("decode_failed")
    return seconds


# --- length -------------------------------------------------------------------
def length_value(sound_s: float, tail_s: float, unit: str, input_type: str,
                 fps: Optional[float] = None, grid: Optional[dict] = None):
    """length.json: the smallest value that covers the sound plus the extra time."""
    s = sound_s + tail_s
    if unit == "frames":
        n = math.ceil(s * fps - 1e-6)
        low = int((grid or {}).get("min") or 0)
        step = max(1, int((grid or {}).get("step") or 1))
        return low + math.ceil(max(0, n - low) / step) * step
    if input_type == "INT":
        return math.ceil(s - 1e-6)
    return math.ceil(s * 1000 - 1e-6) / 1000


def _class_inputs(class_type: str) -> dict:
    """{input name: (type, options)} of a node class, from ComfyUI's /object_info."""
    url = comfy_url("/object_info/" + urllib.parse.quote(class_type, safe=""))
    with urllib.request.urlopen(url, timeout=30) as resp:
        info = json.loads(resp.read().decode("utf-8")).get(class_type) or {}
    found = {}
    for group in ("required", "optional"):
        for name, spec in ((info.get("input") or {}).get(group) or {}).items():
            if isinstance(spec, (list, tuple)) and spec:
                opts = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
                found[name] = (spec[0], opts)
    return found


def _number_input(workflow, node_id, name) -> "tuple[str, dict]":
    class_type = str(_node(workflow, node_id).get("class_type") or "")
    kind, opts = _class_inputs(class_type).get(str(name), (None, {}))
    if kind not in ("INT", "FLOAT"):
        raise _broken("%s of node %s (%s) is not a number input", name, node_id, class_type)
    return kind, opts


def _sound_file(workflow, node_id, prepared) -> "os.PathLike":
    """The file the sound loader will open."""
    node = _node(workflow, node_id)
    inputs = node.get("inputs") or {}
    name = prepared.get(str(node_id)) or "audio"
    if not isinstance(inputs.get(name), str):    # a custom loader: its upload input
        specs = _class_inputs(str(node.get("class_type") or ""))
        name = next((n for n, (_t, o) in specs.items() if o.get("audio_upload") is True), name)
    value = inputs.get(name)
    if not isinstance(value, str) or not value:
        raise _broken("sound node %s has no file", node_id)
    folder = "input"
    for tag in _FOLDER_TAGS:
        if value.endswith(tag):
            value, folder = value[:-len(tag)], tag[2:-1]
    subfolder, _, filename = value.replace("\\", "/").rpartition("/")
    return _resolve({"folder_type": folder, "subfolder": subfolder, "filename": filename})


def _played_seconds(node: dict, seconds: float) -> float:
    """The part the loader plays. Only the VideoHelperSuite loader can cut a sound.
    A cut that comes from another node is not known here and counts as no cut: the
    render is then longer than the sound, never shorter."""
    if not str(node.get("class_type") or "").startswith("VHS_"):
        return seconds
    inputs = node.get("inputs") or {}
    played = seconds - max(0.0, _number(inputs.get("start_time")) or 0.0)
    limit = _number(inputs.get("duration")) or 0.0    # 0 = to the end
    if limit > 0:
        played = min(played, limit)
    if played <= 0:
        raise _broken("the sound loader starts after the end of the sound")
    return played


def _apply_length(workflow: dict, rule: dict, prepared: dict, is_cancelled) -> dict:
    unit, tail_s = rule.get("unit"), _number(rule.get("tail_s"))
    fps = _number(rule.get("fps"))
    if unit not in ("s", "frames") or tail_s is None or tail_s < 0:
        raise _broken("length rule with unit %r and extra %r", unit, rule.get("tail_s"))
    if unit == "frames" and (fps is None or fps <= 0):
        raise _broken("length rule in frames with fps %r", rule.get("fps"))
    node_id, name = rule["node_id"], rule.get("input")
    kind, opts = _number_input(workflow, node_id, name)
    limits = [opts]
    if unit == "frames" and isinstance(rule.get("grid"), dict):
        limits.append(_number_input(workflow, rule["grid"].get("node_id"), rule["grid"].get("input"))[1])

    sound_node = rule["sound_node_id"]
    sound_s = _played_seconds(_node(workflow, sound_node), _sound_seconds(
        _sound_file(workflow, sound_node, prepared), is_cancelled))
    value = length_value(sound_s, tail_s, unit, kind, fps, limits[-1])
    if unit == "s":
        low = _number(opts.get("min"))
        if low is not None and value < low:    # longer than asked still covers the sound
            value = math.ceil(low) if kind == "INT" else low
    tops = [t for t in (_number(o.get("max")) for o in limits) if t is not None]
    if tops and value > min(tops):
        raise MediaPrepError("sound_too_long", "%g" % value if value < 1e6 else int(value),
                             "%g" % min(tops), unit)
    _set_input(workflow, node_id, str(name), value)
    return {"sound_s": round(sound_s, 3), "length_used": value}


# --- the result ---------------------------------------------------------------
def clip_seconds(output_files) -> Optional[float]:
    """The length of the clip a render made (the longest one, when it saved
    several), or None when it made none or it cannot be read. Never raises."""
    found = []
    for desc in output_files or []:
        if not str((desc or {}).get("filename") or "").lower().endswith(_CLIP_EXTS):
            continue
        try:
            found.append(_probe(_resolve(desc, "output"), None, None)[3])
        except Exception as exc:  # noqa: BLE001 - a measurement never fails a finished job
            diag.warning("[Comcon] could not measure %s: %s", desc.get("filename"), exc)
    return round(max(found), 3) if found else None


def result_facts(source) -> dict:
    """The RESULT_FIELDS present in ``source`` (a dict, or its stored JSON text)."""
    if isinstance(source, str):
        try:
            source = json.loads(source)
        except ValueError as exc:
            diag.debug("[Comcon] unreadable stored result facts: %s", exc)
            return {}
    if not isinstance(source, dict):
        return {}
    return {k: source[k] for k in RESULT_FIELDS if source.get(k) is not None}
