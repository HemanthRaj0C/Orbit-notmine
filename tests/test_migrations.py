"""
tests/test_migrations.py
────────────────────────
Schema versioning (task 1.1): PRAGMA user_version + storage/migrations.

  * fresh DB → latest version, no backup
  * v0 DB built from main's schema.sql (+ rows) → latest, row counts equal, backup
  * v0 DB in the OLD pre-review shape → exactly the v1/v2 shape, no row loss
  * a failing migration rolls back and leaves user_version unchanged
  * a DB newer than the code is refused (downgrade protection)
  * several processes opening the same DB at once
  * backups: consistent copy, named by the copy's version, only 2 kept
  * the daemon exits non-zero / the CLI prints the error
"""

from __future__ import annotations

import io
import os
import sqlite3
import subprocess
import sys
import textwrap
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest

from storage import migrations as M
from storage.db import MigrationError, SchemaTooNewError, get_connection, schema_version

ROOT = Path(__file__).resolve().parent.parent
BASELINE_SQL = (ROOT / "storage" / "migrations" / "001_baseline.sql").read_text(encoding="utf-8")
LATEST = M.latest_version()
TABLES = ["events", "events_hourly", "user_corrections", "action_log",
          "active_restrictions", "daemon_health"]

# storage/schema.sql as it was on main before versioning (= 001_baseline.sql's statements).
# The OLD pre-review shape (commit d81d9fd) that the ad-hoc migrate() used to handle:
OLD_PRE_REVIEW_SCHEMA = """
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp INTEGER NOT NULL, app_name TEXT NOT NULL,
    pid INTEGER, event_type TEXT NOT NULL, cpu_pct REAL DEFAULT 0.0,
    net_bytes INTEGER DEFAULT 0, battery_pct REAL DEFAULT NULL);
CREATE INDEX idx_events_time ON events(timestamp);
CREATE INDEX idx_events_app ON events(app_name);
CREATE INDEX idx_events_app_ts ON events(app_name, timestamp);
CREATE TABLE events_hourly (
    id INTEGER PRIMARY KEY AUTOINCREMENT, hour_bucket INTEGER NOT NULL, app_name TEXT NOT NULL,
    avg_cpu_pct REAL DEFAULT 0.0, total_net_bytes INTEGER DEFAULT 0,
    avg_battery_drain REAL DEFAULT NULL, event_count INTEGER DEFAULT 0,
    UNIQUE(hour_bucket, app_name));
CREATE TABLE user_corrections (
    app_name TEXT PRIMARY KEY, correction_factor REAL DEFAULT 1.0,
    observation_count INTEGER DEFAULT 0, last_updated_ts INTEGER);
CREATE TABLE action_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp INTEGER NOT NULL, app_name TEXT NOT NULL,
    pid INTEGER, predicted_label TEXT, confidence REAL, action_taken TEXT NOT NULL, reason TEXT,
    shadow_mode INTEGER DEFAULT 1, battery_before REAL, battery_after REAL,
    reverted INTEGER DEFAULT 0, enforcer_cmd TEXT);
"""


def _counts(conn, tables=TABLES) -> dict[str, int]:
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}


def _shape(conn) -> dict:
    """Comparable schema shape: columns (name, type, notnull, default, pk), indexes, collations."""
    out = {}
    for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                             "AND name NOT LIKE 'sqlite_%' ORDER BY name"):
        cols = [tuple(r[1:]) for r in conn.execute(f"PRAGMA table_info({t})")]
        idx = sorted((r[1], r[2], tuple(c[2] for c in conn.execute(f"PRAGMA index_info('{r[1]}')")))
                     for r in conn.execute(f"PRAGMA index_list({t})"))
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (t,)).fetchone()[0].upper()
        out[t] = (cols, idx, "COLLATE NOCASE" in sql)
    return out


def _seed_v0(path: Path, schema: str = BASELINE_SQL, n: int = 50) -> None:
    c = sqlite3.connect(path)
    c.executescript(schema)
    for i in range(n):
        c.execute("INSERT INTO events (timestamp, app_name, event_type, cpu_pct, battery_pct) "
                  "VALUES (?, ?, 'idle', 1.5, 80.0)", (1_700_000_000 + i, f"app{i % 7}"))
        c.execute("INSERT INTO action_log (timestamp, app_name, action_taken, reason) "
                  "VALUES (?, ?, 'skip', 'r')", (1_700_000_000 + i, f"app{i % 7}"))
    c.execute("INSERT INTO events_hourly (hour_bucket, app_name, avg_cpu_pct, event_count) "
              "VALUES (1699999200, 'app1', 2.0, 10)")
    c.commit()
    assert c.execute("PRAGMA user_version").fetchone()[0] == 0
    c.close()


def _fresh_reference(tmp_path) -> dict:
    conn = get_connection(tmp_path / "reference.db")
    try:
        return _shape(conn)
    finally:
        conn.close()


# ── Discovery / SQL splitting ─────────────────────────────────────────────────

def test_migrations_are_contiguous_and_002_is_restriction_events():
    migs = M.discover()
    assert [m.version for m in migs] == list(range(1, len(migs) + 1))
    assert migs[0].label == "001_baseline" and migs[0].sql and migs[0].py
    assert migs[1].label == "002_restriction_events"
    assert LATEST >= 2


def test_split_sql_ignores_semicolons_in_comments_and_strings():
    sql = "-- a comment; with a semicolon\nCREATE TABLE t (x TEXT DEFAULT 'a;b');\n" \
          "-- trailing; comment\nINSERT INTO t VALUES ('c;d');\n-- end\n"
    stmts = M.split_sql(sql)
    assert len(stmts) == 2 and stmts[1].endswith("('c;d');")


def test_discover_rejects_gaps(tmp_path):
    (tmp_path / "001_a.sql").write_text("CREATE TABLE a (x);")
    (tmp_path / "003_c.sql").write_text("CREATE TABLE c (x);")
    with pytest.raises(MigrationError, match="contiguous"):
        M.discover(tmp_path)


# ── Fresh / v0 → latest ───────────────────────────────────────────────────────

def test_fresh_db_lands_at_latest_version_without_backup(tmp_path):
    db = tmp_path / "fresh.db"
    conn = get_connection(db)
    try:
        assert schema_version(conn) == LATEST
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert set(TABLES) | {"restriction_events"} <= names
        assert "config_error" in {r[1] for r in conn.execute("PRAGMA table_info(daemon_health)")}
    finally:
        conn.close()
    assert not list(tmp_path.glob("*.bak-v*"))
    # Re-opening is a no-op.
    conn = get_connection(db)
    assert schema_version(conn) == LATEST
    conn.close()


def test_v0_db_from_mains_schema_with_rows_migrates_without_row_loss(tmp_path):
    db = tmp_path / "v0.db"
    _seed_v0(db)
    src = sqlite3.connect(db)
    before = _counts(src)
    src.close()

    conn = get_connection(db)
    try:
        assert schema_version(conn) == LATEST
        assert _counts(conn) == before
        assert conn.execute("SELECT COUNT(*) FROM restriction_events").fetchone()[0] == 0
        assert _shape(conn) == _fresh_reference(tmp_path)
    finally:
        conn.close()

    bak = tmp_path / "v0.db.bak-v0"
    assert bak.exists(), list(tmp_path.iterdir())
    b = sqlite3.connect(bak)
    assert b.execute("PRAGMA user_version").fetchone()[0] == 0
    assert _counts(b) == before
    b.close()


def test_v0_db_in_old_pre_review_shape_is_reshaped_exactly_without_loss(tmp_path):
    db = tmp_path / "old.db"
    c = sqlite3.connect(db)
    c.executescript(OLD_PRE_REVIEW_SCHEMA)
    for i in range(30):
        c.execute("INSERT INTO events (timestamp, app_name, pid, event_type, cpu_pct, net_bytes, "
                  "battery_pct) VALUES (?, 'zen', 1, 'idle', 2.0, 0, 70.0)", (1_700_000_000 + i,))
    c.execute("DELETE FROM events WHERE id > 25")       # AUTOINCREMENT counter (30) > max(id)
    c.execute("INSERT INTO events_hourly (hour_bucket, app_name, avg_cpu_pct, event_count) "
              "VALUES (1699999200, 'zen', 2.0, 25)")
    c.executemany("INSERT INTO user_corrections VALUES (?, ?, ?, ?)",
                  [("Discord", 3.0, 1, 10), ("discord", 0.1, 1, 20), ("Spotify", 3.0, 2, 5),
                   ("slack", 1.0, 0, 1)])
    c.execute("INSERT INTO action_log (timestamp, app_name, action_taken) VALUES (1, 'zen', 'skip')")
    c.commit()
    c.close()

    conn = get_connection(db)
    try:
        assert schema_version(conn) == LATEST
        assert _shape(conn) == _fresh_reference(tmp_path)
        assert _counts(conn, ["events", "events_hourly", "action_log"]) == \
            {"events": 25, "events_hourly": 1, "action_log": 1}
        # net_bytes keeps the stored 0; new rows get the v1 default (NULL)
        assert conn.execute("SELECT DISTINCT net_bytes FROM events").fetchall() == [(0,)]
        conn.execute("INSERT INTO events (timestamp, app_name, event_type) VALUES (9, 'x', 'idle')")
        new = conn.execute("SELECT id, net_bytes, io_bytes FROM events WHERE app_name='x'").fetchone()
        assert new == (31, None, None)                  # counter preserved: ids never reused
        rows = dict(conn.execute("SELECT app_name, mode FROM user_corrections").fetchall())
        assert rows == {"discord": "always-throttle", "spotify": "always-allow", "slack": None}
        assert conn.execute("SELECT mode FROM user_corrections WHERE app_name='DISCORD'").fetchone()
    finally:
        conn.close()
    assert (tmp_path / "old.db.bak-v0").exists()


def test_v0_db_half_migrated_by_the_old_adhoc_migrate_is_brought_to_v1_shape(tmp_path):
    """Real-world shape: old tables + ALTER-added columns + NOCASE rebuild (like the live sandbox.db)."""
    db = tmp_path / "adhoc.db"
    c = sqlite3.connect(db)
    c.executescript(OLD_PRE_REVIEW_SCHEMA)
    c.executescript("""
        ALTER TABLE events ADD COLUMN io_bytes INTEGER DEFAULT NULL;
        ALTER TABLE events ADD COLUMN on_ac INTEGER DEFAULT NULL;
        ALTER TABLE events_hourly ADD COLUMN avg_battery_pct REAL DEFAULT NULL;
        DROP TABLE user_corrections;
        CREATE TABLE user_corrections (app_name TEXT PRIMARY KEY COLLATE NOCASE,
            correction_factor REAL DEFAULT 1.0, observation_count INTEGER DEFAULT 0,
            last_updated_ts INTEGER, mode TEXT DEFAULT NULL);
        INSERT INTO user_corrections VALUES ('zoom', 3.0, 1, 5, 'always-allow');
        INSERT INTO events (timestamp, app_name, event_type, io_bytes, on_ac) VALUES (1, 'a', 'idle', 5, 1);
    """)
    c.close()
    conn = get_connection(db)
    try:
        assert _shape(conn) == _fresh_reference(tmp_path)
        assert conn.execute("SELECT app_name, io_bytes, on_ac FROM events").fetchall() == [("a", 5, 1)]
        assert conn.execute("SELECT mode FROM user_corrections").fetchall() == [("always-allow",)]
    finally:
        conn.close()


# ── Failure, downgrade, concurrency ───────────────────────────────────────────

def test_failed_migration_rolls_back_and_keeps_the_version(tmp_path):
    db = tmp_path / "f.db"
    get_connection(db).close()                     # at LATEST
    _boom_calls = []

    def boom(conn):
        conn.execute("CREATE TABLE half_done (x INTEGER)")
        conn.execute("INSERT INTO events (timestamp, app_name, event_type) VALUES (1, 'a', 'idle')")
        _boom_calls.append(1)
        raise RuntimeError("disk on fire")

    migs = M.discover() + [M.Migration(LATEST + 1, "boom", func=boom)]
    conn = sqlite3.connect(db, isolation_level=None)
    try:
        with pytest.raises(MigrationError, match=rf"boom failed.*still at schema v{LATEST}"):
            M.migrate(conn, db, migrations=migs)
        assert _boom_calls == [1]
        assert schema_version(conn) == LATEST
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='half_done'").fetchone()
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
        assert not conn.in_transaction
    finally:
        conn.close()


def test_failed_first_migration_on_a_fresh_db_leaves_it_at_v0(tmp_path):
    db = tmp_path / "f0.db"

    def boom(conn):
        raise sqlite3.OperationalError("simulated")

    migs = [M.Migration(1, "baseline", sql=M.MIGRATIONS_DIR / "001_baseline.sql", func=boom)]
    conn = sqlite3.connect(db, isolation_level=None)
    try:
        with pytest.raises(MigrationError):
            M.migrate(conn, db, migrations=migs)
        assert schema_version(conn) == 0
        assert conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0
    finally:
        conn.close()


def test_newer_schema_is_refused_and_left_untouched(tmp_path):
    db = tmp_path / "new.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE future (x)")
    c.execute(f"PRAGMA user_version = {LATEST + 7}")
    c.commit()
    c.close()
    with pytest.raises(SchemaTooNewError, match=rf"v{LATEST + 7}.*only knows schemas up to v{LATEST}"):
        get_connection(db)
    c = sqlite3.connect(db)
    assert c.execute("PRAGMA user_version").fetchone()[0] == LATEST + 7
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='events'").fetchone()
    c.close()
    assert not list(tmp_path.glob("*.bak-v*"))


@pytest.mark.parametrize("existing", [True, False], ids=["v0-with-data", "brand-new-file"])
def test_concurrent_open_from_several_processes_is_safe(tmp_path, existing):
    db = tmp_path / "race.db"
    before = dict.fromkeys(TABLES, 0)
    if existing:
        _seed_v0(db, n=200)
        src = sqlite3.connect(db)
        before = _counts(src)
        src.close()
    code = textwrap.dedent(f"""
        import sys, time
        sys.path.insert(0, {str(ROOT)!r})
        from storage.db import get_connection, schema_version
        t = float(sys.argv[1])
        while time.time() < t:
            pass
        c = get_connection(sys.argv[2])
        print(schema_version(c))
        c.close()
    """)
    import time
    start_at = time.time() + 1.0
    procs = [subprocess.Popen([sys.executable, "-c", code, str(start_at), str(db)],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for _ in range(4)]
    results = [p.communicate(timeout=60) for p in procs]
    assert all(p.returncode == 0 for p in procs), [r[1] for r in results]
    assert [r[0].strip() for r in results] == [str(LATEST)] * 4
    conn = get_connection(db)
    try:
        assert _counts(conn) == before
        assert schema_version(conn) == LATEST
    finally:
        conn.close()
    baks = sorted(p.name for p in tmp_path.glob("race.db.bak-v*"))
    if not existing:
        assert baks == []                            # nothing to back up in a new DB
        return
    assert baks == ["race.db.bak-v0"], baks          # never a migrated copy under an old name
    b = sqlite3.connect(tmp_path / "race.db.bak-v0")
    assert b.execute("PRAGMA user_version").fetchone()[0] == 0 and _counts(b) == before
    b.close()


# ── Backups ───────────────────────────────────────────────────────────────────

def test_backups_are_named_by_version_and_only_the_latest_two_are_kept(tmp_path):
    db = tmp_path / "b.db"
    _seed_v0(db)
    migs = M.discover()
    extra = [M.Migration(LATEST + 1, "x1", func=lambda c: c.execute("CREATE TABLE x1 (a)")),
             M.Migration(LATEST + 2, "x2", func=lambda c: c.execute("CREATE TABLE x2 (a)"))]
    steps = [migs[:1], migs, migs + extra[:1], migs + extra]
    for i, step in enumerate(steps):
        conn = sqlite3.connect(db, isolation_level=None)
        try:
            M.migrate(conn, db, migrations=step)
        finally:
            conn.close()
        for p in tmp_path.glob("b.db.bak-v*"):          # make mtime order unambiguous
            os.utime(p, (p.stat().st_mtime - 10, p.stat().st_mtime - 10))
    names = sorted(p.name for p in tmp_path.glob("b.db.bak-v*"))
    assert names == [f"b.db.bak-v{LATEST}", f"b.db.bak-v{LATEST + 1}"], names
    b = sqlite3.connect(tmp_path / f"b.db.bak-v{LATEST + 1}")
    assert b.execute("PRAGMA user_version").fetchone()[0] == LATEST + 1
    b.close()


def test_backup_of_a_wal_db_with_uncheckpointed_writes_is_complete(tmp_path):
    db = tmp_path / "w.db"
    _seed_v0(db, n=10)
    writer = sqlite3.connect(db, isolation_level=None)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("INSERT INTO events (timestamp, app_name, event_type) VALUES (5, 'wal', 'idle')")
    assert (tmp_path / "w.db-wal").exists()
    conn = get_connection(db)                     # writer still open: WAL not checkpointed
    conn.close()
    writer.close()
    b = sqlite3.connect(tmp_path / "w.db.bak-v0")
    assert b.execute("SELECT COUNT(*) FROM events WHERE app_name='wal'").fetchone()[0] == 1
    b.close()


# ── Entry points ──────────────────────────────────────────────────────────────

def test_daemon_exits_nonzero_on_a_too_new_db(tmp_path, capsys):
    import tools.orbit_daemon as d
    db = tmp_path / "new.db"
    c = sqlite3.connect(db)
    c.execute(f"PRAGMA user_version = {LATEST + 1}")
    c.close()

    class Lock:
        def acquire(self):
            return True

        def release(self):
            pass

    with patch("core.daemon.InstanceLock", Lock), patch("core.daemon.setup_logging"):
        rc = d.main(["--shadow", "--once", "--db", str(db)])
    assert rc == d.EXIT_DB == 3
    assert "newer Orbit" in capsys.readouterr().err


def test_cli_prints_the_migration_error_and_exits_1(tmp_path):
    from cli.commands import cmd_status
    db = tmp_path / "new.db"
    c = sqlite3.connect(db)
    c.execute(f"PRAGMA user_version = {LATEST + 1}")
    c.close()
    buf = io.StringIO()
    with redirect_stdout(buf), pytest.raises(SystemExit) as e:
        cmd_status(db)
    assert e.value.code == 1
    assert "Database problem" in buf.getvalue() and f"v{LATEST + 1}" in buf.getvalue()


def test_status_shows_the_schema_version(tmp_path):
    from cli.commands import cmd_status
    db = tmp_path / "s.db"
    get_connection(db).close()
    buf = io.StringIO()
    with redirect_stdout(buf):
        cmd_status(db)
    out = buf.getvalue()
    assert "DB schema" in out and f"v{LATEST}" in out
