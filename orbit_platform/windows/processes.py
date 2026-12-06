"""
orbit_platform/windows/processes.py
───────────────────────────────────
ProcessSource for Windows: psutil's process table, shaped like the Linux one
(collector.appid.ProcInfo), so collector/appid.group_apps groups it the same way.

Differences from Linux, all on the safe side:
  * only processes of the user Orbit runs as are returned. SYSTEM, LOCAL/NETWORK
    SERVICE, other users and processes whose owner Windows won't tell us
    (AccessDenied) are dropped here, so they can never become a candidate;
  * uid is None (Windows has no numeric uid) and cgroup is "" (no cgroups);
  * names lose their ".exe" suffix ("Code.exe" → "Code"), so whitelist entries
    and app categories read the same as on Linux;
  * Windows reuses PIDs and keeps a dead parent's PID in the child: a parent
    that started AFTER the child is not its parent (ppid → 0), so an unrelated
    process can never pull the app into its group.
"""

from __future__ import annotations

import os
from typing import Any

import psutil

_PSUTIL_ATTRS = ["pid", "ppid", "name", "cpu_percent", "io_counters", "create_time"]


def strip_exe(name: str) -> str:
    return name[:-4] if name.lower().endswith(".exe") and len(name) > 4 else name


def _norm_user(user: str | None) -> str | None:
    return user.strip().lower() if user else None


def current_user() -> str | None:
    """DOMAIN\\user of this process, lower-case (None if Windows won't say)."""
    try:
        return _norm_user(psutil.Process(os.getpid()).username())
    except (psutil.Error, OSError):
        return None


class WindowsProcessSource:
    def __init__(self, user: str | None = None) -> None:
        self._user = _norm_user(user) or current_user()
        self._pid_io: dict[int, int] = {}
        # (pid, create_time) → is ours. username() is a token lookup per process;
        # a process's owner never changes, so ask once per process lifetime.
        self._owner: dict[tuple[int, float], bool] = {}

    def _is_ours(self, proc: Any, pid: int, created: float) -> bool:
        key = (pid, created)
        hit = self._owner.get(key)
        if hit is None:
            try:
                hit = self._user is not None and _norm_user(proc.username()) == self._user
            except (psutil.AccessDenied, psutil.ZombieProcess):
                hit = False                   # can't tell → not ours (never touched)
            self._owner[key] = hit
        return hit

    def snapshot(self) -> list[Any]:
        from collector.appid import ProcInfo
        rows: list[tuple[Any, dict]] = []
        live: set[int] = set()
        keys: set[tuple[int, float]] = set()
        created_of: dict[int, float] = {}
        for proc in psutil.process_iter(_PSUTIL_ATTRS):
            try:
                info = proc.info
                pid = info["pid"]
                name = info.get("name") or ""
                if not name or pid in (0, 4):         # System Idle Process, System
                    continue
                created = float(info.get("create_time") or 0.0)
                created_of[pid] = created
                keys.add((pid, created))
                if not self._is_ours(proc, pid, created):
                    continue
                live.add(pid)
                rows.append((proc, info))
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue

        procs: list[ProcInfo] = []
        for proc, info in rows:
            pid = info["pid"]
            name = strip_exe(info.get("name") or "")
            io = info.get("io_counters")
            io_total = (io.read_bytes + io.write_bytes) if io else 0
            prev = self._pid_io.get(pid)
            self._pid_io[pid] = io_total
            io_delta = max(0, io_total - prev) if prev is not None else 0
            ppid = int(info.get("ppid") or 0)
            parent_created = created_of.get(ppid)
            if parent_created is None or parent_created > created_of.get(pid, 0.0):
                ppid = 0                       # parent gone, or the PID was reused
            cmd = ""
            if name.lower().startswith("python"):
                try:
                    cmd = " ".join(proc.cmdline())[:512]
                except (psutil.Error, OSError):
                    pass
            procs.append(ProcInfo(pid=pid, ppid=ppid, name=name, uid=None,
                                  cpu_pct=float(info.get("cpu_percent") or 0.0),
                                  io_bytes=io_delta, cgroup="", cmdline=cmd))
        for pid in list(self._pid_io):
            if pid not in live:
                del self._pid_io[pid]
        for key in list(self._owner):
            if key not in keys:
                del self._owner[key]
        return procs
