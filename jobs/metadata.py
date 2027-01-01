# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Comcon contributors
"""PNG metadata embedding + KSampler-param extraction for completed jobs.

Pure-stdlib helpers used by the post-completion path of monitor_comfyui_ws:

- _inject_png_text_chunks: write tEXt chunks into a PNG file's IHDR-adjacent
  position, in stdlib (struct + zlib.crc32). Per-chunk 64KB skip on overflow.
- _inject_png_text_chunk: convenience wrapper for the common case (single
  "comcon" key with a JSON-encoded value).
- _extract_ksamplers: best-effort walk of an API-format ComfyUI workflow
  to surface KSampler parameters (sampler_name / scheduler / steps / cfg /
  seed / width / height) for downstream display + telemetry.
- _embed_metadata_in_outputs: orchestrates the per-output-file PNG patching,
  reading ComfyUI's output directory via folder_paths.get_output_directory.

Kept separate from the ComfyUI execution / monitoring loop.
"""

from __future__ import annotations

import json
import os
import struct
import tempfile
import time
import zlib

from ..core.state import diag


def _inside(folder: str, path: str) -> bool:
    """True if `path`, with links and ".." resolved, is a file under `folder`."""
    try:
        root, real = os.path.realpath(folder), os.path.realpath(path)
        return real != root and os.path.commonpath([root, real]) == root
    except (OSError, ValueError):
        return False


__all__ = [
    "_inject_png_text_chunk",
    "_inject_png_text_chunks",
    "_extract_ksamplers",
    "_embed_metadata_in_outputs",
]


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# on Windows the atomic swap below is refused
# (PermissionError, WinError 5) while another handle holds the new PNG -- an
# antivirus scan or a reader of the fresh file. It lets go within moments, so a
# refused swap is retried for a few seconds before the embed is given up.
_REPLACE_RETRIES = 20
_REPLACE_RETRY_DELAY_S = 0.25
_REPLACE_RETRY_SLEEP = time.sleep


def _while_refused(op):
    """``op()``, tried again while Windows refuses it because another handle or a swap holds the file."""
    for attempt in range(_REPLACE_RETRIES):
        try:
            return op()
        except PermissionError:
            if attempt == _REPLACE_RETRIES - 1:
                raise
            _REPLACE_RETRY_SLEEP(_REPLACE_RETRY_DELAY_S)


def _replace_with_retry(tmp: str, filepath: str) -> None:
    _while_refused(lambda: os.replace(tmp, filepath))


def _read_bytes(filepath: str) -> bytes:
    with open(filepath, "rb") as f:
        return f.read()


def _inject_png_text_chunk(filepath: str, metadata: dict) -> None:
    """Inject a tEXt chunk with Comcon metadata into a PNG file. Pure stdlib."""
    _inject_png_text_chunks(filepath, {"comcon": json.dumps(metadata)})


def _inject_png_text_chunks(filepath: str, chunks: dict) -> None:
    """Inject multiple tEXt chunks into a PNG file after the IHDR chunk. Pure stdlib.

    ``chunks`` is a dict of {keyword: text_value}. Each key becomes a separate tEXt
    chunk. Chunks exceeding 64 KB are silently skipped per-chunk (not per-call).
    """
    # the read is refused too while another writer is swapping the file (Windows)
    png_data = _while_refused(lambda: _read_bytes(filepath))
    # NODE-2376: only ever patch a real PNG. The injector used to rewrite
    # whatever it read, so a read that landed while another writer had just
    # truncated the file (two runs of one job after a reconnect) wrote the
    # chunks alone -- an image destroyed on the user's disk.
    if png_data[:8] != _PNG_SIGNATURE or png_data[12:16] != b"IHDR":
        diag.warning(
            "[Comcon] %s is not a complete PNG (%d bytes); metadata not embedded, file left as is",
            os.path.basename(filepath), len(png_data),
        )
        return
    # Insert position: after PNG signature (8 bytes) + IHDR chunk (4 len + 4 type + 13 data + 4 crc = 25 bytes)
    insert_pos = 8 + 25
    packed_chunks = b""
    for keyword, text_value in chunks.items():
        keyword_bytes = keyword.encode("latin-1")
        text_bytes = text_value.encode("utf-8")
        chunk_data = keyword_bytes + b"\x00" + text_bytes
        if len(chunk_data) > 65536:
            diag.debug(
                "[Comcon] PNG tEXt chunk '%s' too large (%d bytes), skipping",
                keyword, len(chunk_data),
            )
            continue
        chunk_type = b"tEXt"
        chunk_crc = zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF
        packed_chunks += (
            struct.pack(">I", len(chunk_data))
            + chunk_type
            + chunk_data
            + struct.pack(">I", chunk_crc)
        )
    if not packed_chunks:
        return
    new_png = png_data[:insert_pos] + packed_chunks + png_data[insert_pos:]
    # NODE-2376: write a temp file next to it and swap it in (os.replace is
    # atomic on one filesystem), so no reader ever sees a half-written image.
    fd, tmp = tempfile.mkstemp(prefix=".comcon-", suffix=".png.tmp",
                               dir=os.path.dirname(os.path.abspath(filepath)))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(new_png)
        # mkstemp makes the file 0600; keep the image's own permissions.
        os.chmod(tmp, os.stat(filepath).st_mode & 0o7777)
        _replace_with_retry(tmp, filepath)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _extract_ksamplers(workflow: dict) -> list:
    """Extract KSampler parameters from a ComfyUI API-format workflow.

    Walks the workflow dict (node_id -> node definition) and finds all nodes
    whose class_type matches KSampler, KSamplerAdvanced, KSamplerSelect,
    SamplerCustom, or any class_type containing "ksampler" (case-insensitive).

    For each KSampler node, extracts: sampler_name, scheduler, steps, cfg,
    seed (or noise_seed), and width/height (from connected EmptyLatentImage node).

    Returns a list of dicts. Returns [] if none found. Never raises.
    """
    if not isinstance(workflow, dict):
        return []

    _KSAMPLER_EXACT = {"KSampler", "KSamplerAdvanced", "KSamplerSelect", "SamplerCustom"}

    result = []
    try:
        for node_id, node_def in workflow.items():
            if not isinstance(node_def, dict):
                continue
            class_type = node_def.get("class_type", "")
            if not isinstance(class_type, str):
                continue
            # Match exact names or any class_type containing "ksampler"
            if class_type not in _KSAMPLER_EXACT and "ksampler" not in class_type.lower():
                continue

            inputs = node_def.get("inputs") or {}
            if not isinstance(inputs, dict):
                continue

            entry: dict = {}

            # String params
            if "sampler_name" in inputs and isinstance(inputs["sampler_name"], str):
                entry["sampler_name"] = inputs["sampler_name"]
            if "scheduler" in inputs and isinstance(inputs["scheduler"], str):
                entry["scheduler"] = inputs["scheduler"]

            # Int params
            if "steps" in inputs and isinstance(inputs["steps"], (int, float)):
                entry["steps"] = int(inputs["steps"])

            # Float params
            if "cfg" in inputs and isinstance(inputs["cfg"], (int, float)):
                entry["cfg"] = float(inputs["cfg"])

            # Seed: try "seed" first, then "noise_seed"
            for seed_key in ("seed", "noise_seed"):
                if seed_key in inputs and isinstance(inputs[seed_key], (int, float)):
                    entry["seed"] = int(inputs[seed_key])
                    break

            # Resolution: follow latent_image connection to EmptyLatentImage node
            latent_ref = inputs.get("latent_image")
            if isinstance(latent_ref, list) and len(latent_ref) >= 1:
                latent_node_id = str(latent_ref[0])
                latent_node = workflow.get(latent_node_id)
                if isinstance(latent_node, dict):
                    latent_class = latent_node.get("class_type", "")
                    if latent_class in ("EmptyLatentImage", "EmptySD3LatentImage"):
                        latent_inputs = latent_node.get("inputs") or {}
                        if isinstance(latent_inputs, dict):
                            if "width" in latent_inputs and isinstance(latent_inputs["width"], (int, float)):
                                entry["width"] = int(latent_inputs["width"])
                            if "height" in latent_inputs and isinstance(latent_inputs["height"], (int, float)):
                                entry["height"] = int(latent_inputs["height"])

            result.append(entry)
    except Exception as exc:
        diag.debug("[Comcon] _extract_ksamplers failed (best-effort): %s", exc)

    return result


def _embed_metadata_in_outputs(
    output_filenames: list,
    job_id: str,
    job_meta: dict,
) -> None:
    """Embed Comcon metadata into all PNG output files — always, regardless of overrides.

    Each entry is a bare filename (in the output folder) or an output description
    {"filename", "subfolder", "type"}: the file is output_dir/<subfolder>/<filename>.
    Two Save nodes may write the same name into two subfolders; each file is written
    once, and a path seen twice is written once. Only "output" files are ours to
    change (a "temp" preview lives in ComfyUI's temp folder)."""
    # Resolve ComfyUI output directory
    try:
        from folder_paths import get_output_directory
        output_dir = get_output_directory()
    except Exception as exc:
        diag.warning("[Comcon] PNG metadata not embedded for job %s: ComfyUI output directory "
                     "unresolved (%s: %s)", job_id, type(exc).__name__, exc)
        return

    node_overrides = job_meta.get("node_overrides") or {}
    workflow_dict = job_meta.get("workflow") or {}

    # Extract KSampler params (best-effort — never blocks embed)
    ksamplers: list = []
    if workflow_dict:
        try:
            ksamplers = _extract_ksamplers(workflow_dict)
        except Exception as exc:
            diag.debug("[Comcon] KSampler extraction failed: %s", exc)

    comcon_chunk_value = json.dumps({
        "job_id": job_id,
        "workflow_name": job_meta.get("workflow_name", ""),
        "batch_label": job_meta.get("batch_label", ""),
        "node_overrides": node_overrides,
        "ksamplers": ksamplers,
        "created_at": job_meta.get("created_at", ""),
    })

    workflow_chunk_value = json.dumps(workflow_dict) if workflow_dict else None

    done: set = set()
    for entry in output_filenames:
        if isinstance(entry, dict):
            if (entry.get("type") or "output") != "output":
                continue
            filename = str(entry.get("filename") or "")
            subfolder = str(entry.get("subfolder") or "")
        else:
            filename, subfolder = str(entry or ""), ""
        if not filename.lower().endswith(".png"):
            continue
        filepath = os.path.normpath(os.path.join(output_dir, subfolder, filename))
        if filepath in done:
            continue
        done.add(filepath)
        if not _inside(output_dir, filepath):
            diag.warning("[Comcon] PNG metadata skipped, file is outside the output folder (job %s): %r",
                         job_id, filename)
            continue
        try:
            chunks: dict = {"comcon": comcon_chunk_value}
            if workflow_chunk_value:
                chunks["workflow"] = workflow_chunk_value
            _inject_png_text_chunks(filepath, chunks)
            diag.debug("[Comcon] Embedded metadata in %s", filename)
        except Exception as exc:
            # A miss is visible (it was DEBUG, so nobody saw it).
            diag.warning("[Comcon] PNG metadata not embedded in %s (job %s): %s: %s",
                         filename, job_id, type(exc).__name__, exc)
