"""
enforcer/audit.py
─────────────────
Restriction audit trail: the `restriction_events` table (migration 002).

Every restriction gets one row from apply to release:
  * opened in the same transaction that persists its `active_restrictions`
    row, i.e. BEFORE the system is touched;
  * closed exactly once (`UPDATE … WHERE released_at IS NULL`) with ONE
    release reason from RELEASE_REASONS.

Shadow-mode "would throttle" restrictions get rows too (shadow = 1), so the
same before/after/regret data exists while Orbit only observes.

Battery and watts deltas are OBSERVATIONAL, not causal (the whole system's
drain changes for many reasons while one app is restricted).
"""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)

RELEASE_REASONS = frozenset({
    "foreground",      # the app got the focused window
    "audio",           # the app started playing sound
    "fullscreen",      # the app went fullscreen
    "mode_change",     # shadow / pause / live switch (tray, `orbit mode`)
    "manual",          # `orbit override <app> --always-allow`
    "crash_cleanup",   # undone by startup reconcile / --cleanup after a crash
    "shutdown",        # normal daemon stop
    "unit_gone",       # the app / its unit disappeared
    "policy",          # the model / protection rules said "allow" again
    # reserved for Phase 2 (tasks 4.3 / 4.4):
    "max_duration",
    "pressure",
})

CGROUP_FS = Path("/sys/fs/cgroup")


@dataclass(frozen=True)
class PowerSnapshot:
    """System power state at one moment (from collector.battery.BatteryReading)."""
    battery_pct: float | None = None
    watts: float | None = None
    on_ac: bool | None = None

    @classmethod
    def from_reading(cls, reading: Any) -> "PowerSnapshot":
        if reading is None:
            return cls()
        return cls(getattr(reading, "percent", None), getattr(reading, "power_w", None),
                   getattr(reading, "on_ac", None))


def release_reason_for(decision_reason: str | None) -> str:
    """Map a PolicyEngine Decision.reason to a restriction release reason."""
    r = (decision_reason or "").lower()
    if r == "foreground app":
        return "foreground"
    if r == "playing audio":
        return "audio"
    if r == "fullscreen":
        return "fullscreen"
    if r.startswith("user override"):
        return "manual"
    return "policy"


# ── cgroup CPU accounting ─────────────────────────────────────────────────────

def unit_cgroups(units: Iterable[str], cgroups: Iterable[str]) -> list[str]:
    """
    cgroup paths (relative to /sys/fs/cgroup) of the given systemd units,
    derived from the app's process cgroups: '/…/app.slice/app-x.scope/sub'
    → '/…/app.slice/app-x.scope'.
    """
    out: list[str] = []
    for unit in units:
        for cg in cgroups:
            parts = (cg or "").split("/")
            if unit in parts:
                path = "/".join(parts[:parts.index(unit) + 1])
                if path not in out:
                    out.append(path)
                break
    return out


def cpu_usage_usec(paths: Iterable[str], root: Path | None = None) -> int | None:
    """Sum of `usage_usec` from cpu.stat of each cgroup; None if any is unreadable."""
    root = CGROUP_FS if root is None else root
    total, n = 0, 0
    for p in paths:
        try:
            for line in (root / p.lstrip("/") / "cpu.stat").read_text().splitlines():
                k, _, v = line.partition(" ")
                if k == "usage_usec":
                    total += int(v)
                    n += 1
                    break
            else:
                return None
        except (OSError, ValueError):
            return None
    return total if n else None


# ── The table ─────────────────────────────────────────────────────────────────

class RestrictionLog:
    """Reads/writes restriction_events on the daemon's connection (autocommit)."""

    def __init__(self, conn: sqlite3.Connection, regret_window_s: float = 300.0) -> None:
        self.conn = conn
        self.regret_window_s = float(regret_window_s)

    def open(self, *, app_name: str, app_key: str, units: list[str], kind: str,
             snap: PowerSnapshot | None, shadow: bool, now: int | None = None) -> int | None:
        """Insert an open row (caller owns the transaction). Returns its id."""
        snap = snap or PowerSnapshot()
        cur = self.conn.execute(
            """INSERT INTO restriction_events
                   (app_name, app_key, unit, target_kind, applied_at, battery_pct_applied,
                    watts_applied, on_ac_applied, shadow)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (app_name, app_key, ",".join(units) or None, kind, int(now or time.time()),
             snap.battery_pct, snap.watts, None if snap.on_ac is None else int(snap.on_ac),
             int(shadow)))
        return cur.lastrowid

    def delete(self, event_id: int) -> None:
        """Forget a row whose restriction was never applied (apply failed)."""
        self.conn.execute("DELETE FROM restriction_events WHERE id = ? AND released_at IS NULL",
                          (event_id,))

    def close(self, event_id: int, reason: str, snap: PowerSnapshot | None = None,
              cpu_seconds: float | None = None, now: int | None = None) -> bool:
        """
        Close one row with `reason`. Returns False if it was already closed
        (so every row is closed exactly once). Also fills action_log's
        battery_after / reverted for the throttle decision that opened it.
        """
        if reason not in RELEASE_REASONS:
            raise ValueError(f"unknown release reason {reason!r}")
        snap = snap or PowerSnapshot()
        now = int(now or time.time())
        row = self.conn.execute(
            "SELECT applied_at, app_name, shadow FROM restriction_events "
            "WHERE id = ? AND released_at IS NULL", (event_id,)).fetchone()
        if row is None:
            return False
        applied_at, app_name, shadow = row
        regret = int(reason == "foreground" and now - applied_at < self.regret_window_s)
        n = self.conn.execute(
            """UPDATE restriction_events
                  SET released_at = ?, release_reason = ?, battery_pct_released = ?,
                      watts_released = ?, cpu_seconds_while_restricted = ?, regret = ?
                WHERE id = ? AND released_at IS NULL""",
            (now, reason, snap.battery_pct, snap.watts, cpu_seconds, regret, event_id)).rowcount
        if n and not shadow:
            # action_log.battery_after = battery % when the restriction ended;
            # reverted = 1 when the user undid it with `orbit override`.
            self.conn.execute(
                """UPDATE action_log SET battery_after = ?, reverted = ?
                    WHERE id = (SELECT id FROM action_log
                                 WHERE app_name = ? AND action_taken = 'throttle'
                                   AND shadow_mode = 0 AND enforcer_cmd IS NOT NULL
                                   AND battery_after IS NULL AND timestamp >= ?
                                 ORDER BY id DESC LIMIT 1)""",
                (snap.battery_pct, int(reason == "manual"), app_name, applied_at - 60))
        return bool(n)

    def close_orphans(self, reason: str, keep_keys: Iterable[str] = ()) -> int:
        """
        Close every open row whose app no longer has a restriction we track
        (startup reconcile / --cleanup after a crash). Returns rows closed.
        """
        keep = set(keep_keys)
        ids = [i for i, key in self.conn.execute(
            "SELECT id, app_key FROM restriction_events WHERE released_at IS NULL").fetchall()
            if key not in keep]
        return sum(int(self.close(i, reason)) for i in ids)
