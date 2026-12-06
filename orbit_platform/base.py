"""
orbit_platform/base.py
──────────────────────
The OS seam: what the daemon needs from the operating system, as
`typing.Protocol`s, plus the `Capabilities` report and the `Platform` bundle.

Rule: this module (like model/, policy/, storage/, context/focus+store and
core/config) imports nothing OS-specific. The Linux implementations live in
orbit_platform/linux/ and are thin adapters around collector/, enforcer/ and
context/; Windows (Group 4) goes in orbit_platform/windows/.

Mirrors today's code:
  * fullscreen is not a separate source: the foreground probe reports it on
    the `Foreground` it returns (`Foreground.fullscreen`), so it is part of
    ForegroundSource. `Capabilities.fullscreen` says whether the active
    foreground provider can tell.
  * one Linux object (collector.desktop.DesktopProbe) is both the
    ForegroundSource and the IdleSource; `Platform.new_desktop` returns it.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Protocol, runtime_checkable

if TYPE_CHECKING:          # types only: never imported at run time
    from collector.appid import ProcInfo
    from collector.battery import BatteryReading
    from collector.desktop import Foreground
    from enforcer.audit import PowerSnapshot


# ── The enforcer's unit of work (the existing type; `enforcer.Target` is this) ─

@dataclass
class Target:
    """What to throttle: one app."""
    key: str
    name: str
    units: list[str] = field(default_factory=list)
    pids: list[int] = field(default_factory=list)
    cgroups: list[str] = field(default_factory=list)


# ── Sources ───────────────────────────────────────────────────────────────────

@runtime_checkable
class ProcessSource(Protocol):
    """Snapshot of the processes, with the fields the daemon groups into apps."""

    def snapshot(self) -> list[ProcInfo]:
        """pid, ppid, name, uid, cpu_pct (since the last call), io_bytes (delta
        since the last call), cgroup and (python only) cmdline per process."""
        ...


@runtime_checkable
class ForegroundSource(Protocol):
    """The focused window's pid (+ whether it is fullscreen); None = unknown."""
    env: dict[str, str]          # the desktop session's environment (audio, notifications)

    def foreground(self) -> Foreground | None: ...

    def capabilities(self) -> dict[str, str | None]:
        """{"foreground": provider or None, "idle": provider or None}."""
        ...


@runtime_checkable
class IdleSource(Protocol):
    def idle_ms(self) -> int | None:
        """Milliseconds since the last user input; None = unknown."""
        ...


@runtime_checkable
class AudioSource(Protocol):
    def playing_pids(self, env: dict[str, str] | None = None) -> set[int]:
        """PIDs with an audio stream that is playing (not corked)."""
        ...

    def backend(self) -> str:
        """Name of the audio backend for the health report, or "unavailable"."""
        ...


@runtime_checkable
class BatterySource(Protocol):
    def discover(self, configured: str | None = "auto") -> list[Path]:
        """Battery devices to read: the configured one, or every battery found."""
        ...

    def read(self, batteries: list[Path] | None = None) -> BatteryReading: ...


@runtime_checkable
class PressureSource(Protocol):
    def available(self) -> bool: ...

    def read(self) -> dict[str, Any]:
        """System resource pressure (cpu / memory / io); values None when unknown."""
        ...


# ── Enforcement, single instance, service manager ─────────────────────────────

@runtime_checkable
class EnforcerBackend(Protocol):
    """
    Applies and undoes restrictions on a `Target`, crash-safely (persist before
    apply, `reconcile` at startup) and with one restriction_events row each.
    The Linux backend is the `enforcer.Enforcer` facade itself.
    """

    def setup(self, net_iface: str | None = None) -> dict[str, Any]: ...
    def capabilities(self) -> dict[str, str]: ...
    def reconcile(self) -> int: ...
    def can_throttle(self, target: Target) -> str | None: ...
    def throttle(self, target: Target, snap: PowerSnapshot | None = None) -> str | None: ...
    def release(self, key: str, reason: str = "policy", snap: PowerSnapshot | None = None) -> bool: ...
    def release_all(self, reason: str = "shutdown", snap: PowerSnapshot | None = None) -> int: ...
    def shadow_throttle(self, target: Target, snap: PowerSnapshot | None = None) -> bool: ...
    def shadow_release(self, key: str, reason: str, snap: PowerSnapshot | None = None) -> bool: ...
    def shadow_release_all(self, reason: str, snap: PowerSnapshot | None = None) -> int: ...
    def throttled_keys(self) -> list[str]: ...
    def throttled_names(self) -> list[str]: ...
    def set_regret_window(self, minutes: float) -> None: ...
    def teardown(self, reason: str = "shutdown", snap: PowerSnapshot | None = None) -> None: ...


@runtime_checkable
class SingleInstance(Protocol):
    """One daemon per runtime dir: acquire() is non-blocking; writes our PID."""
    pid_path: Path

    def acquire(self) -> bool: ...
    def release(self) -> None: ...


@runtime_checkable
class ServiceHost(Protocol):
    """The OS service manager, as far as the tray and the benchmark use it."""

    def is_active(self, unit: str, timeout: float = 5) -> bool: ...
    def is_installed(self, unit: str, timeout: float = 5) -> bool: ...
    def restart_command(self, unit: str) -> list[str]: ...


# ── Capabilities ──────────────────────────────────────────────────────────────

CAPABILITY_NAMES = ("cpu_throttle", "io_throttle", "net_limit", "net_bytes", "foreground",
                    "idle", "audio", "fullscreen", "battery", "pressure")


@dataclass(frozen=True)
class Capabilities:
    """What Orbit can see and do on this machine. Every False has a reason."""
    cpu_throttle: bool = False
    io_throttle: bool = False
    net_limit: bool = False
    net_bytes: bool = False
    foreground: bool = False
    idle: bool = False
    audio: bool = False
    fullscreen: bool = False
    battery: bool = False
    pressure: bool = False
    reasons: dict[str, str] = field(default_factory=dict, hash=False, compare=True)

    def __post_init__(self) -> None:
        missing = [n for n in CAPABILITY_NAMES if not getattr(self, n) and not self.reasons.get(n)]
        if missing:
            raise ValueError(f"Capabilities: no reason given for unsupported {missing}")

    def items(self) -> Iterator[tuple[str, bool, str | None]]:
        """(name, supported, reason or None) in CAPABILITY_NAMES order."""
        for n in CAPABILITY_NAMES:
            ok = bool(getattr(self, n))
            yield n, ok, None if ok else self.reasons[n]

    def as_dict(self) -> dict[str, Any]:
        d = {f.name: getattr(self, f.name) for f in fields(self) if f.name != "reasons"}
        d["reasons"] = dict(self.reasons)
        return d


# ── The bundle ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Platform:
    """
    Everything OS-specific the daemon and the CLI use. Stateful pieces are
    factories, so two daemons (or tests) in one process never share state:

      new_process_source()                 fresh ProcessSource (per-PID I/O counters)
      new_desktop(fg_pref, idle_pref)      ForegroundSource + IdleSource (one object)
      new_enforcer(config, db_conn)        EnforcerBackend
      new_instance_lock(pid_path)          SingleInstance
      cleanup_restrictions(db_path, cfg)   undo restrictions a dead daemon left (→ count)
      capabilities(runtime_caps)           Capabilities from the daemon's health report

    Optional (None where the OS has a better mechanism, e.g. POSIX signals on Linux):
      watch_stop(stop_event, pid_path, done)  also set stop_event on an OS stop request
                                              (Windows: named event + console control events)
      request_stop(pid_path) -> bool          ask the daemon of that runtime dir to stop
      net_online() -> bool | None             any real network interface up (None = unknown);
                                              None here = context/signals reads /sys/class/net
    """
    name: str
    new_process_source: Callable[[], ProcessSource]
    new_desktop: Callable[..., Any]          # → ForegroundSource & IdleSource
    audio: AudioSource
    battery: BatterySource
    pressure: PressureSource
    new_enforcer: Callable[[dict[str, Any], sqlite3.Connection | None], EnforcerBackend]
    new_instance_lock: Callable[[Path], SingleInstance]
    service_host: ServiceHost
    cleanup_restrictions: Callable[[Path, dict[str, Any] | None], int]
    capabilities: Callable[..., Capabilities]
    watch_stop: Callable[..., Any] | None = None
    request_stop: Callable[[Path], bool] | None = None
    net_online: Callable[[], bool | None] | None = None
