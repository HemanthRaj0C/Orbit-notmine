"""
orbit_platform/windows/capabilities.py
──────────────────────────────────────
Windows `Capabilities`, from the daemon's health report (cpu, network,
foreground, idle, audio: what it detected at run time) plus a local battery
check. Same rules as Linux: without a heartbeat the run-time capabilities are
"unknown"; every unsupported one carries a reason.
"""

from __future__ import annotations

from typing import Any, Callable

from orbit_platform.base import Capabilities

_NO_HEARTBEAT = "unknown: the daemon has not reported yet (no heartbeat)"
CPU_BACKEND = "ecoqos"                    # EcoQoS + BELOW_NORMAL priority class
CPU_DISABLED = "disabled"
DISABLED_REASON = ("Windows enforcement is disabled (enforcer.windows.enabled: false); "
                   "the daemon only observes (shadow)")
IO_REASON = ("not on Windows: EcoQoS + priority class lower CPU only "
             "(per-process I/O priority needs undocumented APIs)")
NET_LIMIT_REASON = "per-app network limiting is not supported on Windows"
NET_BYTES_REASON = "per-app network byte accounting is not implemented (events.net_bytes stays NULL)"


def windows_capabilities(runtime: dict[str, Any] | None = None, *,
                         battery_pct: float | None = None,
                         battery_found: Callable[[], bool] | None = None,
                         psi_available: Callable[[], bool] | None = None) -> Capabilities:
    if battery_found is None:
        from orbit_platform.windows.sources import WindowsBatterySource
        battery_found = lambda: bool(WindowsBatterySource().discover("auto"))   # noqa: E731
    from orbit_platform.windows.sources import PRESSURE_UNAVAILABLE

    caps: dict[str, bool] = {}
    why: dict[str, str] = {}

    def put(name: str, ok: bool, reason: str) -> None:
        caps[name] = bool(ok)
        if not ok:
            why[name] = reason

    if runtime is None:
        for n in ("cpu_throttle", "foreground", "idle", "audio", "fullscreen"):
            put(n, False, _NO_HEARTBEAT)
    else:
        cpu = runtime.get("cpu")
        put("cpu_throttle", cpu == CPU_BACKEND,
            DISABLED_REASON if cpu == CPU_DISABLED
            else f"EcoQoS is not available (backend: {cpu or 'unknown'})")
        fg = runtime.get("foreground")
        put("foreground", bool(fg), "GetForegroundWindow is not available in this session")
        put("idle", bool(runtime.get("idle")), "GetLastInputInfo is not available in this session")
        audio = runtime.get("audio")
        put("audio", bool(audio) and audio != "unavailable",
            "WASAPI audio sessions could not be listed")
        put("fullscreen", fg == "win32",
            "no foreground detection" if not fg
            else f"the '{fg}' foreground provider does not report fullscreen")
    put("io_throttle", False, IO_REASON)
    put("net_limit", False, NET_LIMIT_REASON)
    put("net_bytes", False, NET_BYTES_REASON)
    put("battery", battery_pct is not None or battery_found(),
        "no system battery (GetSystemPowerStatus)")
    put("pressure", bool(psi_available and psi_available()), PRESSURE_UNAVAILABLE)
    return Capabilities(**caps, reasons=why)
