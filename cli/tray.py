"""
cli/tray.py
─────────────────────────────────────────────────────────────────────────────
Orbit Desktop Tray Indicator

Shows a system-tray icon that lets the user see Orbit's battery status at a
glance and access quick actions from a dropdown menu — status dashboard,
battery report, shadow mode toggle, daemon restart, logs, and quit.

Compatibility:
  • GNOME            — requires appindicatorsupport extension
  • KDE Plasma 5/6   — AppIndicator / StatusNotifierItem supported natively
  • XFCE / Kali      — AppIndicator / Gtk.StatusIcon with full terminal support
  • Hyprland / Sway  — via waybar/tray or swaybar tray module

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
from pathlib import Path

logger = logging.getLogger(__name__)

# ── Project root ───────────────────────────────────────────────────────────────
_HERE         = Path(__file__).resolve().parent
_PROJECT_ROOT = _HERE.parent

# ── Icon configuration ─────────────────────────────────────────────────────────
_ICON_DIR      = _PROJECT_ROOT / "assets" / "icons"
_ICON_DIR_STR  = str(_ICON_DIR)
_ICON_ACTIVE   = "powerlayer-active"
_ICON_IDLE     = "powerlayer-idle"
_ICON_THROTTLE = "powerlayer-throttle"
_ICON_FALLBACK = "battery-good-symbolic"


def _icon_path(name: str) -> Path:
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
except Exception:
    _GTK = False

try:
    try:
        gi.require_version("AppIndicator3", "0.1")
        from gi.repository import AppIndicator3
        _APPINDICATOR = True
    except Exception:
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3 as AppIndicator3
        _APPINDICATOR = True
except Exception:
    _APPINDICATOR = False

try:
    gi.require_version("Notify", "0.7")
    from gi.repository import Notify
    Notify.init("Orbit")
    _NOTIFY = True
except Exception:
    _NOTIFY = False


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _send_desktop_notify(title: str, body: str, urgency: str = "normal") -> None:
    """Send a desktop notification via Notify or notify-send."""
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
        except Exception:
            pass
    try:
        subprocess.run(
            ["notify-send", "--urgency", urgency, title, body],
            timeout=3, check=False,
        )
    except FileNotFoundError:
        pass


def _launch_terminal(cmd: str) -> None:
    """
    Launch a terminal emulator running cmd in bash.
    Supports Kali (xfce4-terminal, x-terminal-emulator), Ubuntu, Fedora, KDE, etc.
    """
    bash_cmd = f"{cmd}; echo; read -p 'Press Enter to exit...' dummy"
    
    # Complete list of terminals across distros including Kali, Debian, Fedora, Arch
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
        try:
            if term in ("gnome-terminal", "konsole"):
                subprocess.Popen([term_path, "--", "bash", "-c", bash_cmd])
            elif term == "xfce4-terminal":
                subprocess.Popen([term_path, "-e", f"bash -c \"{bash_cmd}\""])
            else:
                subprocess.Popen([term_path, "-e", "bash", "-c", bash_cmd])
            logger.info("Launched terminal using %s", term)
            return
        except Exception as exc:
            logger.warning("Failed to launch terminal %s: %s", term, exc)
            
    logger.warning("No working terminal found to run: %s", cmd)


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
            except Exception:
                pass

        if not _GTK:
            logger.error("GTK3 is required for Orbit Tray indicator.")
            sys.exit(1)

        self._use_status_icon = not _APPINDICATOR
        if self._use_status_icon:
            logger.warning("AppIndicator3 unavailable. Using Gtk.StatusIcon fallback.")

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
            else:
                self._indicator.set_icon_theme_path(_ICON_DIR_STR)
            self._indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
            self._indicator.set_title("Orbit")
        else:
            if png:
                self._status_icon = Gtk.StatusIcon.new_from_file(str(png))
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
        py  = sys.executable
        cli = str(_PROJECT_ROOT / "cli" / "__init__.py")
        _launch_terminal(f"{py} {cli} --db {self._db_path} status")

    def _on_open_report(self, _item: Gtk.MenuItem) -> None:
        py  = sys.executable
        cli = str(_PROJECT_ROOT / "cli" / "__init__.py")
        _launch_terminal(f"{py} {cli} --db {self._db_path} report")

    def _on_shadow_toggle(self, item: Gtk.CheckMenuItem) -> None:
        self._shadow_mode = item.get_active()
        state = "enabled" if self._shadow_mode else "disabled"
        _send_desktop_notify("Orbit", f"Shadow mode {state}.")
        config_path = _PROJECT_ROOT / "config.yaml"
        if config_path.exists():
            try:
                import yaml
                with open(config_path, "r") as f:
                    cfg = yaml.safe_load(f) or {}
                cfg["shadow_mode"] = self._shadow_mode
                with open(config_path, "w") as f:
                    yaml.safe_dump(cfg, f, default_flow_style=False)
            except Exception as e:
                logger.error("Failed to save shadow_mode: %s", e)

    def _on_restart(self, _item: Gtk.MenuItem) -> None:
        try:
            subprocess.run(
                ["systemctl", "--user", "restart", "powerlayer"],
                timeout=10, check=False,
            )
            _send_desktop_notify("Orbit", "Daemon restarted.")
        except Exception as exc:
            _send_desktop_notify("Orbit", f"Restart failed: {exc}", "critical")

    def _on_show_logs(self, _item: Gtk.MenuItem) -> None:
        _launch_terminal("journalctl --user -u powerlayer -f")

    def _on_quit(self, _item: Gtk.MenuItem) -> None:
        self._reader.stop()
        Gtk.main_quit()

    # ── Gtk.StatusIcon Popup Handlers ────────────────────────────────────────

    def _on_status_icon_popup(self, icon, button, activate_time):
        self._menu.popup(
            None, None,
            Gtk.StatusIcon.position_menu, icon,
            button, activate_time,
        )

    def _on_status_icon_activate(self, icon):
        self._menu.popup(
            None, None,
            Gtk.StatusIcon.position_menu, icon,
            0, Gtk.get_current_event_time(),
        )

    # ── Dynamic Updates ──────────────────────────────────────────────────────

    def _update_menu(self) -> bool:
        st = self._reader.status

        # Status title & icon
        if st["running"]:
            icon_name = _ICON_THROTTLE if st["throttled_apps"] else _ICON_ACTIVE
            self._lbl_status.set_label("⚡ Orbit — Active")
        else:
            icon_name = _ICON_IDLE
            self._lbl_status.set_label("⚡ Orbit — Idle / No DB")

        png = _icon_path(icon_name)

        # Battery & proc info
        bat = st.get("battery_pct")
        bat_str = f"{bat:.0f}%" if bat is not None else "—"
        self._lbl_battery.set_label(f"🔋 Battery: {bat_str}  |  {st['active_procs']} apps tracked")

        # Throttled apps list
        thr = st.get("throttled_apps", [])
        if thr:
            self._lbl_throttled.set_label(f"🚦 Throttled: {', '.join(thr[:3])}")
        else:
            self._lbl_throttled.set_label("🚦 Throttled: none")

        # Update tray icon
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

        return True

    def run(self) -> None:
        self._reader.start()
        _send_desktop_notify("Orbit", "Tray indicator active. ⚡")
        GLib.timeout_add(500, self._update_menu)
        GLib.timeout_add(self.UPDATE_INTERVAL_MS, self._update_menu)
        Gtk.main()


def main() -> None:
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    ap = argparse.ArgumentParser(description="Orbit tray indicator")
    ap.add_argument("--db", type=Path,
                    default=_PROJECT_ROOT / "data" / "runtime" / "sandbox.db",
                    help="Path to the Orbit SQLite database")
    args = ap.parse_args()

    app = OrbitTrayApp(args.db)
    try:
        app.run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
