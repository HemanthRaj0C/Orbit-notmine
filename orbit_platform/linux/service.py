"""
orbit_platform/linux/service.py
───────────────────────────────
ServiceHost for Linux: systemd user units. Only the queries the tray and the
benchmark make: is the unit active / installed, and how to restart it.
"""

from __future__ import annotations

import subprocess


class SystemdUserServiceHost:
    def is_active(self, unit: str, timeout: float = 5) -> bool:
        try:
            r = subprocess.run(["systemctl", "--user", "is-active", unit],
                               capture_output=True, text=True, timeout=timeout)
            return r.stdout.strip() == "active"
        except Exception:
            return False

    def is_installed(self, unit: str, timeout: float = 5) -> bool:
        try:
            r = subprocess.run(["systemctl", "--user", "cat", unit],
                               capture_output=True, text=True, timeout=timeout)
            return r.returncode == 0
        except Exception:
            return False

    def restart_command(self, unit: str) -> list[str]:
        return ["systemctl", "--user", "restart", unit]
