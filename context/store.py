"""
context/store.py
────────────────
context_samples writer (migration 003): the LATEST Context is written at most
once per SAMPLE_EVERY seconds (a snapshot, not an average — PSI avg10/avg60
are already moving averages computed by the kernel). Observation only.
"""

from __future__ import annotations

import sqlite3

from context.signals import Context

SAMPLE_EVERY = 60          # seconds between context_samples rows (≤ 1 per minute)

_COLS = ("ts", "on_ac", "battery_pct", "power_w", "idle_s", "fg_app", "fullscreen", "audio_pids",
         "psi_cpu_some_avg10", "psi_cpu_some_avg60", "psi_mem_some_avg10", "psi_mem_some_avg60",
         "psi_mem_full_avg10", "psi_io_some_avg10", "psi_io_some_avg60", "net_online",
         "hour_of_week", "session_locked")
_INSERT = (f"INSERT INTO context_samples ({', '.join(_COLS)}) "
           f"VALUES ({', '.join(':' + c for c in _COLS)})")


class ContextLog:
    def __init__(self, conn: sqlite3.Connection, every: int = SAMPLE_EVERY) -> None:
        self.conn = conn
        self.every = int(every)
        try:      # a restart within the minute must not add an extra row
            last = conn.execute("SELECT MAX(ts) FROM context_samples").fetchone()[0]
        except sqlite3.Error:
            last = None
        self.last_ts: int | None = int(last) if last is not None else None

    def due(self, now: int) -> bool:
        return self.last_ts is None or int(now) - self.last_ts >= self.every or int(now) < self.last_ts

    def maybe_write(self, ctx: Context) -> bool:
        """Insert `ctx` if a minute has passed since the last row. Caller owns the transaction."""
        if not self.due(ctx.ts):
            return False
        self.conn.execute(_INSERT, ctx.as_row())
        self.last_ts = ctx.ts
        return True
