"""
orbit_platform/linux/
─────────────────────
The Linux platform: thin adapters around today's code, which stays where it
is (collector/, enforcer/, context/).

  processes.py     ProcessSource   psutil + collector/appid.read_cgroup
  sources.py       Foreground/Idle collector/desktop.DesktopProbe (fullscreen on Foreground)
                   AudioSource     collector/media.audio_pids
                   BatterySource   collector/battery
                   PressureSource  collector/psi_reader
  enforcement.py   EnforcerBackend enforcer.Enforcer (systemd units / cgroup / network)
  lock.py          SingleInstance  flock
  service.py       ServiceHost     systemd user units
  capabilities.py  Capabilities    from the daemon's health report
"""

from __future__ import annotations

from orbit_platform.base import Platform


def _flock_instance_lock(pid_path):
    # imported on first use: fcntl doesn't exist on Windows, where tests build
    # this platform (ORBIT_PLATFORM=linux) to run the Linux logic with fakes
    from orbit_platform.linux.lock import FlockInstanceLock
    return FlockInstanceLock(pid_path)


def build() -> Platform:
    from orbit_platform.linux import enforcement, sources
    from orbit_platform.linux.capabilities import linux_capabilities
    from orbit_platform.linux.processes import LinuxProcessSource
    from orbit_platform.linux.service import SystemdUserServiceHost
    return Platform(
        name="linux",
        new_process_source=LinuxProcessSource,
        new_desktop=sources.new_desktop,
        audio=sources.LinuxAudioSource(),
        battery=sources.LinuxBatterySource(),
        pressure=sources.LinuxPressureSource(),
        new_enforcer=enforcement.new_enforcer,
        new_instance_lock=_flock_instance_lock,
        service_host=SystemdUserServiceHost(),
        cleanup_restrictions=enforcement.cleanup_restrictions,
        capabilities=linux_capabilities,
    )
