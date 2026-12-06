"""
tests/test_g2_signals.py
────────────────────────
Group G2 "Signals (observe only)":

  * migration 003 (focus_events + context_samples) from a v2 DB: rows kept, backup taken
  * FocusTracker: A→B, A→idle→A, unknown foreground, lock screen, crash
    recovery at the last heartbeat, flapping, fullscreen, zero-length rows
  * the daemon: focus rows from a scripted window-switch sequence, lock screen
    from the process table, crash recovery on the next start, one write per
    transition (none per cycle), failures never break the cycle
  * Context: PSI present / absent, battery absent, network up / down (fake sysfs)
  * context_samples: at most one row per minute
  * retention (aggregator) and `orbit purge`; `orbit context` / status line
  * config keys and their ranges
  * observation never changes a decision (same votes with the observation
    code switched off)
"""

from __future__ import annotations

import io
import os
import sqlite3
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from collector.appid import App, ProcInfo
from collector.battery import BatteryReading
from context import (Context, ContextLog, FocusTarget, FocusTracker, build_context,
                     cgroup_pressure, hour_of_week, net_online, read_psi, session_locked,
                     unit_cgroup_path)
from storage import aggregator
from storage import migrations as M
from storage.db import get_connection, schema_version, transaction

T0 = 1_800_000_000          # a fixed "now" for pure tests


def _focus(conn) -> list[dict]:
    cur = conn.execute("SELECT * FROM focus_events ORDER BY id")
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


# ── Migration 003 ─────────────────────────────────────────────────────────────

def test_migration_003_is_focus_and_context():
    migs = M.discover()
    assert migs[2].label == "003_focus_context" and migs[2].sql
    assert M.latest_version() >= 3


def test_v2_db_with_rows_migrates_to_latest_without_loss_and_with_backup(tmp_path):
    db = tmp_path / "v2.db"
    c = sqlite3.connect(db, isolation_level=None)
    M.migrate(c, migrations=M.discover()[:2])             # build a real v2 DB
    assert schema_version(c) == 2
    for i in range(40):
        c.execute("INSERT INTO events (timestamp, app_name, event_type, cpu_pct) "
                  "VALUES (?, ?, 'idle', 1.0)", (T0 + i, f"app{i % 5}"))
        c.execute("INSERT INTO action_log (timestamp, app_name, action_taken) VALUES (?, 'a', 'skip')",
                  (T0 + i,))
    c.execute("INSERT INTO restriction_events (app_name, target_kind, applied_at) "
              "VALUES ('zen', 'systemd', ?)", (T0,))
    tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                      "AND name NOT LIKE 'sqlite_%'")]
    before = {t: c.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}
    c.close()

    conn = get_connection(db)
    try:
        assert schema_version(conn) == M.latest_version()
        assert {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables} == before
        assert conn.execute("SELECT COUNT(*) FROM focus_events").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM context_samples").fetchone()[0] == 0
        idx = {r[1] for r in conn.execute("PRAGMA index_list(focus_events)")}
        assert {"idx_focus_app", "idx_focus_started"} <= idx
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
    bak = tmp_path / "v2.db.bak-v2"
    assert bak.exists()
    b = sqlite3.connect(bak)
    assert b.execute("PRAGMA user_version").fetchone()[0] == 2
    assert b.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 40
    b.close()


# ── FocusTracker (pure) ───────────────────────────────────────────────────────

A = FocusTarget("zen", "app-zen.scope", 100, False, "hyprland")
B = FocusTarget("kitty", "app-kitty.scope", 200, False, "hyprland")


@pytest.fixture
def ft(db_conn):
    return FocusTracker(db_conn, idle_gap_s=120)


def test_focus_a_to_b_closes_a_and_opens_b(ft, db_conn):
    assert ft.observe(T0, A, idle_s=1) is not None
    assert ft.observe(T0 + 7, A, idle_s=1) is None            # same app: no write
    assert ft.observe(T0 + 14, B, idle_s=0) is not None
    rows = _focus(db_conn)
    assert [(r["app_name"], r["started_at"], r["ended_at"]) for r in rows] == [
        ("zen", T0, T0 + 14), ("kitty", T0 + 14, None)]
    assert rows[0]["app_key"] == "app-zen.scope" and rows[0]["pid"] == 100
    assert rows[0]["source"] == "hyprland" and rows[0]["fullscreen"] == 0
    assert ft.writes == 2


def test_focus_idle_closes_at_last_input_and_reopens_on_activity(ft, db_conn):
    ft.observe(T0, A, idle_s=0)
    ft.observe(T0 + 60, A, idle_s=50)                          # below the gap: still focused
    ft.observe(T0 + 300, A, idle_s=200)                        # away since T0+100
    assert ft.observe(T0 + 345, A, idle_s=245) is None         # still away: nothing written
    ft.observe(T0 + 400, A, idle_s=2)                          # back
    rows = _focus(db_conn)
    assert [(r["started_at"], r["ended_at"]) for r in rows] == [(T0, T0 + 100), (T0 + 400, None)]
    # focus time (100 s) is not wall time (400 s)


def test_focus_unknown_foreground_closes_and_opens_nothing(ft, db_conn):
    ft.observe(T0, A)
    ft.observe(T0 + 7, None)
    ft.observe(T0 + 14, None)
    rows = _focus(db_conn)
    assert len(rows) == 1 and rows[0]["ended_at"] == T0 + 7
    ft.observe(T0 + 21, A)
    assert len(_focus(db_conn)) == 2


def test_focus_lock_screen_counts_as_not_focused(ft, db_conn):
    ft.observe(T0, A, idle_s=0)
    ft.observe(T0 + 30, A, idle_s=5, locked=True)              # locked 5 s after the last input
    ft.observe(T0 + 60, A, idle_s=35, locked=True)
    rows = _focus(db_conn)
    assert len(rows) == 1 and rows[0]["ended_at"] == T0 + 25
    ft.observe(T0 + 90, A, idle_s=0, locked=False)             # unlocked
    assert len(_focus(db_conn)) == 2 and _focus(db_conn)[1]["started_at"] == T0 + 90


def test_focus_fullscreen_change_is_a_new_stint(ft, db_conn):
    ft.observe(T0, A)
    ft.observe(T0 + 7, FocusTarget("zen", "app-zen.scope", 100, True, "hyprland"))
    rows = _focus(db_conn)
    assert [r["fullscreen"] for r in rows] == [0, 1]


def test_focus_pid_change_within_the_same_app_is_not_a_transition(ft, db_conn):
    ft.observe(T0, A)
    assert ft.observe(T0 + 7, FocusTarget("zen", "app-zen.scope", 101, False, "hyprland")) is None
    assert len(_focus(db_conn)) == 1


def test_focus_flapping_every_cycle_gives_one_row_per_cycle_never_shorter(ft, db_conn):
    for i in range(20):
        ft.observe(T0 + 7 * i, A if i % 2 == 0 else B)
    ft.close(T0 + 7 * 20)
    rows = _focus(db_conn)
    assert len(rows) == 20
    assert all(r["ended_at"] - r["started_at"] == 7 for r in rows)


def test_focus_zero_second_rows_are_dropped(ft, db_conn):
    ft.observe(T0, A)
    ft.observe(T0, B)                                          # same second: A was never really seen
    ft.observe(T0, A)
    ft.observe(T0 + 7, B)
    rows = _focus(db_conn)
    assert [(r["app_name"], r["started_at"], r["ended_at"]) for r in rows] == [
        ("zen", T0, T0 + 7), ("kitty", T0 + 7, None)]


def test_focus_idle_gap_longer_than_the_stint_drops_the_row(ft, db_conn):
    ft.observe(T0, A, idle_s=100)                              # opened while already near-idle
    ft.observe(T0 + 45, A, idle_s=145)                         # left before the row began
    assert _focus(db_conn) == []


def test_focus_crash_recovery_closes_at_the_last_heartbeat_not_now(db_conn):
    FocusTracker(db_conn).observe(T0, A)
    db_conn.execute("INSERT INTO focus_events (app_name, started_at) VALUES ('old', ?)", (T0 + 50,))
    n = FocusTracker(db_conn).recover(last_heartbeat=T0 + 30, now=T0 + 5000)
    rows = _focus(db_conn)
    assert n == 2
    # never before its start, never after the heartbeat
    # the 'old' row would end before it began → 0 s → dropped (review fix)
    assert [(r["started_at"], r["ended_at"]) for r in rows] == [(T0, T0 + 30)]
    assert FocusTracker(db_conn).recover(None, T0 + 6000) == 0


def test_focus_crash_recovery_without_heartbeat_closes_at_start(db_conn):
    db_conn.execute("INSERT INTO focus_events (app_name, started_at) VALUES ('x', ?)", (T0,))
    FocusTracker(db_conn).recover(None, T0 + 999)
    assert _focus(db_conn) == []        # nothing observed → 0 s row dropped (review fix)


# ── Context ───────────────────────────────────────────────────────────────────

PSI_CPU = "some avg10=1.50 avg60=2.25 avg300=0.10 total=123\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
PSI_MEM = "some avg10=0.30 avg60=0.40 avg300=0.10 total=5\nfull avg10=0.20 avg60=0.10 avg300=0.00 total=1\n"
PSI_IO = "some avg10=9.10 avg60=8.30 avg300=1.00 total=99\nfull avg10=4.00 avg60=3.00 avg300=0.50 total=9\n"


def _psi_tree(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "cpu.pressure").write_text(PSI_CPU)
    (root / "memory.pressure").write_text(PSI_MEM)
    (root / "io.pressure").write_text(PSI_IO)
    return root


def _net_tree(root: Path, ifaces: dict[str, str], bridges=()) -> Path:
    for name, state in ifaces.items():
        (root / name).mkdir(parents=True)
        (root / name / "operstate").write_text(state + "\n")
        if name in bridges:
            (root / name / "bridge").mkdir()
    return root


def test_read_psi_present(tmp_path):
    p = read_psi(_psi_tree(tmp_path / "cg"))
    assert p == {"psi_cpu_some_avg10": 1.5, "psi_cpu_some_avg60": 2.25,
                 "psi_mem_some_avg10": 0.3, "psi_mem_some_avg60": 0.4, "psi_mem_full_avg10": 0.2,
                 "psi_io_some_avg10": 9.1, "psi_io_some_avg60": 8.3}


def test_read_psi_absent_is_all_none(tmp_path):
    (tmp_path / "empty").mkdir()
    assert set(read_psi(tmp_path / "empty").values()) == {None}
    assert set(cgroup_pressure(tmp_path / "gone").values()) == {None}


def test_net_online_up_down_and_virtual_links_ignored(tmp_path):
    assert net_online(_net_tree(tmp_path / "a", {"lo": "unknown", "wlo1": "up"})) is True
    assert net_online(_net_tree(tmp_path / "b", {"lo": "unknown", "wlo1": "down",
                                                 "enp3s0": "dormant"})) is False
    # only loopback / bridges / veth / docker up → offline
    assert net_online(_net_tree(tmp_path / "c", {"lo": "up", "virbr0": "up", "br0": "up",
                                                 "veth12": "up", "docker0": "up"},
                                bridges={"br0"})) is False
    assert net_online(tmp_path / "missing") is None


def test_hour_of_week_monday_midnight_is_0_sunday_late_is_167():
    mon = datetime(2026, 12, 7, 0, 30).timestamp()             # a Monday
    assert hour_of_week(mon) == 0
    assert hour_of_week(datetime(2026, 12, 13, 23, 59).timestamp()) == 167
    assert hour_of_week(datetime(2026, 12, 9, 14, 0).timestamp()) == 2 * 24 + 14


def test_session_locked_from_process_names():
    assert session_locked(["zen", "hyprlock"]) is True
    assert session_locked(["swaylock"]) and session_locked(["kscreenlocker_greet"])
    assert session_locked(["zen", "hypridle", "kitty"]) is False


def test_build_context_with_everything(tmp_path):
    bat = BatteryReading(55.5, 30.0, 7.25, "Discharging", False)
    ctx = build_context(now=T0, battery=bat, idle_ms=12_345, fg_app="zen", fullscreen=True,
                        audio_count=2, psi_root=_psi_tree(tmp_path / "cg"),
                        net_root=_net_tree(tmp_path / "net", {"wlo1": "up"}))
    assert ctx.on_ac is False and ctx.battery_pct == 55.5 and ctx.power_w == 7.25
    assert ctx.idle_s == 12.3 and ctx.fg_app == "zen" and ctx.fullscreen is True
    assert ctx.audio_pids == 2 and ctx.net_online is True and ctx.session_locked is False
    assert ctx.psi_io_some_avg60 == 8.3 and ctx.hour_of_week == hour_of_week(T0)
    with pytest.raises(Exception):
        ctx.battery_pct = 1                                     # frozen
    row = ctx.as_row()
    assert row["on_ac"] == 0 and row["fullscreen"] == 1 and row["net_online"] == 1


def test_build_context_without_battery_psi_idle_or_network(tmp_path):
    (tmp_path / "cg").mkdir()
    bat = BatteryReading(None, None, None, None, None)          # desktop, no adapter info
    ctx = build_context(now=T0, battery=bat, idle_ms=None, psi_root=tmp_path / "cg",
                        net_root=tmp_path / "nonet")
    assert ctx.battery_pct is None and ctx.on_ac is None and ctx.power_w is None
    assert ctx.idle_s is None and ctx.fg_app is None and ctx.net_online is None
    assert ctx.psi_cpu_some_avg10 is None and ctx.psi_mem_full_avg10 is None
    assert build_context(now=T0, battery=None, psi_root=tmp_path / "cg").battery_pct is None


def test_build_context_locked_hides_the_focused_app(tmp_path):
    ctx = build_context(now=T0, fg_app="zen", fullscreen=True, locked=True,
                        psi_root=tmp_path, net_root=tmp_path)
    assert ctx.session_locked and ctx.fg_app is None and ctx.fullscreen is False


def test_unit_cgroup_path_and_pressure(tmp_path):
    base = tmp_path / "user.slice" / "user-1000.slice" / "user@1000.service"
    unit_dir = _psi_tree(base / "app.slice" / "app-zen-1.scope")
    assert unit_cgroup_path("app-zen-1.scope", uid=1000, root=tmp_path) == unit_dir
    assert unit_cgroup_path("app-none.scope", uid=1000, root=tmp_path) is None
    assert unit_cgroup_path("../etc", uid=1000, root=tmp_path) is None
    assert cgroup_pressure(unit_dir)["psi_cpu_some_avg10"] == 1.5


# ── context_samples: at most one per minute ──────────────────────────────────

def test_context_log_writes_at_most_once_per_minute(db_conn):
    log = ContextLog(db_conn)
    written = [log.maybe_write(Context(ts=T0 + 7 * i)) for i in range(60)]   # 7 minutes of cycles
    ts = [r[0] for r in db_conn.execute("SELECT ts FROM context_samples ORDER BY ts")]
    assert sum(written) == len(ts) == 7
    assert all(b - a >= 60 for a, b in zip(ts, ts[1:]))
    # a restart within the minute does not add a row
    assert ContextLog(db_conn).maybe_write(Context(ts=ts[-1] + 10)) is False


def test_context_log_row_round_trip(db_conn):
    ContextLog(db_conn).maybe_write(Context(ts=T0, on_ac=True, battery_pct=80.0, idle_s=3.0,
                                            fg_app="zen", session_locked=False,
                                            psi_cpu_some_avg10=1.0, net_online=True))
    r = db_conn.execute("SELECT on_ac, battery_pct, idle_s, fg_app, session_locked, "
                        "psi_cpu_some_avg10, psi_io_some_avg10, net_online FROM context_samples").fetchone()
    assert r == (1, 80.0, 3.0, "zen", 0, 1.0, None, 1)


# ── Retention / purge ─────────────────────────────────────────────────────────

def _seed_obs(conn, now):
    day = 86400
    conn.execute("INSERT INTO focus_events (app_name, started_at, ended_at) VALUES ('old', ?, ?)",
                 (now - 200 * day, now - 199 * day))
    conn.execute("INSERT INTO focus_events (app_name, started_at, ended_at) VALUES ('mid', ?, ?)",
                 (now - 20 * day, now - 20 * day + 60))
    conn.execute("INSERT INTO focus_events (app_name, started_at) VALUES ('open', ?)",
                 (now - 400 * day,))                            # open rows are never pruned
    for d in (40, 10, 0):
        conn.execute("INSERT INTO context_samples (ts) VALUES (?)", (now - d * day,))


def test_aggregator_prunes_focus_and_context_by_their_own_retention(db_conn):
    import time
    now = int(time.time())
    _seed_obs(db_conn, now)
    r = aggregator.run(db_conn, retention_hours=48, focus_retention_days=180, context_retention_days=30)
    assert r["focus_pruned"] == 1 and r["context_pruned"] == 1
    assert {x["app_name"] for x in _focus(db_conn)} == {"mid", "open"}
    r = aggregator.run(db_conn, retention_hours=48, focus_retention_days=7, context_retention_days=5)
    assert {x["app_name"] for x in _focus(db_conn)} == {"open"} and r["context_pruned"] == 1


def test_focus_is_kept_at_least_as_long_as_raw_events(db_conn):
    import time
    now = int(time.time())
    _seed_obs(db_conn, now)
    # focus retention 7 days but raw events are kept 504 h (21 days): 'mid' (20 days) stays
    aggregator.run(db_conn, retention_hours=504, focus_retention_days=7)
    assert {x["app_name"] for x in _focus(db_conn)} == {"mid", "open"}


def test_purge_deletes_focus_and_context_history(tmp_path):
    import time
    from cli.commands import cmd_purge
    db = tmp_path / "p.db"
    conn = get_connection(db)
    now = int(time.time())
    _seed_obs(conn, now)
    conn.close()
    out = io.StringIO()
    with redirect_stdout(out):
        cmd_purge(db, 15, True)
    conn = get_connection(db)
    assert {x["app_name"] for x in _focus(conn)} == {"open"}
    assert conn.execute("SELECT COUNT(*) FROM context_samples").fetchone()[0] == 2
    conn.close()
    assert "2 focus records, 1 context samples" in out.getvalue()
    with redirect_stdout(io.StringIO()):
        cmd_purge(db, None, True)
    conn = get_connection(db)
    assert {x["app_name"] for x in _focus(conn)} == {"open"}
    assert conn.execute("SELECT COUNT(*) FROM context_samples").fetchone()[0] == 0
    conn.close()


# ── Config ────────────────────────────────────────────────────────────────────

def _load(tmp_path, text):
    from core.config import load_config
    p = tmp_path / "c.yaml"
    p.write_text(text)
    return load_config(p)


def test_config_defaults_for_new_keys(tmp_path):
    cfg, problems = _load(tmp_path, "")
    assert cfg["learning"]["idle_gap_seconds"] == 120
    assert cfg["storage"]["focus_retention_days"] == 180
    assert cfg["storage"]["context_retention_days"] == 30
    assert not [p for p in problems if p.level == "error"]


@pytest.mark.parametrize("text, path", [
    ("learning:\n  idle_gap_seconds: 5\n", "learning.idle_gap_seconds"),
    ("learning:\n  idle_gap_seconds: 100000\n", "learning.idle_gap_seconds"),
    ("learning:\n  idle_gap_seconds: soon\n", "learning.idle_gap_seconds"),
    ("storage:\n  focus_retention_days: 0\n", "storage.focus_retention_days"),
    ("storage:\n  context_retention_days: 4000\n", "storage.context_retention_days"),
])
def test_config_new_keys_out_of_range_are_errors(tmp_path, text, path):
    from core.config import ConfigError, ConfigWatcher
    cfg, problems = _load(tmp_path, text)
    assert [p.path for p in problems if p.level == "error"] == [path]
    with pytest.raises(ConfigError, match=path.replace(".", r"\.")):
        ConfigWatcher(tmp_path / "c.yaml", strict=True)


def test_config_focus_shorter_than_raw_is_only_a_warning(tmp_path):
    cfg, problems = _load(tmp_path, "storage:\n  raw_retention_hours: 504\n  focus_retention_days: 7\n")
    assert [p.level for p in problems if p.path == "storage.focus_retention_days"] == ["warning"]


def test_shipped_config_and_users_config_shape_are_valid():
    from core.config import load_config
    root = Path(__file__).resolve().parent.parent
    cfg, problems = load_config(root / "config.yaml")
    assert not problems, problems
    assert cfg["learning"]["idle_gap_seconds"] == 120
    assert cfg["storage"]["raw_retention_hours"] == 504


# ── The daemon ────────────────────────────────────────────────────────────────

class Clock:
    def __init__(self, t: float = T0):
        self.t = float(t)

    def __call__(self):
        return self.t


class FocusHarness:
    """OrbitDaemon with scripted foreground / idle / process table / clock."""

    def __init__(self, tmp_path: Path, db: Path | None = None, shadow: bool = True,
                 start: float = T0):
        from core.config import ConfigWatcher
        from core.daemon import OrbitDaemon
        cfg = tmp_path / "c.yaml"
        cfg.write_text(f"shadow_mode: {str(shadow).lower()}\nnotifications: false\n"
                       "learning:\n  idle_gap_seconds: 120\n")
        self.db = db or tmp_path / "o.db"
        self.clock = Clock(start)
        self.fg: str | None = "zen"          # app name focused, None = detection failed
        self.fullscreen = False
        self.idle_ms: int | None = 0
        self.locked = False
        self.apps = {
            "k-zen": App(key="k-zen", name="zen", pids=[100], units={"app-zen.scope"}, cpu_pct=3.0),
            "k-kitty": App(key="k-kitty", name="kitty", pids=[200], units={"app-kitty.scope"},
                           cpu_pct=1.0),
        }
        self.model = MagicMock()
        self.model.predict.return_value = ("background_unused", 0.999)
        self.probe = MagicMock()
        self.probe.env = dict(os.environ)
        self.probe.idle_ms.side_effect = lambda: self.idle_ms
        self.probe.capabilities.return_value = {"foreground": "fake", "idle": "fake"}
        self.probe.foreground.side_effect = self._fg
        self._patches = [
            patch.dict(os.environ, {"ORBIT_RUNTIME_DIR": str(tmp_path)}),
            patch("core.daemon.read_state", return_value={}),
            patch("collector.media.audio_pids", return_value=set()),
            patch("core.daemon.group_apps", side_effect=self._group),
            patch("collector.battery.read_battery",
                  return_value=BatteryReading(66.0, 30.0, 8.0, "Discharging", False)),
            patch("core.daemon.OrbitDaemon._snapshot", side_effect=self._procs, autospec=True),
            patch("time.time", side_effect=self.clock),
        ]
        for p in self._patches:
            p.start()
        self.d = OrbitDaemon(self.db, cli_shadow=shadow, model=self.model, probe=self.probe,
                             config_watcher=ConfigWatcher(cfg, strict=True))
        self.d.setup()

    def _fg(self):
        from collector.desktop import Foreground
        if self.fg is None:
            return None
        if self.fg == "other":
            return Foreground(pid=4242, fullscreen=False, app_class="Steam", provider="fake")
        return Foreground(pid=self.apps["k-" + self.fg].pids[0], fullscreen=self.fullscreen,
                          provider="fake")

    def _procs(self, _self):
        names = ["zen", "kitty", "hyprlock"] if self.locked else ["zen", "kitty"]
        return [ProcInfo(pid=i + 1, ppid=1, name=n, uid=1000, cpu_pct=0.0) for i, n in enumerate(names)]

    def _group(self, procs, **kw):
        for a in self.apps.values():
            a.foreground = a.fullscreen = a.audio = False
        return dict(self.apps)

    def cycle(self, n: int = 1, step: float = 7.0):
        for _ in range(n):
            self.clock.t += step
            self.d.run_cycle()

    def rows(self):
        return _focus(self.d.conn)

    def close(self, teardown: bool = True):
        try:
            if teardown:
                self.d.teardown()
            else:
                self.d.conn.close()
        finally:
            for p in reversed(self._patches):
                p.stop()


@pytest.fixture
def fh(tmp_path, fake_systemctl):
    hs = []

    def make(**kw):
        h = FocusHarness(tmp_path, **kw)
        hs.append(h)
        return h
    yield make
    for h in hs:
        try:
            h.close()
        except Exception:
            pass


def test_daemon_scripted_window_switches_produce_matching_focus_rows(fh):
    h = fh()
    script = ["zen"] * 3 + ["kitty"] * 2 + ["zen"] + [None] * 2 + ["kitty"] * 4 + ["other"] * 2
    for key in script:
        h.fg = key
        h.cycle()
    writes = h.d.focus.writes
    h.close()
    conn = get_connection(h.db)
    got = _focus(conn)
    conn.close()
    rows = [(r["app_name"], r["ended_at"] - r["started_at"]) for r in got]
    assert rows == [("zen", 21), ("kitty", 14), ("zen", 7), ("kitty", 28), ("Steam", 7)]  # Steam: closed by teardown
    assert all(r["ended_at"] is not None for r in got)               # teardown closed the last
    assert got[-1]["app_key"] == "pid:4242" and got[0]["source"] == "fake"
    assert writes == 6                             # one per transition (zen kitty zen - kitty Steam)


def test_daemon_idle_and_lock_screen_end_the_stint(fh):
    h = fh()
    h.cycle(30)                                    # zen focused from T0+7 to T0+210
    h.idle_ms = 200_000
    h.cycle()                                      # T0+217: away (idle ≥ 120 s) since T0+17
    h.idle_ms = 0
    h.cycle()                                      # T0+224: back
    h.locked = True
    h.cycle(3)                                     # T0+231..245: hyprlock running
    h.locked = False
    h.cycle()                                      # T0+252: unlocked
    rows = [(r["started_at"] - T0, None if r["ended_at"] is None else r["ended_at"] - T0)
            for r in h.rows()]
    assert rows == [(7, 17), (224, 231), (252, None)]                 # focus time ≠ wall time
    locked = [r[0] for r in h.d.conn.execute("SELECT session_locked FROM context_samples")]
    assert locked and h.d.context.session_locked is False


def test_daemon_crash_recovery_closes_open_row_at_last_heartbeat(fh, tmp_path):
    h = fh()
    h.cycle(5)
    hb = h.d.conn.execute("SELECT last_cycle_ts FROM daemon_health").fetchone()[0]
    assert h.rows()[0]["ended_at"] is None
    h.close(teardown=False)                        # kill -9: nothing closed
    h2 = fh(db=h.db, start=h.clock.t + 3600)       # restarted an hour later
    rows = _focus(h2.d.conn)
    assert rows[0]["ended_at"] == hb != int(h2.clock.t)


def test_daemon_writes_nothing_on_cycles_without_a_transition(fh):
    h = fh()
    h.cycle()
    statements: list[str] = []
    h.d.conn.set_trace_callback(statements.append)
    h.cycle(5, step=5)                              # 25 s: no transition, no context sample due
    h.d.conn.set_trace_callback(None)
    assert not [s for s in statements if "focus_events" in s or "context_samples" in s]


def test_daemon_context_sampled_at_most_once_per_minute(fh):
    h = fh()
    h.cycle(60)                                    # 60 × 7 s = 7 minutes
    ts = [r[0] for r in h.d.conn.execute("SELECT ts FROM context_samples ORDER BY ts")]
    assert 6 <= len(ts) <= 8 and all(b - a >= 60 for a, b in zip(ts, ts[1:]))
    assert isinstance(h.d.context, Context) and h.d.context.fg_app == "zen"


def test_daemon_observation_failure_never_breaks_the_cycle(fh):
    h = fh()
    h.cycle()
    with patch.object(h.d.context_log, "maybe_write", side_effect=sqlite3.OperationalError("boom")), \
            patch("core.daemon.build_context", side_effect=RuntimeError("x")):
        h.cycle(2)
    with patch.object(h.d.context_log, "maybe_write", side_effect=sqlite3.OperationalError("boom")):
        h.fg = "kitty"
        h.cycle()                                  # focus write rolled back with the savepoint
    assert h.d.errors == 0
    n_events = h.d.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    assert n_events == 4 * 2                       # every cycle's events were still written
    h.cycle()                                      # recovers: a fresh kitty row is opened
    assert h.rows()[-1]["app_name"] == "kitty" and h.rows()[-1]["ended_at"] is None


def test_daemon_decisions_identical_with_observation_switched_off(tmp_path, fake_systemctl):
    """The observation code is a pure side channel: same votes / actions / states without it."""
    import random

    def run(sub: str, observe: bool):
        (tmp_path / sub).mkdir()
        h = FocusHarness(tmp_path / sub)
        rnd = random.Random(7)
        h.model.predict.side_effect = lambda *a, **k: (
            rnd.choice(["background_unused", "idle_likely", "active_needed"]),
            rnd.choice([0.5, 0.95, 0.999]))
        trace = []
        orig = h.d.engine.decide
        h.d.engine.decide = lambda ev, **kw: trace.append(
            (ev["app_name"], (d := orig(ev, **kw)).action, d.vote, d.label, d.reason)) or d
        if not observe:
            h.d._observe = lambda *a, **k: (None, None, False)
        script = random.Random(3)
        for _ in range(120):
            h.fg = script.choice(["zen", "kitty", None, "other"])
            h.idle_ms = script.choice([0, 5_000, 200_000, None])
            h.locked = script.random() < 0.1
            h.cycle()
            trace.append(("state", tuple(sorted(h.d.shadow_sm.throttled()))))
        h.close()
        return trace

    on, off = run("on", True), run("off", False)
    assert len(on) > 200 and on == off


# ── CLI ───────────────────────────────────────────────────────────────────────

def test_cli_context_prints_context_and_pressure_of_restricted_units(tmp_path):
    from cli.commands import cmd_context
    db = tmp_path / "c.db"
    conn = get_connection(db)
    with transaction(conn):
        conn.execute("INSERT INTO restriction_events (app_name, unit, target_kind, applied_at, shadow) "
                     "VALUES ('zen', 'app-zen-1.scope', 'systemd', ?, 1)", (T0,))
        conn.execute("INSERT INTO restriction_events (app_name, unit, target_kind, applied_at, "
                     "released_at) VALUES ('old', 'app-old.scope', 'systemd', ?, ?)", (T0, T0 + 5))
        conn.execute("INSERT INTO active_restrictions (target, kind, app_name, applied_ts) "
                     "VALUES ('unit:app-gone.scope', 'systemd', 'gone', ?)", (T0,))
    ContextLog(conn).maybe_write(Context(ts=T0, idle_s=42.0, fg_app="kitty"))
    conn.close()
    unit_dir = _psi_tree(tmp_path / "cg" / "app-zen-1.scope")
    probe = MagicMock()
    probe.foreground.return_value = None
    probe.idle_ms.return_value = 3000
    probe.capabilities.return_value = {"foreground": None, "idle": "mutter"}
    probe.env = {}
    out = io.StringIO()
    with patch("context.signals.unit_cgroup_path",
               side_effect=lambda u, *a, **k: unit_dir if u == "app-zen-1.scope" else None), \
            patch("collector.media.audio_pids", return_value={1, 2}), redirect_stdout(out):
        cmd_context(db, probe=probe)
    text = out.getvalue()
    assert "idle:  3s" in text and "audio streams:  2" in text
    assert "zen [shadow]" in text and "cpu 1.5%/2.2%" in text and "io 9.1%/8.3%" in text
    assert "gone [live]" in text and "cgroup not found" in text
    assert "old" not in text.split("Restricted units")[1]
    assert "kitty" in text and "1 samples kept" in text


def test_cli_context_without_db(tmp_path):
    from cli.commands import cmd_context
    probe = MagicMock()
    probe.foreground.return_value = None
    probe.idle_ms.return_value = None
    probe.capabilities.return_value = {"foreground": None, "idle": "interrupts"}
    probe.env = {}
    out = io.StringIO()
    with patch("collector.media.audio_pids", return_value=set()), redirect_stdout(out):
        cmd_context(tmp_path / "none.db", probe=probe)
    assert "no database" in out.getvalue() and "Context" in out.getvalue()
    assert not (tmp_path / "none.db").exists()


def test_cli_parser_has_context_command():
    from cli import build_parser
    assert build_parser().parse_args(["context"]).command == "context"


def test_status_pressure_line(tmp_path):
    from cli.commands import pressure_line
    assert "cpu 1.5%" in pressure_line(_psi_tree(tmp_path / "cg")) and "io 9.1%" in pressure_line(tmp_path / "cg")
    (tmp_path / "none").mkdir()
    assert "unavailable" in pressure_line(tmp_path / "none")
