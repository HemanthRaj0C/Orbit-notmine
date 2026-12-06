"""
storage/db.py
─────────────
SQLite connection manager + BatchedWriter for Orbit.

Design decisions:
- A single persistent connection per process (thread-safe via check_same_thread=False
  + a threading.Lock around all writes).
- WAL mode: readers never block writers, writers never block readers.
- BatchedWriter buffers rows in-memory and flushes as ONE transaction, either
  every `flush_interval_seconds` seconds OR when `flush_batch_size` rows
  accumulate — whichever comes first. This keeps write overhead near zero.
- The schema is versioned (PRAGMA user_version) and brought up to date at
  connection time by storage/migrations (one transaction per migration,
  backup first, downgrade protection). See storage/migrations/__init__.py.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

logger = logging.getLogger(__name__)

# Resolved at runtime by load_config() in the main entry point;
# db.py itself is config-agnostic so it can be used in unit tests with any path.
_DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "runtime" / "sandbox.db"

from storage.migrations import (  # noqa: E402  (re-exported for callers)
    MigrationError, SchemaTooNewError, latest_version, schema_version,
)
from storage.migrations import migrate as _run_migrations  # noqa: E402


# ─────────────────────────────────────────────────────────────────────────────
# Connection factory
# ─────────────────────────────────────────────────────────────────────────────

def get_connection(
    db_path: str | Path = _DEFAULT_DB_PATH,
    *,
    readonly: bool = False,
) -> sqlite3.Connection:
    """
    Open (or create) the SQLite database, migrate it to the latest schema
    version, and return the connection.  Enables WAL mode and sensible PRAGMAs.

    Raises MigrationError (a migration failed and was rolled back) or
    SchemaTooNewError (the DB was written by a newer Orbit); the connection is
    closed in both cases.

    The connection is in autocommit mode (isolation_level=None).  Use
    `transaction(conn)` for multi-statement atomic writes — note that
    `with conn:` does NOT open a transaction in autocommit mode.
    """
    db_path = Path(db_path)
    if readonly:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True,
                               check_same_thread=False, isolation_level=None, timeout=5)
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(db_path),
        check_same_thread=False,   # we guard writes with a Lock ourselves
        isolation_level=None,       # autocommit — transactions via transaction()
        timeout=10,
    )

    # Performance / safety PRAGMAs
    conn.execute("PRAGMA busy_timeout=10000;")        # wait instead of "database is locked"
    _enable_wal(conn)                                 # concurrent reads during writes
    conn.execute("PRAGMA synchronous=NORMAL;")        # safe + fast (not FULL)
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA cache_size=-8000;")          # 8 MB page cache

    try:
        _run_migrations(conn, db_path)
    except BaseException:
        conn.close()
        raise

    logger.debug("SQLite connection opened: %s (WAL mode)", db_path)
    return conn


def _enable_wal(conn: sqlite3.Connection, timeout: float = 10.0) -> None:
    """
    Switch to WAL (persistent once done). Converting a rollback-journal DB
    needs an exclusive lock and SQLite does not always run the busy handler
    for it, so when several processes open a new/old DB at the same moment
    (daemon + CLI + tray) retry for a while instead of failing.
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc):
                raise
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


PROD_DB_NAME = "orbit.db"
LEGACY_DB_NAME = "powerlayer.db"


def legacy_db_path(db_path: str | Path) -> Path | None:
    """The pre-rename production DB (powerlayer.db) next to an orbit.db path, else None."""
    db_path = Path(db_path)
    return db_path.with_name(LEGACY_DB_NAME) if db_path.name == PROD_DB_NAME else None


def migrate_legacy_db_name(db_path: str | Path) -> tuple[Path, Path] | None:
    """
    One-time rename powerlayer.db → orbit.db (call only while holding the
    daemon's single-instance lock). If `db_path` is an absent orbit.db and
    powerlayer.db exists next to it, copy it with the SQLite backup API
    (consistent even with an un-checkpointed WAL), verify the copy, then rename
    the old file (and its -wal/-shm) to powerlayer.db.migrated. Nothing is
    deleted. Returns (old path, kept-as path) when it migrated, else None.
    """
    import os
    db_path = Path(db_path)
    old = legacy_db_path(db_path)
    if old is None or db_path.exists() or not old.exists():
        return None
    tmp = db_path.with_name(f".{db_path.name}.migrating")
    src = sqlite3.connect(str(old), timeout=10)
    try:
        dst = sqlite3.connect(str(tmp))
        try:
            src.backup(dst)
            ok = dst.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            dst.close()
    finally:
        src.close()
    if ok != "ok":
        tmp.unlink(missing_ok=True)
        raise sqlite3.DatabaseError(f"copy of {old} failed its integrity check: {ok}")
    os.replace(tmp, db_path)
    kept = old.with_name(old.name + ".migrated")
    for suffix in ("", "-wal", "-shm"):
        f = Path(str(old) + suffix)
        if f.exists():
            os.replace(f, Path(str(kept) + suffix))
    logger.info("Migrated %s → %s (old file kept as %s)", old, db_path, kept)
    return old, kept


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """
    Atomic BEGIN … COMMIT / ROLLBACK that works for autocommit connections
    (isolation_level=None) as well as default-mode connections.
    """
    if conn.in_transaction:
        # Nested use: become a savepoint so an inner failure rolls back only itself.
        name = f"sp_{id(conn)}_{time.monotonic_ns()}"
        conn.execute(f"SAVEPOINT {name}")
        try:
            yield conn
        except BaseException:
            conn.execute(f"ROLLBACK TO {name}")
            conn.execute(f"RELEASE {name}")
            raise
        conn.execute(f"RELEASE {name}")
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


# ─────────────────────────────────────────────────────────────────────────────
# BatchedWriter
# ─────────────────────────────────────────────────────────────────────────────

class BatchedWriter:
    """
    Buffers event rows in a Python list and flushes them to SQLite in a single
    transaction — either on a time cadence or when the buffer hits a size limit.

    Thread-safe: `add()` and `flush()` can be called from any thread.

    Usage
    -----
        writer = BatchedWriter(conn, flush_interval=30, batch_size=100)
        writer.start()          # start background flush timer thread
        writer.add(row_dict)    # called from the collector loop
        writer.flush()          # can also be called manually at shutdown
        writer.stop()           # stop the timer thread
    """

    _INSERT_EVENT = """
        INSERT INTO events (timestamp, app_name, pid, event_type,
                            cpu_pct, net_bytes, battery_pct, io_bytes, on_ac)
        VALUES (:timestamp, :app_name, :pid, :event_type,
                :cpu_pct, :net_bytes, :battery_pct, :io_bytes, :on_ac)
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        flush_interval: float = 30.0,
        batch_size: int = 100,
    ) -> None:
        self._conn = conn
        self._flush_interval = flush_interval
        self._batch_size = batch_size

        self._buffer: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()      # one flush at a time on the shared connection
        self._max_buffer = max(batch_size * 20, 1000)
        self._stop_event = threading.Event()
        self._flush_thread: threading.Thread | None = None

    # ── Public API ────────────────────────────────────────────────────────────

    def start(self) -> None:
        """Start the background flush timer thread."""
        if self._flush_thread and self._flush_thread.is_alive():
            return
        self._stop_event.clear()
        self._flush_thread = threading.Thread(
            target=self._timer_loop, name="orbit-writer", daemon=True
        )
        self._flush_thread.start()
        logger.debug("BatchedWriter timer thread started (interval=%ss, batch=%s)",
                     self._flush_interval, self._batch_size)

    def stop(self) -> None:
        """Signal the timer thread to stop and do a final flush."""
        self._stop_event.set()
        if self._flush_thread:
            self._flush_thread.join(timeout=self._flush_interval + 5)
        self.flush()   # drain whatever is left
        logger.info("BatchedWriter stopped; buffer drained.")

    def add(self, row: dict[str, Any]) -> None:
        """
        Add a single event row to the in-memory buffer.

        Expected keys (all optional except timestamp/app_name/event_type):
            timestamp   : int   — Unix epoch seconds
            app_name    : str
            pid         : int   — process ID
            event_type  : str   — 'foreground'|'sync'|'network'|'wake'|'idle'
            cpu_pct     : float
            net_bytes   : int
            battery_pct : float | None
        """
        # Fill in defaults so the INSERT never fails on missing keys
        row.setdefault("timestamp", int(time.time()))
        row.setdefault("pid", None)
        row.setdefault("cpu_pct", 0.0)
        row.setdefault("net_bytes", None)
        row.setdefault("battery_pct", None)
        row.setdefault("io_bytes", None)
        row.setdefault("on_ac", None)

        with self._lock:
            self._buffer.append(row)
            should_flush = len(self._buffer) >= self._batch_size

        if should_flush:
            logger.debug("Buffer hit batch_size=%s — flushing early.", self._batch_size)
            self.flush()

    def flush(self) -> int:
        """
        Write all buffered rows to SQLite in a single transaction.
        Returns the number of rows written.
        Thread-safe.
        """
        with self._lock:
            if not self._buffer:
                return 0
            rows, self._buffer = self._buffer, []

        try:
            with self._write_lock, transaction(self._conn):   # real BEGIN … COMMIT
                self._conn.executemany(self._INSERT_EVENT, rows)
            logger.debug("Flushed %d rows to events table.", len(rows))
            return len(rows)
        except sqlite3.Error as exc:
            # Atomic: nothing was written. Put the rows back (bounded) for a retry.
            with self._lock:
                self._buffer[:0] = rows[-self._max_buffer:]
                del self._buffer[self._max_buffer:]
            logger.error("Flush failed (%s) — %d rows kept for retry.", exc, len(rows))
            return 0

    # ── Timer loop (background thread) ────────────────────────────────────────

    def _timer_loop(self) -> None:
        while not self._stop_event.wait(timeout=self._flush_interval):
            self.flush()
        # One last flush after stop is signalled (stop() calls flush() too,
        # but this handles the race where stop() is called just after a flush)


# ─────────────────────────────────────────────────────────────────────────────
# Query helpers (used by features.py and the CLI)
# ─────────────────────────────────────────────────────────────────────────────

def get_recent(
    app_name: str,
    conn: sqlite3.Connection,
    hours: int = 24,
) -> list[dict[str, Any]]:
    """
    Return raw event rows for `app_name` from the last `hours` hours.
    Includes both the raw `events` table and (if the window spans >48h)
    the hourly aggregate.  For feature engineering, 24h of raw data is enough.
    """
    cutoff = int(time.time()) - hours * 3600
    cursor = conn.execute(
        """
        SELECT timestamp, app_name, pid, event_type, cpu_pct, net_bytes, battery_pct
        FROM   events
        WHERE  app_name = ?
          AND  timestamp >= ?
        ORDER  BY timestamp ASC
        """,
        (app_name, cutoff),
    )
    cols = [d[0] for d in cursor.description]
    return [dict(zip(cols, row)) for row in cursor.fetchall()]


def get_app_history(
    app_name: str,
    conn: sqlite3.Connection,
) -> list[dict[str, Any]]:
    """
    Return the full hourly aggregate history for `app_name`.
    Used by features.py to compute an app's own historical baseline.
    """
    cursor = conn.execute(
        """
        SELECT hour_bucket, app_name, avg_cpu_pct, total_net_bytes,
               avg_battery_drain, event_count
        FROM   events_hourly
        WHERE  app_name = ?
        ORDER  BY hour_bucket ASC
        """,
        (app_name,),
    )
    cols = [d[0] for d in cursor.description]
    return [dict(zip(cols, row)) for row in cursor.fetchall()]


def log_action(
    conn: sqlite3.Connection,
    *,
    app_name: str,
    pid: int | None = None,
    predicted_label: str | None = None,
    action_taken: str,
    reason: str | None = None,
    confidence: float | None = None,
    shadow_mode: bool = True,
    battery_before: float | None = None,
    battery_after: float | None = None,
    reverted: bool = False,
    enforcer_cmd: str | None = None,
) -> None:
    """
    Insert a row into action_log.  Called by the policy engine after every
    decision — regardless of whether shadow_mode is on.
    """
    conn.execute(
        """
        INSERT INTO action_log
            (timestamp, app_name, pid, predicted_label, action_taken, reason, confidence,
             shadow_mode, battery_before, battery_after, reverted, enforcer_cmd)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            int(time.time()),
            app_name,
            pid,
            predicted_label,
            action_taken,
            reason,
            confidence,
            int(shadow_mode),
            battery_before,
            battery_after,
            int(reverted),
            enforcer_cmd,
        ),
    )
