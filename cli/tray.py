"""
cli/tray.py
─────────────────────────────────────────────────────────────────────────────
Orbit Desktop Tray Indicator

Shows a system-tray icon that lets the user see Orbit's battery status at a
glance and access quick actions from a dropdown menu — status dashboard,
battery report, shadow mode toggle, daemon restart, logs, and quit.

Writes comprehensive diagnostic logs to:
    data/runtime/tray_debug.log

Run directly (for testing):
    python cli/tray.py --db data/runtime/sandbox.db
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

# ── Project root ───────────────────────────────────────────────────────────────
_HERE         = Path(__file__).resolve().parent
_PROJECT_ROOT = _HERE.parent
_LOG_DIR      = _PROJECT_ROOT / "data" / "runtime"
_LOG_DIR.mkdir(parents=True, exist_ok=True)
_DEBUG_LOG    = _LOG_DIR / "tray_debug.log"

# ── Configure Logging ──────────────────────────────────────────────────────────
logger = logging.getLogger("orbit_tray")
logger.setLevel(logging.DEBUG)

# File handler (writes detailed diagnostic log)
file_handler = logging.FileHandler(_DEBUG_LOG, mode="a", encoding="utf-8")
file_handler.setLevel(logging.DEBUG)
file_formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
file_handler.setFormatter(file_formatter)
logger.addHandler(file_handler)

# Console handler
console_handler = logging.StreamHandler(sys.stderr)
console_handler.setLevel(logging.INFO)
console_handler.setFormatter(file_formatter)
logger.addHandler(console_handler)


# ── Icon configuration ─────────────────────────────────────────────────────────
_ICON_DIR      = _PROJECT_ROOT / "assets" / "icons"
_ICON_DIR_STR  = str(_ICON_DIR)
_ICON_ACTIVE   = "powerlayer-active"
_ICON_IDLE     = "powerlayer-idle"
_ICON_THROTTLE = "powerlayer-throttle"
_ICON_FALLBACK = "battery-good-symbolic"


def _icon_path(name: str) -> Path | None:
    """Return Path to PNG file if exists, else None."""
    p = _ICON_DIR / f"{name}.png"
    return p if p.exists() else None


def _icon_name_or_fallback(name: str) -> str:
    """Return icon bare name if PNG exists, else system fallback icon name."""
    if (_ICON_DIR / f"{name}.png").exists():
        return name
    return _ICON_FALLBACK


# ── Imports for GTK, AppIndicator3, and Desktop Notifications ──────────────────
try:
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk, GLib
    _GTK = True
    logger.debug("GTK 3.0 successfully imported via PyGObject.")
except Exception as exc:
    _GTK = False
    logger.error("Failed to import GTK 3.0: %s", exc)

try:
    try:
        gi.require_version("AppIndicator3", "0.1")
        from gi.repository import AppIndicator3
        _APPINDICATOR = True
        logger.debug("AppIndicator3 0.1 successfully imported.")
    except Exception:
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3 as AppIndicator3
        _APPINDICATOR = True
        logger.debug("AyatanaAppIndicator3 0.1 successfully imported.")
except Exception as exc:
    _APPINDICATOR = False
    logger.debug("AppIndicator3 not available: %s", exc)

try:
    gi.require_version("Notify", "0.7")
    from gi.repository import Notify
    Notify.init("Orbit")
    _NOTIFY = True
    logger.debug("libnotify (Notify 0.7) successfully initialized.")
except Exception as exc:
    _NOTIFY = False
    logger.debug("Notify 0.7 not available: %s", exc)


# ─────────────────────────────────────────────────────────────────────────────
# Diagnostic Logger Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _log_system_diagnostics() -> None:
    """Log environment, OS, display, and available terminal emulators."""
    logger.info("═" * 60)
    logger.info(" Orbit Tray Indicator Diagnostic Session Started")
    logger.info("═" * 60)
    logger.info("Python Executable : %s", sys.executable)
    logger.info("Python Version    : %s", sys.version.replace("\n", " "))
    logger.info("Project Root      : %s", _PROJECT_ROOT)
    logger.info("Debug Log File    : %s", _DEBUG_LOG)
    logger.info("DISPLAY           : %s", os.environ.get("DISPLAY", "<unset>"))
    logger.info("WAYLAND_DISPLAY   : %s", os.environ.get("WAYLAND_DISPLAY", "<unset>"))
    logger.info("DESKTOP_SESSION   : %s", os.environ.get("DESKTOP_SESSION", "<unset>"))
    logger.info("XDG_CURRENT_DESKTOP: %s", os.environ.get("XDG_CURRENT_DESKTOP", "<unset>"))
    logger.info("DBUS_SESSION_BUS  : %s", os.environ.get("DBUS_SESSION_BUS_ADDRESS", "<unset>"))

    # Icon files check
    logger.info("── Icon Files Check ──")
    for name in ["powerlayer-idle.png", "powerlayer-active.png", "powerlayer-throttle.png"]:
        p = _ICON_DIR / name
        logger.info("  %-25s : %s", name, "EXISTS (" + str(p) + ")" if p.exists() else "MISSING")

    # Terminal binaries check
    logger.info("── Terminal Emulators Check ──")
    candidates = [
        "x-terminal-emulator", "xfce4-terminal", "gnome-terminal",
        "konsole", "qterminal", "mate-terminal", "tilix",
        "kitty", "alacritty", "foot", "xterm"
    ]
    found_terms = []
    for term in candidates:
        path = shutil.which(term)
        if path:
            found_terms.append((term, path))
            logger.info("  ✓ Found %-20s -> %s", term, path)
        else:
            logger.debug("  ✗ Not found: %s", term)
    if not found_terms:
        logger.warning("  ⚠️ NO KNOWN TERMINAL EMULATORS FOUND IN PATH!")

    logger.info("═" * 60)


def _send_desktop_notify(title: str, body: str, urgency: str = "normal") -> None:
    """Send a desktop notification via Notify or notify-send."""
    logger.debug("Sending desktop notification: title='%s', body='%s', urgency='%s'", title, body, urgency)
    if _NOTIFY:
        try:
            n = Notify.Notification.new(title, body, "dialog-information")
            urgency_map = {
                "low":      Notify.Urgency.LOW,
                "normal":   Notify.Urgency.NORMAL,
                "critical": Notify.Urgency.CRITICAL,
            }
            n.set_urgency(urgency_map.get(urgency, Notify.Urgency.NORMAL))
            n.show()
            return
        except Exception as exc:
            logger.debug("libnotify failed: %s", exc)

    try:
        subprocess.run(
            ["notify-send", "--urgency", urgency, title, body],
            timeout=3, check=False,
        )
    except Exception as exc:
        logger.debug("notify-send failed: %s", exc)


def _launch_terminal(cmd: str) -> bool:
    """
    Launch a terminal emulator running cmd in bash.
    Logs every execution step and traceback to tray_debug.log.
    """
    logger.info(">>> _launch_terminal requested for command: %s", cmd)
    bash_cmd = f"{cmd}; echo; read -p 'Press Enter to exit...' dummy"

    # Supported terminal list across distros (Kali, Debian, Ubuntu, Fedora, KDE, Arch)
    terms = [
        "x-terminal-emulator",
        "xfce4-terminal",
        "gnome-terminal",
        "konsole",
        "qterminal",
        "mate-terminal",
        "tilix",
        "kitty",
        "alacritty",
        "foot",
        "xterm",
    ]

    for term in terms:
        term_path = shutil.which(term)
        if not term_path:
            continue

        # Build execution variants for the terminal
        invocations = []
        if term == "xfce4-terminal":
            invocations.append([term_path, "-x", "bash", "-c", bash_cmd])
            invocations.append([term_path, "-e", f"bash -c \"{bash_cmd}\""])
        elif term in ("gnome-terminal", "konsole"):
            invocations.append([term_path, "--", "bash", "-c", bash_cmd])
        elif term == "x-terminal-emulator":
            invocations.append([term_path, "-e", "bash", "-c", bash_cmd])
            invocations.append([term_path, "-e", f"bash -c \"{bash_cmd}\""])
        else:
            invocations.append([term_path, "-e", "bash", "-c", bash_cmd])

        for args in invocations:
            try:
                logger.info("Attempting terminal launch with %s: %s", term, args)
                proc = subprocess.Popen(args)
                logger.info("✓ Successfully spawned %s (PID: %d)", term, proc.pid)
                return True
            except Exception as exc:
                logger.warning("Failed launch attempt with %s (%s): %s", term, args, exc)

    logger.error("❌ ALL TERMINAL LAUNCH ATTEMPTS FAILED for command: %s", cmd)
    _send_desktop_notify("Orbit Tray Error", f"Could not launch terminal for: {cmd}", urgency="critical")
    return False


# ─────────────────────────────────────────────────────────────────────────────
# DB Status Reader (background thread)
# ─────────────────────────────────────────────────────────────────────────────

class StatusReader(threading.Thread):
    """Polls the Orbit SQLite database every 15s for live state."""
    POLL_INTERVAL = 15

    def __init__(self, db_path: Path) -> None:
        super().__init__(daemon=True, name="orbit-status-reader")
        self.db_path = db_path
        self._lock   = threading.Lock()
        self._status: dict = {
            "running":        False,
            "battery_pct":    None,
            "active_procs":   0,
            "throttled_apps": [],
            "total_actions":  0,
        }
        self._stop = threading.Event()

    @property
    def status(self) -> dict:
        with self._lock:
            return dict(self._status)

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        logger.debug("StatusReader thread started. Monitoring DB: %s", self.db_path)
        while not self._stop.is_set():
            self._poll()
            self._stop.wait(self.POLL_INTERVAL)

    def _poll(self) -> None:
        if not self.db_path.exists():
            return
        try:
            import sqlite3
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=3)
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT battery_pct FROM events ORDER BY timestamp DESC, id DESC LIMIT 1"
            ).fetchone()
            battery = row["battery_pct"] if row else None
            cutoff = int(time.time()) - 300
            throttled = [
                r["app_name"] for r in conn.execute(
                    """SELECT DISTINCT app_name FROM action_log
                       WHERE timestamp > ? AND action_taken='throttle'
                       ORDER BY timestamp DESC LIMIT 5""",
                    (cutoff,),
                ).fetchall()
            ]
            total  = conn.execute("SELECT COUNT(*) FROM action_log").fetchone()[0]
            cutoff30 = int(time.time()) - 30
            active = conn.execute(
                "SELECT COUNT(DISTINCT app_name) FROM events WHERE timestamp > ?",
                (cutoff30,),
            ).fetchone()[0]
            conn.close()
            with self._lock:
                self._status = {
                    "running":        True,
                    "battery_pct":    battery,
                    "active_procs":   active,
                    "throttled_apps": throttled,
                    "total_actions":  total,
                }
        except Exception as exc:
            logger.debug("StatusReader poll error: %s", exc)
            with self._lock:
                self._status["running"] = False


# ─────────────────────────────────────────────────────────────────────────────
# Orbit Tray Application (GTK3 / AppIndicator3 / StatusIcon)
# ─────────────────────────────────────────────────────────────────────────────

class OrbitTrayApp:
    """
    GTK3 Tray Application for Orbit using AppIndicator3 or Gtk.StatusIcon.
    Renders a drop-down menu with status, actions, shadow mode, and controls.
    """

    UPDATE_INTERVAL_MS = 15_000

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._reader  = StatusReader(db_path)
        self._shadow_mode = True

        config_path = _PROJECT_ROOT / "config.yaml"
        if config_path.exists():
            try:
                import yaml
                with open(config_path) as f:
                    cfg = yaml.safe_load(f) or {}
                self._shadow_mode = bool(cfg.get("shadow_mode", True))
            except Exception as e:
                logger.debug("Error reading config.yaml: %s", e)

        if not _GTK:
            logger.error("GTK3 is required for Orbit Tray indicator.")
            sys.exit(1)

        self._use_status_icon = not _APPINDICATOR
        if self._use_status_icon:
            logger.info("Using Gtk.StatusIcon fallback engine.")
        else:
            logger.info("Using AppIndicator3 engine.")

        self._build()

    def _build(self) -> None:
        png = _icon_path(_ICON_IDLE)

        if not self._use_status_icon:
            icon_name = _icon_name_or_fallback(_ICON_IDLE)
            self._indicator = AppIndicator3.Indicator.new(
                "orbit",
                icon_name,
                AppIndicator3.IndicatorCategory.APPLICATION_STATUS,
            )
            if png:
                self._indicator.set_icon_full(str(png), "Orbit")
                logger.debug("AppIndicator set icon full path: %s", png)
            else:
                self._indicator.set_icon_theme_path(_ICON_DIR_STR)
            self._indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
            self._indicator.set_title("Orbit")
        else:
            if png:
                self._status_icon = Gtk.StatusIcon.new_from_file(str(png))
                logger.debug("Gtk.StatusIcon set icon file path: %s", png)
            else:
                self._status_icon = Gtk.StatusIcon.new_from_icon_name(_ICON_FALLBACK)
            self._status_icon.set_tooltip_text("Orbit — Battery Manager")
            self._status_icon.connect("popup-menu", self._on_status_icon_popup)
            self._status_icon.connect("activate",   self._on_status_icon_activate)

        self._menu = self._build_menu()

        if not self._use_status_icon:
            self._indicator.set_menu(self._menu)

    def _build_menu(self) -> Gtk.Menu:
        menu = Gtk.Menu()

        # Header status labels
        self._lbl_status = Gtk.MenuItem(label="⚡ Orbit — Starting…")
        self._lbl_status.set_sensitive(False)
        menu.append(self._lbl_status)

        self._lbl_battery = Gtk.MenuItem(label="🔋 Battery: —")
        self._lbl_battery.set_sensitive(False)
        menu.append(self._lbl_battery)

        self._lbl_throttled = Gtk.MenuItem(label="🚦 Throttled: none")
        self._lbl_throttled.set_sensitive(False)
        menu.append(self._lbl_throttled)

        menu.append(Gtk.SeparatorMenuItem())

        # Action items
        item_status = Gtk.MenuItem(label="📊  Open Status Dashboard")
        item_status.connect("activate", self._on_open_status)
        menu.append(item_status)

        item_report = Gtk.MenuItem(label="📋  View Battery Report")
        item_report.connect("activate", self._on_open_report)
        menu.append(item_report)

        menu.append(Gtk.SeparatorMenuItem())

        # Shadow Mode Toggle
        self._item_shadow = Gtk.CheckMenuItem(label="🔕  Shadow Mode (no enforcement)")
        self._item_shadow.set_active(self._shadow_mode)
        self._item_shadow.connect("toggled", self._on_shadow_toggle)
        menu.append(self._item_shadow)

        menu.append(Gtk.SeparatorMenuItem())

        # Control items
        item_restart = Gtk.MenuItem(label="🔄  Restart Daemon")
        item_restart.connect("activate", self._on_restart)
        menu.append(item_restart)

        item_logs = Gtk.MenuItem(label="📜  Follow Logs…")
        item_logs.connect("activate", self._on_show_logs)
        menu.append(item_logs)

        menu.append(Gtk.SeparatorMenuItem())

        item_quit = Gtk.MenuItem(label="❌  Quit Tray")
        item_quit.connect("activate", self._on_quit)
        menu.append(item_quit)

        menu.show_all()
        return menu

    # ── Menu Handlers ─────────────────────────────────────────────────────────

    def _on_open_status(self, _item: Gtk.MenuItem) -> None:
        logger.info(">>> Menu clicked: Open Status Dashboard")
        try:
            py  = sys.executable
            cli = str(_PROJECT_ROOT / "cli" / "__init__.py")
            cmd = f"{py} {cli} --db {self._db_path} status"
            _launch_terminal(cmd)
        except Exception as exc:
            logger.exception("Error in _on_open_status handler: %s", exc)

    def _on_open_report(self, _item: Gtk.MenuItem) -> None:
        logger.info(">>> Menu clicked: View Battery Report")
        try:
            py  = sys.executable
            cli = str(_PROJECT_ROOT / "cli" / "__init__.py")
            cmd = f"{py} {cli} --db {self._db_path} report"
            _launch_terminal(cmd)
        except Exception as exc:
            logger.exception("Error in _on_open_report handler: %s", exc)

    def _on_shadow_toggle(self, item: Gtk.CheckMenuItem) -> None:
        logger.info(">>> Menu clicked: Shadow Mode Toggle")
        try:
            self._shadow_mode = item.get_active()
            state = "enabled" if self._shadow_mode else "disabled"
            logger.info("Shadow mode toggled to: %s", state)
            _send_desktop_notify("Orbit", f"Shadow mode {state}.")
            config_path = _PROJECT_ROOT / "config.yaml"
            if config_path.exists():
                import yaml
                with open(config_path, "r") as f:
                    cfg = yaml.safe_load(f) or {}
                cfg["shadow_mode"] = self._shadow_mode
                with open(config_path, "w") as f:
                    yaml.safe_dump(cfg, f, default_flow_style=False)
        except Exception as exc:
            logger.exception("Error in _on_shadow_toggle handler: %s", exc)

    def _on_restart(self, _item: Gtk.MenuItem) -> None:
        logger.info(">>> Menu clicked: Restart Daemon")
        try:
            res = subprocess.run(
                ["systemctl", "--user", "restart", "powerlayer"],
                capture_output=True, text=True, timeout=10
            )
            logger.info("Systemd restart exit code: %d, output: %s", res.returncode, res.stdout + res.stderr)
            _send_desktop_notify("Orbit", "Daemon restarted.")
        except Exception as exc:
            logger.exception("Restart failed: %s", exc)
            _send_desktop_notify("Orbit", f"Restart failed: {exc}", "critical")

    def _on_show_logs(self, _item: Gtk.MenuItem) -> None:
        logger.info(">>> Menu clicked: Follow Logs")
        try:
            _launch_terminal("journalctl --user -u powerlayer -f")
        except Exception as exc:
            logger.exception("Error in _on_show_logs handler: %s", exc)

    def _on_quit(self, _item: Gtk.MenuItem) -> None:
        logger.info(">>> Menu clicked: Quit Tray")
        try:
            self._reader.stop()
            Gtk.main_quit()
        except Exception as exc:
            logger.exception("Error in _on_quit handler: %s", exc)

    # ── Gtk.StatusIcon Popup Handlers ────────────────────────────────────────

    def _on_status_icon_popup(self, icon, button, activate_time):
        logger.info(">>> Gtk.StatusIcon popup-menu signal triggered (button=%s, time=%s)", button, activate_time)
        try:
            self._menu.popup(
                None, None,
                Gtk.StatusIcon.position_menu, icon,
                button, activate_time,
            )
        except Exception as exc:
            logger.exception("Error in _on_status_icon_popup: %s", exc)

    def _on_status_icon_activate(self, icon):
        logger.info(">>> Gtk.StatusIcon activate signal triggered (left click)")
        try:
            self._menu.popup(
                None, None,
                Gtk.StatusIcon.position_menu, icon,
                0, Gtk.get_current_event_time(),
            )
        except Exception as exc:
            logger.exception("Error in _on_status_icon_activate: %s", exc)

    # ── Dynamic Updates ──────────────────────────────────────────────────────

    def _update_menu(self) -> bool:
        try:
            st = self._reader.status

            if st["running"]:
                icon_name = _ICON_THROTTLE if st["throttled_apps"] else _ICON_ACTIVE
                self._lbl_status.set_label("⚡ Orbit — Active")
            else:
                icon_name = _ICON_IDLE
                self._lbl_status.set_label("⚡ Orbit — Idle / No DB")

            png = _icon_path(icon_name)

            bat = st.get("battery_pct")
            bat_str = f"{bat:.0f}%" if bat is not None else "—"
            self._lbl_battery.set_label(f"🔋 Battery: {bat_str}  |  {st['active_procs']} apps tracked")

            thr = st.get("throttled_apps", [])
            if thr:
                self._lbl_throttled.set_label(f"🚦 Throttled: {', '.join(thr[:3])}")
            else:
                self._lbl_throttled.set_label("🚦 Throttled: none")

            if not self._use_status_icon and _APPINDICATOR:
                if png:
                    self._indicator.set_icon_full(str(png), "Orbit status icon")
                else:
                    self._indicator.set_icon_full(_icon_name_or_fallback(icon_name), "Orbit status icon")
            elif self._use_status_icon:
                if png:
                    self._status_icon.set_from_file(str(png))
                else:
                    self._status_icon.set_from_icon_name(_ICON_FALLBACK)
        except Exception as exc:
            logger.exception("Error during _update_menu: %s", exc)

        return True

    def run(self) -> None:
        logger.info("Starting OrbitTrayApp main loop...")
        self._reader.start()
        _send_desktop_notify("Orbit", "Tray indicator active. ⚡")
        GLib.timeout_add(500, self._update_menu)
        GLib.timeout_add(self.UPDATE_INTERVAL_MS, self._update_menu)
        Gtk.main()


def main() -> None:
    ap = argparse.ArgumentParser(description="Orbit tray indicator")
    ap.add_argument("--db", type=Path,
                    default=_PROJECT_ROOT / "data" / "runtime" / "sandbox.db",
                    help="Path to the Orbit SQLite database")
    args = ap.parse_args()

    _log_system_diagnostics()

    app = OrbitTrayApp(args.db)
    try:
        app.run()
    except KeyboardInterrupt:
        logger.info("Tray app interrupted by KeyboardInterrupt. Exiting.")
    except Exception as exc:
        logger.exception("Unhandled exception in main tray app: %s", exc)


if __name__ == "__main__":
    main()
