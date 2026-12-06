"""
tests/test_restriction_events.py
────────────────────────────────
Restriction audit trail (task 1.3): every restriction gets one
restriction_events row, opened in the same transaction as its
active_restrictions row and closed exactly once with one release reason —
on every release path (instant release, policy, mode switch / pause,
teardown, crash reconcile, cleanup_database, `orbit override`, unit gone),
in live and in shadow mode. Systemd is always faked.
"""

from __future__ import annotations

import io
import os
import time
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from collector.appid import App
from collector.battery import BatteryReading
from enforcer import Enforcer, Target, cleanup_database
from enforcer.audit import (RELEASE_REASONS, PowerSnapshot, RestrictionLog, cpu_usage_usec,
                            release_reason_for, unit_cgroups)
from storage.db import get_connection

UNIT = "app-zen-1.scope"
CG = f"/user.slice/user-1000.slice/user@1000.service/app.slice/{UNIT}"


def _events(conn, where: str = "1=1") -> list[dict]:
    cur = conn.execute(f"SELECT * FROM restriction_events WHERE {where} ORDER BY id")
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _one_closed(conn, reason: str, shadow: int = 0) -> dict:
    rows = _events(conn)
    assert len(rows) == 1, rows
    r = rows[0]
    assert r["released_at"] is not None and r["release_reason"] == reason, r
    assert r["shadow"] == shadow
    return r


# ── Pure helpers ──────────────────────────────────────────────────────────────

def test_release_reason_mapping_from_decision_reasons():
    assert release_reason_for("foreground app") == "foreground"
    assert release_reason_for("playing audio") == "audio"
    assert release_reason_for("fullscreen") == "fullscreen"
    assert release_reason_for("user override: always-allow") == "manual"
    assert release_reason_for("whitelisted: x is always protected") == "policy"
    assert release_reason_for("model: active_needed  conf=0.80") == "policy"
    assert release_reason_for(None) == "policy"
    assert {"foreground", "audio", "fullscreen", "mode_change", "manual", "crash_cleanup",
            "shutdown", "unit_gone", "policy", "max_duration", "pressure"} == RELEASE_REASONS


def test_unit_cgroups_and_cpu_usage(tmp_path):
    assert unit_cgroups([UNIT], [CG + "/sub", CG]) == [CG]
    assert unit_cgroups(["other.scope"], [CG]) == []
    d = tmp_path / CG.lstrip("/")
    d.mkdir(parents=True)
    (d / "cpu.stat").write_text("usage_usec 1234567\nuser_usec 1000\n")
    assert cpu_usage_usec([CG], root=tmp_path) == 1234567
    assert cpu_usage_usec(["/gone.scope"], root=tmp_path) is None
    assert cpu_usage_usec([], root=tmp_path) is None


def test_close_is_exactly_once_and_rejects_unknown_reasons(db_conn):
    log = RestrictionLog(db_conn, regret_window_s=300)
    eid = log.open(app_name="zen", app_key="k", units=[UNIT], kind="systemd",
                   snap=PowerSnapshot(80.0, 7.5, False), shadow=False, now=1000)
    with pytest.raises(ValueError):
        log.close(eid, "bored")
    assert log.close(eid, "foreground", PowerSnapshot(79.0, 6.0, False), 1.5, now=1100) is True
    assert log.close(eid, "shutdown", now=1200) is False
    r = _one_closed(db_conn, "foreground")
    assert (r["applied_at"], r["released_at"], r["battery_pct_applied"], r["battery_pct_released"],
            r["watts_applied"], r["watts_released"], r["on_ac_applied"],
            r["cpu_seconds_while_restricted"], r["regret"], r["unit"], r["target_kind"]) == \
        (1000, 1100, 80.0, 79.0, 7.5, 6.0, 0, 1.5, 1, UNIT, "systemd")


@pytest.mark.parametrize("reason, held_s, regret", [
    ("foreground", 299, 1), ("foreground", 300, 0), ("foreground", 4000, 0),
    ("audio", 10, 0), ("manual", 10, 0), ("policy", 10, 0),
])
def test_regret_is_foreground_release_within_the_window(db_conn, reason, held_s, regret):
    log = RestrictionLog(db_conn, regret_window_s=300)
    eid = log.open(app_name="a", app_key="k", units=[], kind="cgroup", snap=None, shadow=False, now=1000)
    log.close(eid, reason, now=1000 + held_s)
    assert _events(db_conn)[0]["regret"] == regret


def test_watts_null_when_not_measurable(db_conn):
    log = RestrictionLog(db_conn)
    eid = log.open(app_name="a", app_key="k", units=[], kind="cgroup",
                   snap=PowerSnapshot.from_reading(BatteryReading(55.0, None, None, "Discharging", False)),
                   shadow=False)
    log.close(eid, "policy", PowerSnapshot.from_reading(None))
    r = _events(db_conn)[0]
    assert r["watts_applied"] is None and r["watts_released"] is None
    assert r["battery_pct_applied"] == 55.0 and r["battery_pct_released"] is None


# ── Enforcer ──────────────────────────────────────────────────────────────────

@pytest.fixture
def enf(tmp_path, fake_systemctl):
    db = tmp_path / "e.db"
    conn = get_connection(db)
    e = Enforcer({"enforcer": {"cpu_throttle_weight": 20, "io_throttle_weight": 30},
                  "policy": {"regret_window_minutes": 5}}, conn)
    e.setup()
    yield e, conn, db
    conn.close()


def _target(key="k-zen", units=(UNIT,)):
    return Target(key=key, name="zen", units=list(units), pids=[1], cgroups=[CG])


def test_row_is_written_before_the_system_is_touched(enf, fake_systemctl):
    e, conn, _ = enf
    seen = []
    fake_systemctl.on_set = lambda unit, assigns: seen.append(
        (unit, _events(conn), conn.execute("SELECT COUNT(*) FROM active_restrictions").fetchone()[0]))
    assert e.throttle(_target(), PowerSnapshot(70.0, 9.0, False))
    unit, rows, n_active = seen[0]
    assert unit == UNIT and n_active == 1
    assert len(rows) == 1 and rows[0]["released_at"] is None and rows[0]["battery_pct_applied"] == 70.0
    assert rows[0]["app_key"] == "k-zen" and rows[0]["shadow"] == 0 and rows[0]["on_ac_applied"] == 0


def test_failed_apply_leaves_no_event_row(enf, fake_systemctl):
    e, conn, _ = enf
    fake_systemctl.fail_units.add(UNIT)
    assert e.throttle(_target()) is None
    assert _events(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM active_restrictions").fetchone()[0] == 0


def test_audit_failure_never_blocks_the_restriction(enf):
    e, conn, _ = enf
    with patch.object(e._audit, "open", side_effect=__import__("sqlite3").OperationalError("x")):
        assert e.throttle(_target())
    assert e.release("k-zen", "policy") is True
    assert conn.execute("SELECT COUNT(*) FROM active_restrictions").fetchone()[0] == 0


@pytest.mark.parametrize("reason", ["foreground", "audio", "fullscreen", "manual", "policy", "unit_gone"])
def test_release_closes_the_row_once_with_its_reason(enf, reason):
    e, conn, _ = enf
    e.throttle(_target())
    assert e.release("k-zen", reason, PowerSnapshot(60.0, None, False)) is True
    assert e.release("k-zen", "shutdown") is False            # nothing left to release
    e.teardown()
    r = _one_closed(conn, reason)
    assert r["battery_pct_released"] == 60.0


def test_release_all_and_teardown_reasons(enf):
    e, conn, _ = enf
    e.throttle(_target("a"))
    e.throttle(_target("b", units=("app-b.scope",)))
    assert e.release_all("mode_change") == 2
    e.throttle(_target("c", units=("app-c.scope",)))
    e.teardown()
    reasons = [r["release_reason"] for r in _events(conn)]
    assert reasons == ["mode_change", "mode_change", "shutdown"]


def test_failed_undo_keeps_the_row_open_until_a_retry_succeeds(enf, fake_systemctl):
    e, conn, _ = enf
    e.throttle(_target())
    fake_systemctl.fail_units.add(UNIT)
    with patch("enforcer.systemd_scope.unit_active", return_value=True):
        assert e.release("k-zen", "foreground") is False
    assert _events(conn)[0]["released_at"] is None
    fake_systemctl.fail_units.clear()
    assert e.release("k-zen", "policy") is True
    _one_closed(conn, "policy")


def test_crash_reconcile_closes_open_rows_with_crash_cleanup(tmp_path, fake_systemctl):
    db = tmp_path / "c.db"
    conn = get_connection(db)
    e = Enforcer({"enforcer": {}}, conn)
    e.setup()
    e.throttle(_target())
    e.shadow_throttle(_target("shadow-key", units=("app-s.scope",)))
    conn.close()                                          # crash: no teardown
    conn2 = get_connection(db)
    e2 = Enforcer({"enforcer": {}}, conn2)
    e2.setup()
    assert e2.reconcile() == 1
    rows = _events(conn2)
    assert [(r["release_reason"], r["shadow"]) for r in rows] == [("crash_cleanup", 0), ("crash_cleanup", 1)]
    assert all(r["regret"] == 0 for r in rows)
    assert e2.reconcile() == 0 and len(_events(conn2, "released_at IS NOT NULL")) == 2
    conn2.close()


def test_cleanup_database_closes_rows_with_crash_cleanup(tmp_path, fake_systemctl):
    db = tmp_path / "c.db"
    conn = get_connection(db)
    e = Enforcer({"enforcer": {}}, conn)
    e.setup()
    e.throttle(_target())
    conn.close()
    assert cleanup_database(db) == 1
    conn = get_connection(db)
    _one_closed(conn, "crash_cleanup")
    conn.close()


def test_cpu_seconds_from_the_units_cgroup(enf, tmp_path):
    e, conn, _ = enf
    d = tmp_path / "cg" / CG.lstrip("/")
    d.mkdir(parents=True)
    (d / "cpu.stat").write_text("usage_usec 1000000\n")
    with patch("enforcer.audit.CGROUP_FS", tmp_path / "cg"):
        e.throttle(_target())
        (d / "cpu.stat").write_text("usage_usec 3500000\n")
        e.release("k-zen", "policy")
    assert _events(conn)[0]["cpu_seconds_while_restricted"] == pytest.approx(2.5)


def test_cpu_seconds_null_when_the_cgroup_is_gone(enf, tmp_path):
    e, conn, _ = enf
    with patch("enforcer.audit.CGROUP_FS", tmp_path / "nothing"):
        e.throttle(_target())
        e.release("k-zen", "unit_gone")
    assert _events(conn)[0]["cpu_seconds_while_restricted"] is None


def test_action_log_battery_after_and_reverted_are_filled_on_release(enf):
    e, conn, _ = enf
    now = int(time.time())
    conn.execute("INSERT INTO action_log (timestamp, app_name, action_taken, shadow_mode, "
                 "battery_before, enforcer_cmd) VALUES (?, 'zen', 'throttle', 0, 80.0, 'cmd')", (now,))
    conn.execute("INSERT INTO action_log (timestamp, app_name, action_taken, shadow_mode) "
                 "VALUES (?, 'zen', 'skip', 0)", (now,))
    e.throttle(_target())
    e.release("k-zen", "manual", PowerSnapshot(77.5, None, False))
    rows = conn.execute("SELECT action_taken, battery_after, reverted FROM action_log ORDER BY id").fetchall()
    assert rows == [("throttle", 77.5, 1), ("skip", None, 0)]


def test_shadow_rows_never_touch_the_system(enf, fake_systemctl):
    e, conn, _ = enf
    assert e.shadow_throttle(_target(), PowerSnapshot(90.0, 5.0, True)) is True
    assert e.shadow_throttle(_target()) is True                  # idempotent, one row
    assert not [c for c in fake_systemctl.calls if "set-property" in c]
    assert conn.execute("SELECT COUNT(*) FROM active_restrictions").fetchone()[0] == 0
    assert e.shadow_release("k-zen", "foreground") is True
    assert e.shadow_release("k-zen", "foreground") is False
    r = _one_closed(conn, "foreground", shadow=1)
    assert r["on_ac_applied"] == 1 and r["regret"] == 1


def test_shadow_rows_only_for_apps_live_mode_could_throttle(enf):
    e, conn, _ = enf
    assert e.shadow_throttle(Target(key="p", name="waybar", units=[], pids=[42])) is False
    assert _events(conn) == []


# ── Daemon: every release path writes exactly one closed row ─────────────────

class Harness:
    """OrbitDaemon with a fake process table, battery, desktop and systemctl."""

    def __init__(self, tmp_path: Path, *, shadow: bool = False, votes: int = 1):
        from core.config import ConfigWatcher
        from core.daemon import OrbitDaemon
        cfg = tmp_path / "c.yaml"
        cfg.write_text(f"shadow_mode: {str(shadow).lower()}\nnotifications: false\n"
                       f"policy:\n  throttle_votes: {votes}\n  release_votes: 2\n"
                       f"  regret_window_minutes: 5\n")
        self.db = tmp_path / "o.db"
        self.state: dict = {}
        self.apps = {"k-zen": dict(fg=False, audio=False, fullscreen=False)}
        self.model = MagicMock()
        self.model.predict.return_value = ("background_unused", 0.999)
        self.probe = MagicMock()
        self.probe.env = dict(os.environ)
        self.probe.idle_ms.return_value = 0
        self.probe.capabilities.return_value = {"foreground": "fake", "idle": "fake"}
        self.probe.foreground.side_effect = self._fg
        self._patches = [
            patch.dict(os.environ, {"ORBIT_RUNTIME_DIR": str(tmp_path)}),
            patch("core.daemon.read_state", side_effect=lambda *a, **k: dict(self.state)),
            patch("collector.media.audio_pids", side_effect=lambda *a, **k: {
                100 for k_, a_ in self.apps.items() if a_["audio"]}),
            patch("core.daemon.group_apps", side_effect=self._group),
            patch("collector.battery.read_battery",
                  return_value=BatteryReading(66.0, 30.0, 8.0, "Discharging", False)),
        ]
        self.closed = False
        for p in self._patches:
            p.start()
        self.d = OrbitDaemon(self.db, cli_shadow=shadow, model=self.model, probe=self.probe,
                             config_watcher=ConfigWatcher(cfg, strict=True))
        self.d.setup()

    def _fg(self):
        from collector.desktop import Foreground
        for a in self.apps.values():
            if a["fg"]:
                return Foreground(pid=100, fullscreen=a["fullscreen"])
        return Foreground(pid=999, fullscreen=False)          # some other (unknown) window

    def _group(self, procs, **kw):
        out = {}
        for key, a in self.apps.items():
            out[key] = App(key=key, name="zen", pids=[100], units={UNIT}, cgroups={CG}, cpu_pct=3.0)
        return out

    def cycle(self, n: int = 1):
        for _ in range(n):
            self.d.run_cycle()

    def rows(self):
        return _events(self.d.conn)

    def close(self, teardown: bool = True):
        if self.closed:
            return
        self.closed = True
        try:
            if teardown:
                self.d.teardown()
            else:
                self.d.conn.close()
        finally:
            for p in reversed(self._patches):
                p.stop()


@pytest.fixture
def harness(tmp_path, fake_systemctl):
    hs = []

    def make(**kw):
        h = Harness(tmp_path, **kw)
        hs.append(h)
        return h
    yield make
    for h in hs:
        h.close()


def _throttled(h):
    h.cycle()
    assert h.d.enforcer.throttled_keys() == ["k-zen"]
    rows = h.rows()
    assert len(rows) == 1 and rows[0]["released_at"] is None and rows[0]["shadow"] == 0
    assert rows[0]["battery_pct_applied"] == 66.0 and rows[0]["watts_applied"] == 8.0


def test_daemon_release_for_foreground_with_regret(harness):
    h = harness()
    _throttled(h)
    h.apps["k-zen"]["fg"] = True
    h.cycle()
    r = _one_closed(h.d.conn, "foreground")
    assert r["regret"] == 1
    tl = h.d.conn.execute("SELECT battery_after, reverted FROM action_log WHERE action_taken='throttle' "
                          "AND enforcer_cmd IS NOT NULL").fetchall()
    assert tl == [(66.0, 0)]


def test_daemon_release_for_audio(harness):
    h = harness()
    _throttled(h)
    h.apps["k-zen"]["audio"] = True
    h.cycle()
    _one_closed(h.d.conn, "audio")


def test_daemon_release_by_policy_after_release_votes(harness):
    h = harness()
    _throttled(h)
    h.model.predict.return_value = ("active_needed", 0.9)
    h.cycle()
    assert _events(h.d.conn)[0]["released_at"] is None          # 1 of 2 allow votes
    h.cycle()
    _one_closed(h.d.conn, "policy")


def test_daemon_release_by_orbit_override(harness):
    from cli.commands import cmd_override
    h = harness()
    _throttled(h)
    with redirect_stdout(io.StringIO()):
        cmd_override(h.db, "zen", "always-allow")
    h.d.corrector.invalidate()
    h.cycle()
    _one_closed(h.d.conn, "manual")
    assert h.d.conn.execute("SELECT reverted FROM action_log WHERE enforcer_cmd IS NOT NULL").fetchone() == (1,)


@pytest.mark.parametrize("state", [{"shadow_mode": True}, {"paused": True}], ids=["shadow", "pause"])
def test_daemon_release_on_mode_switch_and_pause(harness, state):
    h = harness()
    _throttled(h)
    h.state = state
    h.cycle()
    assert h.d.enforcer.throttled_keys() == []
    rows = h.rows()
    assert rows[0]["release_reason"] == "mode_change" and rows[0]["shadow"] == 0


def test_daemon_release_when_the_app_disappears(harness):
    h = harness()
    _throttled(h)
    h.apps.clear()
    h.cycle()
    _one_closed(h.d.conn, "unit_gone")


def test_daemon_release_on_shutdown(harness):
    h = harness()
    _throttled(h)
    h.close()
    conn = get_connection(h.db)
    _one_closed(conn, "shutdown")
    conn.close()


def test_daemon_crash_is_closed_by_the_next_start(harness, tmp_path):
    h = harness()
    _throttled(h)
    h.close(teardown=False)                               # SIGKILL: nothing released
    h2 = harness()                                        # next start → reconcile
    rows = h2.rows()
    assert rows[0]["release_reason"] == "crash_cleanup"
    assert sum(1 for r in rows if r["released_at"] is None) <= 1   # only h2's own new restriction


def test_daemon_shadow_mode_records_would_be_restrictions(harness, fake_systemctl):
    h = harness(shadow=True)
    h.cycle(3)
    rows = h.rows()
    assert len(rows) == 1 and rows[0]["shadow"] == 1 and rows[0]["released_at"] is None
    assert not [c for c in fake_systemctl.calls if "set-property" in c]
    h.apps["k-zen"]["fg"] = True
    h.cycle()
    r = _one_closed(h.d.conn, "foreground", shadow=1)
    assert r["regret"] == 1


def test_daemon_shadow_rows_closed_on_switch_to_live_and_shutdown(harness):
    h = harness(shadow=True)
    h.cycle()
    h.state = {"shadow_mode": False}
    h.cycle()          # switch → shadow row closed (mode_change); live may throttle now
    rows = h.rows()
    assert rows[0]["shadow"] == 1 and rows[0]["release_reason"] == "mode_change"
    h.close()
    conn = get_connection(h.db)
    assert all(r["released_at"] is not None for r in _events(conn))
    conn.close()


def test_history_cli_lists_rows_with_observational_label(harness):
    from cli.commands import cmd_history, history_rows
    h = harness()
    _throttled(h)
    h.apps["k-zen"]["fg"] = True
    h.cycle()
    rows = history_rows(h.d.conn, "ZEN", limit=5)
    assert len(rows) == 1 and rows[0]["reason"] == "foreground · regret"
    assert rows[0]["battery"] == "+0.0%" and rows[0]["kind"] == "live"
    buf = io.StringIO()
    with redirect_stdout(buf):
        cmd_history(h.db, None, 10)
    out = buf.getvalue()
    assert "zen" in out and "foreground" in out and "OBSERVATIONAL, not causal" in out
    buf = io.StringIO()
    with redirect_stdout(buf):
        cmd_history(h.db, "nothing-like-this", 10)
    assert "No restrictions recorded yet for 'nothing-like-this'" in buf.getvalue()


def test_history_rows_open_and_delta_formatting(db_conn):
    from cli.commands import history_rows
    log = RestrictionLog(db_conn)
    log.open(app_name="a", app_key="k", units=[], kind="cgroup", snap=PowerSnapshot(50.0), shadow=True,
             now=1000)
    eid = log.open(app_name="b", app_key="k2", units=[], kind="cgroup", snap=PowerSnapshot(50.0),
                   shadow=False, now=900)
    log.close(eid, "policy", PowerSnapshot(48.5), now=900 + 3725)
    rows = history_rows(db_conn, now=1090)
    assert rows[0]["duration"] == "1m30s (open)" and rows[0]["reason"] == "— still restricted"
    assert rows[0]["kind"] == "shadow"
    assert rows[1]["duration"] == "1h02m" and rows[1]["battery"] == "-1.5%"
