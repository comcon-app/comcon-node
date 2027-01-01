# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""A small picture of a clip, made when it is asked for, so a video tile can show before the film crosses
this PC's upload. Nothing is written to disk. No picture is not an error: the app then shows the tile as
it did before.
"""
from __future__ import annotations

import io
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional, Tuple

VIDEO_SUFFIXES = (".mp4", ".webm", ".mov", ".mkv")
LONG_SIDE = 320
QUALITY = 75
MIN_MEAN = 14.0       # darker than this is a black opening
MIN_DEVIATION = 12.0  # flatter than this has nothing to see
EARLY_SECONDS = (0.0, 0.5, 1.0, 2.0)
LATE_SHARES = (0.25, 0.5)
TIME_LIMIT_S = 15.0
# one at a time, on its own thread: a page full of tiles never competes with renders or jobs
POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="comcon-still")


def find_clip(root: str, filename: str, subfolder: str) -> Optional[Path]:
    """The asked film inside ``root``, or None. As ComfyUI's /view: a bare file name, a subfolder that stays inside."""
    if not filename or "\x00" in filename or "\x00" in subfolder:
        return None
    if filename != os.path.basename(filename) or "\\" in filename or ".." in filename:
        return None
    if Path(filename).suffix.lower() not in VIDEO_SUFFIXES:
        return None
    base = os.path.abspath(root)
    full = os.path.abspath(os.path.join(base, subfolder, filename))
    try:
        if os.path.commonpath((base, full)) != base or not os.path.isfile(full):
            return None
    except (ValueError, OSError):
        return None
    return Path(full)


def make_still(film: Path) -> Optional[Tuple[bytes, Tuple[int, int]]]:
    """(webp bytes, the film's own (width, height)), or None when the film cannot be read. Never raises."""
    from ..core.state import diag

    try:
        import av
        from PIL import ImageStat

        deadline = time.monotonic() + TIME_LIMIT_S
        with av.open(str(film)) as c:
            vs = c.streams.video[0]
            if vs.duration is not None:
                length = float(vs.duration * vs.time_base)
            else:
                length = (c.duration or 0) / av.time_base
            times = [t for t in EARLY_SECONDS if not length or t < length]
            times += [length * s for s in LATE_SHARES if length]
            best = None  # (deviation, picture)
            size = None
            for at in times:
                if time.monotonic() > deadline:
                    break
                frame = _frame_at(c, vs, at, deadline)
                if frame is None:
                    continue
                if getattr(frame, "rotation", 0) % 360:
                    return None  # a turned phone film: the browser turns it itself
                size = (frame.width, frame.height)
                scale = min(1.0, LONG_SIDE / max(size))
                img = frame.reformat(width=max(1, round(size[0] * scale)), height=max(1, round(size[1] * scale)),
                                     format="rgb24").to_image()
                stat = ImageStat.Stat(img.convert("L"))  # L = 0.299R + 0.587G + 0.114B
                mean, deviation = stat.mean[0], stat.stddev[0]
                if mean >= MIN_MEAN and deviation >= MIN_DEVIATION:
                    best = (deviation, img)
                    break
                if best is None or deviation > best[0]:
                    best = (deviation, img)
        if best is None:
            return None
        out = io.BytesIO()
        best[1].save(out, "WEBP", quality=QUALITY)
        return out.getvalue(), size
    except Exception as exc:  # noqa: BLE001 - no picture, the tile loads as before
        diag.warning("[Comcon] no still picture of %s: %s", Path(film).name, exc)
        return None


def _frame_at(container, stream, seconds: float, deadline: float):
    """The first frame at or after ``seconds``."""
    start = stream.start_time or 0
    container.seek(start + int(seconds / stream.time_base), stream=stream, backward=True)
    last = None
    for frame in container.decode(stream):
        last = frame
        if frame.pts is None or float((frame.pts - start) * stream.time_base) >= seconds - 1e-6:
            return frame
        if time.monotonic() > deadline:
            break
    return last
