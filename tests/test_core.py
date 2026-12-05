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

import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

_results: list[tuple[str, bool, str]] = []


def test(name: str):
    def decorator(fn):
        try:
            fn()
            _results.append((name, True, ""))
            print(f"  ✓ {name}")
        except Exception as exc:
            import traceback
            _results.append((name, False, str(exc)))
            print(f"  ✗ {name}\n      {exc!r}")
            traceback.print_exc(limit=3)
        return fn
    return decorator


# ── Config ────────────────────────────────────────────────────────────────────
print("\n── Config ───────────────────────────────────────────")
from core.config import ConfigWatcher, DEFAULT_WHITELIST, load_config  # noqa: E402


@test("config: missing whitelist key keeps the built-in whitelist (never empty)")
def _():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "c.yaml"
        p.write_text("policy:\n  confidence_threshold: 0.8\n")
        cfg, problems = load_config(p)
        assert len(cfg["policy"]["whitelist"]) == len(DEFAULT_WHITELIST)
        assert cfg["policy"]["confidence_threshold"] == 0.8
        assert cfg["policy"]["throttle_votes"] == 3      # default filled in


@test("config: user whitelist is ADDED to the built-in one")
def _():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "c.yaml"
        p.write_text("policy:\n  whitelist: [myapp]\n")
        wl = load_config(p)[0]["policy"]["whitelist"]
        assert "myapp" in wl and "Hyprland" in wl and "waybar" in wl


@test("config: invalid values are reported and replaced by defaults")
def _():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "c.yaml"
        p.write_text("policy:\n  confidence_threshold: 7\n  active_hours: oops\nshadow_mode: maybe\n")
        cfg, problems = load_config(p)
        assert cfg["policy"]["confidence_threshold"] == 0.90
        assert cfg["policy"]["active_hours"] == [9, 18]
        assert cfg["shadow_mode"] is True
        assert len(problems) >= 3


@test("config: watcher keeps the last good config when YAML breaks")
def _():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "c.yaml"
        p.write_text("policy:\n  confidence_threshold: 0.8\n")
        w = ConfigWatcher(p)
        time.sleep(0.01)
        p.write_text("policy: [unclosed\n")
        os.utime(p, (time.time() + 5, time.time() + 5))
        assert w.poll() is False
        assert w.config["policy"]["confidence_threshold"] == 0.8


# ── Runtime state ─────────────────────────────────────────────────────────────
print("\n── Runtime state ────────────────────────────────────")
from core.state import effective_shadow, read_state, write_state  # noqa: E402


@test("state: tray toggle > CLI flag > config; pause always means shadow")
def _():
    with tempfile.TemporaryDirectory() as d:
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
print("\n── Battery ──────────────────────────────────────────")
from collector.battery import find_batteries, on_ac_power, read_battery  # noqa: E402


def _supply(root: Path, name: str, **files):
    d = root / name
    d.mkdir()
    for k, v in files.items():
        (d / k).write_text(f"{v}\n")


@test("battery: finds BAT0/BAT1/CMB0 by type, skips peripheral (scope=Device) batteries")
def _():
    with tempfile.TemporaryDirectory() as d:
        r = Path(d)
        _supply(r, "BAT0", type="Battery", capacity=50, present=1)
        _supply(r, "CMB0", type="Battery", capacity=70)
        _supply(r, "hidpp_battery_0", type="Battery", scope="Device", capacity=10)
        _supply(r, "ADP1", type="Mains", online=0)
        assert [p.name for p in find_batteries(r)] == ["BAT0", "CMB0"]
        assert on_ac_power(r) is False


@test("battery: energy counters give fractional %, dual batteries combine by energy")
def _():
    with tempfile.TemporaryDirectory() as d:
        r = Path(d)
        _supply(r, "BAT0", type="Battery", energy_now=20_000_000, energy_full=40_000_000,
                power_now=8_000_000, status="Discharging", capacity=50)
        _supply(r, "BAT1", type="Battery", energy_now=10_000_000, energy_full=20_000_000,
                status="Unknown", capacity=50)
        rd = read_battery(root=r)
        assert abs(rd.percent - 50.0) < 1e-6 and abs(rd.energy_wh - 30.0) < 1e-6
        assert rd.power_w == 8.0 and rd.status == "Discharging"


@test("battery: charge_now + voltage (µAh) path; empty current_now is tolerated")
def _():
    with tempfile.TemporaryDirectory() as d:
        r = Path(d)
        _supply(r, "BAT0", type="Battery", charge_now=208000, charge_full=416000,
                voltage_now=12_000_000, current_now="", capacity=50)
        rd = read_battery(root=r)
        assert abs(rd.percent - 50.0) < 1e-6 and rd.power_w is None


@test("battery: desktop without battery → percent None (never a fake 100%)")
def _():
    with tempfile.TemporaryDirectory() as d:
        assert read_battery(root=Path(d)).percent is None


# ── Desktop providers ─────────────────────────────────────────────────────────
print("\n── Desktop providers ────────────────────────────────")
from collector import desktop  # noqa: E402


def _cp(stdout: str, rc: int = 0):
    return MagicMock(returncode=rc, stdout=stdout, stderr="")


@test("desktop: hyprland activewindow JSON → pid + fullscreen")
def _():
    out = json.dumps({"pid": 4242, "fullscreen": 2, "class": "mpv"})
    with patch("collector.desktop.shutil.which", return_value="/usr/bin/hyprctl"), \
         patch("collector.desktop.subprocess.run", return_value=_cp(out)):
        fg = desktop._fg_hyprland({"HYPRLAND_INSTANCE_SIGNATURE": "x"})
    assert fg.pid == 4242 and fg.fullscreen and fg.app_class == "mpv"


@test("desktop: sway/i3 tree walk finds the focused node")
def _():
    tree = {"nodes": [{"nodes": [{"focused": False, "pid": 1},
                                 {"focused": True, "pid": 77, "fullscreen_mode": 1, "app_id": "foot"}]}]}
    with patch("collector.desktop.shutil.which", return_value="/usr/bin/swaymsg"), \
         patch("collector.desktop.subprocess.run", return_value=_cp(json.dumps(tree))):
        fg = desktop._fg_sway({"SWAYSOCK": "/x"})
    assert fg.pid == 77 and fg.fullscreen


@test("desktop: x11 via xprop when xdotool is missing")
def _():
    def which(n):
        return "/usr/bin/xprop" if n == "xprop" else None
    outs = iter([_cp("_NET_ACTIVE_WINDOW(WINDOW): window id # 0x3a00007\n"),
                 _cp("_NET_WM_PID(CARDINAL) = 999\n"),
                 _cp("_NET_WM_STATE(ATOM) = _NET_WM_STATE_FULLSCREEN\n")])
    with patch("collector.desktop.shutil.which", side_effect=which), \
         patch("collector.desktop.subprocess.run", side_effect=lambda *a, **k: next(outs)):
        fg = desktop._fg_x11({"DISPLAY": ":0"})
    assert fg.pid == 999 and fg.fullscreen


@test("desktop: probe returns None (unknown) when no provider works")
def _():
    probe = desktop.DesktopProbe(env={})
    with patch.dict(desktop.FOREGROUND_PROVIDERS, {k: (lambda env: None) for k in desktop.FOREGROUND_PROVIDERS}):
        assert probe.foreground() is None


@test("desktop: input-IRQ idle detector counts time since the last counter change")
def _():
    with tempfile.TemporaryDirectory() as d:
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


@test("desktop: compositor sockets are discovered without session env (systemd service case)")
def _():
    with tempfile.TemporaryDirectory() as d:
        rt = Path(d)
        (rt / "hypr" / "abc123").mkdir(parents=True)
        (rt / "hypr" / "abc123" / ".socket.sock").write_text("")
        (rt / "wayland-1").write_text("")
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": d}, clear=True):
            env = desktop._discover_session_env()
        assert env["HYPRLAND_INSTANCE_SIGNATURE"] == "abc123"
        assert env["WAYLAND_DISPLAY"] == "wayland-1"


# ── App identity ──────────────────────────────────────────────────────────────
print("\n── App identity ─────────────────────────────────────")
from collector.appid import ProcInfo, app_of_pid, group_apps, user_unit_of  # noqa: E402

U = 1000
APP = f"/user.slice/user-{U}.slice/user@{U}.service/app.slice"
SESSION = f"/user.slice/user-{U}.slice/session-3.scope"


def P(pid, ppid, name, cg, cpu=1.0, uid=U, cmd=""):
    return ProcInfo(pid=pid, ppid=ppid, name=name, uid=uid, cpu_pct=cpu, cgroup=cg, cmdline=cmd)


@test("appid: user_unit_of accepts app.slice/background.slice units only")
def _():
    assert user_unit_of(f"{APP}/app-firefox-12.scope", U) == "app-firefox-12.scope"
    assert user_unit_of(f"/user.slice/user-{U}.slice/user@{U}.service/background.slice/x.service", U) == "x.service"
    assert user_unit_of(f"/user.slice/user-{U}.slice/user@{U}.service/session.slice/pipewire.service", U) is None
    assert user_unit_of(SESSION, U) is None
    assert user_unit_of(f"/user.slice/user-1001.slice/user@1001.service/app.slice/a.scope", U) is None


@test("appid: flatpak browser + its tab processes are ONE app named after the real binary")
def _():
    cg = f"{APP}/app-flatpak-app.zen_browser.zen-1653415275.scope"
    procs = [P(4156, 4155, "bwrap", cg), P(4157, 4156, "zen", cg, 5),
             P(4359, 4264, "Isolated Web Co", cg, 30), P(4264, 4157, "zen", cg, 1)]
    apps = group_apps(procs, my_uid=U)
    assert len(apps) == 1
    app = next(iter(apps.values()))
    assert app.name == "zen" and app.cpu_pct == 37.0 and app.units == {cg.rsplit('/', 1)[1]}
    assert app_of_pid(apps, 4359) is app


@test("appid: processes outside units group by top-level ancestor; children follow the unit")
def _():
    vs = f"{APP}/app-com.microsoft.VSCode-6591.scope"
    procs = [P(1, 0, "systemd", "/init.scope"), P(3267, 1, "Hyprland", SESSION),
             P(3975, 1, "kitty", SESSION), P(4000, 3975, "zsh", SESSION), P(4100, 4000, "python3", SESSION),
             P(6591, 1, "code", vs), P(6602, 6591, "code", SESSION)]
    apps = group_apps(procs, my_uid=U, whitelist=["Hyprland"])
    kitty = app_of_pid(apps, 4100)
    assert kitty.name == "kitty" and set(kitty.pids) == {3975, 4000, 4100}
    assert app_of_pid(apps, 6602).key == "unit:app-com.microsoft.VSCode-6591.scope"
    assert app_of_pid(apps, 3267).protected


@test("appid: other users, kernel threads and Orbit itself are excluded")
def _():
    procs = [P(2, 0, "kthreadd", ""), P(84, 2, "irq/9-acpi", ""),
             P(500, 1, "sshd", "/system.slice/sshd.service", uid=0),
             P(900, 1, "python3", SESSION, cmd="python3 /opt/orbit/tools/powerlayer_daemon.py"),
             P(901, 1, "dropbox", f"{APP}/app-dropbox.scope")]
    apps = group_apps(procs, my_uid=U, self_markers=["/opt/orbit"])
    assert [a.name for a in apps.values()] == ["dropbox"]


@test("appid: only Orbit's own entry points count as 'self' (editor on the repo / .venv python are apps)")
def _():
    from core.daemon import _SELF_MARKERS
    from core.paths import PROJECT_ROOT as R
    procs = [P(10, 1, "python3", SESSION, cmd=f"python3 {R}/tools/powerlayer_daemon.py"),
             P(11, 1, "code", SESSION, cmd=f"code {R}"),
             P(12, 1, "python3", SESSION, cmd=f"{R}/.venv/bin/python -c pass")]
    apps = group_apps(procs, my_uid=U, self_markers=_SELF_MARKERS)
    assert sorted(a.pids[0] for a in apps.values()) == [11, 12]


@test("appid: a process tree started via 'sh -c' is named after the real program")
def _():
    procs = [P(20, 1, "sh", SESSION, cpu=0), P(21, 20, "dropbox", SESSION, cpu=5)]
    assert [a.name for a in group_apps(procs, my_uid=U).values()] == ["dropbox"]
    procs = [P(30, 1, "kitty", SESSION), P(31, 30, "zsh", SESSION), P(32, 31, "make", SESSION)]
    assert [a.name for a in group_apps(procs, my_uid=U).values()] == ["kitty"]


@test("appid: session.slice services are protected even if not whitelisted")
def _():
    procs = [P(10, 1, "obscure-daemon", f"/user.slice/user-{U}.slice/user@{U}.service/session.slice/x.service")]
    app = next(iter(group_apps(procs, my_uid=U).values()))
    assert app.protected and "session" in app.protected


@test("appid: a whitelisted CHILD does not protect the whole app")
def _():
    cg = f"{APP}/app-dropbox.scope"
    procs = [P(10, 1, "dropbox", cg), P(11, 10, "dbus-daemon", cg)]
    app = next(iter(group_apps(procs, my_uid=U, whitelist=["dbus*"]).values()))
    assert app.protected is None


# ── Audio ─────────────────────────────────────────────────────────────────────
print("\n── Audio ────────────────────────────────────────────")
from collector.media import audio_pids  # noqa: E402


@test("media: pactl JSON → PIDs of non-corked streams")
def _():
    data = [{"corked": False, "properties": {"application.process.id": "321"}},
            {"corked": True, "properties": {"application.process.id": "654"}}]
    with patch("collector.media.shutil.which", return_value="/usr/bin/pactl"), \
         patch("collector.media.subprocess.run", return_value=_cp(json.dumps(data))):
        assert audio_pids() == {321}


# ── State machine ─────────────────────────────────────────────────────────────
print("\n── State machine (hysteresis) ───────────────────────")
from policy.state_machine import ThrottleStateMachine  # noqa: E402


@test("sm: needs N consecutive throttle votes; 'hold' does not reset the streak")
def _():
    sm = ThrottleStateMachine(throttle_votes=3, release_votes=2)
    assert sm.observe("a", "throttle") is None
    assert sm.observe("a", "hold") is None
    assert sm.observe("a", "throttle") is None
    assert sm.observe("a", "throttle") == "throttle"
    sm.commit("a", "throttle")
    assert sm.state("a") == "throttled"


@test("sm: an 'allow' vote resets the throttle streak (no flapping)")
def _():
    sm = ThrottleStateMachine(3, 2)
    for v in ("throttle", "throttle", "allow", "throttle", "throttle"):
        assert sm.observe("a", v) is None


@test("sm: throttled app stays throttled on hold/one allow; releases after M allows")
def _():
    sm = ThrottleStateMachine(1, 2)
    sm.observe("a", "throttle"); sm.commit("a", "throttle")
    assert sm.observe("a", "hold") is None
    assert sm.observe("a", "allow") is None
    assert sm.observe("a", "allow") == "release"


@test("sm: 'release' (foreground/audio/override) releases immediately")
def _():
    sm = ThrottleStateMachine(1, 5)
    sm.observe("a", "throttle"); sm.commit("a", "throttle")
    assert sm.observe("a", "release") == "release"


@test("sm: resume grace blocks new throttles but not releases")
def _():
    sm = ThrottleStateMachine(1, 1)
    sm.block_new_throttles(60)
    assert sm.observe("a", "throttle") is None
    sm.commit("b", "throttle")
    assert sm.observe("b", "release") == "release"


@test("sm: forget_missing prunes vanished apps and reports throttled ones")
def _():
    sm = ThrottleStateMachine(1, 1)
    sm.observe("a", "throttle"); sm.commit("a", "throttle")
    sm.observe("b", "allow")
    assert sm.forget_missing({"c"}) == ["a"]
    assert sm.state("a") == "normal" and not sm._apps


# ── Daemon helpers ────────────────────────────────────────────────────────────
print("\n── Daemon helpers ───────────────────────────────────")
from core.daemon import AppHistory, InstanceLock, app_category, in_active_hours  # noqa: E402


@test("daemon: active hours are [start, end) and may wrap midnight")
def _():
    assert in_active_hours(9, [9, 18]) and in_active_hours(17, [9, 18])
    assert not in_active_hours(18, [9, 18])           # old code: 9 <= h <= 18 included 18:xx
    assert in_active_hours(23, [22, 6]) and in_active_hours(3, [22, 6]) and not in_active_hours(12, [22, 6])


@test("daemon: time-since-foreground uses first-seen when never focused, 0 when focused")
def _():
    h = AppHistory(first_seen_mono=100.0)
    assert h.time_since_foreground(4100.0, False) == 4000.0
    assert h.time_since_foreground(4100.0, True) == 0.0
    h.last_fg_mono = 4000.0
    assert h.time_since_foreground(4100.0, False) == 100.0
    assert AppHistory().time_since_foreground(5.0, False) == 0.0


@test("daemon: sync ratio proxy is neutral until warmed up, then compares recent vs long-term")
def _():
    h = AppHistory()
    for _ in range(9):
        assert h.observe_io(10**6) == 1.0
    for _ in range(40):
        h.observe_io(10**6)
    for _ in range(10):
        r = h.observe_io(0)
    assert r < 0.2, r


@test("daemon: app categories")
def _():
    assert app_category("zen") == "browser" and app_category("Isolated Web Co") == "browser"
    assert app_category("dropbox") == "cloud_sync" and app_category("vesktop") == "communication"


@test("daemon: single-instance lock")
def _():
    with tempfile.TemporaryDirectory() as d:
        a, b = InstanceLock(Path(d) / "d.pid"), InstanceLock(Path(d) / "d.pid")
        assert a.acquire() and not b.acquire()
        a.release()
        assert b.acquire()
        b.release()


# ── Storage: migrations, transactions, aggregator ─────────────────────────────
print("\n── Storage ──────────────────────────────────────────")
from storage.db import get_connection, transaction  # noqa: E402
from storage import aggregator  # noqa: E402


@test("db: transaction() is atomic on an autocommit connection (old `with conn:` was not)")
def _():
    with tempfile.TemporaryDirectory() as d:
        conn = get_connection(Path(d) / "t.db")
        try:
            with transaction(conn):
                conn.execute("INSERT INTO events (timestamp, app_name, event_type) VALUES (1,'a','idle')")
                conn.execute("INSERT INTO nope VALUES (1)")
        except sqlite3.Error:
            pass
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


@test("db: migrating an old DB merges case-duplicate overrides and maps factors to modes")
def _():
    with tempfile.TemporaryDirectory() as d:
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


@test("aggregator: battery drain = first − last reading of the hour (not the level)")
def _():
    with tempfile.TemporaryDirectory() as d:
        conn = get_connection(Path(d) / "t.db")
        base = (int(time.time()) - 100 * 3600) // 3600 * 3600
        for i, b in enumerate([80.0, 78.0, 75.0]):
            conn.execute("INSERT INTO events (timestamp, app_name, event_type, cpu_pct, battery_pct) "
                         "VALUES (?, 'a', 'idle', 1.0, ?)", (base + i * 600, b))
        aggregator.run(conn, retention_hours=48, hourly_retention_days=30)
        drain, level = conn.execute("SELECT avg_battery_drain, avg_battery_pct FROM events_hourly").fetchone()
        assert drain == 5.0 and abs(level - 77.666) < 0.01, (drain, level)


# ── Correction layer ──────────────────────────────────────────────────────────
print("\n── Correction layer ─────────────────────────────────")
from model.correction_layer import CorrectionLayer  # noqa: E402


@test("corrections: modes are case-insensitive hard rules; soft factor no longer forces conf=1.0")
def _():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "t.db"
        conn = get_connection(p)
        conn.execute("INSERT INTO user_corrections VALUES ('spotify', 3.0, 1, 0, 'always-allow')")
        conn.execute("INSERT INTO user_corrections VALUES ('tracker', 0.5, 1, 0, NULL)")
        cl = CorrectionLayer(p)
        assert cl.get_mode("Spotify") == "always-allow"
        label, conf = cl.apply("tracker", "idle_likely", 0.7)
        assert conf < 1.0


# ── Full daemon cycle on the real process table ───────────────────────────────
print("\n── Daemon integration ───────────────────────────────")


@test("daemon: a real cycle runs, writes events + heartbeat, never throttles with unknown foreground")
def _():
    from core.config import ConfigWatcher
    from core.daemon import OrbitDaemon
    with tempfile.TemporaryDirectory() as d:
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
             patch("core.daemon.audio_pids", return_value=set()):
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


# ── Summary ───────────────────────────────────────────────────────────────────
passed = sum(1 for _, ok, _ in _results if ok)
failed = sum(1 for _, ok, _ in _results if not ok)
print(f"\n{'═'*43}\n  Results: {passed} passed, {failed} failed\n{'═'*43}\n")
if failed:
    sys.exit(1)
