"""
storage/aggregator.py
─────────────────────
Rolling aggregation job — keeps the `events` table bounded.

How it works
────────────
Every call to `run()`:
  1. Finds all rows in `events` older than `retention_hours` hours.
  2. Groups them by (hour_bucket, app_name).
  3. Upserts the aggregate into `events_hourly` (adds to existing bucket if
     it already exists — handles re-runs safely via UNIQUE constraint +
     INSERT OR REPLACE with weighted merge logic).
  4. Deletes the raw rows that were just aggregated.

This is designed to be called:
  - From monitor.py's main loop every hour, OR
  - From a systemd timer (simple cron-style).

It is idempotent: running it twice on the same data produces the same result.
"""

from __future__ import annotations

import logging
import sqlite3
import time

from storage.db import transaction

logger = logging.getLogger(__name__)

# Default raw-data retention window (hours).
# Raw rows older than this are aggregated → deleted.
DEFAULT_RETENTION_HOURS: int = 48

# How long to keep hourly aggregate buckets (days).
# After this, hourly buckets are deleted (model training only needs ~30 days).
DEFAULT_HOURLY_RETENTION_DAYS: int = 30

# How long to keep action_log entries (days).
# Long enough for the report/explain CLI, short enough to avoid bloat.
DEFAULT_ACTION_LOG_RETENTION_DAYS: int = 90

# focus_events (foreground stints) and context_samples (≤ 1 row/min) retention.
# Focus history is tiny and is never dropped before the raw events it explains.
DEFAULT_FOCUS_RETENTION_DAYS: int = 180
DEFAULT_CONTEXT_RETENTION_DAYS: int = 30


def run(
    conn: sqlite3.Connection,
    retention_hours: int = DEFAULT_RETENTION_HOURS,
    hourly_retention_days: int = DEFAULT_HOURLY_RETENTION_DAYS,
    action_log_retention_days: int = DEFAULT_ACTION_LOG_RETENTION_DAYS,
    focus_retention_days: int = DEFAULT_FOCUS_RETENTION_DAYS,
    context_retention_days: int = DEFAULT_CONTEXT_RETENTION_DAYS,
) -> dict[str, int]:
    """
    Aggregate raw events older than `retention_hours` hours into
    `events_hourly`, then delete them from `events`.

    Also prunes old rows from:
      - events_hourly : rows older than `hourly_retention_days` days
      - action_log    : rows older than `action_log_retention_days` days
      - focus_events  : CLOSED rows that ended more than
                        max(`focus_retention_days`, `retention_hours`) ago
      - context_samples: rows older than `context_retention_days` days

    Returns
    -------
    dict with keys:
        "buckets_written"  : number of (hour, app) groups aggregated
        "rows_deleted"     : number of raw event rows removed
        "hourly_pruned"    : number of old hourly bucket rows deleted
        "action_log_pruned": number of old action_log rows deleted
        "focus_pruned"     : number of old focus_events rows deleted
        "context_pruned"   : number of old context_samples rows deleted
    """
    now = int(time.time())
    # Only aggregate whole hours: the cutoff is floored to an hour boundary so a
    # bucket is never split between two aggregator runs.
    cutoff_ts = ((now - retention_hours * 3600) // 3600) * 3600
    hourly_cutoff = now - hourly_retention_days * 86400
    action_cutoff = now - action_log_retention_days * 86400
    focus_cutoff = now - max(focus_retention_days * 86400, retention_hours * 3600)
    context_cutoff = now - context_retention_days * 86400

    # ── Step 1: Compute per-(hour_bucket, app_name) aggregates ───────────────
    aggregate_sql = """
        SELECT
            (timestamp / 3600) * 3600   AS hour_bucket,
            app_name,
            AVG(cpu_pct)                AS avg_cpu_pct,
            SUM(COALESCE(net_bytes, 0)) AS total_net_bytes,
            AVG(battery_pct)            AS avg_battery_pct,
            COUNT(*)                    AS event_count
        FROM  events
        WHERE timestamp < ?
        GROUP BY hour_bucket, app_name
    """
    # System battery drain per hour bucket = first reading − last reading
    # (positive = discharged).  Battery level is system-wide, so every app in
    # the bucket shares it; NULL when there was no battery or it was charging.
    drain_sql = """
        SELECT hour_bucket,
               (SELECT battery_pct FROM events e2
                 WHERE e2.timestamp / 3600 * 3600 = b.hour_bucket AND battery_pct IS NOT NULL
                 ORDER BY timestamp ASC, id ASC LIMIT 1) -
               (SELECT battery_pct FROM events e3
                 WHERE e3.timestamp / 3600 * 3600 = b.hour_bucket AND battery_pct IS NOT NULL
                 ORDER BY timestamp DESC, id DESC LIMIT 1)
        FROM (SELECT DISTINCT (timestamp / 3600) * 3600 AS hour_bucket
              FROM events WHERE timestamp < ?) b
    """

    buckets_written = 0
    rows_deleted = 0
    # Everything below is ONE transaction: if we crash between the INSERT and
    # the DELETE nothing is committed, so rows can never be double-counted.
    with transaction(conn):
        new_buckets = conn.execute(aggregate_sql, (cutoff_ts,)).fetchall()
        drains = {hb: (d if d is not None and d >= 0 else None)
                  for hb, d in conn.execute(drain_sql, (cutoff_ts,)).fetchall()}

        for hour_bucket, app_name, avg_cpu, total_net, avg_batt, event_count in new_buckets:
            drain = drains.get(hour_bucket)
            existing = conn.execute(
                """
                SELECT avg_cpu_pct, total_net_bytes, avg_battery_pct, event_count, avg_battery_drain
                FROM   events_hourly
                WHERE  hour_bucket = ? AND app_name = ?
                """,
                (hour_bucket, app_name),
            ).fetchone()

            if existing is not None:
                # Merge: weighted average for cpu/battery level, sum for bytes
                ex_cpu, ex_net, ex_batt, ex_count, ex_drain = existing
                ex_count = ex_count or 0
                total_events = ex_count + event_count
                merged_cpu = ((ex_cpu or 0) * ex_count + (avg_cpu or 0) * event_count) / total_events
                merged_net = (ex_net or 0) + (total_net or 0)
                if ex_batt is not None and avg_batt is not None:
                    merged_batt = (ex_batt * ex_count + avg_batt * event_count) / total_events
                else:
                    merged_batt = ex_batt if ex_batt is not None else avg_batt
                merged_drain = drain if ex_drain is None else (
                    ex_drain if drain is None else ex_drain + drain)
                conn.execute(
                    """
                    UPDATE events_hourly
                    SET    avg_cpu_pct = ?, total_net_bytes = ?, avg_battery_pct = ?,
                           avg_battery_drain = ?, event_count = ?
                    WHERE  hour_bucket = ? AND app_name = ?
                    """,
                    (merged_cpu, merged_net, merged_batt, merged_drain, total_events,
                     hour_bucket, app_name),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO events_hourly
                        (hour_bucket, app_name, avg_cpu_pct, total_net_bytes,
                         avg_battery_drain, event_count, avg_battery_pct)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (hour_bucket, app_name, avg_cpu, total_net, drain, event_count, avg_batt),
                )
            buckets_written += 1

        # ── Step 2: Delete the raw rows we just aggregated ───────────────────
        rows_deleted = conn.execute(
            "DELETE FROM events WHERE timestamp < ?", (cutoff_ts,)
        ).rowcount

        # ── Step 3: Retention for hourly buckets and the decision log ────────
        hourly_pruned = conn.execute(
            "DELETE FROM events_hourly WHERE hour_bucket < ?", (hourly_cutoff,)
        ).rowcount
        action_pruned = conn.execute(
            "DELETE FROM action_log WHERE timestamp < ?", (action_cutoff,)
        ).rowcount
        focus_pruned = _prune(conn, "DELETE FROM focus_events "
                                    "WHERE ended_at IS NOT NULL AND ended_at < ?", focus_cutoff)
        context_pruned = _prune(conn, "DELETE FROM context_samples WHERE ts < ?", context_cutoff)

    if buckets_written or hourly_pruned or action_pruned or focus_pruned or context_pruned:
        logger.info(
            "Aggregator: wrote %d hour-buckets, deleted %d raw rows (>%dh old), "
            "pruned %d hourly / %d action_log / %d focus / %d context rows.",
            buckets_written, rows_deleted, retention_hours, hourly_pruned, action_pruned,
            focus_pruned, context_pruned,
        )

    # ── Step 4: WAL checkpoint ────────────────────────────────────────────────
    # PASSIVE flushes WAL pages back into the main DB without blocking readers.
    try:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
    except Exception as exc:
        logger.warning("Aggregator: WAL checkpoint failed: %s", exc)

    return {
        "buckets_written":   buckets_written,
        "rows_deleted":      rows_deleted,
        "hourly_pruned":     hourly_pruned,
        "action_log_pruned": action_pruned,
        "focus_pruned":      focus_pruned,
        "context_pruned":    context_pruned,
    }


def _prune(conn: sqlite3.Connection, sql: str, cutoff: int) -> int:
    """Run a retention DELETE; 0 if the table doesn't exist (DB opened without migrations)."""
    try:
        return conn.execute(sql, (cutoff,)).rowcount
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return 0
        raise


def get_stats(conn: sqlite3.Connection) -> dict[str, int]:
    """
    Return basic counts — useful for CLI `status` command and health checks.
    """
    raw_count = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    hourly_count = conn.execute("SELECT COUNT(*) FROM events_hourly").fetchone()[0]
    action_count = conn.execute("SELECT COUNT(*) FROM action_log").fetchone()[0]
    correction_count = conn.execute(
        "SELECT COUNT(*) FROM user_corrections WHERE observation_count > 0"
    ).fetchone()[0]

    return {
        "raw_events": raw_count,
        "hourly_buckets": hourly_count,
        "action_log_entries": action_count,
        "apps_with_personalization": correction_count,
    }
