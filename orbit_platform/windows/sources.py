"""
orbit_platform/windows/sources.py
─────────────────────────────────
Windows sources. Every Win32 call goes through orbit_platform.windows.win32
(looked up at call time, so tests patch `win32.<function>`).

  WindowsDesktop        ForegroundSource + IdleSource (one object, like DesktopProbe)
                        GetForegroundWindow → GetWindowThreadProcessId;
                        fullscreen = SHQueryUserNotificationState ∈ {BUSY,
                        RUNNING_D3D_FULL_SCREEN, PRESENTATION_MODE};
                        idle = GetTickCount − GetLastInputInfo (wrap-safe)
  WindowsAudioSource    WASAPI sessions (orbit_platform.windows.audio, pure
                        ctypes COM), else "unavailable"
  WindowsBatterySource  GetSystemPowerStatus, psutil.sensors_battery() fallback;
                        no watts (Windows doesn't report discharge power here)
  WindowsPressureSource unavailable: Windows has no PSI

Safety: any failure ⇒ None / empty ("unknown"), never an exception into the
daemon cycle; unknown foreground ⇒ the daemon never throttles.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from orbit_platform.windows import win32

logger = logging.getLogger(__name__)

PROVIDER = "win32"
BATTERY_DEVICE = Path("GetSystemPowerStatus")     # pseudo-device: Windows has one combined battery
PRESSURE_UNAVAILABLE = ("Windows has no pressure-stall information (PSI); "
                        "a PDH-based approximation is not implemented")


class WindowsDesktop:
    """ForegroundSource + IdleSource. `env` is a copy of this process's environment."""

    def __init__(self, foreground_pref: str = "auto", idle_pref: str = "auto") -> None:
        self.env: dict[str, str] = dict(os.environ)
        self._fg_name = None if foreground_pref == "none" else PROVIDER
        self._idle_name = None if idle_pref == "none" else PROVIDER
        self._warned: set[str] = set()
        # Probe once, like DesktopProbe: a provider that can't even be called is "none".
        if self._idle_name and self._call("idle", win32.idle_ms) is None:
            self._idle_name = None
        if self._fg_name:
            try:
                win32.foreground_pid()
            except Exception as exc:
                self._warn("foreground", exc)
                self._fg_name = None

    def _warn(self, what: str, exc: Exception) -> None:
        if what not in self._warned:
            self._warned.add(what)
            logger.warning("Windows %s detection failed: %s", what, exc)

    def _call(self, what: str, fn) -> Any:
        try:
            return fn()
        except Exception as exc:
            self._warn(what, exc)
            return None

    def foreground(self) -> Any:
        if self._fg_name is None:
            return None
        pid = self._call("foreground", win32.foreground_pid)
        if not pid:
            return None                    # no foreground window (locked, UAC prompt, …)
        state = self._call("fullscreen", win32.notification_state)
        from collector.desktop import Foreground
        return Foreground(pid=int(pid), fullscreen=win32.is_fullscreen_state(state),
                          app_class=None, provider=PROVIDER)

    def idle_ms(self) -> int | None:
        if self._idle_name is None:
            return None
        v = self._call("idle", win32.idle_ms)
        return None if v is None else max(0, int(v))

    def capabilities(self) -> dict[str, str | None]:
        return {"foreground": self._fg_name, "idle": self._idle_name}


def new_desktop(foreground_pref: str = "auto", idle_pref: str = "auto") -> WindowsDesktop:
    return WindowsDesktop(foreground_pref, idle_pref)


# ── Audio ─────────────────────────────────────────────────────────────────────

class WindowsAudioSource:
    """PIDs with an active (playing, not paused) WASAPI render session."""

    def __init__(self) -> None:
        self._state: str | None = None        # None = not probed yet; "wasapi" | "unavailable"
        self.reason: str | None = None
        self._warned = False

    def _probe(self) -> None:
        if self._state is not None:
            return
        from orbit_platform.windows import audio
        ok, why = audio.available()
        self._state, self.reason = ("wasapi", None) if ok else ("unavailable", why)

    def playing_pids(self, env: dict[str, str] | None = None) -> set[int]:
        self._probe()
        if self._state != "wasapi":
            return set()
        from orbit_platform.windows import audio
        try:
            return audio.active_session_pids()
        except Exception as exc:
            if not self._warned:
                self._warned = True
                logger.warning("WASAPI session query failed: %s", exc)
            return set()

    def backend(self) -> str:
        self._probe()
        return self._state or "unavailable"


# ── Battery ───────────────────────────────────────────────────────────────────

def _power_status() -> Any:
    """win32.PowerStatus, or None if neither GetSystemPowerStatus nor psutil answers."""
    try:
        return win32.system_power_status()
    except Exception as exc:
        logger.debug("GetSystemPowerStatus failed: %s", exc)
    try:
        import psutil
        b = psutil.sensors_battery()
    except Exception:
        b = None
    if b is None:
        return None
    plugged = b.power_plugged
    return win32.PowerStatus(on_ac=None if plugged is None else bool(plugged),
                             percent=float(b.percent) if b.percent is not None else None,
                             charging=bool(plugged) and (b.percent or 0) < 100, has_battery=True)


class WindowsBatterySource:
    def discover(self, configured: str | None = "auto") -> list[Path]:
        """[the pseudo-device] when the system has a battery, else []. `configured` is ignored
        (Windows reports one combined system battery)."""
        st = _power_status()
        return [BATTERY_DEVICE] if st is not None and st.has_battery else []

    def read(self, batteries: list[Path] | None = None) -> Any:
        from collector.battery import BatteryReading
        st = _power_status()
        if st is None:
            return BatteryReading(None, None, None, None, None)
        if not st.has_battery or st.percent is None:
            return BatteryReading(None, None, None, None, st.on_ac)
        if st.charging:
            status = "Charging"
        elif st.on_ac is False:
            status = "Discharging"
        elif st.on_ac and st.percent >= 100:
            status = "Full"
        elif st.on_ac:
            status = "Not charging"
        else:
            status = "Unknown"
        return BatteryReading(percent=round(st.percent, 2), energy_wh=None, power_w=None,
                              status=status, on_ac=st.on_ac)


# ── Network ───────────────────────────────────────────────────────────────────

_VIRTUAL_HINTS = ("loopback", "vethernet", "virtualbox", "vmware", "hyper-v", "wsl", "docker",
                  "bluetooth", "tailscale", "zerotier", "isatap", "teredo", "npcap")


def net_online() -> bool | None:
    """True if a real (non-loopback, non-virtual) interface is up; None if unknown."""
    try:
        import psutil
        stats = psutil.net_if_stats()
    except Exception:
        return None
    for name, st in stats.items():
        if st.isup and not any(h in name.lower() for h in _VIRTUAL_HINTS):
            return True
    return False


# ── Pressure ──────────────────────────────────────────────────────────────────

class WindowsPressureSource:
    reason = PRESSURE_UNAVAILABLE

    def available(self) -> bool:
        return False

    def read(self) -> dict[str, Any]:
        return {"cpu": None, "memory": None, "io": None}
