"""
G4: the Windows platform (orbit_platform/windows/) with every Win32 call mocked,
so it runs on Linux CI as well as on Windows.

  * pure helpers: GetTickCount wrap-around, SYSTEM_POWER_STATUS decoding
  * foreground / fullscreen / idle, battery, audio, pressure sources
  * process source: own user only, ".exe" stripped, PID-reuse-safe parents
  * named-mutex single instance, named stop event, Task Scheduler service host
  * capabilities (every False has a reason), config switch, the bundle
  * the daemon runs a full cycle on the Windows platform (shadow only)
  * Windows-safe CLI / tray helpers (no os.kill(pid, 0), pystray menu model)
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import orbit_platform
from orbit_platform import base
from orbit_platform.windows import audio, capabilities, lock, processes, service, sources
from orbit_platform.windows import win32 as W


@pytest.fixture(autouse=True)
def windows_platform(monkeypatch):
    monkeypatch.setenv("ORBIT_PLATFORM", "windows")
    orbit_platform._reset_cache()
    yield
    orbit_platform._reset_cache()


@pytest.fixture
def win(monkeypatch):
    """Mocked Win32 desktop state."""
    st = SimpleNamespace(fg=4242, quns=W.QUNS_ACCEPTS_NOTIFICATIONS, idle=1500,
                         power=W.decode_power_status(0, 1, 77))
    monkeypatch.setattr(W, "foreground_pid", lambda: st.fg)
    monkeypatch.setattr(W, "notification_state", lambda: st.quns)
    monkeypatch.setattr(W, "idle_ms", lambda: st.idle)
    monkeypatch.setattr(W, "system_power_status", lambda: st.power)
    return st


# ── Pure helpers ──────────────────────────────────────────────────────────────

def test_idle_from_ticks_handles_the_49_day_wraparound():
    assert W.idle_from_ticks(10_000, 7_000) == 3_000
    assert W.idle_from_ticks(5, 0xFFFFFFF0) == 21               # GetTickCount wrapped
    assert W.idle_from_ticks(7_000, 7_000) == 0


@pytest.mark.parametrize("ac,flag,pct,expect", [
    (0, 1, 77, (False, 77.0, False, True)),         # on battery, high
    (1, 8, 40, (True, 40.0, True, True)),           # charging
    (1, 128, 255, (True, None, False, False)),      # desktop: no system battery
    (255, 255, 255, (None, None, False, None)),     # unknown
])
def test_decode_power_status(ac, flag, pct, expect):
    s = W.decode_power_status(ac, flag, pct)
    assert (s.on_ac, s.percent, s.charging, s.has_battery) == expect


@pytest.mark.parametrize("state,full", [(W.QUNS_BUSY, True), (W.QUNS_RUNNING_D3D_FULL_SCREEN, True),
                                        (W.QUNS_PRESENTATION_MODE, True), (W.QUNS_APP, False),
                                        (W.QUNS_ACCEPTS_NOTIFICATIONS, False), (None, False)])
def test_fullscreen_states(state, full):
    assert W.is_fullscreen_state(state) is full


def test_win32_functions_raise_oserror_off_windows():
    if sys.platform == "win32":
        pytest.skip("real Win32 here")
    with pytest.raises(OSError):
        W.foreground_pid()


# ── Foreground / idle ─────────────────────────────────────────────────────────

def test_desktop_reports_foreground_fullscreen_and_idle(win):
    d = sources.new_desktop()
    fg = d.foreground()
    assert (fg.pid, fg.fullscreen, fg.provider) == (4242, False, "win32")
    win.quns = W.QUNS_BUSY
    assert d.foreground().fullscreen is True
    assert d.idle_ms() == 1500
    assert d.capabilities() == {"foreground": "win32", "idle": "win32"}
    assert isinstance(d.env, dict) and isinstance(d, base.ForegroundSource)
    assert isinstance(d, base.IdleSource)


def test_no_foreground_window_is_unknown(win):
    win.fg = None                                   # locked / UAC desktop
    assert sources.new_desktop().foreground() is None


def test_failures_mean_unknown_never_an_exception(win, monkeypatch):
    d = sources.new_desktop()
    monkeypatch.setattr(W, "foreground_pid", MagicMock(side_effect=OSError(5, "denied")))
    monkeypatch.setattr(W, "idle_ms", MagicMock(side_effect=OSError(5, "denied")))
    assert d.foreground() is None and d.idle_ms() is None
    monkeypatch.setattr(W, "foreground_pid", lambda: 1)
    monkeypatch.setattr(W, "notification_state", MagicMock(side_effect=OSError(1, "x")))
    assert d.foreground().fullscreen is False                # unknown fullscreen = not fullscreen


def test_providers_that_cannot_be_called_are_reported_as_none(monkeypatch):
    monkeypatch.setattr(W, "foreground_pid", MagicMock(side_effect=OSError(1, "no user32")))
    monkeypatch.setattr(W, "idle_ms", MagicMock(side_effect=OSError(1, "no user32")))
    d = sources.new_desktop()
    assert d.capabilities() == {"foreground": None, "idle": None}
    assert d.foreground() is None and d.idle_ms() is None


def test_providers_can_be_switched_off(win):
    d = sources.new_desktop("none", "none")
    assert d.foreground() is None and d.idle_ms() is None
    assert d.capabilities() == {"foreground": None, "idle": None}


# ── Battery / pressure / audio ────────────────────────────────────────────────

def test_battery_reading(win):
    b = sources.WindowsBatterySource()
    assert b.discover("auto") == [sources.BATTERY_DEVICE]
    r = b.read(b.discover())
    assert (r.percent, r.on_ac, r.status, r.power_w, r.energy_wh) == (77.0, False, "Discharging",
                                                                       None, None)
    win.power = W.decode_power_status(1, 8, 40)
    assert b.read().status == "Charging"
    win.power = W.decode_power_status(1, 0, 100)
    assert b.read().status == "Full"


def test_desktop_without_battery(win):
    win.power = W.decode_power_status(1, 128, 255)
    b = sources.WindowsBatterySource()
    assert b.discover() == []
    r = b.read([])
    assert r.percent is None and r.on_ac is True


def test_battery_falls_back_to_psutil(monkeypatch):
    monkeypatch.setattr(W, "system_power_status", MagicMock(side_effect=OSError(1, "x")))
    import psutil
    monkeypatch.setattr(psutil, "sensors_battery",
                        lambda: SimpleNamespace(percent=63, power_plugged=False), raising=False)
    r = sources.WindowsBatterySource().read()
    assert (r.percent, r.on_ac, r.status) == (63.0, False, "Discharging")
    monkeypatch.setattr(psutil, "sensors_battery", lambda: None, raising=False)
    assert sources.WindowsBatterySource().read().percent is None
    assert sources.WindowsBatterySource().discover() == []


def test_pressure_is_unavailable_with_a_reason():
    p = sources.WindowsPressureSource()
    assert p.available() is False and "PSI" in p.reason
    assert p.read() == {"cpu": None, "memory": None, "io": None}


def test_audio_source(monkeypatch):
    monkeypatch.setattr(audio, "available", lambda: (True, None))
    monkeypatch.setattr(audio, "active_session_pids", lambda: {11, 12})
    a = sources.WindowsAudioSource()
    assert a.backend() == "wasapi" and a.playing_pids({}) == {11, 12}
    monkeypatch.setattr(audio, "active_session_pids", MagicMock(side_effect=OSError(1, "gone")))
    assert a.playing_pids() == set()                           # contained


def test_audio_unavailable(monkeypatch):
    monkeypatch.setattr(audio, "available", lambda: (False, "WASAPI session query failed: x"))
    a = sources.WindowsAudioSource()
    assert a.backend() == "unavailable" and a.playing_pids() == set() and "WASAPI" in a.reason


def test_audio_off_windows_is_unavailable():
    if sys.platform == "win32":
        pytest.skip("real WASAPI here")
    assert audio.available()[0] is False


def test_net_online(monkeypatch):
    import psutil
    st = lambda up: SimpleNamespace(isup=up)                    # noqa: E731
    monkeypatch.setattr(psutil, "net_if_stats", lambda: {
        "Loopback Pseudo-Interface 1": st(True), "vEthernet (WSL)": st(True), "Wi-Fi": st(False)})
    assert sources.net_online() is False
    monkeypatch.setattr(psutil, "net_if_stats", lambda: {"Wi-Fi": st(True)})
    assert sources.net_online() is True


# ── Processes ─────────────────────────────────────────────────────────────────

class FakeProc:
    def __init__(self, pid, ppid, name, created, user="pc\\me", cpu=0.0, io=None, cmd=None):
        self.info = {"pid": pid, "ppid": ppid, "name": name, "cpu_percent": cpu,
                     "io_counters": io, "create_time": created}
        self._user, self._cmd = user, cmd or [name]

    def username(self):
        if isinstance(self._user, Exception):
            raise self._user
        return self._user

    def cmdline(self):
        return self._cmd


def _io(n):
    return SimpleNamespace(read_bytes=n, write_bytes=0)


def test_process_source_only_own_user_and_safe_parents(monkeypatch):
    import psutil
    table = [
        FakeProc(4, 0, "System", 1.0, user="NT AUTHORITY\\SYSTEM"),
        FakeProc(800, 4, "svchost.exe", 2.0, user="NT AUTHORITY\\SYSTEM"),
        FakeProc(900, 1, "explorer.exe", 10.0),
        FakeProc(1000, 900, "Code.exe", 20.0, cpu=3.5, io=_io(100)),
        FakeProc(1001, 1000, "Code.exe", 21.0),
        FakeProc(1100, 77, "orphan.exe", 30.0),                  # parent long gone
        FakeProc(1200, 1300, "child.exe", 40.0),                  # "parent" is a reused PID
        FakeProc(1300, 1, "newer.exe", 50.0),
        FakeProc(1400, 900, "secret.exe", 60.0, user=psutil.AccessDenied(1400)),
        FakeProc(1500, 900, "other.exe", 70.0, user="pc\\someoneelse"),
        FakeProc(1600, 900, "python.exe", 80.0, cmd=["python.exe", "x.py"]),
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda attrs: iter(table))
    src = processes.WindowsProcessSource(user="PC\\me")
    procs = {p.pid: p for p in src.snapshot()}
    assert set(procs) == {900, 1000, 1001, 1100, 1200, 1300, 1600}
    assert procs[1000].name == "Code" and procs[1000].uid is None and procs[1000].cgroup == ""
    assert procs[1000].cpu_pct == 3.5 and procs[1000].ppid == 900
    assert procs[1100].ppid == 0 and procs[1200].ppid == 0
    assert procs[1600].cmdline == "python.exe x.py" and procs[1000].cmdline == ""
    table[3].info["io_counters"] = _io(4196)
    assert {p.pid: p for p in src.snapshot()}[1000].io_bytes == 4096    # delta, like Linux
    assert isinstance(src, base.ProcessSource)


def test_windows_processes_group_into_apps():
    """explorer is a session root and protected; Start-menu apps are their own apps."""
    from collector.appid import ProcInfo, group_apps
    from core.config import DEFAULT_WHITELIST
    procs = [ProcInfo(900, 0, "explorer", None, 0.5), ProcInfo(1000, 900, "Code", None, 3.0),
             ProcInfo(1001, 1000, "Code", None, 1.0), ProcInfo(1100, 900, "Spotify", None, 2.0)]
    apps = group_apps(procs, whitelist=DEFAULT_WHITELIST)
    by_name = {a.name: a for a in apps.values()}
    assert sorted(by_name["Code"].pids) == [1000, 1001]
    assert by_name["explorer"].protected and not by_name["Spotify"].protected


def test_strip_exe():
    assert processes.strip_exe("Code.exe") == "Code" and processes.strip_exe("x.EXE") == "x"
    assert processes.strip_exe(".exe") == ".exe" and processes.strip_exe("zen") == "zen"


# ── Single instance + stop event ──────────────────────────────────────────────

def test_named_mutex_single_instance(tmp_path, monkeypatch):
    held: set[str] = set()
    closed = []

    def create(name):
        existed = name in held
        held.add(name)
        return hash(name) & 0xFFFF, existed

    monkeypatch.setattr(W, "create_mutex", create)
    monkeypatch.setattr(W, "close_handle", lambda h: closed.append(h))
    a, b = lock.MutexInstanceLock(tmp_path / "d.pid"), lock.MutexInstanceLock(tmp_path / "d.pid")
    assert a.acquire() and not b.acquire()
    assert (tmp_path / "d.pid").read_text() == f"{os.getpid()}\n"
    a.release()
    assert not (tmp_path / "d.pid").exists() and len(closed) == 2
    assert isinstance(a, base.SingleInstance)


def test_lock_names_are_per_runtime_dir(tmp_path):
    assert lock.mutex_name(tmp_path / "a" / "d.pid") != lock.mutex_name(tmp_path / "b" / "d.pid")
    assert lock.mutex_name(tmp_path / "d.pid").startswith("Local\\Orbit-daemon-")
    assert lock.stop_event_name(tmp_path / "d.pid").startswith("Local\\Orbit-stop-")


def test_stop_event_sets_the_daemon_stop_flag(tmp_path, monkeypatch):
    signalled = threading.Event()
    calls = []
    monkeypatch.setattr(W, "set_console_ctrl_handler", lambda cb: calls.append(cb) or True)
    monkeypatch.setattr(W, "create_event", lambda name: 7)
    monkeypatch.setattr(W, "reset_event", lambda h: calls.append(("reset", h)))
    monkeypatch.setattr(W, "wait_for", lambda h, ms: signalled.wait(ms / 1000))
    monkeypatch.setattr(W, "close_handle", lambda h: None)
    monkeypatch.setattr(W, "open_event", lambda name: 8)
    monkeypatch.setattr(W, "set_event", lambda h: signalled.set())
    stop = threading.Event()
    t = lock.watch_stop(stop, tmp_path / "d.pid")
    assert ("reset", 7) in calls                     # a stale request can't stop a new daemon
    assert not stop.is_set()
    assert lock.request_stop(tmp_path / "d.pid") is True
    t.join(5)
    assert stop.is_set()


def test_console_close_waits_for_teardown(tmp_path, monkeypatch):
    handlers = []
    monkeypatch.setattr(W, "set_console_ctrl_handler", lambda cb: handlers.append(cb) or True)
    monkeypatch.setattr(W, "create_event", MagicMock(side_effect=OSError(1, "x")))
    stop, done = threading.Event(), threading.Event()
    assert lock.watch_stop(stop, tmp_path / "d.pid", done) is None
    threading.Timer(0.2, done.set).start()
    t0 = time.monotonic()
    assert handlers[0](W.CTRL_CLOSE_EVENT) is True
    assert stop.is_set() and 0.1 < time.monotonic() - t0 < 4.5


def test_request_stop_without_a_daemon(tmp_path, monkeypatch):
    monkeypatch.setattr(W, "open_event", lambda name: None)
    assert lock.request_stop(tmp_path / "d.pid") is False


# ── Service host ──────────────────────────────────────────────────────────────

def test_task_scheduler_service_host(monkeypatch):
    import subprocess
    runs = []

    def fake_run(cmd, **kw):
        runs.append(cmd)
        if "/FO" in cmd:
            return SimpleNamespace(returncode=0, stdout='"\\Orbit","N/A","Running"\r\n')
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    h = service.TaskSchedulerServiceHost()
    assert h.is_active("orbit.service") is True and h.is_installed("orbit.service") is True
    assert runs[0][:4] == ["schtasks", "/Query", "/TN", "Orbit"]
    assert service.task_name("orbit-tray.service") == "Orbit Tray"
    cmd = h.restart_command("orbit.service")
    assert cmd[0] == "powershell.exe" and cmd[-1] == "restart-daemon" and cmd[-2].endswith("run_local.ps1")
    monkeypatch.setattr(subprocess, "run", MagicMock(side_effect=OSError("no schtasks")))
    assert h.is_active("orbit.service") is False and h.is_installed("orbit.service") is False
    assert isinstance(h, base.ServiceHost)


def test_parse_query_status():
    assert service.parse_query_status('"\\Orbit","N/A","Ready"\n') == "Ready"
    assert service.parse_query_status("") is None


# ── Capabilities ──────────────────────────────────────────────────────────────

def test_capabilities_every_false_has_a_reason():
    c = capabilities.windows_capabilities(None, battery_found=lambda: False)
    assert not any(ok for _, ok, _ in c.items())
    assert all(why for _, ok, why in c.items() if not ok)
    assert "no heartbeat" in c.reasons["foreground"]


def test_capabilities_from_a_heartbeat():
    rt = {"cpu": "disabled", "network": "x", "foreground": "win32", "idle": "win32", "audio": "wasapi"}
    c = capabilities.windows_capabilities(rt, battery_pct=80.0)
    d = c.as_dict()
    assert d["foreground"] and d["idle"] and d["audio"] and d["fullscreen"] and d["battery"]
    assert not d["cpu_throttle"] and "enforcer.windows.enabled" in c.reasons["cpu_throttle"]
    for n in ("io_throttle", "net_limit", "net_bytes", "pressure"):
        assert not d[n] and c.reasons[n]
    assert capabilities.windows_capabilities({**rt, "cpu": "ecoqos"}, battery_pct=1.0).cpu_throttle
    c = capabilities.windows_capabilities({**rt, "audio": "unavailable", "foreground": None},
                                          battery_found=lambda: False)
    assert not c.audio and not c.fullscreen and not c.battery


# ── Bundle, config ────────────────────────────────────────────────────────────

def test_windows_bundle_satisfies_the_protocols(win, tmp_path):
    P = orbit_platform.get_platform()
    assert P.name == "windows"
    assert isinstance(P.new_process_source(), base.ProcessSource)
    assert isinstance(P.audio, base.AudioSource) and isinstance(P.battery, base.BatterySource)
    assert isinstance(P.pressure, base.PressureSource) and isinstance(P.service_host, base.ServiceHost)
    assert isinstance(P.new_instance_lock(tmp_path / "d.pid"), base.SingleInstance)
    assert isinstance(P.new_enforcer({"enforcer": {}}, None), base.EnforcerBackend)
    assert callable(P.watch_stop) and callable(P.request_stop) and callable(P.net_online)


def test_config_switch_defaults_off_and_is_validated(tmp_path):
    from core.config import load_config
    cfg, problems = load_config(tmp_path / "missing.yaml")
    assert cfg["enforcer"]["windows"]["enabled"] is False
    f = tmp_path / "c.yaml"
    f.write_text("enforcer:\n  windows:\n    enabled: maybe\n")
    _, problems = load_config(f)
    assert any(p.path == "enforcer.windows.enabled" for p in problems)
    f.write_text("enforcer:\n  windows:\n    enabled: true\n")
    assert load_config(f)[0]["enforcer"]["windows"]["enabled"] is True


def test_shipped_config_keeps_windows_enforcement_off():
    import yaml
    root = Path(__file__).resolve().parent.parent
    cfg = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["enforcer"]["windows"]["enabled"] is False


# ── Context signals through the platform ──────────────────────────────────────

def test_flatten_pressure_and_build_context_overrides(tmp_path):
    from context.signals import build_context, flatten_pressure
    flat = flatten_pressure({"cpu": {"avg10": 1.0, "avg60": 2.0}, "memory": None,
                             "io": {"some": {"avg10": 3.0}, "full": {"avg10": 9.0}}})
    assert flat["psi_cpu_some_avg10"] == 1.0 and flat["psi_io_some_avg10"] == 3.0
    assert flat["psi_mem_some_avg10"] is None and flat["psi_mem_full_avg10"] is None
    assert set(flatten_pressure(None).values()) == {None}
    ctx = build_context(now=1_700_000_000, pressure=flatten_pressure(None), online=True,
                        psi_root=tmp_path / "nope", net_root=tmp_path / "nope")
    assert ctx.net_online is True and ctx.psi_cpu_some_avg10 is None
    assert build_context(now=1_700_000_000, net_root=tmp_path / "nope").net_online is None


# ── The daemon on the Windows platform ────────────────────────────────────────

def test_daemon_runs_a_shadow_cycle_on_the_windows_platform(win, tmp_path, monkeypatch):
    from collector.appid import ProcInfo
    from core.config import ConfigWatcher
    from core.daemon import OrbitDaemon
    monkeypatch.setenv("ORBIT_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(audio, "available", lambda: (True, None))
    monkeypatch.setattr(audio, "active_session_pids", lambda: set())
    monkeypatch.setattr(sources, "net_online", lambda: True)
    monkeypatch.setattr(processes.WindowsProcessSource, "snapshot", lambda self: [
        ProcInfo(900, 0, "explorer", None, 0.5), ProcInfo(4242, 900, "Code", None, 5.0),
        ProcInfo(5000, 900, "OneDrive", None, 9.0)])
    cfg = tmp_path / "c.yaml"
    cfg.write_text("shadow_mode: true\nnotifications: false\n")
    model = MagicMock()
    model.predict.return_value = ("background_unused", 0.999)
    P = orbit_platform.get_platform()
    d = OrbitDaemon(tmp_path / "o.db", cli_shadow=True, model=model, platform=P,
                    config_watcher=ConfigWatcher(cfg, strict=True))
    try:
        d.setup()
        d.run_cycle()
        caps = json.loads(d.conn.execute("SELECT capabilities FROM daemon_health").fetchone()[0])
        assert caps["cpu"] == "disabled" and caps["foreground"] == "win32"
        assert caps["audio"] == "wasapi"
        row = d.conn.execute("SELECT fg_app, net_online, psi_cpu_some_avg10, battery_pct "
                             "FROM context_samples").fetchone()
        assert row == ("Code", 1, None, 77.0)
        assert d.enforcer.throttled_keys() == []                 # shadow: nothing applied
    finally:
        d.teardown()
    assert d.stopped_event.is_set()


def test_daemon_installs_the_platform_stop_watcher(monkeypatch):
    import signal
    from core.daemon import OrbitDaemon
    seen = []
    d = OrbitDaemon.__new__(OrbitDaemon)
    d.stop_event, d.stopped_event = threading.Event(), threading.Event()
    d.platform = SimpleNamespace(watch_stop=lambda stop, pid, done: seen.append((stop, done)))
    monkeypatch.setattr(signal, "signal", lambda *a: None)
    d.install_signal_handlers()
    assert seen == [(d.stop_event, d.stopped_event)]
    d.platform = SimpleNamespace(watch_stop=MagicMock(side_effect=OSError("x")))
    d.install_signal_handlers()                                   # contained


def test_stop_flag_of_the_daemon_entry_point(tmp_path, monkeypatch):
    import tools.orbit_daemon as entry
    P = orbit_platform.get_platform()
    pid = tmp_path / "daemon.pid"
    monkeypatch.setattr(entry, "DAEMON_PID", pid)
    with patch.object(orbit_platform, "_cached", P.__class__(**{**P.__dict__,
                                                             "request_stop": lambda p: False})):
        assert entry.main(["--stop", "--timeout", "0"]) == entry.EXIT_BUSY
    with patch.object(orbit_platform, "_cached", P.__class__(**{**P.__dict__,
                                                             "request_stop": lambda p: True})):
        assert entry.main(["--stop", "--timeout", "1"]) == entry.EXIT_OK     # no PID file: gone
        pid.write_text("1\n")
        assert entry.main(["--stop", "--timeout", "0.3"]) == entry.EXIT_BUSY
    with patch.object(orbit_platform, "_cached", P.__class__(**{**P.__dict__, "request_stop": None})):
        assert entry.main(["--stop"]) == entry.EXIT_BUSY


# ── Windows-safe CLI and tray helpers ─────────────────────────────────────────

def test_pid_checks_never_call_os_kill_on_windows(monkeypatch):
    """os.kill(pid, 0) on Windows is CTRL_C_EVENT to a console group (it interrupted pytest)."""
    import psutil
    from cli import commands, tray
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "kill", MagicMock(side_effect=AssertionError("os.kill called")))
    monkeypatch.setattr(psutil, "pid_exists", lambda pid: pid == 1234)
    assert commands._pid_alive(1234) is True and commands._pid_alive(99) is False
    assert tray._pid_alive(1234) is True and tray._pid_alive("x") is False
    assert commands._pid_alive(None) is False


def test_tray_notify_on_windows_never_runs_notify_send(monkeypatch):
    from cli import tray
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(tray.subprocess, "run", MagicMock(side_effect=AssertionError("ran")))
    icon = MagicMock()
    monkeypatch.setattr(tray, "_PYSTRAY_ICON", icon)
    tray._send_desktop_notify("Orbit", "hello")
    icon.notify.assert_called_once_with("hello", "Orbit")
    icon.notify.side_effect = RuntimeError("no balloon")
    tray._send_desktop_notify("Orbit", "again")                  # never raises
    monkeypatch.setattr(tray, "_PYSTRAY_ICON", None)
    tray._send_desktop_notify("Orbit", "no icon yet")


class _FakePystray:
    class Menu:
        SEPARATOR = "---"

        def __init__(self, *items):
            self.items = items

    class MenuItem:
        def __init__(self, text, action, **kw):
            self.text, self.action, self.kw = text, action, kw

    class Icon:
        def __init__(self, name, image, title, menu):
            self.name, self.icon, self.title, self.menu = name, image, title, menu
            self.updated = 0

        def update_menu(self):
            self.updated += 1

        def stop(self):
            self.stopped = True


def test_pystray_tray_uses_the_same_view_and_menu(tmp_path, monkeypatch):
    from cli import tray
    monkeypatch.setenv("ORBIT_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(tray, "read_state", lambda *a, **k: {"shadow_mode": True})
    monkeypatch.setattr(tray.PystrayTrayApp, "_image", lambda self, name: f"img:{name}")
    writes = []
    monkeypatch.setattr(tray, "write_state", lambda d: writes.append(d))
    app = tray.PystrayTrayApp(tmp_path / "none.db", icon_factory=_FakePystray)
    items = app._icon.menu.items
    labels = [i if i == "---" else (i.text if isinstance(i.text, str) else i.text(None)) for i in items]
    assert labels[0] == "Orbit · Not running" and "Open Dashboard" in labels
    assert [lbl for lbl in labels if isinstance(lbl, str) and "—" in lbl][:2] == [
        "Live — save battery", "Shadow — observe only"]
    assert labels[-1] == "Quit Tray"
    assert app._icon.icon == "img:orbit-idle"
    radios = [i for i in items if i != "---" and i.kw.get("radio")]
    assert [r.kw["checked"](None) for r in radios] == [False, True, False]
    app._reader._status = {"running": True, "battery_pct": 50.0, "on_ac": False, "shadow": False,
                           "active_procs": 4, "throttled_apps": ["slack"]}
    monkeypatch.setattr(tray, "read_state", lambda *a, **k: {})
    monkeypatch.setattr(tray.OrbitTrayApp, "_current_mode", staticmethod(lambda d=None: "live"))
    app.update()
    assert app._icon.icon == "img:orbit-throttle" and app.view.apps_line == "Slowed: slack"
    assert app._icon.title.startswith("Orbit · Saving battery") and len(app._icon.title) <= 127
    app.mode_handler("paused")()
    assert writes[-1] == {"paused": True}
    app.on_quit()
    assert app._icon.stopped


def _fake_tray(tmp_path, monkeypatch):
    from cli import tray
    monkeypatch.setenv("ORBIT_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(tray, "read_state", lambda *a, **k: {"shadow_mode": True})
    monkeypatch.setattr(tray.PystrayTrayApp, "_image", lambda self, name: f"img:{name}")
    return tray, tray.PystrayTrayApp(tmp_path / "none.db", icon_factory=_FakePystray)


def test_pystray_tray_leaves_windows_alone_when_nothing_changed(tmp_path, monkeypatch):
    """(hover freeze) The 10 s loop re-sent tooltip + menu even when unchanged."""
    _tray, app = _fake_tray(tmp_path, monkeypatch)
    app.update()
    first = app._icon.updated
    title_sets = []
    type(app._icon).title = property(lambda s: s.__dict__.get("_t"),
                                     lambda s, v: (title_sets.append(v), s.__dict__.__setitem__("_t", v)))
    try:
        for _ in range(5):
            app.update()
        assert app._icon.updated == first and title_sets == []
        app._reader._status = {"running": True, "battery_pct": 50.0, "on_ac": False, "shadow": True,
                               "active_procs": 4, "throttled_apps": []}
        app.update()                                   # a real change: applied once
        assert app._icon.updated == first + 1 and len(title_sets) == 1
    finally:
        del type(app._icon).title


def test_pystray_tray_changes_the_icon_only_on_its_message_loop_thread(tmp_path, monkeypatch):
    """On Windows, update() only posts; the change is applied by the message-loop handler."""
    tray, app = _fake_tray(tmp_path, monkeypatch)
    monkeypatch.setattr(tray.sys, "platform", "win32")
    posted = []

    class _U32:
        @staticmethod
        def PostMessageW(hwnd, msg, w, l):
            posted.append((hwnd, msg))
            return 1

    app._icon._hwnd, app._icon._message_handlers, app._user32 = 1234, {}, _U32()
    app._reader._status = {"running": True, "battery_pct": 50.0, "on_ac": False, "shadow": False,
                           "active_procs": 4, "throttled_apps": ["slack"]}
    monkeypatch.setattr(tray.OrbitTrayApp, "_current_mode", staticmethod(lambda d=None: "live"))
    before = app._icon.icon
    app.update()                                       # background thread: post only
    assert posted == [(1234, app._WM_ORBIT_REFRESH)]
    assert app._icon.icon == before and app._icon.updated == 0
    app._icon._message_handlers[app._WM_ORBIT_REFRESH](0, 0)    # the message-loop thread
    assert app._icon.icon == "img:orbit-throttle" and app._icon.updated == 1
    app.update()                                       # unchanged: nothing posted
    assert len(posted) == 1


def test_pystray_never_rebuilds_the_menu_while_it_is_open(tmp_path, monkeypatch):
    """(stuck highlight) A status change while the right-click menu was open destroyed
    the menu on screen. It must wait until the menu closes."""
    tray, app = _fake_tray(tmp_path, monkeypatch)
    monkeypatch.setattr(tray.sys, "platform", "win32")
    queue = []

    class _U32:
        @staticmethod
        def PostMessageW(hwnd, msg, w, l):
            queue.append(msg)
            return 1

    seen_during_menu = {}

    def pystray_on_notify(wparam, lparam):            # blocks like TrackPopupMenuEx
        app._reader._status = {"running": True, "battery_pct": 50.0, "on_ac": False,
                               "shadow": True, "active_procs": 25, "throttled_apps": []}
        app.update()                                   # background tick while the menu is open
        for msg in list(queue):                        # the menu's modal loop dispatches it
            handlers[msg](0, 0)
        seen_during_menu["updated"] = app._icon.updated
        return 0

    handlers = {app._WM_PYSTRAY_NOTIFY: pystray_on_notify}
    app._icon._hwnd, app._icon._message_handlers, app._user32 = 1234, handlers, _U32()
    app.update()
    handlers[app._WM_ORBIT_REFRESH](0, 0)
    queue.clear()
    before = app._icon.updated
    handlers[app._WM_PYSTRAY_NOTIFY](0, 0x0205)        # right-click: menu opens, then closes
    assert seen_during_menu["updated"] == before       # untouched while open
    assert app._icon.updated == before + 1             # applied right after it closed
    assert app.view.apps_line.startswith("Monitoring 25")


def test_pystray_restart_does_not_block_the_menu_thread(tmp_path, monkeypatch):
    import threading
    _tray, app = _fake_tray(tmp_path, monkeypatch)
    gate, done = threading.Event(), threading.Event()
    monkeypatch.setattr(app, "_restart", lambda: (gate.wait(5), done.set()))
    app.on_restart()                                   # returns at once
    assert not done.is_set()
    gate.set()
    assert done.wait(5)


def test_tray_view_is_shared_by_both_backends():
    from cli import tray
    v = tray.tray_view({"running": False, "active_procs": 0}, "live")
    assert v.icon == "orbit-idle" and tray._icon_png(v.icon).name == "orbit-idle.png"
    assert tray._icon_png("orbit-nonexistent").name == "orbit.png"
