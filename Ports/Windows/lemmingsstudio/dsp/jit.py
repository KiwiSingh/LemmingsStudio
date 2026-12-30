"""Numba JIT shim.

All per-sample DSP loops are written as plain Python functions decorated with
`@njit`. With numba installed (the shipping configuration) they compile to
native code and release the GIL; without it they still run (slowly), which
keeps unit tests and exotic platforms working.

The compile cache lives in %LOCALAPPDATA%/LemmingsStudio/numba-cache so the
frozen app only JIT-compiles on first launch.
"""
from __future__ import annotations

import os
import sys

if "NUMBA_CACHE_DIR" not in os.environ:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".cache")
    os.environ["NUMBA_CACHE_DIR"] = os.path.join(base, "LemmingsStudio", "numba-cache")

try:  # pragma: no cover - exercised implicitly
    if os.environ.get("LEMMINGS_DISABLE_JIT") == "1":
        raise ImportError("JIT disabled by LEMMINGS_DISABLE_JIT")
    import numba  # noqa: F401
    from numba import njit as _njit

    HAVE_NUMBA = True

    def njit(fn=None, **kw):
        kw.setdefault("cache", True)
        kw.setdefault("nogil", True)
        kw.setdefault("fastmath", False)
        if fn is None:
            return lambda f: _njit(**kw)(f)
        return _njit(**kw)(fn)

except Exception:  # ImportError or broken llvmlite
    HAVE_NUMBA = False

    def njit(fn=None, **kw):
        if fn is None:
            return lambda f: f
        return fn


def jit_status() -> str:
    if HAVE_NUMBA:
        import numba
        return f"numba {numba.__version__} (cache: {os.environ.get('NUMBA_CACHE_DIR')})"
    return "pure-Python DSP fallback (numba unavailable — realtime playback will be limited)"
