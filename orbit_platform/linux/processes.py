"""
orbit_platform/linux/processes.py
─────────────────────────────────
ProcessSource for Linux: psutil's process table plus each process's cgroup
(collector/appid.py `read_cgroup`, which the app grouping is keyed on).

The loop is the daemon's former `OrbitDaemon._snapshot`, unchanged; the
per-PID I/O counters it keeps to compute deltas live here now.
"""

from __future__ import annotations

import psutil

from collector import appid
from collector.appid import ProcInfo

_PSUTIL_ATTRS = ["pid", "ppid", "name", "uids", "cpu_percent", "io_counters"]


class LinuxProcessSource:
    def __init__(self) -> None:
        self._pid_io: dict[int, int] = {}

    def snapshot(self) -> list[ProcInfo]:
        procs: list[ProcInfo] = []
        live: set[int] = set()
        for proc in psutil.process_iter(_PSUTIL_ATTRS):
            try:
                info = proc.info
                name = info.get("name") or ""
                if not name:
                    continue
                pid = info["pid"]
                live.add(pid)
                uids = info.get("uids")
                io = info.get("io_counters")
                io_total = (io.read_bytes + io.write_bytes) if io else 0
                prev = self._pid_io.get(pid)
                self._pid_io[pid] = io_total
                io_delta = max(0, io_total - prev) if prev is not None else 0
                cmd = ""
                if name.startswith("python"):
                    try:
                        cmd = " ".join(proc.cmdline())[:512]
                    except (psutil.Error, OSError):
                        pass
                procs.append(ProcInfo(
                    pid=pid, ppid=info.get("ppid") or 0, name=name,
                    uid=uids.real if uids else None,
                    cpu_pct=float(info.get("cpu_percent") or 0.0),
                    io_bytes=io_delta, cgroup=appid.read_cgroup(pid), cmdline=cmd))
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
        for pid in list(self._pid_io):
            if pid not in live:
                del self._pid_io[pid]
        return procs
