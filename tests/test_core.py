"""
tests/test_core.py
──────────────────
Tests for the review-fix modules:
  config validation, runtime state, battery detection, desktop providers,
  app identity, audio parsing, state machine (hysteresis), daemon helpers
  (suspend-safe foreground time, sync ratio, active hours, single instance),
  DB migrations + real transactions, aggregator drain, correction modes,
  and a full daemon cycle against the real process table.
"""

from __future__ import annotations

import pytest

import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch


# ── Config ────────────────────────────────────────────────────────────────────
from core.config import ConfigWatcher, DEFAULT_WHITELIST, load_config  # noqa: E402


def test_config_missing_whitelist_key_keeps_the_built_in_whitelist_never_empty(tmp_path):
    """config: missing whitelist key keeps the built-in whitelist (never empty)"""
    d = str(tmp_path)
    p = Path(d) / "c.yaml"
    p.write_text("policy:\n  confidence_threshold: 0.8\n")
    cfg, problems = load_config(p)
    assert len(cfg["policy"]["whitelist"]) == len(DEFAULT_WHITELIST)
    assert cfg["policy"]["confidence_threshold"] == 0.8
    assert cfg["policy"]["throttle_votes"] == 3      # default filled in


def test_config_user_whitelist_is_added_to_the_built_in_one(tmp_path):
    """config: user whitelist is ADDED to the built-in one"""
    d = str(tmp_path)
    p = Path(d) / "c.yaml"
    p.write_text("policy:\n  whitelist: [myapp]\n")
    wl = load_config(p)[0]["policy"]["whitelist"]
    assert "myapp" in wl and "Hyprland" in wl and "waybar" in wl


def test_config_invalid_values_are_reported_and_replaced_by_defaults(tmp_path):
    """config: invalid values are reported and replaced by defaults"""
    d = str(tmp_path)
    p = Path(d) / "c.yaml"
    p.write_text("policy:\n  confidence_threshold: 7\n  active_hours: oops\nshadow_mode: maybe\n")
    cfg, problems = load_config(p)
    assert cfg["policy"]["confidence_threshold"] == 0.90
    assert cfg["policy"]["active_hours"] == [9, 18]
    assert cfg["shadow_mode"] is True
    assert len(problems) >= 3


def test_config_watcher_keeps_the_last_good_config_when_yaml_breaks(tmp_path):
    """config: watcher keeps the last good config when YAML breaks"""
    d = str(tmp_path)
    p = Path(d) / "c.yaml"
    p.write_text("policy:\n  confidence_threshold: 0.8\n")
    w = ConfigWatcher(p)
    time.sleep(0.01)
    p.write_text("policy: [unclosed\n")
    os.utime(p, (time.time() + 5, time.time() + 5))
    assert w.poll() is False
    assert w.config["policy"]["confidence_threshold"] == 0.8


# ── Runtime state ─────────────────────────────────────────────────────────────
from core.state import effective_shadow, read_state, write_state  # noqa: E402


def test_state_tray_toggle_gt_cli_flag_gt_config_pause_always_means_shadow(tmp_path):
    """state: tray toggle > CLI flag > config; pause always means shadow"""
    d = str(tmp_path)
    sp = Path(d) / "state.json"
    cfg = {"shadow_mode": True}
    assert effective_shadow(cfg, read_state(sp), cli_default=False) is False   # --live
    assert effective_shadow(cfg, read_state(sp)) is True                       # config
    write_state({"shadow_mode": True}, sp)
    assert effective_shadow(cfg, read_state(sp), cli_default=False) is True    # toggle wins
    write_state({"shadow_mode": False, "paused": True}, sp)
    assert effective_shadow(cfg, read_state(sp)) is True
    assert json.loads(sp.read_text())["paused"] is True
    assert not list(Path(d).glob(".state-*"))                                   # atomic, no temp left


# ── Battery ───────────────────────────────────────────────────────────────────
from collector.battery import find_batteries, on_ac_power, read_battery  # noqa: E402


def _supply(root: Path, name: str, **files):
    d = root / name
    d.mkdir()
    for k, v in files.items():
        (d / k).write_text(f"{v}\n")


def test_battery_finds_bat0_bat1_cmb0_by_type_skips_peripheral_scope_device(tmp_path):
    """battery: finds BAT0/BAT1/CMB0 by type, skips peripheral (scope=Device) batteries"""
    d = str(tmp_path)
    r = Path(d)
    _supply(r, "BAT0", type="Battery", capacity=50, present=1)
    _supply(r, "CMB0", type="Battery", capacity=70)
    _supply(r, "hidpp_battery_0", type="Battery", scope="Device", capacity=10)
    _supply(r, "ADP1", type="Mains", online=0)
    assert [p.name for p in find_batteries(r)] == ["BAT0", "CMB0"]
    assert on_ac_power(r) is False


def test_battery_energy_counters_fractional_pct_and_dual_batteries_combine(tmp_path):
    """battery: energy counters give fractional %, dual batteries combine by energy"""
    d = str(tmp_path)
    r = Path(d)
    _supply(r, "BAT0", type="Battery", energy_now=20_000_000, energy_full=40_000_000,
            power_now=8_000_000, status="Discharging", capacity=50)
    _supply(r, "BAT1", type="Battery", energy_now=10_000_000, energy_full=20_000_000,
            status="Unknown", capacity=50)
    rd = read_battery(root=r)
    assert abs(rd.percent - 50.0) < 1e-6 and abs(rd.energy_wh - 30.0) < 1e-6
    assert rd.power_w == 8.0 and rd.status == "Discharging"


def test_battery_charge_now_voltage_ah_path_empty_current_now_is_tolerated(tmp_path):
    """battery: charge_now + voltage (µAh) path; empty current_now is tolerated"""
    d = str(tmp_path)
    r = Path(d)
    _supply(r, "BAT0", type="Battery", charge_now=208000, charge_full=416000,
            voltage_now=12_000_000, current_now="", capacity=50)
    rd = read_battery(root=r)
    assert abs(rd.percent - 50.0) < 1e-6 and rd.power_w is None


def test_battery_desktop_without_battery_to_percent_none_never_a_fake_100_pct(tmp_path):
    """battery: desktop without battery → percent None (never a fake 100%)"""
    d = str(tmp_path)
    assert read_battery(root=Path(d)).percent is None


# ── Desktop providers ─────────────────────────────────────────────────────────
from collector import desktop  # noqa: E402


def _cp(stdout: str, rc: int = 0):
    return MagicMock(returncode=rc, stdout=stdout, stderr="")


def test_desktop_hyprland_activewindow_json_to_pid_fullscreen():
    """desktop: hyprland activewindow JSON → pid + fullscreen"""
    out = json.dumps({"pid": 4242, "fullscreen": 2, "class": "mpv"})
    with patch("collector.desktop.shutil.which", return_value="/usr/bin/hyprctl"), \
         patch("collector.desktop.subprocess.run", return_value=_cp(out)):
        fg = desktop._fg_hyprland({"HYPRLAND_INSTANCE_SIGNATURE": "x"})
    assert fg.pid == 4242 and fg.fullscreen and fg.app_class == "mpv"


def test_desktop_sway_i3_tree_walk_finds_the_focused_node():
    """desktop: sway/i3 tree walk finds the focused node"""
    tree = {"nodes": [{"nodes": [{"focused": False, "pid": 1},
                                 {"focused": True, "pid": 77, "fullscreen_mode": 1, "app_id": "foot"}]}]}
    with patch("collector.desktop.shutil.which", return_value="/usr/bin/swaymsg"), \
         patch("collector.desktop.subprocess.run", return_value=_cp(json.dumps(tree))):
        fg = desktop._fg_sway({"SWAYSOCK": "/x"})
    assert fg.pid == 77 and fg.fullscreen


def test_desktop_x11_via_xprop_when_xdotool_is_missing():
    """desktop: x11 via xprop when xdotool is missing"""
    def which(n):
        return "/usr/bin/xprop" if n == "xprop" else None
    outs = iter([_cp("_NET_ACTIVE_WINDOW(WINDOW): window id # 0x3a00007\n"),
                 _cp("_NET_WM_PID(CARDINAL) = 999\n"),
                 _cp("_NET_WM_STATE(ATOM) = _NET_WM_STATE_FULLSCREEN\n")])
    with patch("collector.desktop.shutil.which", side_effect=which), \
         patch("collector.desktop.subprocess.run", side_effect=lambda *a, **k: next(outs)):
        fg = desktop._fg_x11({"DISPLAY": ":0"})
    assert fg.pid == 999 and fg.fullscreen


def test_desktop_probe_returns_none_unknown_when_no_provider_works():
    """desktop: probe returns None (unknown) when no provider works"""
    probe = desktop.DesktopProbe(env={})
    with patch.dict(desktop.FOREGROUND_PROVIDERS, {k: (lambda env: None) for k in desktop.FOREGROUND_PROVIDERS}):
        assert probe.foreground() is None


def test_desktop_input_irq_idle_detector_counts_time_since_the_last_counter(tmp_path):
    """desktop: input-IRQ idle detector counts time since the last counter change"""
    d = str(tmp_path)
    f = Path(d) / "interrupts"
    f.write_text("CPU0 CPU1\n  1:  10  5  IR-IO-APIC 1-edge i8042\n  9: 3 3 acpi\n")
    idle = desktop._InterruptIdle(f)
    idle({})
    time.sleep(0.05)
    assert idle({}) >= 40
    f.write_text("CPU0 CPU1\n  1:  11  5  IR-IO-APIC 1-edge i8042\n  9: 3 3 acpi\n")
    assert idle({}) < 40
    f.write_text("CPU0\n 9: 3 acpi\n")
    assert idle({}) is None            # no input IRQs → unknown


@pytest.mark.linux_only("compositor sockets in $XDG_RUNTIME_DIR (collector/desktop.py is the Linux desktop probe)")
def test_desktop_compositor_sockets_are_discovered_without_session_env_systemd(tmp_path):
    """desktop: compositor sockets are discovered without session env (systemd service case)"""
    d = str(tmp_path)
    rt = Path(d)
    (rt / "hypr" / "abc123").mkdir(parents=True)
    (rt / "hypr" / "abc123" / ".socket.sock").write_text("")
    (rt / "wayland-1").write_text("")
    with patch.dict(os.environ, {"XDG_RUNTIME_DIR": d}, clear=True):
        env = desktop._discover_session_env()
    assert env["HYPRLAND_INSTANCE_SIGNATURE"] == "abc123"
    assert env["WAYLAND_DISPLAY"] == "wayland-1"


# ── App identity ──────────────────────────────────────────────────────────────
from collector.appid import ProcInfo, app_of_pid, group_apps, user_unit_of  # noqa: E402

U = 1000
APP = f"/user.slice/user-{U}.slice/user@{U}.service/app.slice"
SESSION = f"/user.slice/user-{U}.slice/session-3.scope"


def P(pid, ppid, name, cg, cpu=1.0, uid=U, cmd=""):
    return ProcInfo(pid=pid, ppid=ppid, name=name, uid=uid, cpu_pct=cpu, cgroup=cg, cmdline=cmd)


def test_appid_user_unit_of_accepts_app_slice_background_slice_units_only():
    """appid: user_unit_of accepts app.slice/background.slice units only"""
    assert user_unit_of(f"{APP}/app-firefox-12.scope", U) == "app-firefox-12.scope"
    assert user_unit_of(f"/user.slice/user-{U}.slice/user@{U}.service/background.slice/x.service", U) == "x.service"
    assert user_unit_of(f"/user.slice/user-{U}.slice/user@{U}.service/session.slice/pipewire.service", U) is None
    assert user_unit_of(SESSION, U) is None
    assert user_unit_of(f"/user.slice/user-1001.slice/user@1001.service/app.slice/a.scope", U) is None


def test_appid_flatpak_browser_and_tabs_are_one_app_named_after_binary():
    """appid: flatpak browser + its tab processes are ONE app named after the real binary"""
    cg = f"{APP}/app-flatpak-app.zen_browser.zen-1653415275.scope"
    procs = [P(4156, 4155, "bwrap", cg), P(4157, 4156, "zen", cg, 5),
             P(4359, 4264, "Isolated Web Co", cg, 30), P(4264, 4157, "zen", cg, 1)]
    apps = group_apps(procs, my_uid=U)
    assert len(apps) == 1
    app = next(iter(apps.values()))
    assert app.name == "zen" and app.cpu_pct == 37.0 and app.units == {cg.rsplit('/', 1)[1]}
    assert app_of_pid(apps, 4359) is app


def test_appid_processes_outside_units_group_by_top_level_ancestor_children():
    """appid: processes outside units group by top-level ancestor; children follow the unit"""
    vs = f"{APP}/app-com.microsoft.VSCode-6591.scope"
    procs = [P(1, 0, "systemd", "/init.scope"), P(3267, 1, "Hyprland", SESSION),
             P(3975, 1, "kitty", SESSION), P(4000, 3975, "zsh", SESSION), P(4100, 4000, "python3", SESSION),
             P(6591, 1, "code", vs), P(6602, 6591, "code", SESSION)]
    apps = group_apps(procs, my_uid=U, whitelist=["Hyprland"])
    kitty = app_of_pid(apps, 4100)
    assert kitty.name == "kitty" and set(kitty.pids) == {3975, 4000, 4100}
    assert app_of_pid(apps, 6602).key == "unit:app-com.microsoft.VSCode-6591.scope"
    assert app_of_pid(apps, 3267).protected


def test_appid_other_users_kernel_threads_and_orbit_itself_are_excluded():
    """appid: other users, kernel threads and Orbit itself are excluded"""
    procs = [P(2, 0, "kthreadd", ""), P(84, 2, "irq/9-acpi", ""),
             P(500, 1, "sshd", "/system.slice/sshd.service", uid=0),
             P(900, 1, "python3", SESSION, cmd="python3 /opt/orbit/tools/powerlayer_daemon.py"),
             P(901, 1, "dropbox", f"{APP}/app-dropbox.scope")]
    apps = group_apps(procs, my_uid=U, self_markers=["/opt/orbit"])
    assert [a.name for a in apps.values()] == ["dropbox"]


def test_appid_only_orbit_s_own_entry_points_count_as_self_editor_on_the_repo():
    """appid: only Orbit's own entry points count as 'self' (editor on the repo / .venv python are apps)"""
    from core.daemon import _SELF_MARKERS
    from core.paths import PROJECT_ROOT as R
    procs = [P(10, 1, "python3", SESSION, cmd=f"python3 {R}/tools/powerlayer_daemon.py"),
             P(11, 1, "code", SESSION, cmd=f"code {R}"),
             P(12, 1, "python3", SESSION, cmd=f"{R}/.venv/bin/python -c pass")]
    apps = group_apps(procs, my_uid=U, self_markers=_SELF_MARKERS)
    assert sorted(a.pids[0] for a in apps.values()) == [11, 12]


def test_appid_a_process_tree_started_via_sh_c_is_named_after_the_real_program():
    """appid: a process tree started via 'sh -c' is named after the real program"""
    procs = [P(20, 1, "sh", SESSION, cpu=0), P(21, 20, "dropbox", SESSION, cpu=5)]
    assert [a.name for a in group_apps(procs, my_uid=U).values()] == ["dropbox"]
    procs = [P(30, 1, "kitty", SESSION), P(31, 30, "zsh", SESSION), P(32, 31, "make", SESSION)]
    assert [a.name for a in group_apps(procs, my_uid=U).values()] == ["kitty"]


def test_appid_session_slice_services_are_protected_even_if_not_whitelisted():
    """appid: session.slice services are protected even if not whitelisted"""
    procs = [P(10, 1, "obscure-daemon", f"/user.slice/user-{U}.slice/user@{U}.service/session.slice/x.service")]
    app = next(iter(group_apps(procs, my_uid=U).values()))
    assert app.protected and "session" in app.protected


def test_appid_a_whitelisted_child_does_not_protect_the_whole_app():
    """appid: a whitelisted CHILD does not protect the whole app"""
    cg = f"{APP}/app-dropbox.scope"
    procs = [P(10, 1, "dropbox", cg), P(11, 10, "dbus-daemon", cg)]
    app = next(iter(group_apps(procs, my_uid=U, whitelist=["dbus*"]).values()))
    assert app.protected is None


# ── Audio ─────────────────────────────────────────────────────────────────────
from collector.media import audio_pids  # noqa: E402


def test_media_pactl_json_to_pids_of_non_corked_streams():
    """media: pactl JSON → PIDs of non-corked streams"""
    data = [{"corked": False, "properties": {"application.process.id": "321"}},
            {"corked": True, "properties": {"application.process.id": "654"}}]
    with patch("collector.media.shutil.which", return_value="/usr/bin/pactl"), \
         patch("collector.media.subprocess.run", return_value=_cp(json.dumps(data))):
        assert audio_pids() == {321}


# ── State machine ─────────────────────────────────────────────────────────────
from policy.state_machine import ThrottleStateMachine  # noqa: E402


def test_sm_needs_n_consecutive_throttle_votes_hold_does_not_reset_the_streak():
    """sm: needs N consecutive throttle votes; 'hold' does not reset the streak"""
    sm = ThrottleStateMachine(throttle_votes=3, release_votes=2)
    assert sm.observe("a", "throttle") is None
    assert sm.observe("a", "hold") is None
    assert sm.observe("a", "throttle") is None
    assert sm.observe("a", "throttle") == "throttle"
    sm.commit("a", "throttle")
    assert sm.state("a") == "throttled"


def test_sm_an_allow_vote_resets_the_throttle_streak_no_flapping():
    """sm: an 'allow' vote resets the throttle streak (no flapping)"""
    sm = ThrottleStateMachine(3, 2)
    for v in ("throttle", "throttle", "allow", "throttle", "throttle"):
        assert sm.observe("a", v) is None


def test_sm_throttled_app_stays_throttled_on_hold_one_allow_releases_after_m():
    """sm: throttled app stays throttled on hold/one allow; releases after M allows"""
    sm = ThrottleStateMachine(1, 2)
    sm.observe("a", "throttle"); sm.commit("a", "throttle")
    assert sm.observe("a", "hold") is None
    assert sm.observe("a", "allow") is None
    assert sm.observe("a", "allow") == "release"


def test_sm_release_foreground_audio_override_releases_immediately():
    """sm: 'release' (foreground/audio/override) releases immediately"""
    sm = ThrottleStateMachine(1, 5)
    sm.observe("a", "throttle"); sm.commit("a", "throttle")
    assert sm.observe("a", "release") == "release"


def test_sm_resume_grace_blocks_new_throttles_but_not_releases():
    """sm: resume grace blocks new throttles but not releases"""
    sm = ThrottleStateMachine(1, 1)
    sm.block_new_throttles(60)
    assert sm.observe("a", "throttle") is None
    sm.commit("b", "throttle")
    assert sm.observe("b", "release") == "release"


def test_sm_forget_missing_prunes_vanished_apps_and_reports_throttled_ones():
    """sm: forget_missing prunes vanished apps and reports throttled ones"""
    sm = ThrottleStateMachine(1, 1)
    sm.observe("a", "throttle"); sm.commit("a", "throttle")
    sm.observe("b", "allow")
    assert sm.forget_missing({"c"}) == ["a"]
    assert sm.state("a") == "normal" and not sm._apps


# ── Daemon helpers ────────────────────────────────────────────────────────────
from core.daemon import AppHistory, InstanceLock, app_category, in_active_hours  # noqa: E402


def test_daemon_active_hours_are_start_end_and_may_wrap_midnight():
    """daemon: active hours are [start, end) and may wrap midnight"""
    assert in_active_hours(9, [9, 18]) and in_active_hours(17, [9, 18])
    assert not in_active_hours(18, [9, 18])           # old code: 9 <= h <= 18 included 18:xx
    assert in_active_hours(23, [22, 6]) and in_active_hours(3, [22, 6]) and not in_active_hours(12, [22, 6])


def test_daemon_time_since_foreground_uses_first_seen_when_never_focused_0_when():
    """daemon: time-since-foreground uses first-seen when never focused, 0 when focused"""
    h = AppHistory(first_seen_mono=100.0)
    assert h.time_since_foreground(4100.0, False) == 4000.0
    assert h.time_since_foreground(4100.0, True) == 0.0
    h.last_fg_mono = 4000.0
    assert h.time_since_foreground(4100.0, False) == 100.0
    assert AppHistory().time_since_foreground(5.0, False) == 0.0


def test_daemon_sync_ratio_proxy_is_neutral_until_warmed_up_then_compares():
    """daemon: sync ratio proxy is neutral until warmed up, then compares recent vs long-term"""
    h = AppHistory()
    for _ in range(9):
        assert h.observe_io(10**6) == 1.0
    for _ in range(40):
        h.observe_io(10**6)
    for _ in range(10):
        r = h.observe_io(0)
    assert r < 0.2, r


def test_daemon_app_categories():
    """daemon: app categories"""
    assert app_category("zen") == "browser" and app_category("Isolated Web Co") == "browser"
    assert app_category("dropbox") == "cloud_sync" and app_category("vesktop") == "communication"


@pytest.mark.linux_only("the Linux instance lock is flock (fcntl); Windows: tests/test_windows_platform.py")
def test_daemon_single_instance_lock(tmp_path):
    """daemon: single-instance lock"""
    d = str(tmp_path)
    a, b = InstanceLock(Path(d) / "d.pid"), InstanceLock(Path(d) / "d.pid")
    assert a.acquire() and not b.acquire()
    a.release()
    assert b.acquire()
    b.release()


# ── Storage: migrations, transactions, aggregator ─────────────────────────────
from storage.db import get_connection, transaction  # noqa: E402
from storage import aggregator  # noqa: E402


def test_db_transaction_is_atomic_on_an_autocommit_connection_old_with_conn_was(tmp_path):
    """db: transaction() is atomic on an autocommit connection (old `with conn:` was not)"""
    d = str(tmp_path)
    conn = get_connection(Path(d) / "t.db")
    try:
        with transaction(conn):
            conn.execute("INSERT INTO events (timestamp, app_name, event_type) VALUES (1,'a','idle')")
            conn.execute("INSERT INTO nope VALUES (1)")
    except sqlite3.Error:
        pass
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    conn.close()


def test_db_migrating_an_old_db_merges_case_duplicate_overrides_and_maps(tmp_path):
    """db: migrating an old DB merges case-duplicate overrides and maps factors to modes"""
    d = str(tmp_path)
    p = Path(d) / "old.db"
    c = sqlite3.connect(p)
    c.executescript("""
        CREATE TABLE user_corrections (app_name TEXT PRIMARY KEY, correction_factor REAL DEFAULT 1.0,
                                       observation_count INTEGER DEFAULT 0, last_updated_ts INTEGER);
        INSERT INTO user_corrections VALUES ('Discord', 3.0, 1, 10), ('discord', 0.1, 1, 20);
        CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp INTEGER NOT NULL,
                             app_name TEXT NOT NULL, pid INTEGER, event_type TEXT NOT NULL,
                             cpu_pct REAL DEFAULT 0.0, net_bytes INTEGER DEFAULT 0, battery_pct REAL);
    """)
    c.commit(); c.close()
    conn = get_connection(p)
    rows = conn.execute("SELECT app_name, mode FROM user_corrections").fetchall()
    assert rows == [("discord", "always-throttle")], rows
    assert conn.execute("SELECT mode FROM user_corrections WHERE app_name='DISCORD'").fetchone()
    assert "io_bytes" in {r[1] for r in conn.execute("PRAGMA table_info(events)")}
    conn.close()


def test_aggregator_battery_drain_first_last_reading_of_the_hour_not_the_level(tmp_path):
    """aggregator: battery drain = first − last reading of the hour (not the level)"""
    d = str(tmp_path)
    conn = get_connection(Path(d) / "t.db")
    base = (int(time.time()) - 100 * 3600) // 3600 * 3600
    for i, b in enumerate([80.0, 78.0, 75.0]):
        conn.execute("INSERT INTO events (timestamp, app_name, event_type, cpu_pct, battery_pct) "
                     "VALUES (?, 'a', 'idle', 1.0, ?)", (base + i * 600, b))
    aggregator.run(conn, retention_hours=48, hourly_retention_days=30)
    drain, level = conn.execute("SELECT avg_battery_drain, avg_battery_pct FROM events_hourly").fetchone()
    conn.close()
    assert drain == 5.0 and abs(level - 77.666) < 0.01, (drain, level)


# ── Correction layer ──────────────────────────────────────────────────────────
from model.correction_layer import CorrectionLayer  # noqa: E402


def test_corrections_modes_are_case_insensitive_and_soft_factor_not_forced(tmp_path):
    """corrections: modes are case-insensitive hard rules; soft factor no longer forces conf=1.0"""
    d = str(tmp_path)
    p = Path(d) / "t.db"
    conn = get_connection(p)
    conn.execute("INSERT INTO user_corrections VALUES ('spotify', 3.0, 1, 0, 'always-allow')")
    conn.execute("INSERT INTO user_corrections VALUES ('tracker', 0.5, 1, 0, NULL)")
    cl = CorrectionLayer(p)
    assert cl.get_mode("Spotify") == "always-allow"
    label, conf = cl.apply("tracker", "idle_likely", 0.7)
    conn.close()
    assert conf < 1.0


# ── Full daemon cycle on the real process table ───────────────────────────────


@pytest.mark.linux_only("a real cycle of the Linux platform (process table, systemd probe, euid)")
def test_daemon_real_cycle_writes_events_and_never_throttles_unknown_fg(tmp_path):
    """daemon: a real cycle runs, writes events + heartbeat, never throttles with unknown foreground"""
    from core.config import ConfigWatcher
    from core.daemon import OrbitDaemon
    d = str(tmp_path)
    cfgp = Path(d) / "c.yaml"
    cfgp.write_text("shadow_mode: false\npolicy:\n  throttle_votes: 1\n")
    model = MagicMock()
    model.predict.return_value = ("background_unused", 0.999)
    probe = MagicMock()
    probe.foreground.return_value = None
    probe.idle_ms.return_value = None
    probe.env = dict(os.environ)
    probe.capabilities.return_value = {"foreground": None, "idle": None}
    with patch.dict(os.environ, {"ORBIT_RUNTIME_DIR": d}), \
         patch("core.daemon.read_state", return_value={}), \
         patch("collector.media.audio_pids", return_value=set()):
        dmn = OrbitDaemon(Path(d) / "o.db", cli_shadow=False, model=model, probe=probe,
                          config_watcher=ConfigWatcher(cfgp))
        dmn.enforcer.throttle = MagicMock(return_value="x")
        # A busy background process guarantees at least one app to decide on,
        # even in a near-empty container.
        import subprocess as _sp
        busy = _sp.Popen([sys.executable, "-c", "while True: pass"])
        try:
            dmn.setup()
            time.sleep(0.5)
            dmn.run_cycle()
            time.sleep(0.5)
            dmn.run_cycle()
        finally:
            busy.kill(); busy.wait()
        dmn.enforcer.throttle.assert_not_called()
        h = dmn.conn.execute("SELECT cycle, shadow_mode FROM daemon_health").fetchone()
        assert h == (2, 0), h
        reasons = [r[0] for r in dmn.conn.execute("SELECT reason FROM action_log")]
        assert reasons and all(("unknown" in r) or ("protected" in r) or ("whitelisted" in r)
                               for r in reasons), reasons[:5]
        dmn.teardown()
