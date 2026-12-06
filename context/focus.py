"""
context/focus.py
────────────────
Focus history (task 3.1, data part): the `focus_events` table (migration 003).

One row = one uninterrupted stint of an app owning the focused window. The
daemon already learns the focused app every cycle; FocusTracker turns that
into rows and writes ONLY on transitions (close the previous row, open the
next one), inside the cycle's existing transaction. Nothing here influences
decisions (observation only).

Rules
  * focused app (or its fullscreen state) changes   → close at now, open new
  * user away (idle ≥ learning.idle_gap_seconds)    → close at the last input
    (now − idle), open nothing until input comes back, so focus time ≠ wall time
  * screen locked (hyprlock, swaylock, …)           → same as away
  * focused window unknown (detection failed)       → close at now, open nothing
  * daemon start after a crash                      → open rows are closed at the
    last heartbeat (daemon_health.last_cycle_ts), not at "now"
  * clean shutdown                                  → close at now
  * gap between cycles > learning.idle_gap_seconds  → the machine was suspended
    (or the daemon stalled): close at the previous cycle, never count the gap
Rows are opened only at cycle boundaries, so a stint is never shorter than
one cycle; a row that would end in the same second it started (0 s) is dropped.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FocusTarget:
    """What owns the focused window this cycle."""
    app_name: str
    app_key: str | None = None
    pid: int | None = None
    fullscreen: bool = False
    source: str | None = None

    def same_stint(self, other: "FocusTarget | None") -> bool:
        if other is None:
            return False
        return ((self.app_key or self.app_name) == (other.app_key or other.app_name)
                and bool(self.fullscreen) == bool(other.fullscreen))


class FocusTracker:
    """Keeps the one open focus_events row in step with the focused app."""

    def __init__(self, conn: sqlite3.Connection, idle_gap_s: float = 120.0) -> None:
        self.conn = conn
        self.idle_gap_s = float(idle_gap_s)
        self.current: FocusTarget | None = None
        self._open_id: int | None = None
        self._open_started: int | None = None
        self._last_seen: int | None = None   # time of the previous observe()
        self.writes = 0             # transitions written (tests / overhead checks)

    # ── Startup / shutdown ────────────────────────────────────────────────────

    def recover(self, last_heartbeat: int | None, now: int) -> int:
        """
        Close rows left open by a crash (or kill -9). They end at the last
        heartbeat the old daemon wrote, never before they started and never
        after `now`. Returns the number of rows closed.
        """
        hb = int(last_heartbeat) if last_heartbeat else None
        n = self.conn.execute(
            """UPDATE focus_events
                  SET ended_at = MAX(started_at, MIN(COALESCE(?, started_at), ?))
                WHERE ended_at IS NULL""", (hb, int(now))).rowcount
        # A crash in the cycle that opened a row leaves nothing observed: drop it
        # (rows are never legitimately 0 s long — observe() drops those too).
        self.conn.execute("DELETE FROM focus_events WHERE ended_at = started_at")
        if n:
            logger.info("Closed %d focus row(s) left open by the previous run.", n)
        return n

    def close(self, now: int) -> None:
        """Close the open row (clean shutdown). Caller owns the transaction."""
        self._close(int(now))
        self.current = None

    def forget(self) -> None:
        """
        Drop the in-memory state after a failed (rolled back) write. A row the
        DB still has open is closed by recover() on the next start.
        """
        self.current = None
        self._open_id = self._open_started = None
        self._last_seen = None

    # ── Per cycle ─────────────────────────────────────────────────────────────

    def observe(self, now: int, target: FocusTarget | None, *, idle_s: float | None = None,
                locked: bool = False) -> str | None:
        """
        Feed one cycle. Returns a short description when a transition was
        written, else None (no DB write at all). Caller owns the transaction.
        """
        now = int(now)
        prev, self._last_seen = self._last_seen, now
        away = locked or (idle_s is not None and idle_s >= self.idle_gap_s)
        if (not away and self.current is not None and prev is not None
                and now - prev > self.idle_gap_s):
            # Long gap between cycles but recent input now: the machine was
            # suspended (resume resets the idle clock) or the daemon stalled.
            # Nobody was seen in between, so end the stint at the previous cycle
            # and start fresh below. (If the user is away, the idle clock already
            # gives the last-input time, handled by the normal path.)
            self._close(prev)
            self.current = None
            self.writes += 1
        new = None if away else target
        if new is not None and new.same_stint(self.current):
            return None
        if new is None and self.current is None:
            return None
        end = now
        if away and idle_s is not None:
            end = now - int(idle_s)          # the user left at their last input
        self._close(end)
        old, self.current = self.current, new
        if new is not None:
            cur = self.conn.execute(
                """INSERT INTO focus_events (app_name, app_key, pid, started_at, fullscreen, source)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (new.app_name, new.app_key, new.pid, now, int(bool(new.fullscreen)),
                 new.source or None))
            self._open_id, self._open_started = cur.lastrowid, now
        self.writes += 1
        why = "locked" if locked else "away" if away else "unknown" if target is None else "switch"
        return f"{old.app_name if old else '-'} → {new.app_name if new else '-'} ({why})"

    def _close(self, end: int) -> None:
        if self._open_id is None:
            return
        started = self._open_started if self._open_started is not None else end
        if end <= started:
            # Never observed for a whole second: not a stint, drop it.
            self.conn.execute("DELETE FROM focus_events WHERE id = ? AND ended_at IS NULL",
                              (self._open_id,))
        else:
            self.conn.execute("UPDATE focus_events SET ended_at = ? WHERE id = ? AND ended_at IS NULL",
                              (end, self._open_id))
        self._open_id = self._open_started = None
