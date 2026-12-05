"""
collector/desktop.py
────────────────────
Desktop-environment abstraction: which window is focused, is it fullscreen,
and how long has the user been idle.

Works on X11 and Wayland, across compositors/DEs:

  Foreground providers (tried in order when foreground_provider = auto)
    hyprland  `hyprctl -j activewindow`                (pid + fullscreen)
    sway/i3   `swaymsg -t get_tree` / `i3-msg -t get_tree`
    niri      `niri msg -j focused-window`
    kde       `kdotool getactivewindow getwindowpid`   (KWin Wayland + X11)
    gnome     org.gnome.Shell.Extensions.Windows (window-calls extension)
              or org.gnome.Shell.Introspect.GetWindows (unsafe-mode only)
    x11       `xdotool`, else `xprop` (_NET_ACTIVE_WINDOW / _NET_WM_PID / _NET_WM_STATE)

  Idle providers
    mutter       org.gnome.Mutter.IdleMonitor.GetIdletime (GNOME, X11 + Wayland)
    screensaver  org.freedesktop.ScreenSaver.GetSessionIdleTime (KDE, XFCE, …)
    xprintidle   X11
    interrupts   input-device IRQ counters in /proc/interrupts (any session,
                 no permissions needed — a last-resort heuristic)

When run as a systemd --user service the session variables (WAYLAND_DISPLAY,
HYPRLAND_INSTANCE_SIGNATURE, SWAYSOCK, NIRI_SOCKET, DISPLAY) are often
missing; `_discover_session_env()` finds the sockets in $XDG_RUNTIME_DIR.

Safety contract: when nothing works, `foreground()` returns None and
`idle_ms()` returns None ("unknown").  Callers must treat unknown as
"do not throttle".
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

_TIMEOUT = 1.5


@dataclass
class Foreground:
    pid: int
    fullscreen: bool = False
    app_class: str | None = None
    provider: str = ""


def _run(cmd: list[str], env: dict[str, str] | None = None) -> str | None:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=_TIMEOUT, env=env)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _runtime_dir() -> Path:
    return Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))


def _newest(paths: list[Path]) -> Path | None:
    try:
        return max(paths, key=lambda p: p.stat().st_mtime) if paths else None
    except OSError:
        return None


def _discover_session_env() -> dict[str, str]:
    """Copy of os.environ with compositor socket variables filled in when missing."""
    env = dict(os.environ)
    rt = _runtime_dir()
    if "HYPRLAND_INSTANCE_SIGNATURE" not in env:
        sock = _newest(list((rt / "hypr").glob("*/.socket.sock")))
        if sock:
            env["HYPRLAND_INSTANCE_SIGNATURE"] = sock.parent.name
    if "SWAYSOCK" not in env:
        sock = _newest(list(rt.glob("sway-ipc.*.sock")))
        if sock:
            env["SWAYSOCK"] = str(sock)
    if "I3SOCK" not in env:
        sock = _newest(list(rt.glob("i3/ipc-socket.*")))
        if sock:
            env["I3SOCK"] = str(sock)
    if "NIRI_SOCKET" not in env:
        sock = _newest(list(rt.glob("niri.*.sock")))
        if sock:
            env["NIRI_SOCKET"] = str(sock)
    if "WAYLAND_DISPLAY" not in env:
        sock = _newest([p for p in rt.glob("wayland-*") if not p.name.endswith(".lock")])
        if sock:
            env["WAYLAND_DISPLAY"] = sock.name
    if "DISPLAY" not in env:
        xs = sorted(Path("/tmp/.X11-unix").glob("X*"))
        if xs:
            env["DISPLAY"] = ":" + xs[0].name[1:]
    if "DBUS_SESSION_BUS_ADDRESS" not in env and (rt / "bus").exists():
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={rt / 'bus'}"
    return env


# ─────────────────────────────────────────────────────────────────────────────
# Foreground providers
# ─────────────────────────────────────────────────────────────────────────────

def _fg_hyprland(env: dict[str, str]) -> Foreground | None:
    if not shutil.which("hyprctl") or "HYPRLAND_INSTANCE_SIGNATURE" not in env:
        return None
    out = _run(["hyprctl", "-j", "activewindow"], env)
    if not out:
        return None
    try:
        data = json.loads(out)
    except ValueError:
        return None
    pid = int(data.get("pid") or 0)
    if pid <= 0:
        return None
    fs = data.get("fullscreen")
    return Foreground(pid, bool(fs) and fs not in (0, "0", False), data.get("class"), "hyprland")


def _find_focused(node: dict) -> dict | None:
    if node.get("focused") and node.get("pid"):
        return node
    for child in node.get("nodes", []) + node.get("floating_nodes", []):
        hit = _find_focused(child)
        if hit:
            return hit
    return None


def _fg_sway(env: dict[str, str]) -> Foreground | None:
    for tool, var in (("swaymsg", "SWAYSOCK"), ("i3-msg", "I3SOCK")):
        if not shutil.which(tool) or (var not in env and tool == "swaymsg"):
            continue
        out = _run([tool, "-t", "get_tree"], env)
        if not out:
            continue
        try:
            node = _find_focused(json.loads(out))
        except ValueError:
            continue
        if node:
            return Foreground(int(node["pid"]), bool(node.get("fullscreen_mode")),
                              node.get("app_id") or (node.get("window_properties") or {}).get("class"),
                              tool.split("-")[0].replace("msg", ""))
    return None


def _fg_niri(env: dict[str, str]) -> Foreground | None:
    if not shutil.which("niri") or "NIRI_SOCKET" not in env:
        return None
    out = _run(["niri", "msg", "-j", "focused-window"], env)
    try:
        data = json.loads(out) if out else None
    except ValueError:
        return None
    if not data or not data.get("pid"):
        return None
    return Foreground(int(data["pid"]), False, data.get("app_id"), "niri")


def _fg_kde(env: dict[str, str]) -> Foreground | None:
    if not shutil.which("kdotool"):
        return None
    win = _run(["kdotool", "getactivewindow"], env)
    if not win or not win.strip():
        return None
    pid = _run(["kdotool", "getwindowpid", win.strip()], env)
    try:
        return Foreground(int(pid.strip()), False, None, "kde") if pid else None
    except ValueError:
        return None


def _fg_gnome(env: dict[str, str]) -> Foreground | None:
    if not shutil.which("gdbus"):
        return None
    # 1. "Window Calls" extension (works without unsafe mode)
    out = _run(["gdbus", "call", "--session", "--dest", "org.gnome.Shell",
                "--object-path", "/org/gnome/Shell/Extensions/Windows",
                "--method", "org.gnome.Shell.Extensions.Windows.List"], env)
    if out:
        m = re.search(r"\('(.*)',\)", out.strip(), re.S)
        try:
            wins = json.loads(m.group(1).encode().decode("unicode_escape")) if m else []
        except ValueError:
            wins = []
        for w in wins:
            if w.get("focus") and w.get("pid"):
                return Foreground(int(w["pid"]), False, w.get("wm_class"), "gnome")
    # 2. Introspect (requires unsafe-mode / allowlisted caller)
    out = _run(["gdbus", "call", "--session", "--dest", "org.gnome.Shell",
                "--object-path", "/org/gnome/Shell/Introspect",
                "--method", "org.gnome.Shell.Introspect.GetWindows"], env)
    if out:
        for block in re.finditer(r"\{([^{}]*'has-focus': <true>[^{}]*)\}", out):
            pm = re.search(r"'pid': <(?:uint64 |int64 |uint32 )?(\d+)>", block.group(1))
            if pm:
                return Foreground(int(pm.group(1)), False, None, "gnome")
    return None


def _fg_x11(env: dict[str, str]) -> Foreground | None:
    if "DISPLAY" not in env:
        return None
    if shutil.which("xdotool"):
        win = _run(["xdotool", "getactivewindow"], env)
        if win and win.strip():
            pid = _run(["xdotool", "getwindowpid", win.strip()], env)
            if pid and pid.strip().isdigit():
                return Foreground(int(pid.strip()), _x11_fullscreen(win.strip(), env), None, "x11")
    if shutil.which("xprop"):
        out = _run(["xprop", "-root", "_NET_ACTIVE_WINDOW"], env)
        m = re.search(r"window id # (0x[0-9a-fA-F]+)", out or "")
        if m and int(m.group(1), 16) != 0:
            win = m.group(1)
            pout = _run(["xprop", "-id", win, "_NET_WM_PID"], env)
            pm = re.search(r"= (\d+)", pout or "")
            if pm:
                return Foreground(int(pm.group(1)), _x11_fullscreen(win, env), None, "x11")
    return None


def _x11_fullscreen(win: str, env: dict[str, str]) -> bool:
    if not shutil.which("xprop"):
        return False
    out = _run(["xprop", "-id", str(win), "_NET_WM_STATE"], env) or ""
    return "_NET_WM_STATE_FULLSCREEN" in out


FOREGROUND_PROVIDERS = {
    "hyprland": _fg_hyprland,
    "sway": _fg_sway,
    "niri": _fg_niri,
    "kde": _fg_kde,
    "gnome": _fg_gnome,
    "x11": _fg_x11,
}


def _auto_order(env: dict[str, str]) -> list[str]:
    desk = (env.get("XDG_CURRENT_DESKTOP", "") + ":" + env.get("DESKTOP_SESSION", "")).lower()
    order: list[str] = []
    if "HYPRLAND_INSTANCE_SIGNATURE" in env or "hyprland" in desk:
        order.append("hyprland")
    if "SWAYSOCK" in env or "I3SOCK" in env or "sway" in desk or "i3" in desk:
        order.append("sway")
    if "NIRI_SOCKET" in env or "niri" in desk:
        order.append("niri")
    if "kde" in desk or "plasma" in desk:
        order.append("kde")
    if "gnome" in desk or "ubuntu" in desk or "unity" in desk:
        order.append("gnome")
    # X11 last: on Wayland it only sees XWayland windows and would be wrong
    for name in ("hyprland", "sway", "niri", "kde", "gnome", "x11"):
        if name not in order:
            order.append(name)
    return order


# ─────────────────────────────────────────────────────────────────────────────
# Idle providers
# ─────────────────────────────────────────────────────────────────────────────

def _idle_mutter(env: dict[str, str]) -> int | None:
    if not shutil.which("gdbus"):
        return None
    out = _run(["gdbus", "call", "--session", "--dest", "org.gnome.Mutter.IdleMonitor",
                "--object-path", "/org/gnome/Mutter/IdleMonitor/Core",
                "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime"], env)
    m = re.search(r"(\d+)", out or "")
    return int(m.group(1)) if m else None


def _idle_screensaver(env: dict[str, str]) -> int | None:
    if not shutil.which("dbus-send"):
        return None
    out = _run(["dbus-send", "--session", "--print-reply",
                "--dest=org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver",
                "org.freedesktop.ScreenSaver.GetSessionIdleTime"], env)
    m = re.search(r"uint32 (\d+)", out or "")
    if not m:
        return None
    val = int(m.group(1))
    # KDE returns ms; some implementations return seconds. Values < 1e5 that
    # are suspiciously small would be ambiguous; treat as ms (spec says ms).
    return val


def _idle_xprintidle(env: dict[str, str]) -> int | None:
    if "DISPLAY" not in env or not shutil.which("xprintidle"):
        return None
    out = _run(["xprintidle"], env)
    try:
        return int(out.strip()) if out else None
    except ValueError:
        return None


_INPUT_IRQ_RE = re.compile(r"i8042|hid|keyboard|kbd|touchpad|mouse|elan|syna|alps|atml|wacom",
                           re.IGNORECASE)


class _InterruptIdle:
    """
    Estimate idle time from input-device interrupt counters.

    Any change in the counters of IRQ lines belonging to input devices
    (i8042 PS/2 keyboard+touchpad, i2c-hid touchpads, USB HID) means the user
    touched something.  Needs no permissions and no display server.
    """

    def __init__(self, path: Path = Path("/proc/interrupts")) -> None:
        self._path = path
        self._last_total: int | None = None
        self._last_change = time.monotonic()

    def _total(self) -> int | None:
        try:
            lines = self._path.read_text().splitlines()
        except OSError:
            return None
        total, found = 0, False
        for line in lines[1:]:
            if not _INPUT_IRQ_RE.search(line):
                continue
            found = True
            for tok in line.split()[1:]:
                if tok.isdigit():
                    total += int(tok)
                else:
                    break
        return total if found else None

    def __call__(self, env: dict[str, str]) -> int | None:  # noqa: ARG002
        total = self._total()
        if total is None:
            return None
        now = time.monotonic()
        if self._last_total is None or total != self._last_total:
            if self._last_total is not None:
                self._last_change = now
            self._last_total = total
        return int((now - self._last_change) * 1000)


# ─────────────────────────────────────────────────────────────────────────────
# Public facade
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class DesktopProbe:
    """Caches which provider works so each cycle costs one subprocess at most."""
    foreground_pref: str = "auto"
    idle_pref: str = "auto"
    env: dict[str, str] = field(default_factory=_discover_session_env)
    _fg_name: str | None = None
    _idle_name: str | None = None
    _fg_fail: int = 0
    _env_refreshed: float = field(default_factory=time.monotonic)

    def __post_init__(self) -> None:
        self._interrupts = _InterruptIdle()
        self._idle_providers = {
            "mutter": _idle_mutter,
            "screensaver": _idle_screensaver,
            "xprintidle": _idle_xprintidle,
            "interrupts": self._interrupts,
        }

    def _refresh_env(self) -> None:
        # Compositor restarts change socket names; re-discover every 5 min or on failure.
        if time.monotonic() - self._env_refreshed > 300 or self._fg_fail >= 3:
            self.env = _discover_session_env()
            self._env_refreshed = time.monotonic()
            self._fg_name = None if self._fg_fail >= 3 else self._fg_name
            self._fg_fail = 0

    def foreground(self) -> Foreground | None:
        if self.foreground_pref == "none":
            return None
        self._refresh_env()
        if self.foreground_pref != "auto":
            names = [self.foreground_pref]
        elif self._fg_name:
            names = [self._fg_name]
        else:
            names = _auto_order(self.env)
        for name in names:
            fn = FOREGROUND_PROVIDERS.get(name)
            if not fn:
                continue
            try:
                fg = fn(self.env)
            except Exception as exc:          # never let a provider crash the daemon
                logger.debug("foreground provider %s failed: %s", name, exc)
                fg = None
            if fg:
                if self._fg_name != name:
                    logger.info("Foreground detection: using '%s'", name)
                self._fg_name = name
                self._fg_fail = 0
                return fg
        if self._fg_name:
            self._fg_fail += 1
        return None

    def idle_ms(self) -> int | None:
        if self.idle_pref == "none":
            return None
        names = ([self.idle_pref] if self.idle_pref != "auto"
                 else [self._idle_name] if self._idle_name
                 else ["mutter", "screensaver", "xprintidle", "interrupts"])
        for name in names:
            fn = self._idle_providers.get(name)
            if not fn:
                continue
            try:
                v = fn(self.env)
            except Exception:
                v = None
            if v is not None and v >= 0:
                if self._idle_name != name:
                    logger.info("Idle detection: using '%s'", name)
                self._idle_name = name
                return v
        self._idle_name = None
        return None

    def capabilities(self) -> dict[str, str | None]:
        return {"foreground": self._fg_name, "idle": self._idle_name}


def session_type() -> str:
    t = os.environ.get("XDG_SESSION_TYPE")
    if t:
        return t
    return "wayland" if os.environ.get("WAYLAND_DISPLAY") else "x11" if os.environ.get("DISPLAY") else "tty"
