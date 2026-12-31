"""A light copy of a joined film, for the first playback.

A film crosses this PC's upload before it can play in the app. The copy is small (480 px short side,
faststart) and lies in output/comcon_preview/<name>.preview.mp4; the film itself is not touched.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

PREVIEW_DIR = "comcon_preview"
MIN_FILM_BYTES = 4 * 1024 * 1024  # a smaller film is quick enough as it is
_SHORT_SIDE = 480
PREVIEW_TIMEOUT_S = 120  # past this the film goes without a copy


def preview_path(film: Path) -> Path:
    return Path(film).parent / PREVIEW_DIR / (Path(film).stem + ".preview.mp4")


def trash_preview(film, send2trash) -> None:
    """A deleted film takes its light copy with it. Never raises: the film is already in the trash."""
    from ..core.state import diag

    try:
        copy = preview_path(Path(film))
        if Path(film).suffix.lower() == ".mp4" and copy.is_file() and not copy.is_symlink():
            send2trash(str(copy))
    except Exception as exc:  # noqa: BLE001
        diag.warning("[Comcon] the preview copy of %s stays: %s", Path(film).name, exc)


def make_preview(film: Path, cancelled=lambda: False) -> Optional[str]:
    """Write the copy beside ``film``; its file name, or None (small film, stopped, or it failed).
    Never raises: a missing copy must not fail the join, the app then plays the film itself."""
    from ..core.state import diag

    film = Path(film)
    dest = preview_path(film)
    part = dest.with_name(dest.name + ".part")
    try:
        if film.stat().st_size < MIN_FILM_BYTES:
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not _transcode(film, part, cancelled):
            part.unlink(missing_ok=True)
            return None
        os.replace(part, dest)
        return dest.name
    except Exception as exc:  # noqa: BLE001 - the film is saved; only the copy is missing
        diag.warning("[Comcon] no preview copy for %s: %s", film.name, exc)
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def _transcode(src: Path, out_path: Path, cancelled) -> bool:
    import av

    with av.open(str(src)) as c:
        vs = c.streams.video[0]
        vw, vh = vs.codec_context.width, vs.codec_context.height
        scale = min(1.0, _SHORT_SIDE / min(vw, vh))  # the short side: an upright film stays 480 wide
        w, h = int(vw * scale) // 2 * 2, int(vh * scale) // 2 * 2
        audio = c.streams.audio[0] if c.streams.audio else None
        with av.open(str(out_path), "w", format="mp4", options={"movflags": "+faststart"}) as out:
            ov = out.add_stream("libx264", rate=vs.average_rate)
            cc = ov.codec_context
            cc.width, cc.height, cc.pix_fmt = w, h, "yuv420p"
            # a key frame every 12 frames and none out of order: the app drags through this copy, and a seek decodes from one
            cc.options = {"crf": "30", "preset": "veryfast", "g": "12", "bf": "0"}
            cc.thread_type = "FRAME"  # one slice per frame, as the join writes
            oa = resample = None
            if audio is not None:
                rate = audio.codec_context.sample_rate
                oa = out.add_stream("aac", rate=rate)
                oa.codec_context.layout = "stereo"
                resample = av.AudioResampler(format="fltp", layout="stereo", rate=rate)
            n = 0
            for packet in c.demux(*([vs, audio] if audio is not None else [vs])):
                if cancelled():
                    return False
                for frame in packet.decode():
                    if packet.stream.type == "video":
                        small = frame.reformat(width=w, height=h, format="yuv420p")
                        small.pts, small.time_base = n, 1 / vs.average_rate
                        n += 1
                        out.mux(ov.encode(small))
                    else:
                        for part in resample.resample(frame):
                            out.mux(oa.encode(part))
            out.mux(ov.encode(None))
            if oa is not None:
                for part in resample.resample(None):
                    out.mux(oa.encode(part))
                out.mux(oa.encode(None))
    return n > 0
