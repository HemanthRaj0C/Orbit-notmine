"""
collector/proc_reader.py
────────────────────────
Snapshot per-process resource usage using psutil.
Cross-distro: no apt/dnf assumptions; xprintidle is optional.

Key design choices:
- psutil.process_iter() with explicit `attrs` list avoids re-fetching
  the same data twice (each attr fetched once per process).
- cpu_percent() with interval=None uses delta from last call — must be
  called in a loop (first call always returns 0.0; that's fine here
  because the monitor calls this every poll cycle).
- Foreground / idle detection lives in collector/desktop.py (X11 + Wayland).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import psutil

logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

# Processes we never want to report as "foreground" resource hogs
_KERNEL_PROCS = frozenset({"kthreadd", "ksoftirqd", "migration", "rcu_sched",
                            "rcu_bh", "watchdog", "kworker", "kdevtmpfs"})

# How long (ms) of idle time counts as "user is away from keyboard"
_IDLE_THRESHOLD_MS = 30_000   # 30 seconds

_probe = None


def _desktop():
    """Shared DesktopProbe (collector/desktop.py) — X11 + every major Wayland compositor."""
    global _probe
    if _probe is None:
        from collector.desktop import DesktopProbe
        _probe = DesktopProbe()
    return _probe


def get_idle_ms() -> int:
    """
    Milliseconds since the last user input (never negative).

    Delegates to collector/desktop.py (Mutter, org.freedesktop.ScreenSaver,
    xprintidle, input-IRQ counters).  Unknown → 0, i.e. "assume the user is
    active", which is the safe default (never wrongly throttle).

    The old /sys/class/backlight mtime heuristic was removed: sysfs mtimes are
    not updated by input and produced negative idle times.
    """
    v = _desktop().idle_ms()
    return max(0, int(v)) if v is not None else 0


def is_user_active() -> bool:
    """True if the user has interacted with the system recently."""
    return get_idle_ms() < _IDLE_THRESHOLD_MS


def get_active_window_pid() -> int | None:
    """
    PID owning the focused window, or None if it cannot be determined.
    Works on Hyprland, sway/i3, niri, KDE (kdotool), GNOME (Window Calls
    extension) and X11 (xdotool / xprop) — see collector/desktop.py.
    """
    fg = _desktop().foreground()
    return fg.pid if fg else None


# ── Process snapshot ──────────────────────────────────────────────────────────

_PSUTIL_ATTRS = [
    "pid", "name", "status",
    "cpu_percent",          # delta since last call — always call every cycle
    "num_threads",
    "io_counters",
]


def snapshot_processes(
    foreground_pid: int | None = None,
    min_cpu_pct: float = 0.0,
) -> list[dict[str, Any]]:
    """
    Return a list of per-process snapshots for all non-kernel processes.

    Each dict has:
        pid          : int
        name         : str
        status       : str   (psutil status string)
        cpu_pct      : float (% of one CPU core)
        num_threads  : int
        io_read_bytes: int   (cumulative, or 0 if unavailable)
        io_write_bytes: int
        io_bytes     : int   (io_read + io_write, cumulative DISK bytes)
        net_bytes    : int   (always 0: per-process network bytes are not
                              measurable without eBPF; kept for compatibility)
        is_foreground: bool  (True if pid matches the active window pid)
        event_type   : str   ('foreground' | 'idle')
    """
    results: list[dict[str, Any]] = []

    for proc in psutil.process_iter(_PSUTIL_ATTRS):
        try:
            info = proc.info
            name: str = info.get("name") or ""

            if name in _KERNEL_PROCS or not name:
                continue

            pid: int = info["pid"]
            cpu: float = info.get("cpu_percent") or 0.0

            # Skip processes with no CPU activity unless they are foreground
            if cpu < min_cpu_pct and pid != foreground_pid:
                continue

            io = info.get("io_counters")
            io_read  = io.read_bytes  if io else 0
            io_write = io.write_bytes if io else 0

            is_fg = (pid == foreground_pid)
            event_type = "foreground" if is_fg else "idle"

            results.append({
                "pid":            pid,
                "name":           name,
                "status":         info.get("status", "unknown"),
                "cpu_pct":        round(cpu, 2),
                "num_threads":    info.get("num_threads") or 1,
                "io_read_bytes":  io_read,
                "io_write_bytes": io_write,
                "io_bytes":       io_read + io_write,   # disk I/O, NOT network
                "net_bytes":      0,
                "is_foreground":  is_fg,
                "event_type":     event_type,
            })
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    return results


def get_system_cpu_pct() -> float:
    """System-wide CPU % (non-blocking, uses delta from last call)."""
    return psutil.cpu_percent(interval=None)


def get_system_memory() -> dict[str, int]:
    """Return virtual memory stats in bytes."""
    mem = psutil.virtual_memory()
    return {"total": mem.total, "available": mem.available, "used": mem.used}
