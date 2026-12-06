"""
context/signals.py
──────────────────
The per-cycle `Context` (task 3.2) and the cheap readers it is built from.

OBSERVATION ONLY: the daemon builds one Context per cycle and logs it
(context_samples, ≤ 1 row per minute). PolicyEngine does NOT consume it yet,
so it cannot change any decision.

Every reader is a plain file read under /sys or /proc (no subprocess) and
returns None when the signal does not exist on this machine (no PSI, no
battery, no network sysfs, …). Roots are parameters so tests use fake trees.

Other platforms (Windows) pass `pressure=` (the platform PressureSource's
reading, see `flatten_pressure`) and `online=` to build_context instead; the
battery always comes from the daemon's BatterySource reading.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from collector.psi_reader import _parse_psi_file

CGROUP_ROOT = Path("/sys/fs/cgroup")
NET_ROOT = Path("/sys/class/net")

# Screen lockers that run as their own process while the session is locked.
# (GNOME's and KDE's built-in lock screens live inside the shell; KDE's greeter
# is kscreenlocker_greet. GNOME's can't be seen from the process table.)
SCREEN_LOCKERS = frozenset({
    "hyprlock", "swaylock", "gtklock", "waylock", "i3lock", "i3lock-color", "physlock",
    "slock", "xsecurelock", "xlock", "light-locker", "kscreenlocker_greet", "betterlockscreen",
})

# Interfaces that being "up" says nothing about connectivity.
_VIRTUAL_PREFIXES = ("lo", "veth", "docker", "virbr", "br-", "vnet", "podman", "cni", "flannel")


@dataclass(frozen=True)
class Context:
    """One cycle's view of the machine and the user. None = unknown / unavailable."""
    ts: int
    on_ac: bool | None = None
    battery_pct: float | None = None
    power_w: float | None = None
    idle_s: float | None = None
    fg_app: str | None = None
    fullscreen: bool = False
    audio_pids: int = 0
    psi_cpu_some_avg10: float | None = None
    psi_cpu_some_avg60: float | None = None
    psi_mem_some_avg10: float | None = None
    psi_mem_some_avg60: float | None = None
    psi_mem_full_avg10: float | None = None
    psi_io_some_avg10: float | None = None
    psi_io_some_avg60: float | None = None
    net_online: bool | None = None
    hour_of_week: int = 0
    session_locked: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def as_row(self) -> dict[str, Any]:
        """Column → value for context_samples (booleans as 0/1, None kept)."""
        out = {}
        for k, v in asdict(self).items():
            out[k] = int(v) if isinstance(v, bool) else v
        return out


# ── Readers ──────────────────────────────────────────────────────────────────

_SYSFS = object()          # build_context(online=…) default: read /sys/class/net

_PSI_KEYS = ("psi_cpu_some_avg10", "psi_cpu_some_avg60", "psi_mem_some_avg10",
             "psi_mem_some_avg60", "psi_mem_full_avg10", "psi_io_some_avg10", "psi_io_some_avg60")


def read_psi(root: Path = CGROUP_ROOT) -> dict[str, float | None]:
    """
    System-wide PSI from <root>/{cpu,memory,io}.pressure as flat keys
    (psi_cpu_some_avg10, …, psi_mem_full_avg10). Missing file / no PSI → None.
    """
    out: dict[str, float | None] = {}
    for res, short in (("cpu", "cpu"), ("memory", "mem"), ("io", "io")):
        data = _parse_psi_file(root / f"{res}.pressure") or {}
        some = data.get("some") or {}
        out[f"psi_{short}_some_avg10"] = some.get("avg10")
        out[f"psi_{short}_some_avg60"] = some.get("avg60")
        if res == "memory":
            out["psi_mem_full_avg10"] = (data.get("full") or {}).get("avg10")
    return out


def flatten_pressure(reading: dict[str, Any] | None) -> dict[str, float | None]:
    """
    A PressureSource reading ({"cpu": {"avg10", "avg60", …} | None, "memory": …,
    "io": …}; "full" sub-dicts optional) as read_psi()'s flat keys.
    """
    reading = reading or {}
    out: dict[str, float | None] = {}
    for res, short in (("cpu", "cpu"), ("memory", "mem"), ("io", "io")):
        data = reading.get(res) or {}
        some = data.get("some", data) if isinstance(data, dict) else {}
        out[f"psi_{short}_some_avg10"] = (some or {}).get("avg10")
        out[f"psi_{short}_some_avg60"] = (some or {}).get("avg60")
        if res == "memory":
            out["psi_mem_full_avg10"] = ((data.get("full") if isinstance(data, dict) else None)
                                         or {}).get("avg10")
    return out


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def net_online(root: Path = NET_ROOT) -> bool | None:
    """
    True if any real (non-loopback, non-bridge, non-veth) interface has
    operstate "up"; False if none; None if /sys/class/net can't be read.
    """
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return None
    for name in names:
        if name.startswith(_VIRTUAL_PREFIXES):
            continue
        d = root / name
        if (d / "bridge").exists():
            continue
        if _read(d / "operstate") == "up":
            return True
    return False


def hour_of_week(ts: float) -> int:
    """0 = Monday 00:00–00:59 local time … 167 = Sunday 23:00–23:59."""
    t = datetime.fromtimestamp(ts)
    return t.weekday() * 24 + t.hour


def session_locked(proc_names: Iterable[str]) -> bool:
    """True if a screen-locker process is running (names from the cycle's snapshot)."""
    return any((n or "").lower() in SCREEN_LOCKERS for n in proc_names)


def build_context(*, now: float, battery: Any = None, idle_ms: int | None = None,
                  fg_app: str | None = None, fullscreen: bool = False,
                  audio_count: int = 0, locked: bool = False,
                  psi_root: Path = CGROUP_ROOT, net_root: Path = NET_ROOT,
                  pressure: dict[str, float | None] | None = None,
                  online: Any = _SYSFS) -> Context:
    """
    Assemble a Context from values the daemon already has + cheap sysfs reads.
    `pressure` (flat psi_* keys) and `online` replace the sysfs reads when given
    (platforms without /sys).
    """
    on_ac = getattr(battery, "on_ac", None)
    return Context(
        ts=int(now),
        on_ac=None if on_ac is None else bool(on_ac),
        battery_pct=getattr(battery, "percent", None),
        power_w=getattr(battery, "power_w", None),
        idle_s=None if idle_ms is None else round(max(0, idle_ms) / 1000.0, 1),
        fg_app=None if locked else fg_app,
        fullscreen=bool(fullscreen) and not locked,
        audio_pids=int(audio_count),
        net_online=net_online(net_root) if online is _SYSFS else online,
        hour_of_week=hour_of_week(now),
        session_locked=bool(locked),
        **(read_psi(psi_root) if pressure is None else {k: pressure.get(k) for k in _PSI_KEYS}),
    )


# ── Per-unit (cgroup) pressure — only used for restricted units (debug CLI) ──

def unit_cgroup_path(unit: str, uid: int | None = None, root: Path = CGROUP_ROOT) -> Path | None:
    """
    The cgroup directory of a systemd --user unit (app-….scope / ….service),
    searched under user@UID.service's slices. None if not found.
    """
    if not unit or "/" in unit or unit.startswith("."):
        return None
    uid = os.getuid() if uid is None else uid
    base = root / "user.slice" / f"user-{uid}.slice" / f"user@{uid}.service"
    for pattern in (unit, f"*.slice/{unit}", f"*.slice/*.slice/{unit}"):
        try:
            for hit in base.glob(pattern):
                if hit.is_dir():
                    return hit
        except OSError:
            continue
    return None


def cgroup_pressure(path: Path | str) -> dict[str, float | None]:
    """
    PSI of one cgroup (its cpu/memory/io.pressure files): flat keys like
    read_psi(). All None if the cgroup is gone or has no PSI files.
    """
    path = Path(path)
    if not path.is_dir():
        return dict.fromkeys(_PSI_KEYS)
    return read_psi(path)
