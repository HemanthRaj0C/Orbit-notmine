"""
orbit_platform/windows/
───────────────────────
Windows platform: not implemented yet (Group 4 fills this in: psutil process
source, GetForegroundWindow, GetLastInputInfo, WASAPI audio,
GetSystemPowerStatus, EcoQoS enforcer, named-mutex lock, logon task).
"""

from __future__ import annotations

from orbit_platform.base import Platform

NOT_IMPLEMENTED = "Windows support: Group 4"


def build() -> Platform:
    raise NotImplementedError(NOT_IMPLEMENTED)
