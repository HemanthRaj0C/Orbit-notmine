"""
orbit_platform/linux/sources.py
───────────────────────────────
Thin adapters around today's Linux collectors. No logic lives here: each call
goes to the wrapped module's function, looked up at call time (so patching
`collector.battery.read_battery` etc. still works).

  desktop   collector/desktop.py   DesktopProbe (foreground + fullscreen + idle)
  audio     collector/media.py     audio_pids (pactl / pw-dump)
  battery   collector/battery.py   find_batteries / read_battery (sysfs)
  pressure  collector/psi_reader.py PSI (/proc/pressure)
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from collector import battery as _battery
from collector import desktop as _desktop
from collector import media as _media
from collector import psi_reader as _psi


def new_desktop(foreground_pref: str = "auto", idle_pref: str = "auto") -> Any:
    """The ForegroundSource + IdleSource: collector.desktop.DesktopProbe itself."""
    return _desktop.DesktopProbe(foreground_pref, idle_pref)


class LinuxAudioSource:
    def playing_pids(self, env: dict[str, str] | None = None) -> set[int]:
        return _media.audio_pids(env)

    def backend(self) -> str:
        # The daemon's health report has always named pactl only (pw-dump is a
        # silent fallback inside audio_pids).
        return "pactl" if shutil.which("pactl") else "unavailable"


class LinuxBatterySource:
    def discover(self, configured: str | None = "auto") -> list[Path]:
        return [Path(configured)] if configured not in (None, "auto") else _battery.find_batteries()

    def read(self, batteries: list[Path] | None = None) -> Any:
        return _battery.read_battery(batteries)


class LinuxPressureSource:
    def available(self) -> bool:
        return _psi.psi_available()

    def read(self) -> dict[str, Any]:
        return _psi.read_all_pressure()
