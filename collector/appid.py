"""
collector/appid.py
──────────────────
App identity layer: turn a flat list of processes into *apps*.

Why: one application is usually many processes (browser tabs are
"Isolated Web Co", Electron apps spawn helpers, terminals own shells).
Decisions, history, overrides and notifications must be per app, otherwise
the tab playing your video gets throttled because "Isolated Web Co" was never
the focused PID.

Grouping rule for a process:
  1. Walk up the parent chain (inclusive). The first ancestor that lives in a
     per-app systemd unit under user@UID.service/app.slice or background.slice
     (app-*.scope, app-*.service, *.scope launched by the compositor/terminal)
     defines the app: key = "unit:<unit name>".
  2. Otherwise the top-most ancestor below a session root (PID 1, the systemd
     user manager, the compositor, a display manager) defines the app:
     key = "proc:<pid of that ancestor>".

Each app records:
  - display name  : process name of its leader (zen, code, kitty, dropbox)
  - units         : user-owned systemd units that can be throttled with
                    `systemctl --user set-property`
  - protected     : reason string if the app must never be throttled
                    (system/session services, compositor, other users,
                    kernel threads, Orbit itself, whitelist match)
"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

# Processes that start a desktop session: their children are top-level apps.
SESSION_ROOT_NAMES = frozenset({
    "systemd", "init", "Hyprland", "sway", "niri", "river", "wayfire", "labwc",
    "gnome-shell", "kwin_wayland", "kwin_x11", "plasmashell", "startplasma-wayland",
    "startplasma-x11", "Xorg", "Xwayland", "xinit", "startx", "gdm-wayland-session",
    "gdm-x-session", "sddm-helper", "lightdm", "greetd", "login", "sshd", "uwsm",
    "gnome-session-binary", "xfce4-session", "lxsession", "openbox", "i3", "bspwm",
    "cosmic-session", "cosmic-comp", "dbus-daemon", "dbus-broker",
    # Windows (names without ".exe"; orbit_platform/windows drops other users'
    # processes, so services.exe / svchost.exe (SYSTEM) are never seen as parents)
    "explorer", "userinit", "sihost", "svchost", "winlogon", "wininit", "services",
})

# Launchers / sandboxes that are never the "real" app name.
WRAPPER_NAMES = frozenset({
    "bwrap", "flatpak-portal", "flatpak-session-helper", "xdg-dbus-proxy", "flatpak-spawn",
    "sh", "bash", "dash", "zsh", "fish", "env", "systemd-run", "uwsm", "app2unit",
    "snap", "snapctl", "firejail", "steam-runtime-launcher-service", "pressure-vessel-wrap",
})

_UNIT_RE = re.compile(r"^(?P<unit>[^/]+\.(?:scope|service))$")


@dataclass
class ProcInfo:
    pid: int
    ppid: int
    name: str
    uid: int | None
    cpu_pct: float
    io_bytes: int = 0             # cumulative read+write bytes (delta computed by caller)
    cgroup: str = ""              # cgroup v2 path, e.g. /user.slice/.../app.slice/app-x.scope
    cmdline: str = ""


@dataclass
class App:
    key: str
    name: str
    pids: list[int] = field(default_factory=list)
    units: set[str] = field(default_factory=set)       # throttleable user units
    cgroups: set[str] = field(default_factory=set)
    cpu_pct: float = 0.0
    io_bytes: int = 0
    protected: str | None = None
    foreground: bool = False
    fullscreen: bool = False
    audio: bool = False

    @property
    def main_pid(self) -> int:
        return min(self.pids) if self.pids else 0


def read_cgroup(pid: int) -> str:
    """cgroup v2 path of a process ('' if unknown / cgroup v1)."""
    try:
        for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
            if line.startswith("0::"):
                return line[3:]
    except OSError:
        pass
    return ""


def user_unit_of(cgroup: str, uid: int | None = None) -> str | None:
    """
    Return the throttleable user unit for a cgroup path, or None.

    Only units inside user@UID.service/app.slice or background.slice qualify:
    those are owned by the user, so `systemctl --user set-property` works
    without root.  session.slice (pipewire, portals …) is deliberately excluded.
    """
    parts = [p for p in cgroup.split("/") if p]
    try:
        i = next(i for i, p in enumerate(parts) if p.startswith("user@") and p.endswith(".service"))
    except StopIteration:
        return None
    if uid is not None and parts[i] != f"user@{uid}.service":
        return None
    rest = parts[i + 1:]
    if len(rest) < 2 or rest[0] not in ("app.slice", "background.slice"):
        return None
    # app.slice/<unit>  or  app.slice/app-foo.slice/<unit>
    for p in rest[1:]:
        if _UNIT_RE.match(p) and not p.endswith(".slice"):
            return p
    return None


def protected_cgroup_reason(cgroup: str) -> str | None:
    parts = [p for p in cgroup.split("/") if p]
    if not parts:
        return None
    if parts[0] in ("system.slice", "init.scope", "machine.slice"):
        return f"system service ({parts[-1]})"
    if "session.slice" in parts or "init.scope" in parts:
        return f"session service ({parts[-1]})"
    return None


def name_matches(name: str, patterns: Iterable[str]) -> bool:
    low = name.lower()
    for pat in patterns:
        p = pat.lower()
        if p == low or (("*" in p or "?" in p) and fnmatch.fnmatchcase(low, p)):
            return True
    return False


def _better_leader(cand: ProcInfo, cur: ProcInfo) -> bool:
    """Lowest PID wins, but a real app process always beats a wrapper (bwrap, sh …)."""
    cw, uw = cand.name in WRAPPER_NAMES, cur.name in WRAPPER_NAMES
    if cw != uw:
        return uw
    return cand.pid < cur.pid


def _is_kernel_thread(p: ProcInfo) -> bool:
    return p.pid == 2 or p.ppid == 2 or p.pid == 0


def group_apps(
    procs: list[ProcInfo],
    *,
    my_uid: int | None = None,
    whitelist: Iterable[str] = (),
    self_pids: Iterable[int] = (),
    self_markers: Iterable[str] = (),
) -> dict[str, App]:
    """Group processes into apps. Processes of other users and kernel threads are dropped."""
    if my_uid is None:
        # Windows has no uids: its ProcessSource returns only our own processes (uid None).
        my_uid = os.getuid() if hasattr(os, "getuid") else None
    whitelist = list(whitelist)
    self_pids = set(self_pids)
    self_markers = [m for m in self_markers if m]
    if os.sep == "\\":
        # Windows: compare paths with "/" so "C:\x\tools" matches "C:/x/tools" (and mixes)
        self_markers = [m.replace("\\", "/") for m in self_markers]
    by_pid = {p.pid: p for p in procs}

    def unit(p: ProcInfo) -> str | None:
        return user_unit_of(p.cgroup, my_uid)

    def group_of(p: ProcInfo) -> tuple[str, ProcInfo]:
        cur, seen = p, set()
        top = p
        while True:
            u = unit(cur)
            if u:
                return f"unit:{u}", cur
            seen.add(cur.pid)
            parent = by_pid.get(cur.ppid)
            if (parent is None or parent.pid in seen or parent.pid <= 1
                    or parent.name in SESSION_ROOT_NAMES or parent.uid != cur.uid):
                return f"proc:{top.pid}", top
            cur = top = parent

    apps: dict[str, App] = {}
    leaders: dict[str, ProcInfo] = {}
    for p in procs:
        if _is_kernel_thread(p):
            continue
        cmdline = p.cmdline.replace("\\", "/") if os.sep == "\\" else p.cmdline
        if p.pid in self_pids or any(m in cmdline for m in self_markers):
            continue      # Orbit's own daemon / tray / CLI: never a candidate
        if my_uid != 0 and p.uid is not None and p.uid != my_uid:
            continue      # other users / root daemons: never ours to touch
        if my_uid == 0 and p.uid is not None and p.uid < 1000:
            continue      # running as root: still never touch system accounts
        key, anchor = group_of(p)
        app = apps.get(key)
        if app is None:
            app = apps[key] = App(key=key, name=anchor.name)
            leaders[key] = anchor
        elif ((key.startswith("unit:") or leaders[key].name in WRAPPER_NAMES)
              and _better_leader(p, leaders[key])):
            # Units: pick the real app process. Process trees: only rename when the
            # top ancestor is a wrapper (`sh -c dropbox` → "dropbox"); a terminal
            # such as kitty keeps its name for everything started inside it.
            leaders[key] = p
            app.name = p.name
        app.pids.append(p.pid)
        app.cpu_pct += p.cpu_pct
        app.io_bytes += p.io_bytes
        if p.cgroup:
            app.cgroups.add(p.cgroup)
        u = unit(p)
        if u:
            app.units.add(u)

        reason = protected_cgroup_reason(p.cgroup)
        if reason and not app.protected:
            app.protected = reason

    for app in apps.values():
        app.cpu_pct = round(app.cpu_pct, 2)
        if not app.protected and name_matches(app.name, whitelist):
            app.protected = f"whitelisted: {app.name}"
        if not app.protected and app.name in SESSION_ROOT_NAMES:
            app.protected = f"session root: {app.name}"
    return apps


def app_of_pid(apps: dict[str, App], pid: int | None) -> App | None:
    if pid is None:
        return None
    for app in apps.values():
        if pid in app.pids:
            return app
    return None


def procs_from_psutil(iterable: Iterable[Any]) -> list[ProcInfo]:
    """Build ProcInfo list from psutil.process_iter(attrs=[…]) results."""
    out: list[ProcInfo] = []
    for proc in iterable:
        try:
            info = proc.info
        except Exception:
            continue
        name = info.get("name") or ""
        if not name:
            continue
        uids = info.get("uids")
        io = info.get("io_counters")
        cmd = info.get("cmdline") or []
        out.append(ProcInfo(
            pid=info["pid"],
            ppid=info.get("ppid") or 0,
            name=name,
            uid=uids.real if uids else None,
            cpu_pct=float(info.get("cpu_percent") or 0.0),
            io_bytes=(io.read_bytes + io.write_bytes) if io else 0,
            cgroup=read_cgroup(info["pid"]),
            cmdline=" ".join(cmd)[:512],
        ))
    return out
