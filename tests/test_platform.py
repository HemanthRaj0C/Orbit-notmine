"""
G3: the platform layer (orbit_platform/).

  * every Linux adapter delegates to the code it wraps
  * get_platform(): caching, ORBIT_PLATFORM override, Windows stub
  * Capabilities: a reason for every False; status/context output additions only
  * the daemon gets collectors / enforcer / lock through the platform
  * portable signals, Windows paths
  * import guard: shared code imports nothing OS-specific
"""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import textwrap
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import orbit_platform
from orbit_platform import base, get_platform
from orbit_platform.base import CAPABILITY_NAMES, Capabilities, Platform, Target

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def fresh_platform(monkeypatch):
    """Every test starts (and ends) without a cached Platform or override (on Windows: pinned
    to the Linux platform, like the rest of the pre-G4 suite; see tests/conftest.py)."""
    if sys.platform == "win32":
        monkeypatch.setenv("ORBIT_PLATFORM", "linux")
    else:
        monkeypatch.delenv("ORBIT_PLATFORM", raising=False)
    orbit_platform._reset_cache()
    yield
    orbit_platform._reset_cache()


# ── get_platform ──────────────────────────────────────────────────────────────

def test_get_platform_is_cached():
    a, b = get_platform(), get_platform()
    assert a is b and a.name == "linux" and isinstance(a, Platform)


def test_reset_cache_builds_a_new_instance():
    a = get_platform()
    orbit_platform._reset_cache()
    assert get_platform() is not a


def test_detect_from_sys_platform(monkeypatch):
    monkeypatch.delenv("ORBIT_PLATFORM", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    assert orbit_platform.detect() == "windows"
    monkeypatch.setattr(sys, "platform", "linux")
    assert orbit_platform.detect() == "linux"
    monkeypatch.setattr(sys, "platform", "darwin")     # other POSIX: today's code path
    assert orbit_platform.detect() == "linux"


def test_orbit_platform_env_override(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("ORBIT_PLATFORM", "linux")
    assert orbit_platform.detect() == "linux"
    assert get_platform().name == "linux"
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("ORBIT_PLATFORM", " Windows ")
    assert orbit_platform.detect() == "windows"


def test_orbit_platform_env_override_rejects_unknown(monkeypatch):
    monkeypatch.setenv("ORBIT_PLATFORM", "beos")
    with pytest.raises(ValueError, match="ORBIT_PLATFORM"):
        get_platform()


def test_windows_platform_builds_on_any_os(monkeypatch):
    """G4: the Windows platform replaces the stub; building it touches no Win32 API."""
    monkeypatch.setenv("ORBIT_PLATFORM", "windows")
    P = get_platform()
    assert P.name == "windows" and P.watch_stop is not None and P.request_stop is not None


def test_a_failed_platform_build_is_not_cached(monkeypatch):
    from orbit_platform import windows
    monkeypatch.setattr(windows, "build", MagicMock(side_effect=NotImplementedError("nope")))
    monkeypatch.setenv("ORBIT_PLATFORM", "windows")
    with pytest.raises(NotImplementedError, match="nope"):
        get_platform()
    monkeypatch.setenv("ORBIT_PLATFORM", "linux")
    assert get_platform().name == "linux"


@pytest.mark.linux_only("the Linux bundle incl. its flock lock (fcntl); Windows: test_windows_platform.py")
def test_platform_bundle_fields_satisfy_the_protocols(tmp_path):
    P = get_platform()
    assert isinstance(P.new_process_source(), base.ProcessSource)
    assert isinstance(P.audio, base.AudioSource)
    assert isinstance(P.battery, base.BatterySource)
    assert isinstance(P.pressure, base.PressureSource)
    assert isinstance(P.service_host, base.ServiceHost)
    assert isinstance(P.new_instance_lock(tmp_path / "d.pid"), base.SingleInstance)
    probe = P.new_desktop("none", "none")
    assert isinstance(probe, base.ForegroundSource) and isinstance(probe, base.IdleSource)
    enf = P.new_enforcer({"enforcer": {}}, None)
    assert isinstance(enf, base.EnforcerBackend)


def test_enforcer_target_is_the_platform_target():
    import enforcer
    assert enforcer.Target is Target
    t = Target(key="k", name="n")
    assert (t.units, t.pids, t.cgroups) == ([], [], []) and repr(t).startswith("Target(")


# ── Linux adapters delegate ───────────────────────────────────────────────────

def test_audio_adapter_delegates_to_collector_media():
    from orbit_platform.linux.sources import LinuxAudioSource
    with patch("collector.media.audio_pids", return_value={7, 8}) as ap:
        assert LinuxAudioSource().playing_pids({"A": "1"}) == {7, 8}
    ap.assert_called_once_with({"A": "1"})


def test_audio_backend_names_pactl_like_the_daemon_did():
    from orbit_platform.linux.sources import LinuxAudioSource
    with patch("orbit_platform.linux.sources.shutil.which", return_value="/usr/bin/pactl"):
        assert LinuxAudioSource().backend() == "pactl"
    with patch("orbit_platform.linux.sources.shutil.which", return_value=None):
        assert LinuxAudioSource().backend() == "unavailable"


def test_battery_adapter_delegates_to_collector_battery():
    from orbit_platform.linux.sources import LinuxBatterySource
    src = LinuxBatterySource()
    with patch("collector.battery.find_batteries", return_value=[Path("/x/BAT0")]) as fb:
        assert src.discover("auto") == [Path("/x/BAT0")]
        assert src.discover(None) == [Path("/x/BAT0")]
        assert src.discover("/sys/class/power_supply/BAT1") == [Path("/sys/class/power_supply/BAT1")]
    assert fb.call_count == 2
    sentinel = object()
    with patch("collector.battery.read_battery", return_value=sentinel) as rb:
        assert src.read([Path("/x/BAT0")]) is sentinel
    rb.assert_called_once_with([Path("/x/BAT0")])


def test_pressure_adapter_delegates_to_psi_reader():
    from orbit_platform.linux.sources import LinuxPressureSource
    with patch("collector.psi_reader.psi_available", return_value=True) as av, \
            patch("collector.psi_reader.read_all_pressure", return_value={"cpu": None}) as rd:
        src = LinuxPressureSource()
        assert src.available() is True and src.read() == {"cpu": None}
    av.assert_called_once_with()
    rd.assert_called_once_with()


def test_desktop_adapter_builds_a_desktop_probe():
    from orbit_platform.linux.sources import new_desktop
    with patch("collector.desktop.DesktopProbe") as dp:
        assert new_desktop("hyprland", "interrupts") is dp.return_value
    dp.assert_called_once_with("hyprland", "interrupts")


def test_enforcer_adapter_builds_the_enforcer_facade():
    from orbit_platform.linux import enforcement
    conn, cfg = object(), {"enforcer": {}}
    with patch("enforcer.Enforcer") as E:
        assert enforcement.new_enforcer(cfg, conn) is E.return_value
    E.assert_called_once_with(cfg, conn)
    with patch("enforcer.cleanup_database", return_value=3) as cd:
        assert enforcement.cleanup_restrictions(Path("/x.db"), cfg) == 3
    cd.assert_called_once_with(Path("/x.db"), cfg)


def _proc(pid, name, cpu=1.0, io=None, cmdline=None, ppid=1, uid=1000):
    p = MagicMock()
    p.info = {"pid": pid, "ppid": ppid, "name": name, "uids": SimpleNamespace(real=uid),
              "cpu_percent": cpu,
              "io_counters": None if io is None else SimpleNamespace(read_bytes=io, write_bytes=0)}
    p.cmdline.return_value = cmdline or [name]
    return p


def test_process_source_snapshot_uses_psutil_and_appid():
    from orbit_platform.linux.processes import _PSUTIL_ATTRS, LinuxProcessSource
    src = LinuxProcessSource()
    table = [[_proc(10, "zen", 5.0, io=1000), _proc(11, "python3", io=50,
                                                    cmdline=["python3", "x.py"]),
              _proc(12, "")],
             [_proc(10, "zen", 6.0, io=1500)]]
    with patch("psutil.process_iter", side_effect=lambda attrs: iter(table.pop(0))) as it, \
            patch("collector.appid.read_cgroup", side_effect=lambda pid: f"/cg/{pid}") as rc:
        first = src.snapshot()
        second = src.snapshot()
    assert it.call_args.args == (_PSUTIL_ATTRS,)
    assert [(p.pid, p.name, p.cpu_pct, p.io_bytes, p.cgroup, p.uid) for p in first] == [
        (10, "zen", 5.0, 0, "/cg/10", 1000), (11, "python3", 1.0, 0, "/cg/11", 1000)]
    assert first[1].cmdline == "python3 x.py" and first[0].cmdline == ""
    assert [(p.pid, p.io_bytes) for p in second] == [(10, 500)]
    assert src._pid_io == {10: 1500}           # pid 11 exited: its counter is dropped
    assert rc.call_count == 3


def test_process_sources_do_not_share_io_counters():
    P = get_platform()
    assert P.new_process_source() is not P.new_process_source()


@pytest.mark.linux_only("flock (fcntl); the Windows mutex lock is tested in tests/test_windows_platform.py")
def test_flock_instance_lock(tmp_path):
    from orbit_platform.linux.lock import FlockInstanceLock
    a, b = FlockInstanceLock(tmp_path / "d.pid"), FlockInstanceLock(tmp_path / "d.pid")
    assert a.acquire() and not b.acquire()
    assert (tmp_path / "d.pid").read_text() == f"{os.getpid()}\n"
    assert a.lock_path == tmp_path / "d.lock"
    a.release()
    assert not (tmp_path / "d.pid").exists()
    assert b.acquire()
    b.release()


def test_daemon_instance_lock_comes_from_the_platform(tmp_path):
    from core.daemon import InstanceLock
    fake = MagicMock()
    P = get_platform()
    with patch.object(orbit_platform, "_cached", P.__class__(**{**P.__dict__,
                                                             "new_instance_lock": fake})):
        assert InstanceLock(tmp_path / "x.pid") is fake.return_value
    fake.assert_called_once_with(tmp_path / "x.pid")


def test_service_host_runs_the_same_systemctl_queries():
    from orbit_platform.linux.service import SystemdUserServiceHost
    sh = SystemdUserServiceHost()
    with patch("subprocess.run", return_value=MagicMock(stdout="active\n", returncode=0)) as run:
        assert sh.is_active("orbit.service", timeout=3) is True
        run.assert_called_with(["systemctl", "--user", "is-active", "orbit.service"],
                               capture_output=True, text=True, timeout=3)
        assert sh.is_installed("orbit.service") is True
        run.assert_called_with(["systemctl", "--user", "cat", "orbit.service"],
                               capture_output=True, text=True, timeout=5)
    with patch("subprocess.run", return_value=MagicMock(stdout="inactive\n", returncode=1)):
        assert sh.is_active("orbit.service") is False and sh.is_installed("orbit.service") is False
    with patch("subprocess.run", side_effect=FileNotFoundError):
        assert sh.is_active("orbit.service") is False and sh.is_installed("orbit.service") is False
    assert sh.restart_command("orbit.service") == ["systemctl", "--user", "restart", "orbit.service"]


def test_tray_and_benchmark_use_the_service_host():
    from evaluation import benchmark
    host = MagicMock()
    host.is_active.return_value = True
    host.is_installed.return_value = False
    P = get_platform()
    with patch.object(orbit_platform, "_cached", P.__class__(**{**P.__dict__, "service_host": host})):
        assert benchmark._systemd_active() is True and benchmark._systemd_installed() is False
        src = (ROOT / "cli" / "tray.py").read_text(encoding="utf-8")
        assert "service_host.is_active(unit, timeout=3)" in src
    host.is_active.assert_called_once_with("orbit.service", timeout=5)
    host.is_installed.assert_called_once_with("orbit.service", timeout=5)


# ── Capabilities ──────────────────────────────────────────────────────────────

def test_capabilities_requires_a_reason_for_every_false():
    with pytest.raises(ValueError, match="no reason"):
        Capabilities(cpu_throttle=True)
    caps = Capabilities(**{n: True for n in CAPABILITY_NAMES})
    assert all(ok for _, ok, _ in caps.items()) and caps.reasons == {}


def test_capabilities_items_and_dict():
    reasons = {n: f"why {n}" for n in CAPABILITY_NAMES if n != "battery"}
    caps = Capabilities(battery=True, reasons=reasons)
    items = list(caps.items())
    assert [n for n, _, _ in items] == list(CAPABILITY_NAMES)
    assert dict((n, w) for n, ok, w in items if not ok) == reasons
    assert caps.as_dict()["battery"] is True and caps.as_dict()["reasons"] == reasons
    with pytest.raises(AttributeError):
        caps.battery = False          # frozen


_HEALTH_CAPS = {"cpu": "systemd-user-units",
                "network": "disabled in config (enforcer.network.enabled: false)",
                "foreground": "hyprland", "idle": "interrupts", "audio": "pactl"}


@pytest.mark.parametrize("runtime,battery,psi", [
    (None, False, False),
    ({}, False, False),
    (_HEALTH_CAPS, True, True),
    ({"cpu": "raw-cgroup", "network": "ready", "foreground": "niri", "idle": None,
      "audio": "unavailable"}, False, True),
    ({"cpu": "unavailable", "network": "no active network interface", "foreground": None,
      "idle": "mutter", "audio": "pactl"}, True, False),
])
def test_linux_capabilities_reason_for_every_false(runtime, battery, psi):
    from orbit_platform.linux.capabilities import linux_capabilities
    caps = linux_capabilities(runtime, battery_found=lambda: battery, psi_available=lambda: psi)
    for name, ok, why in caps.items():
        assert ok or (isinstance(why, str) and why.strip()), name
    assert caps.net_bytes is False


def test_linux_capabilities_mapping():
    from orbit_platform.linux.capabilities import linux_capabilities
    c = linux_capabilities(_HEALTH_CAPS, battery_found=lambda: False, psi_available=lambda: True,
                           battery_pct=55.0)
    assert (c.cpu_throttle, c.io_throttle, c.net_limit, c.foreground, c.idle, c.audio,
            c.fullscreen, c.battery, c.pressure) == (True, True, False) + (True,) * 6
    assert c.reasons["net_limit"] == _HEALTH_CAPS["network"]
    raw = linux_capabilities({"cpu": "raw-cgroup", "foreground": "kde"},
                             battery_found=lambda: True, psi_available=lambda: True)
    assert raw.cpu_throttle and not raw.io_throttle and "cpu.weight only" in raw.reasons["io_throttle"]
    assert not raw.fullscreen and "'kde'" in raw.reasons["fullscreen"]
    none = linux_capabilities(None, battery_found=lambda: True, psi_available=lambda: True)
    assert not none.cpu_throttle and "no heartbeat" in none.reasons["cpu_throttle"]


# ── status / context output: additions only ───────────────────────────────────

def _db_with_health(path: Path, caps: dict | None) -> Path:
    from storage.db import get_connection
    conn = get_connection(path)
    if caps is not None:
        conn.execute(
            """INSERT INTO daemon_health (id, pid, started_ts, last_cycle_ts, cycle, shadow_mode,
                                          capabilities, throttled_apps, battery_pct, on_ac, errors,
                                          message, config_error)
               VALUES (1, ?, 0, 0, 5, 1, ?, '[]', 80.0, 0, 0, NULL, NULL)""",
            (os.getpid(), json.dumps(caps)))
    conn.close()
    return path


def _run(fn, *a, **k) -> str:
    out = io.StringIO()
    with redirect_stdout(out), patch("time.time", return_value=1_800_000_000.0):
        fn(*a, **k)
    return out.getvalue()


def _without_caps_block(text: str) -> str:
    """Drop the Capabilities section (title, rule and its ✓/✗ lines)."""
    lines = text.splitlines()
    i = lines.index("  Capabilities")
    j = i + 2
    while j < len(lines) and lines[j].startswith(("  ✓", "  ✗", "  (unavailable")):
        j += 1
    assert lines[i - 1] == ""                    # the section's own blank line
    return "\n".join(lines[:i - 1] + lines[j:])


@pytest.mark.parametrize("caps", [_HEALTH_CAPS, None])
def test_status_keeps_old_lines_and_adds_the_capability_block(tmp_path, caps):
    from cli import commands
    db = _db_with_health(tmp_path / "o.db", caps)
    new = _run(commands.cmd_status, db, limit=5)
    with patch.object(commands, "capabilities_section", lambda health: None):
        old = _run(commands.cmd_status, db, limit=5)
    assert _without_caps_block(new) == "\n".join(old.splitlines())
    if caps is None:
        assert "✗ No heartbeat — the daemon has never run against this database." in new
        assert "✗ cpu_throttle" in new and "no heartbeat" in new
    else:
        for line in ("  foreground:  hyprland", "  idle:  interrupts",
                     "  cpu/io throttling:  systemd-user-units",
                     "  network throttling:  disabled in config (enforcer.network.enabled: false)"):
            assert line in new.splitlines()
        assert "✓ cpu_throttle  ✓ io_throttle" in new
        assert "✗ net_limit  disabled in config (enforcer.network.enabled: false)" in new
        assert "✗ net_bytes" in new


def test_status_capability_block_survives_a_platform_error(tmp_path, monkeypatch):
    from cli import commands
    from orbit_platform import windows
    db = _db_with_health(tmp_path / "o.db", _HEALTH_CAPS)
    monkeypatch.setattr(windows, "build",
                        MagicMock(side_effect=NotImplementedError("Windows support: Group 4")))
    monkeypatch.setenv("ORBIT_PLATFORM", "windows")
    out = _run(commands.cmd_status, db, limit=5)
    assert "(unavailable: Windows support: Group 4)" in out
    assert "  cpu/io throttling:  systemd-user-units" in out.splitlines()


def test_context_lists_capabilities(tmp_path):
    from cli import commands
    probe = MagicMock()
    probe.foreground.return_value = None
    probe.idle_ms.return_value = 1000
    probe.capabilities.return_value = {"foreground": None, "idle": "mutter"}
    probe.env = {}
    db = _db_with_health(tmp_path / "o.db", _HEALTH_CAPS)
    with patch("collector.media.audio_pids", return_value=set()):
        out = _run(commands.cmd_context, db, probe=probe)
        assert "  Capabilities" in out.splitlines() and "✓ fullscreen" in out
        out = _run(commands.cmd_context, tmp_path / "none.db", probe=probe)
    assert "  Capabilities" in out.splitlines() and "no heartbeat" in out


def test_run_local_has_a_context_shortcut():
    src = (ROOT / "run_local.sh").read_text(encoding="utf-8")
    assert 'cli/__init__.py" --db "$PROJECT_ROOT/data/runtime/sandbox.db" context' in src
    assert "    context  " in src.split("usage() {")[1].split("\n}\n")[0]


# ── The daemon goes through the platform ──────────────────────────────────────

def test_daemon_module_has_no_os_specific_imports():
    tree = ast.parse((ROOT / "core" / "daemon.py").read_text(encoding="utf-8"))
    top = set()
    for node in tree.body:                      # module level only (TYPE_CHECKING excluded)
        if isinstance(node, ast.Import):
            top |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            top.add(node.module)
    banned = {"fcntl", "psutil", "collector.desktop", "collector.media", "collector.battery",
              "collector.proc_reader", "enforcer", "enforcer.systemd_scope", "enforcer.cgroup"}
    assert not (top & banned), top & banned


def _fake_platform(log: list):
    class Src:
        def __init__(self, name):
            self.name = name

        def __getattr__(self, attr):
            def call(*a, **k):
                log.append((self.name, attr))
                return {"discover": [], "playing_pids": set(), "backend": "fake",
                        "snapshot": [], "read": None}.get(attr)
            return call
    from collector.battery import BatteryReading
    bat = Src("battery")
    bat.read = lambda *a, **k: (log.append(("battery", "read")),
                                BatteryReading(50.0, None, None, None, False))[1]
    enf = MagicMock()
    enf.setup.return_value = {"cpu": "fake", "network": "fake"}
    enf.capabilities.return_value = {"cpu": "fake", "network": "fake"}
    enf.reconcile.return_value = 0
    enf.throttled_names.return_value = []
    enf.throttled_keys.return_value = []
    probe = MagicMock()
    probe.env = {}
    probe.foreground.return_value = None
    probe.idle_ms.return_value = 0
    probe.capabilities.return_value = {"foreground": None, "idle": "fake"}
    return Platform(name="fake", new_process_source=lambda: Src("procs"),
                    new_desktop=lambda *a: (log.append(("desktop", a)), probe)[1],
                    audio=Src("audio"), battery=bat, pressure=Src("pressure"),
                    new_enforcer=lambda cfg, conn: (log.append(("enforcer", "new")), enf)[1],
                    new_instance_lock=MagicMock(), service_host=MagicMock(),
                    cleanup_restrictions=MagicMock(), capabilities=MagicMock())


def test_daemon_uses_the_platform_sources(tmp_path, monkeypatch):
    from core.config import ConfigWatcher
    from core.daemon import OrbitDaemon
    monkeypatch.setenv("ORBIT_RUNTIME_DIR", str(tmp_path))
    cfg = tmp_path / "config.yaml"
    cfg.write_text("notifications: false\n")
    log: list = []
    with patch("core.daemon.read_state", return_value={}):
        d = OrbitDaemon(tmp_path / "o.db", cli_shadow=True, model=MagicMock(),
                        config_watcher=ConfigWatcher(cfg, strict=True), platform=_fake_platform(log))
        try:
            d.setup()
            d.run_cycle()
            caps = json.loads(d.conn.execute("SELECT capabilities FROM daemon_health").fetchone()[0])
        finally:
            d.teardown()
    assert ("enforcer", "new") in log and ("desktop", ("auto", "auto")) in log
    assert ("battery", "discover") in log and ("battery", "read") in log
    assert ("audio", "playing_pids") in log and ("procs", "snapshot") in log
    assert caps["audio"] == "fake" and caps["cpu"] == "fake"


# ── Portable signals ──────────────────────────────────────────────────────────

@pytest.mark.linux_only("SIGHUP exists only on POSIX")
def test_stop_signals_on_linux_keep_the_old_set_and_order():
    from core.daemon import stop_signals
    assert stop_signals()[:3] == [signal.SIGTERM, signal.SIGINT, signal.SIGHUP]
    assert not hasattr(signal, "SIGBREAK") and len(stop_signals()) == 3


def test_stop_signals_without_sighup(monkeypatch):
    from core.daemon import stop_signals
    monkeypatch.delattr(signal, "SIGHUP", raising=False)        # (Windows has none)
    monkeypatch.setattr(signal, "SIGBREAK", 21, raising=False)
    assert stop_signals() == [signal.SIGTERM, signal.SIGINT, 21]


def test_install_signal_handlers_without_sighup(monkeypatch):
    from core.daemon import OrbitDaemon
    monkeypatch.delattr(signal, "SIGHUP", raising=False)        # (Windows has none)
    monkeypatch.delattr(signal, "SIGBREAK", raising=False)      # (Windows only)
    seen = []
    monkeypatch.setattr(signal, "signal", lambda sig, fn: seen.append(sig))
    d = OrbitDaemon.__new__(OrbitDaemon)
    d.stop_event = MagicMock()
    d.install_signal_handlers()
    assert seen == [signal.SIGTERM, signal.SIGINT]


# ── Paths ─────────────────────────────────────────────────────────────────────

def test_default_runtime_dir_linux_unchanged():
    from core.paths import PROJECT_ROOT, default_runtime_dir
    assert default_runtime_dir("linux", {}) == PROJECT_ROOT / "data" / "runtime"
    assert default_runtime_dir("linux", {"LOCALAPPDATA": "C:/x"}) == PROJECT_ROOT / "data" / "runtime"


def test_default_runtime_dir_windows():
    from core.paths import default_runtime_dir
    assert default_runtime_dir("win32", {"LOCALAPPDATA": r"C:\Users\me\AppData\Local"}) == \
        Path(r"C:\Users\me\AppData\Local") / "Orbit"
    assert default_runtime_dir("win32", {}) == Path.home() / "AppData" / "Local" / "Orbit"


def _fresh_paths_module():
    spec = importlib.util.spec_from_file_location("_paths_copy", ROOT / "core" / "paths.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_paths_module_on_patched_windows(monkeypatch, tmp_path):
    monkeypatch.delenv("ORBIT_RUNTIME_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setattr(sys, "platform", "win32")
    m = _fresh_paths_module()
    assert m.RUNTIME_DIR == tmp_path / "Local" / "Orbit"
    assert m.DAEMON_PID == tmp_path / "Local" / "Orbit" / "daemon.pid"
    assert m.resolve("data/runtime/orbit.db") == tmp_path / "Local" / "Orbit" / "orbit.db"
    assert m.resolve("model/x.joblib") == m.PROJECT_ROOT / "model" / "x.joblib"
    monkeypatch.setenv("ORBIT_RUNTIME_DIR", str(tmp_path / "rt"))
    assert _fresh_paths_module().RUNTIME_DIR == tmp_path / "rt"


@pytest.mark.linux_only("'/abs/x.db' is only an absolute path on POSIX")
def test_paths_module_on_linux_is_unchanged(monkeypatch):
    monkeypatch.delenv("ORBIT_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    m = _fresh_paths_module()
    assert m.RUNTIME_DIR == m.PROJECT_ROOT / "data" / "runtime"
    assert m.resolve("data/runtime/orbit.db") == m.PROJECT_ROOT / "data" / "runtime" / "orbit.db"
    assert m.resolve("/abs/x.db") == Path("/abs/x.db")


# ── Import guard ──────────────────────────────────────────────────────────────

_GUARD = textwrap.dedent("""
    import importlib, importlib.abc, sys
    sys.path.insert(0, ROOT)
    # Third-party libraries are not ours to police: load them before the patch.
    import numpy, pandas, sklearn.ensemble, joblib, yaml  # noqa: F401
    for name in list(sys.modules):
        if name in BLOCKED or name.startswith(BLOCKED) or name.split(".")[0] in (
                "collector", "enforcer", "policy", "model", "storage", "context", "core",
                "orbit_platform"):
            sys.modules.pop(name, None)

    class Guard(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if name in BLOCKED or any(name.startswith(b + ".") for b in BLOCKED):
                raise ImportError(f"OS-specific module imported by shared code: {name}")
            return None

    sys.meta_path.insert(0, Guard())
    sys.platform = "win32"
    for mod in MODULES:
        importlib.import_module(mod)
    import orbit_platform
    assert orbit_platform.detect() == "windows"
    P = orbit_platform.get_platform()          # G4: the Windows platform, built without Linux code
    assert P.name == "windows", P.name
    print("GUARD-OK")
""")

_SHARED = ["policy.engine", "policy.state_machine", "model.features", "model.base_model",
           "model.correction_layer", "storage.db", "storage.aggregator", "storage.migrations",
           "context.focus", "context.store", "core.config", "core.paths", "core.state",
           "orbit_platform", "orbit_platform.base", "orbit_platform.windows",
           # G4: the enforcer facade + the Windows backend and adapters load no Linux module
           "enforcer", "enforcer.ecoqos", "orbit_platform.windows.win32",
           "orbit_platform.windows.audio", "orbit_platform.windows.sources",
           "orbit_platform.windows.processes", "orbit_platform.windows.lock",
           "orbit_platform.windows.service", "orbit_platform.windows.capabilities",
           "orbit_platform.windows.enforcement"]


_BLOCKED = ("fcntl", "termios", "pwd", "grp", "collector.desktop", "collector.proc_reader",
            "collector.media", "collector.battery", "enforcer.systemd_scope", "enforcer.cgroup",
            "enforcer.network", "orbit_platform.linux")


def _guard(modules: list[str], extra_path: Path | None = None,
           blocked: tuple[str, ...] = _BLOCKED) -> subprocess.CompletedProcess:
    code = f"ROOT = {str(ROOT)!r}\nMODULES = {modules!r}\nBLOCKED = {blocked!r}\n" + _GUARD
    if extra_path is not None:
        code = f"import sys; sys.path.insert(0, {str(extra_path)!r})\n" + code
    env = {k: v for k, v in os.environ.items() if k != "ORBIT_PLATFORM"}   # detect() must see win32
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          timeout=120, cwd=str(ROOT), env=env)


def test_import_guard_shared_code_imports_nothing_os_specific():
    r = _guard(_SHARED)
    assert r.returncode == 0 and "GUARD-OK" in r.stdout, r.stderr[-3000:]


@pytest.mark.parametrize("body,blocked", [
    ("import fcntl\n", "fcntl"),
    ("from collector.desktop import Foreground\n", "collector.desktop"),
    ("from enforcer import systemd_scope\n", "enforcer.systemd_scope"),
    ("from orbit_platform.linux.lock import FlockInstanceLock\n", "orbit_platform.linux"),
])
def test_import_guard_catches_a_violation(tmp_path, body, blocked):
    """The guard is real: a shared module with a Linux-only import fails it."""
    (tmp_path / "bad_shared_mod.py").write_text(body)
    r = _guard(["bad_shared_mod"], extra_path=tmp_path)
    assert r.returncode != 0
    assert f"OS-specific module imported by shared code: {blocked}" in r.stderr, r.stderr[-2000:]


def test_daemon_imports_without_fcntl_or_the_linux_collectors():
    """core.daemon gets those through the platform now. (It still loads the
    enforcer package via enforcer.audit; those modules are stdlib-only.)"""
    blocked = ("fcntl", "termios", "pwd", "grp", "collector.desktop", "collector.proc_reader",
               "collector.media", "collector.battery", "orbit_platform.linux")
    r = _guard(["core.daemon"], blocked=blocked)
    assert r.returncode == 0 and "GUARD-OK" in r.stdout, r.stderr[-3000:]
