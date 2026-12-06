"""
orbit_platform/windows/service.py
─────────────────────────────────
ServiceHost for Windows: Task Scheduler "at logon" tasks registered by
install.ps1 (no admin needed: the tasks run as the logged-on user).

The tray and the benchmark ask by systemd unit name; those map to task names:
  orbit.service       → "Orbit"        (the daemon)
  orbit-tray.service  → "Orbit Tray"
Restart goes through run_local.ps1 restart-daemon, which stops the daemon
gracefully (named stop event, so restrictions are undone) and starts the task
again (or a background daemon when no task is installed).
"""

from __future__ import annotations

import csv
import io
import subprocess
import sys
from pathlib import Path

TASK_NAMES = {"orbit.service": "Orbit", "orbit-tray.service": "Orbit Tray"}
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0   # CREATE_NO_WINDOW: no console flash


def task_name(unit: str) -> str:
    return TASK_NAMES.get(unit, unit)


def _schtasks(args: list[str], timeout: float) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["schtasks", *args], capture_output=True, text=True,
                              timeout=timeout, creationflags=_NO_WINDOW)
    except Exception:
        return None


def parse_query_status(csv_text: str) -> str | None:
    """Status column of `schtasks /Query /TN x /FO CSV /NH` ("Ready", "Running", …)."""
    for row in csv.reader(io.StringIO(csv_text)):
        if len(row) >= 3:
            return row[2].strip()
    return None


class TaskSchedulerServiceHost:
    def is_active(self, unit: str, timeout: float = 5) -> bool:
        r = _schtasks(["/Query", "/TN", task_name(unit), "/FO", "CSV", "/NH"], timeout)
        return bool(r and r.returncode == 0 and parse_query_status(r.stdout) == "Running")

    def is_installed(self, unit: str, timeout: float = 5) -> bool:
        r = _schtasks(["/Query", "/TN", task_name(unit)], timeout)
        return bool(r and r.returncode == 0)

    def restart_command(self, unit: str) -> list[str]:
        return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                str(_PROJECT_ROOT / "run_local.ps1"),
                "restart-tray" if unit == "orbit-tray.service" else "restart-daemon"]
