"""
G4: the Windows enforcer backend (enforcer/ecoqos.py: EcoQoS + BELOW_NORMAL priority).

Every Win32 call is replaced by FakeWin32 (a tiny in-memory process table), so
these tests run on Linux CI as well as on Windows. They check the same safety
contract as the Linux enforcer tests:
  * persist BEFORE apply (active_restrictions + restriction_events in one transaction)
  * exact undo (original priority class and power-throttling state), only of
    what Orbit set; PID reuse never "restored"
  * reconcile / --cleanup after a crash, with crash_cleanup audit rows
  * disabled by default; shadow rows still recorded; protected processes untouched
  * every Win32 failure contained
"""

from __future__ import annotations

import json

import pytest

from enforcer import ecoqos
from enforcer.audit import PowerSnapshot
from enforcer.ecoqos import EcoQoSEnforcer
from orbit_platform.base import Target
from orbit_platform.windows import win32 as W

ECO = W.PROCESS_POWER_THROTTLING_EXECUTION_SPEED
ON = {"enforcer": {"windows": {"enabled": True}}}
OFF = {"enforcer": {}}


class FakeWin32:
    """The subset of orbit_platform.windows.win32 the enforcer uses, over a dict of processes."""

    def __init__(self):
        for k in dir(W):
            if k.isupper():
                setattr(self, k, getattr(W, k))
        self.procs: dict[int, dict] = {}
        self.calls: list[tuple] = []
        self.fail: dict[str, Exception] = {}       # method name → exception to raise
        self.on_set_power = None                   # callback(pid) before EcoQoS is applied
        self.query_power = True                    # GetProcessInformation supported
        self.open_handles = 0

    def add(self, pid, prio=W.NORMAL_PRIORITY_CLASS, created=1000, power=(0, 0), cpu=0):
        self.procs[pid] = dict(prio=prio, created=created, power=tuple(power), cpu=cpu, alive=True)

    def _p(self, h):
        return self.procs[h]

    def _maybe_fail(self, name):
        if name in self.fail:
            raise self.fail[name]

    def open_process(self, pid, access):
        self._maybe_fail("open_process")
        if pid not in self.procs:
            raise OSError(87, "no such process")
        self.open_handles += 1
        return pid

    def close_handle(self, h):
        self.open_handles -= 1

    def process_alive(self, h):
        return self._p(h)["alive"]

    def process_times(self, h):
        self._maybe_fail("process_times")
        p = self._p(h)
        return p["created"], p["cpu"]

    def get_priority_class(self, h):
        return self._p(h)["prio"]

    def set_priority_class(self, h, v):
        self._maybe_fail("set_priority_class")
        self.calls.append(("prio", h, v))
        self._p(h)["prio"] = v

    def get_power_throttling(self, h):
        return self._p(h)["power"] if self.query_power else None

    def set_power_throttling(self, h, c, s):
        self._maybe_fail("set_power_throttling")
        if self.on_set_power:
            self.on_set_power(h)
        self.calls.append(("power", h, c, s))
        self._p(h)["power"] = (c, s)


@pytest.fixture
def api(monkeypatch):
    fake = FakeWin32()
    monkeypatch.setattr(ecoqos, "_api", lambda: fake)
    monkeypatch.setattr(ecoqos, "_proc_name", lambda pid: fake.procs.get(pid, {}).get("name", "app"))
    monkeypatch.setattr(ecoqos, "_pid_exists", lambda pid: pid in fake.procs)
    monkeypatch.setattr(EcoQoSEnforcer, "_probe", staticmethod(lambda: True))
    return fake


def _enf(conn, cfg=ON):
    e = EcoQoSEnforcer(cfg, conn)
    e.setup()
    return e


def _target(*pids, name="slack", key="proc:1"):
    return Target(key=key, name=name, pids=list(pids))


def _rows(conn):
    return [(t, k, json.loads(u)) for t, k, u in
            conn.execute("SELECT target, kind, undo FROM active_restrictions ORDER BY target")]


def _events(conn):
    return conn.execute("SELECT app_name, target_kind, shadow, released_at IS NOT NULL, "
                        "release_reason, cpu_seconds_while_restricted FROM restriction_events "
                        "ORDER BY id").fetchall()


# ── Disabled (the default) ────────────────────────────────────────────────────

def test_disabled_by_default_never_touches_a_process(api, db_conn):
    api.add(500)
    e = _enf(db_conn, OFF)
    assert e.capabilities() == {"cpu": "disabled", "network": ecoqos.NET_REASON}
    assert "enforcer.windows.enabled" in e.can_throttle(_target(500))
    assert e.throttle(_target(500)) is None
    assert api.calls == [] and _rows(db_conn) == [] and _events(db_conn) == []


def test_disabled_still_records_shadow_rows_without_touching_anything(api, db_conn):
    api.add(500, cpu=10_000_000)
    e = _enf(db_conn, OFF)
    assert e.shadow_throttle(_target(500), PowerSnapshot(80.0, None, False)) is True
    assert _events(db_conn) == [("slack", "ecoqos", 1, 0, None, None)]
    api.procs[500]["cpu"] = 30_000_000                      # +2 s of CPU (100 ns units)
    assert e.shadow_release("proc:1", "foreground") is True
    assert _events(db_conn) == [("slack", "ecoqos", 1, 1, "foreground", 2.0)]
    assert api.calls == [] and _rows(db_conn) == []


def test_unavailable_ecoqos_is_reported(monkeypatch, db_conn):
    monkeypatch.setattr(EcoQoSEnforcer, "_probe", staticmethod(lambda: False))
    e = _enf(db_conn)
    assert e.capabilities()["cpu"] == "unavailable"
    assert "not available" in e.can_throttle(_target(500))


# ── Apply / release ───────────────────────────────────────────────────────────

def test_throttle_persists_before_applying_then_sets_ecoqos_and_below_normal(api, db_conn):
    api.add(500, created=111)
    api.add(501, created=222)
    seen = []
    api.on_set_power = lambda pid: seen.append(
        (pid, [r[0] for r in _rows(db_conn)], len(_events(db_conn))))
    e = _enf(db_conn)
    cmd = e.throttle(_target(500, 501), PowerSnapshot(55.0, 7.0, False))
    assert cmd and cmd.startswith("ecoqos slack: 2 process(es)")
    # the row of each process existed (and the app's audit row was open) before it was touched
    assert seen == [(500, ["win:500:111"], 1), (501, ["win:500:111", "win:501:222"], 1)]
    for pid in (500, 501):
        assert api.procs[pid]["prio"] == W.BELOW_NORMAL_PRIORITY_CLASS
        assert api.procs[pid]["power"] == (ECO, ECO)
    t, kind, undo = _rows(db_conn)[0]
    assert kind == "ecoqos" and undo["priority"] == W.NORMAL_PRIORITY_CLASS
    assert undo["power"] == [0, 0] and undo["key"] == "proc:1" and undo["created"] == 111
    assert _events(db_conn) == [("slack", "ecoqos", 0, 0, None, None)]
    assert e.throttled_keys() == ["proc:1"] and e.throttled_names() == ["slack"]
    assert api.open_handles == 0


def test_release_restores_exactly_and_closes_the_row_once(api, db_conn):
    api.add(500, prio=W.ABOVE_NORMAL_PRIORITY_CLASS, power=(ECO, 0), cpu=0)
    e = _enf(db_conn)
    assert e.throttle(_target(500))
    api.procs[500]["cpu"] = 5_000_000
    assert e.release("proc:1", "foreground", PowerSnapshot(50.0, None, False)) is True
    assert api.procs[500]["prio"] == W.ABOVE_NORMAL_PRIORITY_CLASS
    assert api.procs[500]["power"] == (ECO, 0)               # the app's own opt-out, back
    assert _rows(db_conn) == []
    assert _events(db_conn) == [("slack", "ecoqos", 0, 1, "foreground", 0.5)]
    assert e.release("proc:1", "foreground") is False         # closed exactly once
    assert e.throttled_keys() == []


def test_unqueryable_power_state_is_undone_to_system_default(api, db_conn):
    api.query_power = False
    api.add(500)
    e = _enf(db_conn)
    assert e.throttle(_target(500))
    assert _rows(db_conn)[0][2]["power"] is None
    e.release("proc:1", "policy")
    assert api.procs[500]["power"] == (0, 0) and api.procs[500]["prio"] == W.NORMAL_PRIORITY_CLASS


def test_already_low_priority_is_never_lowered_further(api, db_conn):
    api.add(500, prio=W.IDLE_PRIORITY_CLASS)
    api.add(501, prio=W.BELOW_NORMAL_PRIORITY_CLASS)
    e = _enf(db_conn)
    assert e.throttle(_target(500, 501))
    assert [c for c in api.calls if c[0] == "prio"] == []
    assert api.procs[500]["prio"] == W.IDLE_PRIORITY_CLASS
    assert api.procs[500]["power"] == (ECO, ECO)
    e.release("proc:1", "policy")
    assert [c for c in api.calls if c[0] == "prio"] == []
    assert api.procs[501]["prio"] == W.BELOW_NORMAL_PRIORITY_CLASS


def test_already_efficient_and_low_is_left_alone(api, db_conn):
    api.add(500, prio=W.IDLE_PRIORITY_CLASS, power=(ECO, ECO))
    e = _enf(db_conn)
    assert e.throttle(_target(500)) is None
    assert api.calls == [] and _rows(db_conn) == [] and _events(db_conn) == []


@pytest.mark.parametrize("prio", [W.HIGH_PRIORITY_CLASS, W.REALTIME_PRIORITY_CLASS])
def test_high_and_realtime_processes_are_never_touched(api, db_conn, prio):
    api.add(500, prio=prio)
    e = _enf(db_conn)
    assert e.throttle(_target(500)) is None
    assert api.calls == [] and _rows(db_conn) == [] and _events(db_conn) == []


def test_windows_shell_processes_and_orbit_itself_are_never_touched(api, db_conn):
    import os
    api.add(500)
    api.procs[500]["name"] = "explorer"
    api.add(os.getpid())
    api.add(4)
    e = _enf(db_conn)
    assert "never throttled" in e.can_throttle(_target(500, name="explorer.exe"))
    assert e.throttle(_target(500, os.getpid(), 4, name="weird")) is None
    assert e.can_throttle(_target(os.getpid(), 4)) is not None
    assert api.calls == [] and _rows(db_conn) == []


def test_processes_that_cannot_be_opened_are_skipped_others_still_restricted(api, db_conn):
    api.add(501)
    e = _enf(db_conn)
    assert e.throttle(_target(500, 501))                     # 500 does not exist / access denied
    assert [r[0] for r in _rows(db_conn)] == ["win:501:1000"]


def test_failed_apply_is_rolled_back_and_leaves_no_rows(api, db_conn):
    api.add(500)
    api.fail["set_priority_class"] = OSError(5, "access denied")
    e = _enf(db_conn)
    assert e.throttle(_target(500)) is None
    assert api.procs[500]["power"] == (0, 0)                 # EcoQoS that did apply was undone
    assert _rows(db_conn) == [] and _events(db_conn) == []


def test_unexpected_win32_errors_are_contained(api, db_conn):
    api.add(500)
    api.fail["process_times"] = RuntimeError("boom")
    e = _enf(db_conn)
    assert e.throttle(_target(500)) is None                  # no exception into the daemon
    assert _rows(db_conn) == [] and api.open_handles == 0


def test_no_database_means_no_restriction(api):
    api.add(500)
    e = _enf(None)
    assert e.throttle(_target(500)) is None and api.calls == []


def test_a_priority_changed_by_someone_else_is_not_overridden(api, db_conn):
    api.add(500)
    e = _enf(db_conn)
    e.throttle(_target(500))
    api.procs[500]["prio"] = W.HIGH_PRIORITY_CLASS           # the user raised it in Task Manager
    assert e.release("proc:1", "policy") is True
    assert api.procs[500]["prio"] == W.HIGH_PRIORITY_CLASS
    assert api.procs[500]["power"] == (0, 0)


def test_teardown_releases_everything_with_shutdown(api, db_conn):
    api.add(500)
    api.add(600)
    e = _enf(db_conn)
    e.throttle(_target(500, key="a"))
    e.throttle(_target(600, key="b", name="b"))
    e.teardown("shutdown")
    assert all(p["prio"] == W.NORMAL_PRIORITY_CLASS and p["power"] == (0, 0)
               for p in api.procs.values())
    assert [r[4] for r in _events(db_conn)] == ["shutdown", "shutdown"]


# ── Crash recovery ────────────────────────────────────────────────────────────

def test_reconcile_after_a_crash_restores_and_closes_with_crash_cleanup(api, db_conn):
    api.add(500)
    _enf(db_conn).throttle(_target(500))                     # the daemon dies here (no release)
    assert api.procs[500]["prio"] == W.BELOW_NORMAL_PRIORITY_CLASS
    assert _enf(db_conn).reconcile() == 1                    # next start
    assert api.procs[500]["prio"] == W.NORMAL_PRIORITY_CLASS and api.procs[500]["power"] == (0, 0)
    assert _rows(db_conn) == []
    assert _events(db_conn)[0][3:5] == (1, "crash_cleanup")


def test_reconcile_works_with_enforcement_disabled(api, db_conn):
    api.add(500)
    _enf(db_conn).throttle(_target(500))
    assert _enf(db_conn, OFF).reconcile() == 1               # undo never needs the switch
    assert api.procs[500]["prio"] == W.NORMAL_PRIORITY_CLASS


def test_a_reused_pid_is_never_restored(api, db_conn):
    api.add(500, created=111)
    _enf(db_conn).throttle(_target(500))
    api.add(500, created=999, prio=W.BELOW_NORMAL_PRIORITY_CLASS, power=(ECO, ECO))  # new process
    api.calls.clear()
    assert _enf(db_conn).reconcile() == 1
    assert api.calls == []                                    # the new process is not ours
    assert api.procs[500]["prio"] == W.BELOW_NORMAL_PRIORITY_CLASS and _rows(db_conn) == []


def test_an_exited_process_needs_no_undo(api, db_conn):
    api.add(500)
    _enf(db_conn).throttle(_target(500))
    del api.procs[500]
    assert _enf(db_conn).reconcile() == 1 and _rows(db_conn) == []


def test_an_undo_that_fails_keeps_the_row_for_a_retry(api, db_conn):
    api.add(500)
    _enf(db_conn).throttle(_target(500))
    api.fail["open_process"] = OSError(5, "access denied")    # still running, can't open
    assert _enf(db_conn).reconcile() == 0
    assert len(_rows(db_conn)) == 1 and _events(db_conn)[0][3] == 0
    del api.fail["open_process"]
    assert _enf(db_conn).reconcile() == 1 and _rows(db_conn) == []


def test_rows_from_another_backend_are_dropped(api, db_conn):
    db_conn.execute("INSERT INTO active_restrictions (target, kind, app_name, applied_ts, undo) "
                    "VALUES ('unit:x.scope', 'systemd', 'x', 1, '{}')")
    assert _enf(db_conn).reconcile() == 1 and _rows(db_conn) == []


def test_cleanup_database_undoes_and_closes(api, tmp_path):
    from storage.db import get_connection
    db = tmp_path / "o.db"
    conn = get_connection(db)
    api.add(500)
    _enf(conn).throttle(_target(500))
    conn.close()
    assert ecoqos.cleanup_database(db, OFF) == 1
    assert api.procs[500]["prio"] == W.NORMAL_PRIORITY_CLASS
    conn = get_connection(db)
    assert _events(conn)[0][4] == "crash_cleanup"
    conn.close()
    assert ecoqos.cleanup_database(tmp_path / "missing.db") == 0


def test_platform_adapter_builds_this_backend(api, db_conn):
    from orbit_platform.windows import enforcement
    assert isinstance(enforcement.new_enforcer(ON, db_conn), EcoQoSEnforcer)
    from orbit_platform.base import EnforcerBackend
    assert isinstance(enforcement.new_enforcer(ON, db_conn), EnforcerBackend)


def test_status_lists_throttled_pids(api, db_conn):
    api.add(500)
    e = _enf(db_conn)
    e.throttle(_target(500))
    st = e.status()
    assert st["throttled"] == {"proc:1": {"name": "slack", "pids": [500]}}
    assert st["capabilities"]["cpu"] == "ecoqos"

