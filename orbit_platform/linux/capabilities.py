"""
orbit_platform/linux/capabilities.py
────────────────────────────────────
Linux `Capabilities` from the daemon's own health report (the `capabilities`
JSON it writes to daemon_health every cycle: cpu, network, foreground, idle,
audio) plus two cheap local checks (battery devices, PSI).

The daemon's report is the source of truth for everything it detects at run
time (the CLI cannot know which foreground provider the daemon found), so
without a heartbeat those capabilities are reported as unknown (False, with
that reason).
"""

from __future__ import annotations

from typing import Any, Callable

from orbit_platform.base import Capabilities

# Foreground providers in collector/desktop.py that also report fullscreen.
_FULLSCREEN_PROVIDERS = {"hyprland", "sway", "x11"}
_NO_HEARTBEAT = "unknown: the daemon has not reported yet (no heartbeat)"


def linux_capabilities(runtime: dict[str, Any] | None = None, *,
                       battery_pct: float | None = None,
                       battery_found: Callable[[], bool] | None = None,
                       psi_available: Callable[[], bool] | None = None) -> Capabilities:
    """
    runtime      daemon_health.capabilities (None = no heartbeat)
    battery_pct  the daemon's last battery reading, if any
    """
    if battery_found is None:
        from orbit_platform.linux.sources import LinuxBatterySource
        battery_found = lambda: bool(LinuxBatterySource().discover("auto"))   # noqa: E731
    if psi_available is None:
        from orbit_platform.linux.sources import LinuxPressureSource
        psi_available = LinuxPressureSource().available

    caps: dict[str, bool] = {}
    why: dict[str, str] = {}

    def put(name: str, ok: bool, reason: str) -> None:
        caps[name] = bool(ok)
        if not ok:
            why[name] = reason

    if runtime is None:
        for n in ("cpu_throttle", "io_throttle", "net_limit", "foreground", "idle", "audio",
                  "fullscreen"):
            put(n, False, _NO_HEARTBEAT)
    else:
        cpu = runtime.get("cpu")
        put("cpu_throttle", cpu in ("systemd-user-units", "raw-cgroup"),
            f"no systemd user manager and no writable cgroup (backend: {cpu or 'unknown'})")
        put("io_throttle", cpu == "systemd-user-units",
            "the raw cgroup backend sets cpu.weight only" if cpu == "raw-cgroup"
            else f"needs systemd user units (backend: {cpu or 'unknown'})")
        net = runtime.get("network")
        put("net_limit", net == "ready", str(net or "unknown"))
        fg = runtime.get("foreground")
        put("foreground", bool(fg), "no foreground provider works in this session")
        put("idle", bool(runtime.get("idle")), "no idle provider works in this session")
        audio = runtime.get("audio")
        put("audio", bool(audio) and audio != "unavailable", "pactl not found")
        put("fullscreen", fg in _FULLSCREEN_PROVIDERS,
            f"the '{fg}' foreground provider does not report fullscreen" if fg
            else "no foreground detection")
    put("net_bytes", False,
        "per-app network byte accounting is not implemented (events.net_bytes stays NULL)")
    put("battery", battery_pct is not None or battery_found(),
        "no battery under /sys/class/power_supply")
    put("pressure", psi_available(), "kernel without PSI (/proc/pressure/cpu missing)")
    return Capabilities(**caps, reasons=why)
