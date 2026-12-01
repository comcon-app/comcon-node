"""Each checkpoint's model
architecture, read from the FILE itself, never guessed from its name.

The backend picks a render's default size from the checkpoint's family
(comi_registry.MODEL_FAMILIES ``native_size``, the ONE master of family ->
size). The family cannot be guessed from the FILE NAME: an SD1.5 fine-tune
whose name says nothing (``absoluteRealisticVision_v20``, ``dreamshaper_8``,
``epicrealism``) would render at SDXL's 1024 instead of 512.

What this reads -- ONLY the safetensors JSON header (an 8-byte little-endian
length, then that many bytes of JSON: tensor names, dtypes, shapes, and an
optional ``__metadata__`` map). The tensor data is never read and the model is
never loaded:

  1. the tensor-key / shape signature of the architecture -- STRUCTURAL, so it
     is definitive when it matches (metadata can survive a merge or conversion
     stale):
       flux  -- ``double_blocks.*`` + ``single_blocks.*`` (Flux transformer)
       sd35  -- ``joint_blocks.*`` (SD3 / SD3.5 MMDiT)
       sdxl  -- the UNet's ``label_emb`` or ``conditioner.embedders.*`` (SD-Turbo has
                the latter on a 1024-wide UNet: sd2_512)
       sd2   -- the OpenCLIP text encoder (``cond_stage_model.model.*``) or a
                1024-wide cross-attention context in the UNet
       sd15  -- the CLIP-L text encoder (``cond_stage_model.transformer.*``) or a
                768-wide cross-attention context in the UNet
  2. else ``__metadata__["modelspec.architecture"]`` (the Stability model-spec),
     then ``__metadata__["ss_base_model_version"]`` (kohya), when present;
  3. else unknown (None) -- the backend then falls back to the file name.

An unreadable / malformed / oversized header is logged ONCE per file version
(the result is cached) with the reason, then treated as unknown.

Trust boundary: paths come ONLY from ComfyUI's own
``folder_paths.get_full_path("checkpoints", name)`` -- nothing on the wire
names a path. A ``.safetensors`` symlink there is followed (as ComfyUI itself
does when it loads the model); at most its architecture id leaves the machine.

``.ckpt`` / ``.pt`` / ``.pth`` / ``.bin`` are Python pickles: unpickling runs
arbitrary code, so they are NEVER opened here -- always unknown (name fallback).

Results are cached per file by (absolute path, mtime_ns, size), so a registry
sync re-reads only files that changed.

The architecture ids are the backend's MODEL_FAMILIES ids; the backend contract
test (backend/tests/test_comi_size_unknown_family.py,
test_node_architecture_ids_are_exactly_the_sized_families_of_the_master) pins
ARCHITECTURES to that master so the two sides cannot drift.
"""
from __future__ import annotations

import json
import os
import re
import struct
import threading
from typing import Dict, Iterable, Optional, Tuple

# "sd2_512" is a VARIANT id of the sd2 family --
# the SD 2.x 512 base build, natively 512 (the backend's arch_variants row).
ARCHITECTURES: Tuple[str, ...] = ("sd15", "sd2", "sd2_512", "sdxl", "sd35", "flux")

SAFETENSORS_EXTS = (".safetensors", ".sft")
# The format allows up to 100 MB, but a real checkpoint's header (tensor names +
# shapes) is a few hundred KB; 16 MB bounds the read with a wide margin.
MAX_HEADER_BYTES = 16 * 1024 * 1024

_cache: Dict[str, Tuple[int, int, Optional[str]]] = {}
_stat_warned: set = set()   # paths whose stat failure was already logged
_cache_lock = threading.Lock()


def read_header_with_reason(path: str) -> Tuple[Optional[dict], Optional[str]]:
    """(parsed JSON header, None), or (None, why it is unreadable). Reads
    8 + header-length bytes and nothing else."""
    try:
        with open(path, "rb") as fh:
            prefix = fh.read(8)
            if len(prefix) != 8:
                return None, "file shorter than the 8-byte header length"
            (n,) = struct.unpack("<Q", prefix)
            if n <= 1 or n > MAX_HEADER_BYTES:
                return None, "header length %d outside 2..%d bytes" % (n, MAX_HEADER_BYTES)
            raw = fh.read(n)
            if len(raw) != n:
                return None, "header truncated (%d of %d bytes)" % (len(raw), n)
    except OSError as exc:
        return None, "I/O error: %s" % (exc.strerror or exc)
    try:
        header = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, "header is not JSON"
    if not isinstance(header, dict):
        return None, "header is not a JSON object"
    return header, None


def _warn_unreadable(path: str, reason: str) -> None:
    """Say which file and why -- once per file version (callers cache)."""
    from .state import diag
    diag.warning("[Comcon] checkpoint %s: %s; its architecture is unknown "
                 "(Comi falls back to the file name)", os.path.basename(path), reason)


def _from_metadata(meta: object) -> Optional[str]:
    if not isinstance(meta, dict):
        return None
    spec = str(meta.get("modelspec.architecture") or "").strip().lower()
    if spec:
        # Order matters: "stable-diffusion-xl-v1-base" contains "v1".
        if spec.startswith("flux"):
            return "flux"
        if "stable-diffusion-xl" in spec or spec.startswith("sdxl"):
            return "sdxl"
        if "stable-diffusion-v3" in spec or spec.startswith("sd3"):
            return "sd35"
        if "stable-diffusion-v2" in spec:
            return "sd2"
        if "stable-diffusion-v1" in spec:
            return "sd15"
    base = str(meta.get("ss_base_model_version") or "").strip().lower()
    if base:
        if base.startswith("sdxl"):
            return "sdxl"
        if base.startswith("flux"):
            return "flux"
        if re.match(r"sd_?v?3", base):
            return "sd35"
        if re.match(r"sd_?v?2", base):
            return "sd2"
        if re.match(r"sd_?v?1", base):
            return "sd15"
    return None


def _shape(header: dict, key: str) -> Optional[list]:
    entry = header.get(key)
    shape = entry.get("shape") if isinstance(entry, dict) else None
    return shape if isinstance(shape, list) else None


def _from_tensors(header: dict) -> Optional[str]:
    keys = [k for k in header if k != "__metadata__"]
    if any("double_blocks." in k for k in keys) and any("single_blocks." in k for k in keys):
        return "flux"
    if any("joint_blocks." in k for k in keys):
        return "sd35"
    if any(k.endswith("diffusion_model.label_emb.0.0.weight") for k in keys):
        return "sdxl"
    if any(k.startswith("conditioner.embedders.") for k in keys):
        # SD-Turbo is an SD2.1 UNet (1024 wide, trained at 512) saved with SDXL-style
        # text-encoder names; its own mark is the baked noise schedule.
        if _context_width(header, keys) == 1024:
            return "sd2_512" if "denoiser.sigmas" in keys else "sd2"
        return "sdxl"
    if any(k.startswith("cond_stage_model.model.") for k in keys):
        return "sd2"      # OpenCLIP ViT-H text encoder: SD2.x
    if any(k.startswith("cond_stage_model.transformer.") for k in keys):
        return "sd15"     # CLIP-L text encoder: SD1.x
    # A UNet-only file: the cross-attention context width tells SD1.x (768)
    # from SD2.x (1024).
    return {768: "sd15", 1024: "sd2"}.get(_context_width(header, keys))


def _context_width(header: dict, keys: list) -> Optional[int]:
    """The UNet's cross-attention context width, from its first attn2 key."""
    for k in keys:
        if k.endswith("attn2.to_k.weight") and "diffusion_model" in k:
            shape = _shape(header, k)
            return shape[1] if shape and len(shape) == 2 else None
    return None


def _sd2_variant(meta: object) -> str:
    """The 512 base and 768-v builds have identical
    tensors, so only the file's own model-spec splits them. Anything else
    (768-v, no metadata, kohya-only) stays "sd2"."""
    if isinstance(meta, dict):
        spec = str(meta.get("modelspec.architecture") or "").strip().lower()
        if spec.startswith("stable-diffusion-v2-512"):
            return "sd2_512"
    return "sd2"


def architecture_from_header(header: Optional[dict]) -> Optional[str]:
    """Architecture id (one of ARCHITECTURES) from a parsed header, or None."""
    if not isinstance(header, dict):
        return None
    # The structural signature is definitive; metadata breaks the tie only when
    # the tensors say nothing.
    meta = header.get("__metadata__")
    arch = _from_tensors(header) or _from_metadata(meta)
    return _sd2_variant(meta) if arch == "sd2" else arch


def architecture_of_file(path: str) -> Optional[str]:
    """The architecture of one checkpoint file, cached by (path, mtime, size).
    Never opens a pickle format; never raises."""
    if not str(path).lower().endswith(SAFETENSORS_EXTS):
        return None
    ap = os.path.abspath(path)
    try:
        st = os.stat(ap)
    except OSError as exc:
        with _cache_lock:
            first = ap not in _stat_warned
            _stat_warned.add(ap)
        if first:
            _warn_unreadable(ap, "cannot stat the file (%s)" % (exc.strerror or exc))
        return None
    sig = (st.st_mtime_ns, st.st_size)
    with _cache_lock:
        _stat_warned.discard(ap)
        hit = _cache.get(ap)
        if hit is not None and hit[:2] == sig:
            return hit[2]
    header, reason = read_header_with_reason(ap)
    if reason:
        _warn_unreadable(ap, reason)
    arch = architecture_from_header(header)
    with _cache_lock:
        _cache[ap] = (sig[0], sig[1], arch)
    return arch


def checkpoint_architectures(files: Iterable[Tuple[str, str]]) -> Dict[str, str]:
    """{checkpoint name -> architecture} for (name, absolute path) pairs; files
    whose architecture is unknown are left out (unknown == absent)."""
    out: Dict[str, str] = {}
    for name, path in files:
        arch = architecture_of_file(path)
        if arch:
            out[str(name)] = arch
    return out


def installed_checkpoint_architectures() -> Optional[Dict[str, str]]:
    """The architectures of every checkpoint ComfyUI lists (``folder_paths``,
    the same list ``/object_info`` serves), keyed by that SAME name. None when
    ComfyUI's model paths are not importable (outside ComfyUI). Never raises."""
    try:
        import folder_paths  # ComfyUI's own module
    except Exception:
        return None
    pairs = []
    try:
        for name in folder_paths.get_filename_list("checkpoints"):
            full = folder_paths.get_full_path("checkpoints", name)
            if full:
                pairs.append((name, full))
    except Exception:
        from .state import diag
        diag.exception("[Comcon] checkpoint architecture scan failed")
        return None
    return checkpoint_architectures(pairs)
