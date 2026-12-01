"""RUN-LATENCY G: the latest ComfyUI preview frame of each running job, in RAM.

ComfyUI sends its sampler previews as binary WebSocket frames to the client id
that queued the prompt -- the job's own monitor socket (pipeline.py). The
monitor used to drop every binary frame, so the dashboard showed nothing until
the job finished.

The monitor now hands each binary frame to ``put``; ``get`` serves the newest
one to the backend relay (the TUNNEL route ``/comcon/job-preview``). Only the
LATEST frame per job is kept, only in memory, and a finished job's frame is
dropped (``drop``). Nothing is written to disk and nothing is pushed: the
browser pulls the frame through the relay while the job runs.

ComfyUI wire format (server.py, identical on 0.18.1 and 0.20.1):
  event 1 PREVIEW_IMAGE:  >I event | >I image type (1 JPEG, 2 PNG) | image bytes
  event 4 PREVIEW_IMAGE_WITH_METADATA:
                          >I event | >I json length | json (image_type mime) | image bytes
Any other binary event (TEXT = 3, unknown) is ignored.
"""
from __future__ import annotations

import json
import struct
import threading
import time
from collections import OrderedDict
from typing import Optional

from ..core.state import diag

# A preview is a small sampler image (ComfyUI caps it at 512 px); anything far
# bigger is not a preview and is not kept.
MAX_FRAME_BYTES = 2 * 1024 * 1024
# Running jobs on one worker at a time is 1; a few more cover a quick hand-over.
MAX_JOBS = 4

_EVENT_PREVIEW = 1
_EVENT_PREVIEW_WITH_METADATA = 4
_IMAGE_TYPES = {1: "image/jpeg", 2: "image/png"}
_ALLOWED_MIME = frozenset(_IMAGE_TYPES.values())

_lock = threading.Lock()
_frames: "OrderedDict[str, tuple[str, bytes, float]]" = OrderedDict()


def parse_frame(message: bytes) -> Optional[tuple[str, bytes]]:
    """(mime, image bytes) of a ComfyUI preview frame, or None for anything else."""
    if not isinstance(message, (bytes, bytearray)) or len(message) < 8:
        return None
    (event,) = struct.unpack(">I", message[:4])
    if event == _EVENT_PREVIEW:
        (kind,) = struct.unpack(">I", message[4:8])
        mime = _IMAGE_TYPES.get(kind)
        image = bytes(message[8:])
    elif event == _EVENT_PREVIEW_WITH_METADATA:
        (meta_len,) = struct.unpack(">I", message[4:8])
        if meta_len > len(message) - 8:
            return None
        try:
            meta = json.loads(bytes(message[8:8 + meta_len]).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        mime = meta.get("image_type") if isinstance(meta, dict) else None
        image = bytes(message[8 + meta_len:])
    else:
        return None
    if mime not in _ALLOWED_MIME or not image or len(image) > MAX_FRAME_BYTES:
        return None
    return mime, image


def put(job_id: str, message: bytes) -> bool:
    """Keep *message* as the job's newest preview when it is one. True if kept."""
    frame = parse_frame(message)
    if frame is None:
        return False
    with _lock:
        first = _frames.pop(str(job_id), None) is None
        _frames[str(job_id)] = (frame[0], frame[1], time.time())
        while len(_frames) > MAX_JOBS:
            _frames.popitem(last=False)
    if first:
        # Once per job: proves ComfyUI sends this job's previews.
        diag.info("[Comcon-Preview] job %s: first preview frame (%s, %d bytes)",
                  str(job_id)[:8], frame[0], len(frame[1]))
    return True


def get(job_id: str) -> Optional[tuple[str, bytes]]:
    with _lock:
        hit = _frames.get(str(job_id))
    return (hit[0], hit[1]) if hit else None


def drop(job_id: str) -> None:
    with _lock:
        _frames.pop(str(job_id), None)


# The cheapest ComfyUI preview method: a fixed latent -> RGB matrix, no model
# file needed (TAESD would need its decoder files on the worker).
PROMPT_PREVIEW_METHOD = "latent2rgb"


def prompt_extra_data() -> dict:
    """``extra_data`` for the job's /prompt POST: turn previews on for THIS prompt
    only when the user's ComfyUI runs without previews (its default,
    ``--preview-method none``). A user who chose a method keeps it. Outside a
    ComfyUI process (no ``latent_preview`` to read) nothing is asked."""
    try:
        import latent_preview  # ComfyUI's own module; comcon-node runs inside ComfyUI
        from comfy.cli_args import LatentPreviewMethod
    except Exception as exc:  # not inside ComfyUI (tests, a broken import)
        diag.debug("[Comcon-Preview] ComfyUI preview settings unreadable (%s); previews not requested", exc)
        return {}
    # default_preview_method is the launch setting; args.preview_method is
    # overwritten per prompt while one executes.
    if getattr(latent_preview, "default_preview_method", None) == LatentPreviewMethod.NoPreviews:
        return {"preview_method": PROMPT_PREVIEW_METHOD}
    return {}
