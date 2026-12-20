"""
comcon-node/power_tools/containment.py
======================================
Containment-zone write-path resolver (SECURITY-CRITICAL).

resolve_model_write_path(model_type, filename) returns an absolute path that is
provably inside the folder_paths-resolved model directory for model_type, and
RAISES on anything else. This is a SECOND fence, independent of the output-dir
delete guard in connection/messages.py, and it fails closed: an unknown model
type, an absolute filename, a filename with a path separator or a parent
reference, or any resolved path that escapes the zone all raise ContainmentError.

The final containment proof copies the fail-closed pattern from the IMAGE_DELETE
guard in connection/messages.py: resolve both the zone root and the candidate,
then require the candidate to be a strict descendant of the root.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

# Model folder types this resolver may write into. Mirrors the set probed by
# core/telemetry.py and power_tools/disk.MODEL_FOLDER_TYPES so the write zone and
# the disk probe agree on which folders exist.
ALLOWED_MODEL_TYPES = (
    "checkpoints", "loras", "vae", "controlnet", "clip",
    "clip_vision", "unet", "diffusion_models", "embeddings",
    "upscale_models", "gguf",
)


class ContainmentError(Exception):
    """Raised when a write path cannot be proven inside the model zone."""


def _zone_root(model_type: str) -> Path:
    """Resolve the model directory for model_type via folder_paths (fail closed).

    Raises ContainmentError when the type is unknown, folder_paths is
    unavailable, or no existing directory is registered for the type.
    """
    if model_type not in ALLOWED_MODEL_TYPES:
        raise ContainmentError("unknown model_type: %r" % (model_type,))
    try:
        import folder_paths
    except Exception as exc:
        raise ContainmentError("folder_paths unavailable: %s" % (exc,))
    try:
        paths = folder_paths.get_folder_paths(model_type)
    except Exception as exc:
        raise ContainmentError(
            "cannot resolve folder for %r: %s" % (model_type, exc)
        )
    for p in paths or ():
        if p and os.path.isdir(p):
            return Path(p).resolve()
    raise ContainmentError(
        "no existing directory for model_type %r" % (model_type,)
    )


def resolve_model_write_path(model_type: str, filename: str) -> Path:
    """Return an absolute path inside the model dir for model_type (fail closed).

    Raises ContainmentError for: unknown model_type; a filename that is empty,
    not a string, absolute, contains a path separator, or contains a parent
    reference; and for any resolved path that escapes the zone root.
    """
    if not isinstance(filename, str) or not filename:
        raise ContainmentError("filename must be a non-empty string")
    if os.path.isabs(filename):
        raise ContainmentError(
            "filename must be relative, got absolute: %r" % (filename,)
        )
    if "/" in filename or "\\" in filename:
        raise ContainmentError(
            "filename must not contain a path separator: %r" % (filename,)
        )
    if filename == ".." or ".." in Path(filename).parts:
        raise ContainmentError(
            "filename must not contain a parent reference: %r" % (filename,)
        )

    root = _zone_root(model_type)
    candidate = (root / filename).resolve()

    # Fail-closed containment proof: the candidate must be a strict descendant of
    # the zone root. The root itself is never a valid write target for a file.
    contained = candidate != root and root in candidate.parents
    if not contained:
        raise ContainmentError(
            "resolved path %s escapes containment zone %s" % (candidate, root)
        )
    return candidate


def installed_model_path(model_type: str, filename: str) -> Optional[Path]:
    """The file ComfyUI itself would load for
    (model_type, filename), searched across EVERY folder ComfyUI registered for
    the type (extra_model_paths.yaml folders included) by ComfyUI's own
    folder_paths.get_full_path -- never a second path list. None when no folder
    holds it. Read-only (the download only hashes it). Raises ContainmentError
    for an unknown type, a non-bare filename, or folder_paths unavailable."""
    if model_type not in ALLOWED_MODEL_TYPES:
        raise ContainmentError("unknown model_type: %r" % (model_type,))
    if (not isinstance(filename, str) or not filename or os.path.isabs(filename)
            or "/" in filename or "\\" in filename or ".." in Path(filename).parts):
        raise ContainmentError("filename must be a bare file name: %r" % (filename,))
    try:
        import folder_paths
        found = folder_paths.get_full_path(model_type, filename)
    except Exception as exc:
        raise ContainmentError("cannot look up %r in ComfyUI's model folders: %s"
                               % (filename, exc))
    return Path(found) if found else None


#: ComfyUI folder kinds a VIDEO_LAST_FRAME / VIDEO_JOIN frame may name.
MEDIA_FOLDER_TYPES = ("output", "temp", "input")


def resolve_media_path(folder_type: str, subfolder: str, filename: str) -> Path:
    """Absolute path of ``subfolder/filename`` inside ComfyUI's output, temp or
    input folder (fail closed, same proof as resolve_model_write_path).

    Raises ContainmentError for: a folder_type other than output|temp|input; a
    filename that is empty, absolute, holds a path separator or a parent
    reference; an absolute subfolder or one with a parent reference; and any
    resolved path (symlinks followed) that is not a strict descendant of the
    folder root. The file need not exist.
    """
    if folder_type not in MEDIA_FOLDER_TYPES:
        raise ContainmentError("unknown folder_type: %r" % (folder_type,))
    if not isinstance(filename, str) or not filename:
        raise ContainmentError("filename must be a non-empty string")
    if (os.path.isabs(filename) or "/" in filename or "\\" in filename
            or ".." in Path(filename).parts):
        raise ContainmentError("filename must be a bare file name: %r" % (filename,))
    if not isinstance(subfolder, str):
        raise ContainmentError("subfolder must be a string")
    sub = subfolder.replace("\\", "/")
    if os.path.isabs(sub) or sub.startswith("/") or ".." in Path(sub).parts:
        raise ContainmentError("subfolder must stay inside the folder: %r" % (subfolder,))
    try:
        import folder_paths
        getter = {"output": folder_paths.get_output_directory,
                  "temp": folder_paths.get_temp_directory,
                  "input": folder_paths.get_input_directory}[folder_type]
        root = Path(getter()).resolve()
    except Exception as exc:
        raise ContainmentError("cannot resolve the %s folder: %s" % (folder_type, exc))
    candidate = (root / sub / filename).resolve()
    if candidate == root or root not in candidate.parents:
        raise ContainmentError(
            "resolved path %s escapes the %s folder %s" % (candidate, folder_type, root)
        )
    return candidate


if __name__ == "__main__":
    # No pytest harness for comcon-node: this self-test proves the resolver fails
    # closed. A fake folder_paths module gives the resolver a real on-disk zone
    # without requiring ComfyUI to be installed.
    import sys
    import tempfile
    import types

    failures = []

    zone = tempfile.mkdtemp(prefix="comcon-containment-selftest-")
    zone_resolved = Path(zone).resolve()
    fake = types.ModuleType("folder_paths")

    def _get_folder_paths(ftype, _zone=zone):
        return [_zone]

    fake.get_folder_paths = _get_folder_paths
    sys.modules["folder_paths"] = fake

    # 1. A normal filename resolves INSIDE the zone.
    try:
        resolved = resolve_model_write_path("checkpoints", "model.safetensors")
        expected = zone_resolved / "model.safetensors"
        assert resolved == expected, "%s != %s" % (resolved, expected)
        print("PASS: normal filename resolves inside zone -> %s" % resolved)
    except Exception as exc:
        failures.append("normal filename should resolve, got: %r" % (exc,))

    # 2. A traversal filename RAISES.
    try:
        resolve_model_write_path("checkpoints", "../etc/passwd")
        failures.append("traversal filename should have raised")
    except ContainmentError:
        print("PASS: traversal '../etc/passwd' raised ContainmentError")

    # 3. An unknown model_type RAISES.
    try:
        resolve_model_write_path("not_a_real_type", "model.safetensors")
        failures.append("unknown model_type should have raised")
    except ContainmentError:
        print("PASS: unknown model_type raised ContainmentError")

    # 4. An absolute path RAISES.
    try:
        resolve_model_write_path("checkpoints", "/etc/passwd")
        failures.append("absolute path should have raised")
    except ContainmentError:
        print("PASS: absolute path raised ContainmentError")

    if failures:
        print("SELF-TEST FAILED:")
        for f in failures:
            print("  - " + f)
        sys.exit(1)
    print("SELF-TEST OK: fails closed on traversal, unknown type, absolute path")
    sys.exit(0)
