"""
G4 acceptance (independent tester): the Windows port against the HANDOFF.md gate and
the safety contract. Every Win32 call is replaced by an in-memory fake (no ctypes),
so these run on Linux CI too. One test uses the real named mutex and is skipped
off Windows.

Covers: PID reuse, exit before release, protected / whitelisted / shell / Orbit-self
processes, HIGH/REALTIME untouched, enforcement disabled, contained Win32 failures,
persist-before-apply ordering, undo only of what Orbit set, GetTickCount wraparound,
unknown foreground => no throttle, single instance via a named mutex.
"""

from __future__ import annotations

import json
import ntpath
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import orbit_platform
from collector.appid import ProcInfo, group_apps
from core.config import DEFAULT_WHITELIST
from enforcer import ecoqos
from enforcer.ecoqos import EcoQoSEnforcer
from orbit_platform.base import Target
from orbit_platform.windows import lock, sources
from orbit_platform.windows import win32 as W
from storage.db import get_connection

NORMAL, BELOW, ABOVE = W.NORMAL_PRIORITY_CLASS, W.BELOW_NORMAL_PRIORITY_CLASS, W.ABOVE_NORMAL_PRIORITY_CLASS
HIGH, REALTIME, IDLE = W.HIGH_PRIORITY_CLASS, W.REALTIME_PRIORITY_CLASS, W.IDLE_PRIORITY_CLASS
ECO = W.PROCESS_POWER_THROTTLING_EXECUTION_SPEED
ON = {"enforcer": {"windows": {"enabled": True}}}

pytestmark = pytest.mark.native_platform      # tests pick the platform they need themselves


class Proc:
    def __init__(self, name="app", prio=NORMAL, created=1000, power=(0, 0), cpu=0, alive=True):
        self.name, self.prio, self.created, self.power, self.cpu, self.alive = \
            name, prio, created, tuple(power), cpu, alive


class Win:
    """Fake orbit_platform.windows.win32 (constants copied from the real module)."""

    def __init__(self, conn=None):
        for k in dir(W):
            if k.isupper():
                setattr(self, k, getattr(W, k))
        self.procs: dict[int, Proc] = {}
        self.writes: list[tuple] = []           # every mutating call
        self.raise_on: dict[str, BaseException] = {}
        self.conn = conn
        self.rows_at_write: list[int] = []      # active_restrictions row count seen at each write
        self.handles = 0

    def _chk(self, name):
        if name in self.raise_on:
            raise self.raise_on[name]

    def open_process(self, pid, access):
        self._chk("open_process")
        if pid not in self.procs:
            raise OSError(87, "no such process")
        self.handles += 1
        return pid

    def close_handle(self, h):
        self.handles -= 1

    def process_alive(self, h):
        return self.procs[h].alive

    def process_times(self, h):
        self._chk("process_times")
        p = self.procs[h]
        return p.created, p.cpu

    def get_priority_class(self, h):
        self._chk("get_priority_class")
        return self.procs[h].prio

    def get_power_throttling(self, h):
        return self.procs[h].power

    def _record(self, *call):
        if self.conn is not None:
            self.rows_at_write.append(
                self.conn.execute("SELECT COUNT(*) FROM active_restrictions").fetchone()[0])
        self.writes.append(call)

    def set_priority_class(self, h, v):
        self._chk("set_priority_class")
        self._record("prio", h, v)
        self.procs[h].prio = v

    def set_power_throttling(self, h, c, s):
        self._chk("set_power_throttling")
        self._record("power", h, c, s)
        self.procs[h].power = (c, s)


@pytest.fixture
def conn(tmp_path):
    c = get_connection(tmp_path / "g4.db")
    yield c
    c.close()


@pytest.fixture
def win(monkeypatch, conn):
    w = Win(conn)
    monkeypatch.setattr(ecoqos, "_api", lambda: w)
    monkeypatch.setattr(ecoqos, "_proc_name",
                        lambda pid: w.procs[pid].name.lower() if pid in w.procs else "")
    monkeypatch.setattr(ecoqos, "_pid_exists", lambda pid: pid in w.procs)
    monkeypatch.setattr(EcoQoSEnforcer, "_probe", staticmethod(lambda: True))
    return w


def enf(conn, cfg=ON):
    e = EcoQoSEnforcer(cfg, conn)
    e.setup()
    return e


def tgt(*pids, name="slack", key="k:slack"):
    return Target(key=key, name=name, pids=list(pids))


def active_rows(conn):
    return conn.execute("SELECT target, kind, undo FROM active_restrictions").fetchall()


def events(conn):
    return conn.execute("SELECT shadow, released_at IS NOT NULL, release_reason FROM restriction_events "
                        "ORDER BY id").fetchall()


# ── PID reuse ─────────────────────────────────────────────────────────────────

def test_pid_reuse_after_crash_is_never_restored(win, conn):
    win.procs[100] = Proc(created=1000)
    e = enf(conn)
    assert e.throttle(tgt(100))
    assert win.procs[100].prio == BELOW and win.procs[100].power == (ECO, ECO)
    # daemon killed; pid 100 exits and Windows hands the PID to a new process that set
    # itself to below-normal + EcoQoS on purpose
    win.procs[100] = Proc(created=5555, prio=BELOW, power=(ECO, ECO))
    win.writes.clear()
    assert enf(conn).reconcile() == 1
    assert win.writes == []                                   # never touched the new process
    assert win.procs[100].prio == BELOW and win.procs[100].power == (ECO, ECO)
    assert active_rows(conn) == []
    assert events(conn) == [(0, 1, "crash_cleanup")]


def test_pid_reuse_during_a_live_release(win, conn):
    win.procs[100] = Proc(created=1000)
    e = enf(conn)
    e.throttle(tgt(100))
    win.procs[100] = Proc(created=2000, prio=BELOW, power=(ECO, ECO))
    win.writes.clear()
    assert e.release("k:slack", "policy") is True
    assert win.writes == [] and active_rows(conn) == []


def test_restriction_row_is_keyed_by_creation_time(win, conn):
    win.procs[100] = Proc(created=4242)
    enf(conn).throttle(tgt(100))
    (row, kind, undo), = active_rows(conn)
    assert row == "win:100:4242" and kind == "ecoqos"
    data = json.loads(undo)
    assert data["priority"] == NORMAL and data["power"] == [0, 0] and data["created"] == 4242


# ── Exit before release ───────────────────────────────────────────────────────

@pytest.mark.parametrize("how", ["gone", "zombie"])
def test_process_exited_before_release(win, conn, how):
    win.procs[100] = Proc()
    e = enf(conn)
    e.throttle(tgt(100))
    if how == "gone":
        del win.procs[100]
    else:
        win.procs[100].alive = False                          # handle still openable, exited
    win.writes.clear()
    assert e.release("k:slack", "policy") is True
    assert win.writes == [] and active_rows(conn) == []
    assert events(conn) == [(0, 1, "policy")]
    assert e.throttled_keys() == []


def test_process_exited_before_cleanup(win, conn, tmp_path):
    win.procs[100] = Proc()
    win.procs[200] = Proc(created=9)
    enf(conn).throttle(tgt(100, 200))
    del win.procs[100]
    win.conn = None                                            # cleanup uses its own connection
    # `--cleanup` entry point (works with enforcement off)
    assert ecoqos.cleanup_database(tmp_path / "g4.db", {"enforcer": {}}) == 2
    assert win.procs[200].prio == NORMAL and win.procs[200].power == (0, 0)
    assert active_rows(conn) == [] and events(conn) == [(0, 1, "crash_cleanup")]


# ── Never touched ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["explorer", "EXPLORER.EXE", "csrss", "svchost.exe", "dwm",
                                  "winlogon", "lsass", "audiodg", "Taskmgr", "LockApp"])
def test_shell_and_session_apps_are_never_throttled(win, conn, name):
    win.procs[100] = Proc(name=name)
    e = enf(conn)
    assert e.throttle(tgt(100, name=name)) is None
    assert win.writes == [] and active_rows(conn) == []
    assert e.can_throttle(tgt(100, name=name))


def test_a_critical_process_inside_an_app_group_is_skipped(win, conn):
    win.procs[100] = Proc(name="slack")
    win.procs[101] = Proc(name="conhost")                     # grouped under the app by ppid
    assert enf(conn).throttle(tgt(100, 101))
    assert {c[1] for c in win.writes} == {100}
    assert win.procs[101].prio == NORMAL and win.procs[101].power == (0, 0)


def test_orbit_itself_and_system_pids_are_never_throttled(win, conn):
    me, parent = os.getpid(), os.getppid()
    for pid in (0, 4, me, parent):
        win.procs[pid] = Proc(name="python")
    e = enf(conn)
    assert e.throttle(tgt(0, 4, me, parent, name="python")) is None
    assert win.writes == [] and active_rows(conn) == []


@pytest.mark.parametrize("prio", [HIGH, REALTIME])
def test_high_and_realtime_priority_are_left_alone(win, conn, prio):
    win.procs[100] = Proc(prio=prio)
    assert enf(conn).throttle(tgt(100)) is None
    assert win.writes == [] and active_rows(conn) == [] and events(conn) == []


def test_idle_priority_is_never_raised(win, conn):
    win.procs[100] = Proc(prio=IDLE)
    e = enf(conn)
    assert e.throttle(tgt(100))
    assert win.procs[100].prio == IDLE                        # only EcoQoS added
    assert not any(c[0] == "prio" for c in win.writes)
    e.release("k:slack")
    assert win.procs[100].prio == IDLE and win.procs[100].power == (0, 0)


def test_whitelisted_shell_and_self_processes_are_protected_when_grouped(monkeypatch):
    # Windows path rules ("\\" == "/"), also when the suite runs on Linux CI
    monkeypatch.setattr(os, "sep", "\\")
    me = os.getpid()
    tools_dir = ntpath.join("C:\\", "x", "orbit", "tools")
    procs = [
        ProcInfo(900, 0, "explorer", None, 0.5),
        ProcInfo(910, 900, "RuntimeBroker", None, 0.2),
        ProcInfo(911, 900, "runtimebroker", None, 0.2),       # case-insensitive whitelist
        ProcInfo(920, 900, "SearchHost", None, 0.2),
        ProcInfo(1000, 900, "Spotify", None, 2.0),
        ProcInfo(1100, 900, "pythonw", None, 1.0,
                 cmdline=f"pythonw {tools_dir}\\orbit_daemon.py --shadow"),
        ProcInfo(me, 900, "python", None, 1.0),
    ]
    apps = group_apps(procs, whitelist=DEFAULT_WHITELIST, self_pids={me},
                      self_markers=["C:/x/orbit/tools/orbit_daemon.py"])
    by = {a.name: a for a in apps.values()}
    for n in ("explorer", "RuntimeBroker", "runtimebroker", "SearchHost"):
        assert by[n].protected, n
    assert not by["Spotify"].protected
    assert "pythonw" not in by and me not in {p for a in apps.values() for p in a.pids}


# ── Enforcement disabled ──────────────────────────────────────────────────────

def test_disabled_means_no_win32_writes_and_a_reason(win, conn):
    win.procs[100] = Proc()
    e = enf(conn, {"enforcer": {}})
    assert e.capabilities()["cpu"] == "disabled"
    assert e.throttle(tgt(100)) is None
    assert win.writes == [] and active_rows(conn) == []
    assert "enforcer.windows.enabled" in e.can_throttle(tgt(100))
    # shadow rows are still recorded (observe only) and touch nothing
    assert e.shadow_throttle(tgt(100)) is True
    assert win.writes == [] and events(conn) == [(1, 0, None)]
    from orbit_platform.windows.capabilities import windows_capabilities
    caps = windows_capabilities(e.capabilities() | {"foreground": "win32", "idle": "win32",
                                                    "audio": "wasapi"}, battery_pct=50.0)
    assert caps.cpu_throttle is False and "enforcer.windows.enabled" in caps.reasons["cpu_throttle"]


def test_disabled_is_the_default(win, conn):
    from core.config import DEFAULTS
    assert DEFAULTS["enforcer"]["windows"]["enabled"] is False
    win.procs[100] = Proc()
    assert enf(conn, {}).throttle(tgt(100)) is None and win.writes == []


def test_capabilities_every_unsupported_one_has_a_reason():
    from orbit_platform.windows.capabilities import windows_capabilities
    for rt in (None, {"cpu": "disabled"}, {"cpu": "unavailable", "audio": "unavailable"},
               {"cpu": "ecoqos", "foreground": "win32", "idle": "win32", "audio": "wasapi"}):
        c = windows_capabilities(rt, battery_found=lambda: False)
        for name, ok, why in c.items():
            assert ok or why, (rt, name)
        assert c.net_limit is False and c.io_throttle is False and c.pressure is False


# ── Contained failures ────────────────────────────────────────────────────────

@pytest.mark.parametrize("where", ["open_process", "process_times", "get_priority_class",
                                   "set_power_throttling", "set_priority_class"])
def test_win32_errors_are_contained(win, conn, where):
    win.procs[100] = Proc()
    win.raise_on[where] = OSError(5, "Access is denied")
    e = enf(conn)
    assert e.throttle(tgt(100)) is None                      # no exception into the cycle
    assert active_rows(conn) == []                           # nothing left half-recorded
    assert win.procs[100].prio == NORMAL and win.procs[100].power == (0, 0)
    assert e.throttled_keys() == []


def test_unexpected_exception_types_are_contained_too(win, conn):
    import ctypes
    win.procs[100] = Proc()
    win.raise_on["set_priority_class"] = ctypes.ArgumentError("bad handle")
    e = enf(conn)
    assert e.throttle(tgt(100)) is None


def test_undo_errors_keep_the_row_for_a_later_retry(win, conn):
    win.procs[100] = Proc()
    e = enf(conn)
    e.throttle(tgt(100))
    win.raise_on["set_priority_class"] = OSError(5, "denied")
    assert e.release("k:slack") is False
    assert len(active_rows(conn)) == 1 and e.throttled_keys() == ["k:slack"]
    del win.raise_on["set_priority_class"]
    assert e.release("k:slack") is True
    assert active_rows(conn) == [] and win.procs[100].prio == NORMAL


def test_daemon_cycle_survives_a_raising_enforcer(tmp_path, monkeypatch):
    d = _live_daemon(tmp_path, monkeypatch)
    try:
        def boom(*a, **k):
            raise RuntimeError("enforcer exploded")
        monkeypatch.setattr(d.enforcer, "throttle", boom)
        for _ in range(3):
            d.run_cycle()          # a raising enforcer surfaces here; must not kill the daemon
    except RuntimeError:
        pytest.fail("an enforcer exception escaped run_cycle")
    finally:
        d.teardown()


# ── Persist before apply ──────────────────────────────────────────────────────

def test_row_is_persisted_before_any_win32_write(win, conn):
    win.procs[100] = Proc()
    win.procs[101] = Proc()
    enf(conn).throttle(tgt(100, 101))
    assert [c[0] for c in win.writes] == ["power", "prio", "power", "prio"]
    # the restriction row of each process exists before its first write
    assert win.rows_at_write[0] >= 1 and win.rows_at_write[2] >= 2
    ev = conn.execute("SELECT COUNT(*) FROM restriction_events WHERE shadow = 0").fetchone()[0]
    assert ev == 1


def test_crash_between_persist_and_apply_is_recoverable(win, conn):
    """Daemon dies right after the row is written (before SetProcessInformation)."""
    win.procs[100] = Proc()

    class Crash(BaseException):
        pass
    win.raise_on["set_power_throttling"] = Crash()
    with pytest.raises(Crash):
        enf(conn).throttle(tgt(100))
    assert len(active_rows(conn)) == 1
    del win.raise_on["set_power_throttling"]
    assert enf(conn).reconcile() == 1
    assert win.procs[100].prio == NORMAL and win.procs[100].power == (0, 0)
    assert active_rows(conn) == []


# ── Undo only what Orbit set ──────────────────────────────────────────────────

def test_undo_restores_exact_original_state(win, conn):
    win.procs[100] = Proc(prio=ABOVE, power=(ECO, 0))          # app opted OUT of EcoQoS
    e = enf(conn)
    e.throttle(tgt(100))
    assert win.procs[100].prio == BELOW and win.procs[100].power == (ECO, ECO)
    e.release("k:slack")
    assert win.procs[100].prio == ABOVE and win.procs[100].power == (ECO, 0)


def test_user_changes_after_throttle_are_left_alone(win, conn):
    win.procs[100] = Proc()
    e = enf(conn)
    e.throttle(tgt(100))
    win.procs[100].prio = HIGH                                 # user raised it in Task Manager
    win.procs[100].power = (ECO, 0)                            # app turned EcoQoS off itself
    win.writes.clear()
    assert e.release("k:slack") is True
    assert win.writes == []
    assert win.procs[100].prio == HIGH and win.procs[100].power == (ECO, 0)


def test_cleanup_after_crash_restores_and_closes_audit(win, conn):
    win.procs[100] = Proc(prio=NORMAL)
    win.procs[200] = Proc(prio=ABOVE, created=7)
    enf(conn).throttle(tgt(100, 200))
    assert enf(conn, {"enforcer": {}}).reconcile() == 2
    assert win.procs[100].prio == NORMAL and win.procs[200].prio == ABOVE
    assert win.procs[100].power == (0, 0) and win.procs[200].power == (0, 0)
    assert active_rows(conn) == [] and events(conn) == [(0, 1, "crash_cleanup")]


def test_original_state_survives_a_retry_after_failed_undo(win, conn):
    """A row whose undo failed must keep the ORIGINAL state if the app is throttled again."""
    win.procs[100] = Proc(prio=NORMAL, power=(0, 0))
    e = enf(conn)
    e.throttle(tgt(100))
    win.raise_on["set_power_throttling"] = OSError(5, "denied")
    assert e.release("k:slack") is False                      # priority restored, power not
    del win.raise_on["set_power_throttling"]
    # daemon restarts (state lost); reconcile fails again for the power part ...
    win.raise_on["set_power_throttling"] = OSError(5, "denied")
    e2 = enf(conn)
    e2.reconcile()
    del win.raise_on["set_power_throttling"]
    # ... and the policy throttles the same app again
    e2.throttle(tgt(100))
    e2.release("k:slack")
    assert win.procs[100].power == (0, 0), "original power state lost: EcoQoS left on"


def test_failed_partial_apply_does_not_overwrite_the_original(win, conn):
    """Non-OSError after EcoQoS was applied: the next throttle must not record EcoQoS as 'original'."""
    import ctypes
    win.procs[100] = Proc()
    e = enf(conn)
    win.raise_on["set_priority_class"] = ctypes.ArgumentError("x")
    assert e.throttle(tgt(100)) is None
    del win.raise_on["set_priority_class"]
    e.throttle(tgt(100))
    e.release("k:slack")
    assert win.procs[100].power == (0, 0), "EcoQoS left on after release"


# ── Idle: GetTickCount wraparound ─────────────────────────────────────────────

@pytest.mark.parametrize("now,last,expect", [
    (10_000, 4_000, 6_000),
    (100, 0xFFFFFF00, 356),                  # wrapped once (49.7 days)
    (0, 0xFFFFFFFF, 1),
    (5, 5, 0),
])
def test_idle_wraparound(monkeypatch, now, last, expect):
    monkeypatch.setattr(W, "tick_count", lambda: now)
    monkeypatch.setattr(W, "last_input_tick", lambda: last)
    assert W.idle_ms() == expect
    d = sources.WindowsDesktop()
    assert d.idle_ms() == expect and d.idle_ms() >= 0


# ── Unknown foreground => no throttle ─────────────────────────────────────────

def _live_daemon(tmp_path, monkeypatch, fg_pid=None, enabled=True):
    from core.config import ConfigWatcher
    from core.daemon import OrbitDaemon
    from orbit_platform.windows import audio, processes
    monkeypatch.setenv("ORBIT_PLATFORM", "windows")
    orbit_platform._reset_cache()
    state = SimpleNamespace(fg=fg_pid)
    monkeypatch.setattr(W, "foreground_pid", lambda: state.fg)
    monkeypatch.setattr(W, "notification_state", lambda: W.QUNS_ACCEPTS_NOTIFICATIONS)
    monkeypatch.setattr(W, "idle_ms", lambda: 600_000)
    monkeypatch.setattr(W, "system_power_status", lambda: W.decode_power_status(0, 1, 50))
    monkeypatch.setattr(audio, "available", lambda: (True, None))
    monkeypatch.setattr(audio, "active_session_pids", lambda: set())
    monkeypatch.setattr(sources, "net_online", lambda: True)
    monkeypatch.setattr(processes.WindowsProcessSource, "snapshot", lambda self: [
        ProcInfo(900, 0, "explorer", None, 0.5), ProcInfo(4242, 900, "Code", None, 5.0),
        ProcInfo(5000, 900, "OneDrive", None, 9.0)])
    cfg = tmp_path / "c.yaml"
    cfg.write_text("shadow_mode: false\nnotifications: false\n"
                   "policy:\n  throttle_votes: 1\n  release_votes: 1\n"
                   f"enforcer:\n  windows:\n    enabled: {'true' if enabled else 'false'}\n",
                   encoding="utf-8")

    class Model:
        def predict(self, event, **kw):
            return "background_unused", 0.999

    w = Win()
    for pid, name in ((900, "explorer"), (4242, "Code"), (5000, "OneDrive")):
        w.procs[pid] = Proc(name=name)
    monkeypatch.setattr(ecoqos, "_api", lambda: w)
    monkeypatch.setattr(ecoqos, "_proc_name", lambda pid: w.procs[pid].name.lower() if pid in w.procs else "")
    monkeypatch.setattr(ecoqos, "_pid_exists", lambda pid: pid in w.procs)
    monkeypatch.setattr(EcoQoSEnforcer, "_probe", staticmethod(lambda: True))
    monkeypatch.setenv("ORBIT_RUNTIME_DIR", str(tmp_path))
    d = OrbitDaemon(tmp_path / "o.db", cli_shadow=False, model=Model(),
                    platform=orbit_platform.get_platform(),
                    config_watcher=ConfigWatcher(cfg, strict=True))
    d.setup()
    d._fake_win, d._fg_state = w, state
    return d


def test_unknown_foreground_never_throttles(tmp_path, monkeypatch):
    d = _live_daemon(tmp_path, monkeypatch, fg_pid=None)
    try:
        for _ in range(4):
            d.run_cycle()
        assert d.enforcer.throttled_keys() == []
        assert d._fake_win.writes == []
        # control: once the foreground is known (Code), the background app is throttled
        d._fg_state.fg = 4242
        for _ in range(4):
            d.run_cycle()
        names = d.enforcer.throttled_names()
        assert names == ["OneDrive"], names
        touched = {c[1] for c in d._fake_win.writes}
        assert touched == {5000}                       # never explorer, never the foreground app
    finally:
        d.teardown()
    assert d._fake_win.procs[5000].prio == NORMAL and d._fake_win.procs[5000].power == (0, 0)


def test_live_mode_with_enforcement_disabled_runs_as_shadow(tmp_path, monkeypatch):
    """(review) Live + enforcer.windows.enabled false would record nothing: it must run as shadow."""
    d = _live_daemon(tmp_path, monkeypatch, fg_pid=4242, enabled=False)
    try:
        assert d.shadow is True
        for _ in range(4):
            d.run_cycle()
        d._apply_mode()                                # a live state.json must not flip it back
        assert d.shadow is True
        assert d._fake_win.writes == []                # nothing applied
        assert d.enforcer.throttled_keys() == []
        rows = d.conn.execute("SELECT app_name FROM restriction_events WHERE shadow = 1").fetchall()
        assert [r[0] for r in rows] == ["OneDrive"]   # but the would-be restriction is recorded
    finally:
        d.teardown()


# ── Single instance (named mutex) ─────────────────────────────────────────────

def test_named_mutex_blocks_a_second_daemon_mocked(tmp_path, monkeypatch):
    live: dict[str, int] = {}

    def create(name):
        existed = live.get(name, 0) > 0
        live[name] = live.get(name, 0) + 1
        return name, existed

    def close(h):
        live[h] -= 1

    monkeypatch.setattr(W, "create_mutex", create)
    monkeypatch.setattr(W, "close_handle", close)
    a = lock.MutexInstanceLock(tmp_path / "daemon.pid")
    b = lock.MutexInstanceLock(tmp_path / "daemon.pid")
    other = lock.MutexInstanceLock(tmp_path / "other" / "daemon.pid")
    assert a.acquire() is True
    assert b.acquire() is False
    assert (tmp_path / "daemon.pid").read_text().strip() == str(os.getpid())   # b didn't clobber it
    assert other.acquire() is True                     # another runtime dir: independent
    a.release()
    assert b.acquire() is True                         # released (or crashed) → free again
    b.release()
    other.release()


@pytest.mark.skipif(sys.platform != "win32", reason="real named mutex: Windows only")
def test_named_mutex_blocks_a_second_daemon_real(tmp_path):
    a = lock.MutexInstanceLock(tmp_path / "daemon.pid")
    b = lock.MutexInstanceLock(tmp_path / "daemon.pid")
    try:
        assert a.acquire() is True
        assert b.acquire() is False
    finally:
        a.release()
    assert b.acquire() is True
    b.release()


def test_daemon_entry_refuses_a_second_instance(tmp_path, monkeypatch, capsys):
    import tools.orbit_daemon as entry
    monkeypatch.setenv("ORBIT_PLATFORM", "windows")
    orbit_platform._reset_cache()

    class Busy:
        name = "Local\\Orbit-daemon-test"

        def acquire(self):
            return False

        def release(self):
            pass

    with patch("core.daemon.InstanceLock", lambda *a, **k: Busy()), \
            patch("core.daemon.setup_logging", lambda *a, **k: None):
        assert entry.main(["--shadow", "--once", "--db", str(tmp_path / "x.db")]) == entry.EXIT_BUSY
    assert "already running" in capsys.readouterr().err
    assert not (tmp_path / "x.db").exists()            # refused before touching the database
    orbit_platform._reset_cache()
