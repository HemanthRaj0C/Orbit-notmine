"""
tests/test_tray.py
──────────────────
Tray logic that does not need a display: the status → icon/menu-text mapping
(tray_view), mode precedence (_current_mode) and backend choice (_choose_backend).

cli/tray.py imports PyGObject inside try/except, so the module imports fine on
machines without GTK; only the `gtk`-marked test needs the real thing.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from cli import tray
from cli.tray import (
    _ICON_ACTIVE, _ICON_IDLE, _ICON_SHADOW, _ICON_THROTTLE,
    OrbitTrayApp, TrayView, tray_view,
)


def _status(**kw) -> dict:
    st = {"running": True, "battery_pct": 81.4, "on_ac": 0, "shadow": 0,
          "active_procs": 12, "throttled_apps": [], "total_actions": 5}
    st.update(kw)
    return st


# ── tray_view: headline + icon per state ──────────────────────────────────────

def test_tray_view_not_running_is_idle_icon_and_ignores_throttled_list():
    """daemon not running → slate icon, 'Not running', stale throttled list not shown"""
    v = tray_view(_status(running=False, throttled_apps=["zen"]), "live")
    assert v.icon == _ICON_IDLE
    assert v.headline == "Orbit · Not running"
    assert v.apps_line == "Monitoring 12 apps  ·  none slowed"


def test_tray_view_not_running_wins_over_every_mode():
    """'not running' takes precedence over paused / shadow / live"""
    for mode in ("paused", "shadow", "live"):
        assert tray_view(_status(running=False), mode).headline == "Orbit · Not running"


def test_tray_view_paused():
    """paused → slate icon, 'Paused' (even with throttled apps reported)"""
    v = tray_view(_status(throttled_apps=["zen"]), "paused")
    assert (v.icon, v.headline) == (_ICON_IDLE, "Orbit · Paused")


def test_tray_view_shadow():
    """shadow → indigo icon, 'Observing (shadow mode)'"""
    v = tray_view(_status(), "shadow")
    assert (v.icon, v.headline) == (_ICON_SHADOW, "Orbit · Observing (shadow mode)")


def test_tray_view_live_idle_is_active_icon():
    """live with nothing throttled → teal icon, 'Active', monitoring count"""
    v = tray_view(_status(active_procs=7), "live")
    assert (v.icon, v.headline) == (_ICON_ACTIVE, "Orbit · Active")
    assert v.apps_line == "Monitoring 7 apps  ·  none slowed"


def test_tray_view_live_with_throttled_apps_is_amber():
    """live with throttled apps → amber icon, 'Saving battery', apps listed"""
    v = tray_view(_status(throttled_apps=["zen", "dropbox"]), "live")
    assert (v.icon, v.headline) == (_ICON_THROTTLE, "Orbit · Saving battery")
    assert v.apps_line == "Slowed: zen, dropbox"


def test_tray_view_more_than_three_throttled_apps_are_summarised():
    """more than 3 slowed apps → first 3 plus '+N'"""
    v = tray_view(_status(throttled_apps=["a", "b", "c", "d", "e"]), "live")
    assert v.apps_line == "Slowed: a, b, c +2"
    assert tray_view(_status(throttled_apps=["a", "b", "c"]), "live").apps_line == "Slowed: a, b, c"


def test_tray_view_monitoring_singular():
    """exactly one monitored app → 'app', not 'apps'"""
    assert tray_view(_status(active_procs=1), "live").apps_line == "Monitoring 1 app  ·  none slowed"
    assert tray_view(_status(active_procs=0), "live").apps_line == "Monitoring 0 apps  ·  none slowed"


# ── tray_view: battery line ───────────────────────────────────────────────────

def test_tray_view_battery_none():
    """battery None (desktop) → 'No battery detected'"""
    assert tray_view(_status(battery_pct=None), "live").battery_line == "No battery detected"


def test_tray_view_battery_on_ac():
    """on AC → 'Battery 81%  ·  plugged in' (rounded)"""
    assert tray_view(_status(battery_pct=80.6, on_ac=1), "live").battery_line == "Battery 81%  ·  plugged in"


def test_tray_view_battery_discharging():
    """on battery (on_ac 0 or missing) → 'discharging'"""
    assert tray_view(_status(battery_pct=42.0, on_ac=0), "live").battery_line == "Battery 42%  ·  discharging"
    st = _status(battery_pct=42.0)
    del st["on_ac"]
    assert tray_view(st, "live").battery_line == "Battery 42%  ·  discharging"


def test_tray_view_tooltip_is_headline_and_battery():
    """tooltip = headline + newline + battery line"""
    v = tray_view(_status(battery_pct=None), "shadow")
    assert v.tooltip == "Orbit · Observing (shadow mode)\nNo battery detected"
    assert isinstance(v, TrayView)


def test_tray_view_initial_reader_status_works():
    """the StatusReader's initial dict (no on_ac/shadow keys) is accepted"""
    reader = tray.StatusReader.__new__(tray.StatusReader)
    tray.StatusReader.__init__(reader, db_path=tray.Path("/nonexistent.db"))
    v = tray_view(reader.status, "shadow")
    assert v.headline == "Orbit · Not running" and v.battery_line == "No battery detected"


def test_tray_view_missing_running_key_raises_like_before():
    """a status without 'running' raises KeyError (as the inline code did; _update_menu logs it)"""
    with pytest.raises(KeyError):
        tray_view({}, "live")


# ── _current_mode precedence ──────────────────────────────────────────────────

def _mode(state: dict, daemon_shadow=None, config_shadow=True):
    cfg = {"shadow_mode": config_shadow}
    with patch("cli.tray.read_state", return_value=state), \
         patch("core.config.load_config", return_value=(cfg, [])):
        return OrbitTrayApp._current_mode(daemon_shadow)


def test_current_mode_paused_in_state_wins():
    """state.json paused → 'paused', whatever the rest says"""
    assert _mode({"paused": True, "shadow_mode": False}, daemon_shadow=0, config_shadow=False) == "paused"


def test_current_mode_state_shadow_flag_beats_daemon_and_config():
    """state.json shadow_mode beats the daemon heartbeat flag and config"""
    assert _mode({"shadow_mode": False}, daemon_shadow=1, config_shadow=True) == "live"
    assert _mode({"shadow_mode": True}, daemon_shadow=0, config_shadow=False) == "shadow"
    assert _mode({"paused": False, "shadow_mode": False}, daemon_shadow=1) == "live"


def test_current_mode_daemon_flag_beats_config():
    """no state toggle → the daemon's reported shadow flag decides"""
    assert _mode({}, daemon_shadow=0, config_shadow=True) == "live"
    assert _mode({}, daemon_shadow=1, config_shadow=False) == "shadow"


def test_current_mode_falls_back_to_config():
    """no state and no daemon flag → config.yaml shadow_mode"""
    assert _mode({}, daemon_shadow=None, config_shadow=False) == "live"
    assert _mode({}, daemon_shadow=None, config_shadow=True) == "shadow"


def test_current_mode_config_error_means_shadow():
    """config cannot be loaded → safe default 'shadow'"""
    with patch("cli.tray.read_state", return_value={}), \
         patch("core.config.load_config", side_effect=RuntimeError("broken")):
        assert OrbitTrayApp._current_mode(None) == "shadow"


# ── _choose_backend ───────────────────────────────────────────────────────────

def _backend(*, env: dict, host, appindicator: bool = True) -> str:
    with patch.dict(tray.os.environ, env, clear=True), \
         patch("cli.tray._sni_host_available", return_value=host), \
         patch("cli.tray._APPINDICATOR", appindicator):
        return tray._choose_backend()


X11 = {"DISPLAY": ":0", "XDG_SESSION_TYPE": "x11"}
WAYLAND = {"WAYLAND_DISPLAY": "wayland-1", "XDG_SESSION_TYPE": "wayland"}


@pytest.mark.parametrize("forced", ["appindicator", "statusicon", "AppIndicator", "STATUSICON"])
def test_choose_backend_env_override_wins(forced):
    """ORBIT_TRAY_BACKEND=appindicator|statusicon (any case) is obeyed without probing"""
    with patch.dict(tray.os.environ, {**WAYLAND, "ORBIT_TRAY_BACKEND": forced}, clear=True), \
         patch("cli.tray._sni_host_available", side_effect=AssertionError("must not probe")), \
         patch("cli.tray._APPINDICATOR", False):
        assert tray._choose_backend() == forced.lower()


def test_choose_backend_invalid_override_is_ignored():
    """an unknown ORBIT_TRAY_BACKEND value falls through to auto-detection"""
    assert _backend(env={**X11, "ORBIT_TRAY_BACKEND": "qt"}, host=False) == "statusicon"


@pytest.mark.parametrize("env_name,env", [("x11", X11), ("wayland", WAYLAND)])
@pytest.mark.parametrize("host", [True, None])
def test_choose_backend_appindicator_when_host_present_or_unknown(env_name, env, host):
    """with AppIndicator available, an SNI host (or an unknown answer) → appindicator"""
    assert _backend(env=env, host=host) == "appindicator"


def test_choose_backend_x11_without_sni_host_uses_statusicon():
    """X11 and no SNI host → classic XEmbed StatusIcon"""
    assert _backend(env=X11, host=False) == "statusicon"


def test_choose_backend_wayland_without_sni_host_still_appindicator():
    """Wayland has no XEmbed: stay on appindicator (icon shows once a host starts)"""
    assert _backend(env=WAYLAND, host=False) == "appindicator"
    assert _backend(env={"XDG_SESSION_TYPE": "wayland"}, host=False) == "appindicator"


@pytest.mark.parametrize("host", [True, False, None])
def test_choose_backend_x11_without_appindicator_uses_statusicon(host):
    """no AppIndicator typelib on X11 → statusicon regardless of host"""
    assert _backend(env=X11, host=host, appindicator=False) == "statusicon"


@pytest.mark.parametrize("host", [True, False, None])
def test_choose_backend_wayland_without_appindicator_is_none(host):
    """no AppIndicator typelib on Wayland → 'none' (tray cannot start)"""
    assert _backend(env=WAYLAND, host=host, appindicator=False) == "none"


# ── Needs real PyGObject ──────────────────────────────────────────────────────

@pytest.mark.gtk
def test_sni_host_probe_with_real_gi_never_raises():
    """with PyGObject installed, the D-Bus SNI probe returns True/False/None and never raises"""
    gi = pytest.importorskip("gi")
    try:
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk  # noqa: F401
    except (ValueError, ImportError) as exc:
        pytest.skip(f"GTK 3 typelibs not (fully) installed: {exc}")
    assert tray._GTK is True
    assert tray._sni_host_available() in (True, False, None)


# ── _update_menu wiring (GTK widgets replaced by mocks) ───────────────────────

def _fake_app(status: dict, use_status_icon: bool):
    app = OrbitTrayApp.__new__(OrbitTrayApp)        # skip __init__ (needs a display)
    app._reader = MagicMock(status=status)
    app._use_status_icon = use_status_icon
    app._last_icon = None
    app._mode_items = {}
    app._updating_toggle = False
    app._lbl_status, app._lbl_battery, app._lbl_throttled = MagicMock(), MagicMock(), MagicMock()
    app._indicator, app._status_icon = MagicMock(), MagicMock()
    return app


def test_update_menu_sets_labels_and_indicator_from_tray_view():
    """_update_menu writes tray_view's lines to the menu and the icon/title to the indicator"""
    st = _status(throttled_apps=["zen"], battery_pct=50.0, on_ac=1)
    app = _fake_app(st, use_status_icon=False)
    with patch("cli.tray.read_state", return_value={"shadow_mode": False}), \
         patch("cli.tray._theme_icon", side_effect=lambda n: n):
        assert app._update_menu() is True
    app._lbl_status.set_label.assert_called_once_with("Orbit · Saving battery")
    app._lbl_battery.set_label.assert_called_once_with("Battery 50%  ·  plugged in")
    app._lbl_throttled.set_label.assert_called_once_with("Slowed: zen")
    app._indicator.set_icon_full.assert_called_once_with(_ICON_THROTTLE, "Orbit · Saving battery")
    app._indicator.set_title.assert_called_once_with("Orbit · Saving battery")
    assert app._last_icon == _ICON_THROTTLE


def test_update_menu_status_icon_gets_tooltip_and_icon_only_on_change():
    """StatusIcon backend: tooltip every time, icon only when it changes"""
    app = _fake_app(_status(battery_pct=None), use_status_icon=True)
    with patch("cli.tray.read_state", return_value={"shadow_mode": True}), \
         patch("cli.tray._theme_icon", side_effect=lambda n: n):
        app._update_menu()
        app._update_menu()
    app._status_icon.set_from_icon_name.assert_called_once_with(_ICON_SHADOW)
    assert app._status_icon.set_tooltip_text.call_count == 2
    app._status_icon.set_tooltip_text.assert_called_with("Orbit · Observing (shadow mode)\nNo battery detected")


def test_update_menu_bad_status_is_logged_not_raised():
    """a malformed status dict is logged and the GLib timer keeps running (returns True)"""
    app = _fake_app({}, use_status_icon=False)
    with patch("cli.tray.read_state", return_value={}):
        assert app._update_menu() is True
    app._lbl_status.set_label.assert_not_called()
