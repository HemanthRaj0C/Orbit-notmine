"""
orbit_platform/
───────────────
The platform layer: everything OS-specific the daemon and the CLI use, behind
the Protocols in `base.py`.

    from orbit_platform import get_platform
    P = get_platform()                 # cached; linux | windows
    procs = P.new_process_source()

Detection uses `sys.platform` ("win32" → windows, anything else → linux, i.e.
today's POSIX code). `ORBIT_PLATFORM=linux|windows` overrides it (tests).

Not called `platform/`: that would shadow Python's stdlib `platform` module.
"""

from __future__ import annotations

import os
import sys
import threading

from orbit_platform.base import (CAPABILITY_NAMES, Capabilities, Platform,  # noqa: F401
                                 Target)

PLATFORM_NAMES = ("linux", "windows")

_lock = threading.Lock()
_cached: Platform | None = None


def detect() -> str:
    """Name of the platform to use: $ORBIT_PLATFORM, else from sys.platform."""
    forced = os.environ.get("ORBIT_PLATFORM", "").strip().lower()
    if forced:
        if forced not in PLATFORM_NAMES:
            raise ValueError(f"ORBIT_PLATFORM={forced!r}: expected one of {', '.join(PLATFORM_NAMES)}")
        return forced
    return "windows" if sys.platform == "win32" else "linux"


def _build(name: str) -> Platform:
    if name == "windows":
        from orbit_platform import windows
        return windows.build()
    from orbit_platform import linux
    return linux.build()


def get_platform() -> Platform:
    """The Platform for this machine, built once per process."""
    global _cached
    if _cached is None:
        with _lock:
            if _cached is None:
                _cached = _build(detect())
    return _cached


def _reset_cache() -> None:
    """Tests only: forget the cached Platform."""
    global _cached
    with _lock:
        _cached = None


__all__ = ["CAPABILITY_NAMES", "Capabilities", "PLATFORM_NAMES", "Platform", "Target", "detect",
           "get_platform"]
