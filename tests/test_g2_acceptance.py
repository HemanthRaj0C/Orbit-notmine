"""
tests/test_g2_acceptance.py
───────────────────────────
Independent acceptance tests for G2 (focus history / context), written by the
tester. Edge cases not covered by tests/test_g2_signals.py:

  * wall clock going backwards (suspend / NTP): never a negative duration
  * a long gap between cycles (suspend → resume with the same app focused)
  * daemon restart while the user is idle (no phantom row)
  * crash right after a row was opened (recovery must not leave a 0-s row)

Tests marked xfail(strict=True) document a real gap: they fail today and
will start "XPASS → fail" once the gap is fixed (then drop the marker).
"""

from __future__ import annotations

import pytest

from context import ContextLog, FocusTarget, FocusTracker, build_context
from test_g2_signals import fh  # noqa: F401  (fixture re-export)

T0 = 1_800_000_000
A = FocusTarget("zen", "app-zen.scope", 100, False, "hyprland")
B = FocusTarget("kitty", "app-kitty.scope", 200, False, "hyprland")


def _rows(conn):
    return [dict(zip(("app", "s", "e"), r)) for r in
            conn.execute("SELECT app_name, started_at, ended_at FROM focus_events ORDER BY id")]


def _no_negative(conn):
    bad = conn.execute("SELECT COUNT(*) FROM focus_events "
                       "WHERE ended_at IS NOT NULL AND ended_at < started_at").fetchone()[0]
    assert bad == 0


# ── Clock going backwards ─────────────────────────────────────────────────────

def test_clock_backwards_on_switch_gives_no_negative_duration(db_conn):
    ft = FocusTracker(db_conn, 120)
    ft.observe(T0, A, idle_s=0)
    ft.observe(T0 + 100, A, idle_s=0)
    ft.observe(T0 - 50, B, idle_s=0)            # NTP stepped the clock back 150 s
    ft.observe(T0 - 43, A, idle_s=0)
    ft.close(T0 - 36)
    _no_negative(db_conn)
    assert all(r["e"] is not None for r in _rows(db_conn))


def test_clock_backwards_while_away_gives_no_negative_duration(db_conn):
    ft = FocusTracker(db_conn, 120)
    ft.observe(T0, A, idle_s=0)
    ft.observe(T0 - 500, A, idle_s=300)         # clock back + away
    _no_negative(db_conn)


def test_clock_backwards_crash_recovery_never_ends_before_start(db_conn):
    ft = FocusTracker(db_conn, 120)
    ft.observe(T0, A)
    FocusTracker(db_conn).recover(last_heartbeat=T0 - 1000, now=T0 - 900)
    _no_negative(db_conn)


def test_context_log_samples_again_after_clock_goes_backwards(db_conn):
    log = ContextLog(db_conn)
    assert log.maybe_write(build_context(now=T0))
    assert log.maybe_write(build_context(now=T0 - 3600))    # would otherwise stall for an hour
    assert not log.maybe_write(build_context(now=T0 - 3590))


# ── Suspend / resume: long gap between cycles ────────────────────────────────

def test_suspend_gap_is_not_counted_as_focus_time(db_conn):
    ft = FocusTracker(db_conn, 120)
    ft.observe(T0, A, idle_s=0)
    ft.observe(T0 + 7, A, idle_s=0)             # last cycle before suspend
    ft.observe(T0 + 8 * 3600, A, idle_s=1)      # resume 8 h later, user opened the lid
    ft.observe(T0 + 8 * 3600 + 7, B, idle_s=0)
    total = sum(r["e"] - r["s"] for r in _rows(db_conn) if r["e"] is not None)
    assert total <= 7 + 7 + 7                    # observed time (+ slack), not 8 h


def test_suspend_with_idle_timer_running_closes_at_last_input(db_conn):
    ft = FocusTracker(db_conn, 120)
    ft.observe(T0, A, idle_s=0)
    ft.observe(T0 + 7, A, idle_s=0)
    ft.observe(T0 + 3600, A, idle_s=3593)       # idle clock kept counting through the suspend
    assert _rows(db_conn) == [{"app": "zen", "s": T0, "e": T0 + 7}]


# ── Restarts ──────────────────────────────────────────────────────────────────

def test_daemon_restart_while_idle_opens_no_row(fh, tmp_path):  # noqa: F811
    h = fh()
    h.cycle(40)                                  # zen focused for 280 s
    h.idle_ms = 150_000
    h.cycle()                                    # away: row closed at last input
    before = h.rows()
    assert before and all(r["ended_at"] is not None for r in before)
    h.close()                                    # clean stop while idle
    h2 = fh(db=h.db, start=h.clock.t + 60)
    h2.idle_ms = 360_000
    h2.cycle(3)                                  # still idle after restart
    after = h2.rows()
    assert [(r["app_name"], r["started_at"], r["ended_at"]) for r in after] == \
           [(r["app_name"], r["started_at"], r["ended_at"]) for r in before]
    h2.idle_ms = 0
    h2.cycle()
    assert h2.rows()[-1]["ended_at"] is None     # comes back: a new stint


def test_daemon_kill9_while_idle_then_restart_keeps_rows_closed(fh, tmp_path):  # noqa: F811
    h = fh()
    h.cycle(40)
    h.idle_ms = 150_000
    h.cycle(2)
    before = h.rows()
    assert before and before[0]["ended_at"] is not None
    h.close(teardown=False)                      # kill -9 while idle
    h2 = fh(db=h.db, start=h.clock.t + 7200)
    h2.idle_ms = 300_000
    h2.cycle()
    assert h2.rows() == before


def test_crash_right_after_open_leaves_no_zero_length_row(db_conn):
    FocusTracker(db_conn).observe(T0, A)
    FocusTracker(db_conn).recover(last_heartbeat=T0, now=T0 + 600)
    assert db_conn.execute("SELECT COUNT(*) FROM focus_events "
                           "WHERE ended_at = started_at").fetchone()[0] == 0


def test_normal_idle_poll_interval_is_not_mistaken_for_suspend(db_conn):
    """Review: cycles 45 s apart (poll_interval_idle) must not split a stint."""
    ft = FocusTracker(db_conn, 120)
    for i in range(5):
        ft.observe(T0 + 45 * i, A, idle_s=10)
    ft.observe(T0 + 45 * 5, B, idle_s=0)
    assert _rows(db_conn)[0] == {"app": "zen", "s": T0, "e": T0 + 225}
