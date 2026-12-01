"""ComfyUI runs this before torch and before any custom node is imported.

comcon-node 2.3.63: take the ComfyUI lease, the ONE owner of
"a ComfyUI is starting or running here" (ownership.claim), before anything heavy.
Loaded by path under ownership.MODULE_KEY so the node import shares the same lease.
The comcon_node package is not importable yet, and must not be. A broken claim never
stops ComfyUI from starting: the node import's ownership.ensure() decides again.
"""
import os as _os
import sys as _sys

try:
    import importlib.util as _ilu

    _path = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "runtime", "ownership.py")
    _spec = _ilu.spec_from_file_location("_comcon_ownership", _path)
    _mod = _ilu.module_from_spec(_spec)
    _sys.modules["_comcon_ownership"] = _mod
    try:
        _spec.loader.exec_module(_mod)
    except Exception:
        _sys.modules.pop("_comcon_ownership", None)   # never loaded: nothing held
        raise
    # Kept in sys.modules even if claim() raises: a lease it took stays visible
    # (Windows locks are per handle; a second instance would see its own lock).
    _verdict = _mod.claim()
except Exception:
    _verdict = None


def _drive_check(own) -> None:
    """DRIVE-MISSING-001 (2.3.66): before ComfyUI imports its custom nodes, wait
    (bounded) for a drive that held them / its models at the last good start, then
    say ONCE what is still missing (core/drive_wait.prestartup_check). Only the
    ComfyUI that owns this install."""
    dw = own._sibling("core/drive_wait.py", "drive_wait")
    main = getattr(_sys.modules.get("__main__"), "__file__", None) or (_sys.argv[0] if _sys.argv else "")
    dw.prestartup_check(own._data_dir(), main, getattr(_sys.modules.get("comfy.cli_args"), "args", None),
                        say=own._say_console)


if _verdict in ("won", "took_over"):
    try:
        _drive_check(_sys.modules["_comcon_ownership"])
    except Exception:
        pass                                    # never stop ComfyUI from starting
