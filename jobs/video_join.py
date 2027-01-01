# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""VIDEO_LAST_FRAME and VIDEO_JOIN (GUYLIST-1211 7-A, node 2.3.101).

Two video jobs done with PyAV on files that already sit in
this PC's ComfyUI output / temp / input folders. The node NEVER fetches a URL:
the backend stages a cloud clip into ComfyUI's input folder first. Every path
goes through power_tools.containment.resolve_media_path (fail closed). Frames
and codes: connection/protocol.py (VIDEO_* catalog). Errors reach the backend as
one fixed code in VIDEO_JOIN_ERROR_CODES, never a traceback.

A repeated VIDEO_JOIN job_id is the SAME join: while it runs the repeat is
ignored; after it finished OK the stored result is sent again (the file is the
same, output_name is fixed); after a node restart it runs again and replaces the
same output_name through a .part file, so there is never a second file.
"""
from __future__ import annotations

import os
import re
import threading
import time
from collections import OrderedDict, deque
from fractions import Fraction
from typing import Callable, Iterator, Optional

from ..core.state import diag
from .film_preview import PREVIEW_TIMEOUT_S, make_preview, preview_path
from ..power_tools.containment import ContainmentError, resolve_media_path

MAX_TOTAL_S = 600.0                  # joined length cap
MAX_CLIP_BYTES = 512 * 1024 * 1024   # per source clip
JOIN_TIMEOUT_S = 1800.0
LAST_FRAME_TIMEOUT_S = 60.0
CROSSFADE_S = 0.5
FADE_BLACK_S = 0.25                  # each side of the seam: 0.5 s through black
SAMPLE_RATE = 44100
_BETWEEN = ("cut", "crossfade", "fade_black")
# even loudness (2.3.121): every clip's sounding parts are brought to one level
EVEN_LEVEL_DB = -19.0                # about -16 LUFS for speech, the usual level for web video
EVEN_MAX_GAIN_DB = 12.0              # never turn a clip up or down by more
EVEN_SILENT_DB = -45.0               # a clip quieter than this is silence: left as it is
_LIMIT_FROM = 0.8                    # peaks above this are bent, never clipped
# quality -> (x264 crf, preset) for the RE-ENCODE path. "original" first tries a
# stream copy (no decode) when the clips match and the seam is a plain cut.
_QUALITY = {"original": (18, "veryfast"), "high": (14, "medium"), "smaller": (28, "medium")}

_lock = threading.Lock()
_active: dict[str, threading.Event] = {}
_done: "OrderedDict[str, dict]" = OrderedDict()   # finished joins: ok result or None
_DONE_KEEP = 64
_run_lock = threading.Lock()         # one encode at a time on this PC


class _JoinError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _open_clip(path):
    import av
    return av.open(str(path))


def _av_errors():
    import av
    base = getattr(getattr(av, "error", None), "FFmpegError", None) or getattr(av, "AVError", Exception)
    return (base, OSError, ValueError)


def _vstart(vs) -> float:
    return float(vs.start_time * vs.time_base) if vs.start_time is not None else 0.0


def _resolve(entry: dict, default_type="input") -> "os.PathLike":
    try:
        p = resolve_media_path(str(entry.get("type") or entry.get("folder_type") or default_type),
                               str(entry.get("subfolder") or ""), str(entry.get("filename") or ""))
    except ContainmentError as exc:
        diag.warning("[Comcon] video job refused: %s", exc)
        raise _JoinError("outside_allowed")
    if not p.is_file():
        raise _JoinError("not_found")
    if p.stat().st_size > MAX_CLIP_BYTES:
        raise _JoinError("too_large")
    return p


def _probe(path, start_s, end_s):
    """(fps, width, height, seconds in the trim) of one clip; decode_failed if unreadable."""
    try:
        with _open_clip(path) as c:
            vs = c.streams.video[0]
            fps = float(vs.average_rate or vs.guessed_rate or 24)
            dur = float(vs.duration * vs.time_base) if vs.duration else (
                (c.duration or 0) / 1_000_000.0)
            w, h = vs.codec_context.width, vs.codec_context.height
    except IndexError:
        raise _JoinError("decode_failed")
    except _av_errors() as exc:
        diag.warning("[Comcon] video job cannot read %s: %s", path, exc)
        raise _JoinError("decode_failed")
    lo = max(0.0, float(start_s or 0.0))
    hi = min(dur, float(end_s)) if end_s is not None else dur
    return fps, w, h, max(0.0, hi - lo)


def _clip_frames(path, start_s, end_s, fps, size, cancel, deadline) -> Iterator["numpy.ndarray"]:  # noqa: F821
    """RGB frames of one trimmed clip at ``fps``, letterboxed into ``size``."""
    import numpy as np
    W, H = size
    lo = max(0.0, float(start_s or 0.0))
    try:
        c = _open_clip(path)
    except _av_errors():
        raise _JoinError("decode_failed")
    with c:
        vs = c.streams.video[0]
        base = _vstart(vs)
        if lo > 0:
            try:
                c.seek(int((lo + base) / vs.time_base), stream=vs, backward=True)
            except _av_errors():
                pass
        step, n, cur, last_t, src_fps = 1.0 / fps, 0, None, 0.0, float(vs.average_rate or fps)
        try:
            for fr in c.decode(vs):
                if cancel.is_set():
                    raise _JoinError("cancelled")
                if time.monotonic() > deadline:
                    raise _JoinError("timeout")
                t = float(fr.pts * vs.time_base) - base - lo if fr.pts is not None else last_t + 1 / src_fps
                if t < -1e-6:
                    continue
                if end_s is not None and t + lo >= float(end_s) - 1e-6:
                    break
                while cur is not None and (n + 0.5) * step < t:
                    yield cur
                    n += 1
                cur, last_t = _letterbox(fr, W, H, np), t
            end_t = last_t + 1 / src_fps
            while cur is not None and (n + 0.5) * step < end_t:
                yield cur
                n += 1
        except _JoinError:
            raise
        except _av_errors() as exc:
            diag.warning("[Comcon] video job decode failed for %s: %s", path, exc)
            raise _JoinError("decode_failed")


def _letterbox(fr, W, H, np):
    sc = min(W / fr.width, H / fr.height)
    w, h = max(2, int(fr.width * sc) // 2 * 2), max(2, int(fr.height * sc) // 2 * 2)
    arr = fr.reformat(width=w, height=h, format="rgb24").to_ndarray()
    if (w, h) == (W, H):
        return arr
    out = np.zeros((H, W, 3), np.uint8)
    y, x = (H - h) // 2, (W - w) // 2
    out[y:y + h, x:x + w] = arr
    return out


_AUDIO_CHUNK = 1 << 16               # samples per streamed audio block (about 1.5 s)


def _has_audio(path) -> bool:
    try:
        with _open_clip(path) as c:
            return bool(c.streams.audio)
    except _av_errors():
        return False


def _zeros(n):
    import numpy as np
    for s in range(0, n, _AUDIO_CHUNK):
        yield np.zeros((2, min(_AUDIO_CHUNK, n - s)), np.float32)


def _stereo(stream):
    """What turns one audio stream's frames into float32 (2, n) at SAMPLE_RATE. A mono
    stream is copied to both sides at its own level, as the app's browser join does;
    PyAV's own mono to stereo step turns it down by 3 dB."""
    import av
    import numpy as np
    mono = stream.codec_context.channels == 1
    rs = av.AudioResampler(format="fltp", layout="mono" if mono else "stereo", rate=SAMPLE_RATE)

    def run(frame):
        for o in rs.resample(frame):
            arr = o.to_ndarray()
            yield np.repeat(arr, 2, axis=0) if mono else arr

    return run


def _clip_audio_iter(path, start_s, end_s, seconds, skip_s, cancel, deadline) -> Iterator["numpy.ndarray"]:  # noqa: F821
    """Yield float32 (2, n) blocks at SAMPLE_RATE: the trim of one clip, cut or
    padded with silence to ``seconds``, minus its first ``skip_s``. Streams the
    decode, so only one block is in RAM; cancel and the deadline are checked
    for every decoded frame. A clip with no audio, or a decode that dies part
    way, becomes silence for the rest."""
    import av
    n_want = int(round(seconds * SAMPLE_RATE))
    first = int(round(skip_s * SAMPLE_RATE))
    lo = int(max(0.0, float(start_s or 0.0)) * SAMPLE_RATE)
    w0, w1 = lo + first, lo + n_want         # window of the decoded stream to keep
    sent, pos = 0, 0
    todo = max(0, n_want - first)

    def window(arr):
        nonlocal pos
        a0, pos = pos, pos + arr.shape[1]
        i, j = max(w0, a0) - a0, min(w1, pos) - a0
        return arr[:, i:j] if j > i else None

    def check():
        if cancel.is_set():
            raise _JoinError("cancelled")
        if time.monotonic() > deadline:
            raise _JoinError("timeout")

    try:
        with _open_clip(path) as c:
            if c.streams.audio:
                st = c.streams.audio[0]
                resample = _stereo(st)
                for fr in c.decode(st):
                    check()
                    for arr in resample(fr):
                        blk = window(arr)
                        if blk is not None:
                            sent += blk.shape[1]
                            yield blk.astype("float32", copy=False)
                    if pos >= w1:
                        break
                if pos < w1:
                    for arr in resample(None):
                        blk = window(arr)
                        if blk is not None:
                            sent += blk.shape[1]
                            yield blk.astype("float32", copy=False)
    except _av_errors():
        pass
    check()
    yield from _zeros(max(0, todo - sent))


def _seam(clips, i, between) -> str:
    """How clip ``i`` comes in: its own "between" (2.3.121), else the whole join's."""
    return clips[i].get("between") or between


def _even_gain(cl, cancel, deadline) -> float:
    """What brings this clip's sounding parts to EVEN_LEVEL_DB; 1 for a clip that is silence."""
    import numpy as np
    size = SAMPLE_RATE * 2 // 5
    powers, held = [], np.zeros((2, 0), np.float32)
    for blk in _clip_audio_iter(cl["path"], cl["start_s"], cl["end_s"], cl["seconds"], 0.0, cancel, deadline):
        held = np.concatenate([held, blk], axis=1)
        while held.shape[1] >= size:
            powers.append(float(np.mean(np.square(held[:, :size], dtype=np.float64))))
            held = held[:, size:]
    if held.shape[1]:
        powers.append(float(np.mean(np.square(held, dtype=np.float64))))
    loud = [p for p in powers if p > 10 ** (EVEN_SILENT_DB / 10)]
    if not loud:
        return 1.0
    gate = 0.1 * sum(loud) / len(loud)   # the pauses between words do not count
    loud = [p for p in loud if p >= gate]
    level = 10 * np.log10(sum(loud) / len(loud))
    gain_db = max(-EVEN_MAX_GAIN_DB, min(EVEN_MAX_GAIN_DB, EVEN_LEVEL_DB - level))
    return float(10 ** (gain_db / 20))


def _leveled(blocks, gain) -> Iterator["numpy.ndarray"]:  # noqa: F821
    """The blocks at ``gain``, peaks bent under full scale; None = as they are."""
    if gain is None:
        yield from blocks
        return
    import numpy as np
    room = 0.99 - _LIMIT_FROM
    for blk in blocks:
        out = blk * gain
        over = np.abs(out) > _LIMIT_FROM
        if over.any():
            out = np.where(over, np.sign(out) * (_LIMIT_FROM + room * np.tanh((np.abs(out) - _LIMIT_FROM) / room)), out)
        yield out.astype(np.float32)


def _audio_blocks(clips, fps, between, skip, cancel, deadline) -> Iterator["numpy.ndarray"]:  # noqa: F821
    """The joined audio as blocks, following the same seams as the video. Only
    the last seam-length of samples is held back, never the whole track."""
    import numpy as np
    def length(kind):
        return int(round((CROSSFADE_S if kind == "crossfade" else FADE_BLACK_S) * SAMPLE_RATE))

    hold = np.zeros((2, 0), np.float32)
    last = len(clips) - 1
    for i, cl in enumerate(clips):
        skip_s = (1.0 / fps) if (i > 0 and skip) else 0.0
        it = _leveled(_clip_audio_iter(cl["path"], cl["start_s"], cl["end_s"], cl["seconds"], skip_s, cancel,
                                       deadline), cl.get("gain"))
        after = _seam(clips, i + 1, between) if i < last else "cut"
        keep = length(after) if after != "cut" else 0
        seam = _seam(clips, i, between) if i > 0 else "cut"
        T = length(seam)
        buf = np.zeros((2, 0), np.float32)
        if i > 0 and seam in ("crossfade", "fade_black"):
            head = np.zeros((2, 0), np.float32)
            for blk in it:                    # the first seam-length of this clip
                head = np.concatenate([head, blk], axis=1)
                if head.shape[1] >= T:
                    break
            if seam == "crossfade":
                m = min(hold.shape[1], head.shape[1])
                if hold.shape[1] > m:
                    yield hold[:, :hold.shape[1] - m]
                a = (np.arange(m, dtype=np.float32) + 1) / (m + 1)
                # The blended part is out for good (the video does the same): it
                # never joins the held-back tail, so a clip shorter than the seam
                # is not blended a second time against the next clip.
                if m:
                    yield hold[:, hold.shape[1] - m:] * (1 - a) + head[:, :m] * a
                buf = head[:, m:]
            else:
                m1, m2 = hold.shape[1], min(T, head.shape[1])
                if m1:
                    yield hold * np.linspace(1, 0, m1, dtype=np.float32)
                head = head.copy()
                head[:, :m2] *= np.linspace(0, 1, m2, dtype=np.float32)
                buf = head
        else:
            if hold.shape[1]:
                yield hold
        for blk in it:
            buf = np.concatenate([buf, blk], axis=1) if buf.shape[1] else blk
            if buf.shape[1] > keep:
                yield buf[:, :buf.shape[1] - keep]
                buf = buf[:, buf.shape[1] - keep:]
        if buf.shape[1] > keep:
            yield buf[:, :buf.shape[1] - keep]
            buf = buf[:, buf.shape[1] - keep:]
        hold = buf
    if hold.shape[1]:
        yield hold


# --- a sound track over the whole film (2.3.113) ------------------------------
def _track_of(data: dict) -> Optional[dict]:
    """The frame's ``soundtrack``, checked and resolved, or None when there is none."""
    raw = data.get("soundtrack")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise _JoinError("not_found")

    def number(key, top):
        v = raw.get(key)
        return min(float(top), max(0.0, float(v))) if isinstance(v, (int, float)) else 0.0

    path = _resolve(raw)
    if not _has_audio(path):
        raise _JoinError("decode_failed")
    both = number("fade_s", 60)  # 2.3.113 app: one fade for both ends
    return {"path": path, "gain": number("track_volume", 100) / 100.0,
            "clip_gain": number("clip_volume", 100) / 100.0,
            "fade_in_s": number("fade_in_s", 60) if "fade_in_s" in raw else both,
            "fade_out_s": number("fade_out_s", 60) if "fade_out_s" in raw else both}


def _looped_audio(path, cancel, deadline) -> Iterator["numpy.ndarray"]:  # noqa: F821
    """The track's samples as float32 (2, n) blocks, starting again each time it ends."""
    while True:
        got = 0
        try:
            with _open_clip(path) as c:
                st = c.streams.audio[0]
                resample = _stereo(st)
                for fr in c.decode(st):
                    if cancel.is_set():
                        raise _JoinError("cancelled")
                    if time.monotonic() > deadline:
                        raise _JoinError("timeout")
                    for arr in resample(fr):
                        got += arr.shape[1]
                        yield arr.astype("float32", copy=False)
                for arr in resample(None):
                    got += arr.shape[1]
                    yield arr.astype("float32", copy=False)
        except _av_errors() as exc:
            diag.warning("[Comcon] video job cannot read the sound track %s: %s", path, exc)
            raise _JoinError("decode_failed")
        if not got:
            raise _JoinError("decode_failed")


def _with_track(blocks, track, clip_gain, cancel, deadline) -> Iterator["numpy.ndarray"]:  # noqa: F821
    """The clips' joined sound plus the track. The track fades in at the start and
    out at the end of the film; the same sum as the app's browser join. Only the
    last fade-out length is held back, to know where the film ends."""
    import numpy as np
    fade_in = int(round(track["fade_in_s"] * SAMPLE_RATE))
    fade_out = int(round(track["fade_out_s"] * SAMPLE_RATE))
    source = _looped_audio(track["path"], cancel, deadline)
    spare = np.zeros((2, 0), np.float32)
    own, under = spare, spare
    at = 0                                    # film sample of the first held one

    def mix(a, b, start, total=None):
        gain = np.full(a.shape[1], track["gain"], np.float32)
        pos = np.arange(start, start + a.shape[1], dtype=np.float32)
        env = np.ones(a.shape[1], np.float32)
        if fade_in:
            env = np.minimum(env, pos / fade_in)
        if fade_out and total is not None:
            env = np.minimum(env, (total - pos) / fade_out)
        gain *= np.clip(env, 0.0, 1.0)
        return np.clip(a * clip_gain + b * gain, -1.0, 1.0).astype(np.float32)

    for blk in blocks:
        n = blk.shape[1]
        while spare.shape[1] < n:
            spare = np.concatenate([spare, next(source)], axis=1)
        own = np.concatenate([own, blk], axis=1)
        under = np.concatenate([under, spare[:, :n]], axis=1)
        spare = spare[:, n:]
        ready = own.shape[1] - fade_out
        if ready > 0:
            yield mix(own[:, :ready], under[:, :ready], at)
            own, under = own[:, ready:], under[:, ready:]
            at += ready
    if own.shape[1]:
        yield mix(own, under, at, total=at + own.shape[1])


def _sound_blocks(clips, fps, between, skip, sound, track, cancel, deadline) -> Iterator["numpy.ndarray"]:  # noqa: F821
    """The film's sound: the clips' own, or with a track the mix of both. Sound
    "none" with a track leaves the track alone (the clips at volume 0)."""
    blocks = _audio_blocks(clips, fps, between, skip, cancel, deadline)
    if track is None:
        return blocks
    return _with_track(blocks, track, track["clip_gain"] if sound == "keep" else 0.0, cancel, deadline)


def _add_audio_stream(out):
    a_st = out.add_stream("aac", rate=SAMPLE_RATE)
    a_st.codec_context.layout = "stereo"
    return a_st


def _timeline(clips, fps, size, between, skip, cancel, deadline):
    """Yield the joined RGB frames, streaming; only the seam tail is buffered."""
    import numpy as np
    def length(kind):
        if kind == "cut":
            return 0
        return max(1, round((CROSSFADE_S if kind == "crossfade" else FADE_BLACK_S) * fps))

    tail: list = []
    for i, cl in enumerate(clips):
        it = _clip_frames(cl["path"], cl["start_s"], cl["end_s"], fps, size, cancel, deadline)
        if i > 0 and skip:
            next(it, None)
        seam = _seam(clips, i, between) if i > 0 else "cut"
        T = length(seam)
        if seam == "crossfade":
            head = [f for _, f in zip(range(len(tail)), it)]
            m = min(len(tail), len(head))
            for j in range(m):
                a = (j + 1) / (m + 1)
                yield (tail[j].astype(np.float32) * (1 - a) + head[j].astype(np.float32) * a).astype(np.uint8)
            for f in tail[m:]:
                yield f
        elif seam == "fade_black":
            for j, f in enumerate(tail):
                yield (f.astype(np.float32) * ((len(tail) - 1 - j) / len(tail))).astype(np.uint8)
            head = [f for _, f in zip(range(T), it)]
            for j, f in enumerate(head):
                yield (f.astype(np.float32) * (j / T)).astype(np.uint8)
        buf: deque = deque()
        keep = length(_seam(clips, i + 1, between)) if i < len(clips) - 1 else 0
        for f in it:
            buf.append(f)
            if len(buf) > keep:
                yield buf.popleft()
        tail = list(buf)
    # tail of the final clip is empty by construction (keep == 0)


def _encode_audio(out, a_st, blocks, cancel, deadline) -> Iterator[float]:
    """Feed the streamed blocks to the AAC encoder in 1024-sample frames; the
    last frame is padded with silence. Cancel and the deadline are checked
    per block. A generator: after each block it says how many seconds are in,
    so the caller writes the sound beside the picture, not after it."""
    import av
    import numpy as np
    pend, pts = np.zeros((2, 0), np.float32), 0

    def push(blk):
        nonlocal pts
        af = av.AudioFrame.from_ndarray(np.ascontiguousarray(blk), format="fltp", layout="stereo")
        af.sample_rate, af.pts = SAMPLE_RATE, pts
        pts += 1024
        for pkt in a_st.encode(af):
            out.mux(pkt)

    for blk in blocks:
        if cancel.is_set():
            raise _JoinError("cancelled")
        if time.monotonic() > deadline:
            raise _JoinError("timeout")
        pend = np.concatenate([pend, blk], axis=1) if pend.shape[1] else blk
        n = pend.shape[1] // 1024 * 1024
        for s0 in range(0, n, 1024):
            push(pend[:, s0:s0 + 1024])
        pend = pend[:, n:].copy()
        yield pts / SAMPLE_RATE
    if pend.shape[1]:
        push(np.pad(pend, ((0, 0), (0, 1024 - pend.shape[1]))))
    for pkt in a_st.encode():
        out.mux(pkt)


#: The index goes to the front of the file, so a player can start before it has all of it.
_MP4_OPTIONS = {"movflags": "+faststart"}


def _finish(out) -> None:
    """Close a film that is complete. The index is written here, so a failure (a full disk) is a
    broken film, never a finished one."""
    try:
        out.close()
    except _av_errors():
        raise _JoinError("encode_failed")


def _encode_join(clips, fps, size, opts, out_part, cancel, deadline, progress, track=None) -> dict:
    import av
    import numpy as np
    W, H = size
    between, sound, quality, skip = opts
    crf, preset = _QUALITY.get(quality, _QUALITY["original"])
    has_audio = track is not None or (sound == "keep" and any(_has_audio(c["path"]) for c in clips))
    est = max(1, int(sum(c["seconds"] for c in clips) * fps))
    frames_out, last_pct = 0, -1
    try:
        out = av.open(str(out_part), "w", format="mp4", options=_MP4_OPTIONS)
    except _av_errors():
        raise _JoinError("encode_failed")
    try:
        rate = Fraction(fps).limit_denominator(1001)
        vs = out.add_stream("libx264", rate=rate)
        cc = vs.codec_context
        cc.width, cc.height, cc.pix_fmt = W, H, "yuv420p"
        cc.thread_type = "FRAME"  # one slice per frame, like the clips: PyAV's default cuts one per thread
        cc.options = {"crf": str(crf), "preset": preset}
        a_st = feed = None
        if has_audio:
            a_st = _add_audio_stream(out)
            feed = _encode_audio(out, a_st, _sound_blocks(clips, fps, between, skip, sound, track, cancel, deadline),
                                 cancel, deadline)
        sound_s = 0.0
        tb = 1 / rate
        for arr in _timeline(clips, fps, size, between, skip, cancel, deadline):
            if cancel.is_set():
                raise _JoinError("cancelled")
            if time.monotonic() > deadline:
                raise _JoinError("timeout")
            try:
                fr = av.VideoFrame.from_ndarray(arr, format="rgb24")
                fr.pts, fr.time_base = frames_out, tb
                for pkt in vs.encode(fr.reformat(format="yuv420p")):
                    out.mux(pkt)
                while feed is not None and sound_s < frames_out / fps:
                    sound_s = next(feed, float("inf"))
            except _av_errors():
                raise _JoinError("encode_failed")
            frames_out += 1
            pct = min(99, int(frames_out * 100 / est))
            if pct != last_pct:
                last_pct = pct
                progress("join", pct)
        try:
            for pkt in vs.encode():
                out.mux(pkt)
            for _ in feed or ():
                pass
        except _av_errors():
            raise _JoinError("encode_failed")
        _finish(out)
    finally:
        try:
            out.close()
        except _av_errors():
            pass
    if frames_out == 0:
        raise _JoinError("decode_failed")
    return {"frames": frames_out}


# --- stream copy ("Original (fastest)") ----------------------------------------
class _NoCopy(Exception):
    """The clips cannot be joined without re-encoding; the caller re-encodes."""


def _sig(c):
    cc = c.streams.video[0].codec_context
    sig = ["v", cc.name, cc.width, cc.height, str(cc.pix_fmt),
           str(c.streams.video[0].average_rate), str(c.streams.video[0].time_base),
           bytes(cc.extradata or b"")]
    if c.streams.audio:
        ac = c.streams.audio[0].codec_context
        sig += ["a", ac.name, ac.sample_rate, str(ac.layout.name if ac.layout else ""),
                str(c.streams.audio[0].time_base), bytes(ac.extradata or b"")]
    return sig


def _copy_plan(clips):
    """[(lo_s, hi_s|None)] per clip and whether the clips carry audio, or _NoCopy.
    Needs: every clip the same codec, size, rate, parameter sets and audio layout;
    a trim must start and end on a keyframe (the FE snaps trims to keyframes)."""
    first, plan = None, []
    for cl in clips:
        try:
            with _open_clip(cl["path"]) as c:
                sig = _sig(c)
                if first is None:
                    first = sig
                elif sig != first:
                    raise _NoCopy("clips differ")
                vs = c.streams.video[0]
                base = _vstart(vs)
                keys, last_end = [], 0.0
                for pk in c.demux(vs):
                    if pk.pts is None:
                        continue
                    t = float(pk.pts * vs.time_base) - base
                    last_end = max(last_end, t + float((pk.duration or 0) * vs.time_base))
                    if pk.is_keyframe:
                        keys.append(t)
        except _av_errors() as exc:
            raise _NoCopy(str(exc))
        tol = 0.5 / max(cl["fps"], 1)
        s, e = cl["start_s"], cl["end_s"]
        lo = 0.0
        if s:
            lo = min(keys, key=lambda k: abs(k - float(s)), default=None)
            if lo is None or abs(lo - float(s)) > tol:
                raise _NoCopy("trim start is not a keyframe")
        hi = None
        if e is not None and float(e) < last_end - tol:
            hi = min(keys, key=lambda k: abs(k - float(e)), default=None)
            if hi is None or abs(hi - float(e)) > tol:
                raise _NoCopy("trim end is not a keyframe")
        cl["copy_s"] = (hi if hi is not None else last_end) - lo
        plan.append((lo, hi))
    return plan, "a" in first


def _copy_join(clips, plan, with_audio, out_part, cancel, deadline, progress,
               sound="keep", track=None) -> dict:
    """Remux the clips' packets, no decode: pts/dts shifted to follow each other."""
    import av
    try:
        out = av.open(str(out_part), "w", format="mp4", options=_MP4_OPTIONS)
    except _av_errors():
        raise _JoinError("encode_failed")
    try:
        with _open_clip(clips[0]["path"]) as c0:
            ov = out.add_stream_from_template(c0.streams.video[0])
            oa = out.add_stream_from_template(c0.streams.audio[0]) if with_audio else None
        feed, sound_s = None, 0.0
        if track is not None:
            # the picture's packets are copied; the sound is mixed and written anew beside them
            spans = [{**cl, "start_s": lo, "end_s": hi, "seconds": cl["copy_s"]}
                     for cl, (lo, hi) in zip(clips, plan)]
            feed = _encode_audio(out, _add_audio_stream(out),
                                 _sound_blocks(spans, spans[0]["fps"], "cut", False, sound, track, cancel, deadline),
                                 cancel, deadline)
        t0, done = 0.0, 0.0
        total = sum(cl["seconds"] for cl in clips) or 1.0
        for cl, (lo, hi) in zip(clips, plan):
            with _open_clip(cl["path"]) as c:
                vs = c.streams.video[0]
                base = _vstart(vs)
                if lo:
                    c.seek(int((lo + base) / vs.time_base), stream=vs, backward=True)
                streams = [vs] + ([c.streams.audio[0]] if with_audio else [])
                dv = da = None
                v_lo = v_hi = None
                for pk in c.demux(*streams):
                    if pk.pts is None or pk.dts is None:
                        continue
                    if cancel.is_set():
                        raise _JoinError("cancelled")
                    if time.monotonic() > deadline:
                        raise _JoinError("timeout")
                    st = pk.stream
                    is_v = st.type == "video"
                    t = float(pk.pts * st.time_base) - (base if is_v else 0.0)
                    if t < lo - 1e-4 or (hi is not None and t >= hi - 1e-4):
                        continue
                    if is_v:
                        if dv is None:
                            dv = int(round(t0 / st.time_base)) - pk.dts
                        pk.pts += dv
                        pk.dts += dv
                        pk.stream = ov
                        end = t + float((pk.duration or 0) * st.time_base)
                        v_lo = t if v_lo is None else min(v_lo, t)
                        v_hi = end if v_hi is None else max(v_hi, end)
                    else:
                        if da is None:
                            da = int(round((t0 - lo) / st.time_base))
                        pk.pts += da
                        pk.dts += da
                        pk.stream = oa
                    out.mux(pk)
                    while feed is not None and is_v and sound_s < t0 + t - lo:
                        sound_s = next(feed, float("inf"))
            if v_hi is None:
                raise _JoinError("decode_failed")
            t0 += v_hi - v_lo
            done += cl["seconds"]
            progress("join", min(99, int(done * 100 / total)))
        for _ in feed or ():
            pass
        _finish(out)
    except _av_errors():
        raise _JoinError("encode_failed")
    finally:
        try:
            out.close()
        except _av_errors():
            pass
    return {"seconds": t0}


# --- frames ---------------------------------------------------------------
def _pick(value, allowed, default):
    return value if value in allowed else default


def _safe_id(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(raw))[:80] or "x"


def _code_of(exc: BaseException) -> str:
    if isinstance(exc, _JoinError):
        return exc.code
    if isinstance(exc, ImportError):
        return "av_missing"
    diag.exception("[Comcon] video job failed unexpectedly")
    return "unexpected_error"


def _send(send, payload: dict) -> None:
    try:
        send(payload)
    except Exception as exc:
        diag.debug("[Comcon] %s send failed: %s", payload.get("type"), exc)


def _last_frame(data: dict, send: Callable[[dict], object]) -> None:
    rid = str(data.get("request_id") or "")
    try:
        import av  # noqa: F401
        path = _resolve({"type": data.get("folder_type"), "subfolder": data.get("subfolder"),
                         "filename": data.get("filename")})
        at = data.get("at_s")
        at = float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else None
        deadline = time.monotonic() + LAST_FRAME_TIMEOUT_S
        try:
            with _open_clip(path) as c:
                vs = c.streams.video[0]
                base = _vstart(vs)
                dur = float(vs.duration * vs.time_base) if vs.duration else (c.duration or 0) / 1e6
                seek_to = max(0.0, (at if at is not None else dur - 2.0))
                if seek_to > 0:
                    try:
                        c.seek(int((seek_to + base) / vs.time_base), stream=vs, backward=True)
                    except _av_errors():
                        pass
                pick, pick_t = None, 0.0
                for fr in c.decode(vs):
                    if time.monotonic() > deadline:
                        raise _JoinError("timeout")
                    t = (float(fr.pts * vs.time_base) - base) if fr.pts is not None else pick_t
                    if at is not None and t > at + 1e-3 and pick is not None:
                        break
                    pick, pick_t = fr, t
                if pick is None:
                    raise _JoinError("decode_failed")
                img = pick.to_image()
        except IndexError:
            raise _JoinError("decode_failed")
        except _av_errors() as exc:
            diag.warning("[Comcon] VIDEO_LAST_FRAME cannot read %s: %s", path, exc)
            raise _JoinError("decode_failed")
        name = "comcon_lastframe_%s.png" % _safe_id(rid)
        dest = resolve_media_path("temp", "", name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        img.save(str(dest), "PNG")
        _send(send, {"type": "VIDEO_LAST_FRAME_RESULT", "request_id": rid, "ok": True,
                     "filename": name, "subfolder": "", "folder_type": "temp",
                     "width": img.width, "height": img.height, "at_s": round(pick_t, 4),
                     "error": None})
    except BaseException as exc:  # noqa: BLE001 - always answer the request
        _send(send, {"type": "VIDEO_LAST_FRAME_RESULT", "request_id": rid, "ok": False,
                     "error": _code_of(exc)})


def _run_join(data: dict, send, cancel: threading.Event) -> Optional[dict]:
    job_id = str(data.get("job_id") or "")

    def progress(step, pct):
        _send(send, {"type": "VIDEO_JOIN_PROGRESS", "job_id": job_id, "step": step,
                     "percent": int(max(0, min(100, pct)))})

    progress("fetch", 0)
    between = _pick(data.get("between"), _BETWEEN, "cut")
    sound = _pick(data.get("sound"), ("keep", "none"), "keep")
    quality = _pick(data.get("quality"), tuple(_QUALITY), "original")
    skip = bool(data.get("skip_repeated_frame"))
    name = str(data.get("output_name") or "")
    if not name.lower().endswith(".mp4"):
        name += ".mp4"
    out_final = resolve_media_path("output", "", name)  # ContainmentError -> outside_allowed
    raw = data.get("clips")
    if not isinstance(raw, list) or not raw:
        raise _JoinError("not_found")
    clips = []
    for e in raw:
        if not isinstance(e, dict):
            raise _JoinError("not_found")
        path = _resolve(e)
        s, en = e.get("start_s"), e.get("end_s")
        fps, w, h, sec = _probe(path, s, en)
        if cancel.is_set():
            raise _JoinError("cancelled")
        clips.append({"path": path, "start_s": s, "end_s": en, "fps": fps, "w": w, "h": h, "seconds": sec,
                      "between": _pick(e.get("between"), _BETWEEN, None) if clips else None})
    if sum(c["seconds"] for c in clips) > MAX_TOTAL_S:
        raise _JoinError("too_long")
    track = _track_of(data)
    fps = clips[0]["fps"] if 1 <= clips[0]["fps"] <= 120 else 24.0
    size = (max(2, clips[0]["w"] // 2 * 2), max(2, clips[0]["h"] // 2 * 2))
    part = out_final.with_name(out_final.name + ".part")
    deadline = time.monotonic() + JOIN_TIMEOUT_S
    while not _run_lock.acquire(timeout=2.0):  # another join is encoding: wait, stoppable
        if cancel.is_set():
            raise _JoinError("cancelled")
        progress("fetch", 0)
    even = bool(data.get("even_loudness")) and sound == "keep"
    try:
        try:
            info = None
            if even:  # under the lock: it decodes every clip's sound
                for cl in clips:
                    cl["gain"] = _even_gain(cl, cancel, deadline)
                    progress("fetch", 0)
            cuts = all(_seam(clips, i, between) == "cut" for i in range(1, len(clips)))
            if quality == "original" and cuts and not skip and not even:
                try:
                    plan, has_a = _copy_plan(clips)
                    info = _copy_join(clips, plan, has_a and sound == "keep" and track is None, part,
                                      cancel, deadline, progress, sound, track)
                except _NoCopy as why:
                    diag.debug("[Comcon] join %s re-encodes: %s", job_id, why)
            if info is None:
                info = _encode_join(clips, fps, size, (between, sound, quality, skip), part,
                                    cancel, deadline, progress, track)
            if cancel.is_set():
                raise _JoinError("cancelled")
            progress("save", 99)
            os.replace(part, out_final)
        except BaseException:
            try:
                part.unlink()
            except OSError:
                pass
            raise
    finally:
        _run_lock.release()
    give_up = time.monotonic() + PREVIEW_TIMEOUT_S
    preview = make_preview(out_final, lambda: cancel.is_set() or time.monotonic() > give_up)
    if cancel.is_set():  # Stop while the copy was written: a stopped join saves nothing
        for made in (preview_path(out_final), out_final):
            try:
                made.unlink()
            except OSError:
                pass
        raise _JoinError("cancelled")
    progress("save", 100)
    secs = info["seconds"] if "seconds" in info else info["frames"] / fps
    return {"type": "VIDEO_JOIN_RESULT", "job_id": job_id, "ok": True, "filename": out_final.name,
            "subfolder": "", "folder_type": "output", "duration_s": round(secs, 3),
            "width": size[0], "height": size[1], "fps": round(fps, 3),
            "size_bytes": out_final.stat().st_size, "preview_filename": preview, "error": None}


def _join_thread(data: dict, send, cancel: threading.Event) -> None:
    job_id = str(data.get("job_id") or "")
    ok = None
    try:
        ok = _run_join(data, send, cancel)
        result = ok
    except ContainmentError:
        result = {"type": "VIDEO_JOIN_RESULT", "job_id": job_id, "ok": False, "error": "outside_allowed"}
    except BaseException as exc:  # noqa: BLE001 - always answer the job
        result = {"type": "VIDEO_JOIN_RESULT", "job_id": job_id, "ok": False, "error": _code_of(exc)}
    with _lock:
        _active.pop(job_id, None)
        _done[job_id] = ok
        while len(_done) > _DONE_KEEP:
            _done.popitem(last=False)
    _send(send, result)


def start_last_frame(data: dict, send) -> None:
    rid = _safe_id(data.get("request_id") or "")
    threading.Thread(target=_last_frame, args=(data, send), daemon=True,
                     name="comcon-video-lf-%s" % rid[:8]).start()


def start_join(data: dict, send) -> None:
    job_id = str(data.get("job_id") or "")
    if not job_id:
        diag.warning("[Comcon] VIDEO_JOIN without job_id ignored")
        return
    with _lock:
        if job_id in _active:
            return  # the same join is already running
        prev = _done.get(job_id)
        if prev is not None:
            try:
                same = resolve_media_path("output", "", prev["filename"]).is_file()
            except ContainmentError:
                same = False
            if same:
                _send(send, prev)  # finished earlier: same file, same answer
                return
        ev = threading.Event()
        _active[job_id] = ev
    threading.Thread(target=_join_thread, args=(data, send, ev), daemon=True,
                     name="comcon-video-join-%s" % _safe_id(job_id)[:8]).start()


def cancel_join(job_id: str) -> bool:
    """True when job_id is a join (running or recently finished): the caller then
    skips the render cancel path, so a join stop never pauses chaining."""
    with _lock:
        ev = _active.get(job_id)
        if ev is not None:
            ev.set()
            return True
        return job_id in _done
