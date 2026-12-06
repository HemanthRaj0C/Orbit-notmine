"""
orbit_platform/linux/lock.py
────────────────────────────
SingleInstance for Linux: an flock on <pid>.lock (the kernel drops it if the
daemon dies), plus the PID file tools read. Formerly core.daemon.InstanceLock.
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path


class FlockInstanceLock:
    """flock-based single-instance guard; also writes our PID for tools."""

    def __init__(self, pid_path: Path) -> None:
        self.pid_path = pid_path
        self.lock_path = pid_path.with_suffix(".lock")
        self._fd: int | None = None

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        self._fd = fd
        self.pid_path.write_text(f"{os.getpid()}\n")
        return True

    def release(self) -> None:
        if self._fd is not None:
            try:
                if self.pid_path.read_text().strip() == str(os.getpid()):
                    self.pid_path.unlink()
            except OSError:
                pass
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None
