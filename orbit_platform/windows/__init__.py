"""
orbit_platform/windows/
───────────────────────
The Windows platform (Group 4). Everything imports on any OS: Win32 is only
called through orbit_platform/windows/win32.py, lazily, so the unit tests run
(with those calls mocked) on Linux CI too.

  processes.py     ProcessSource   psutil; own user's processes only, ".exe" stripped
  sources.py       Foreground/Idle GetForegroundWindow, SHQueryUserNotificationState,
                                   GetLastInputInfo
                   AudioSource     WASAPI sessions (audio.py, ctypes COM)
                   BatterySource   GetSystemPowerStatus (psutil fallback); no watts
                   PressureSource  unavailable (no PSI on Windows)
  enforcement.py   EnforcerBackend enforcer.ecoqos.EcoQoSEnforcer (EcoQoS + BELOW_NORMAL),
                                   behind enforcer.windows.enabled (default off)
  lock.py          SingleInstance  named mutex (+ PID file); named stop event
  service.py       ServiceHost     Task Scheduler "at logon" tasks (install.ps1)
  capabilities.py  Capabilities    from the daemon's health report
"""

from __future__ import annotations

from orbit_platform.base import Platform


def build() -> Platform:
    from orbit_platform.windows import enforcement, lock, sources
    from orbit_platform.windows.capabilities import windows_capabilities
    from orbit_platform.windows.processes import WindowsProcessSource
    from orbit_platform.windows.service import TaskSchedulerServiceHost
    return Platform(
        name="windows",
        new_process_source=WindowsProcessSource,
        new_desktop=sources.new_desktop,
        audio=sources.WindowsAudioSource(),
        battery=sources.WindowsBatterySource(),
        pressure=sources.WindowsPressureSource(),
        new_enforcer=enforcement.new_enforcer,
        new_instance_lock=lock.MutexInstanceLock,
        service_host=TaskSchedulerServiceHost(),
        cleanup_restrictions=enforcement.cleanup_restrictions,
        capabilities=windows_capabilities,
        watch_stop=lock.watch_stop,
        request_stop=lock.request_stop,
        net_online=sources.net_online,
    )
