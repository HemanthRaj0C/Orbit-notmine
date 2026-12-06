"""
Migration 001 (Python part): reshape pre-versioning databases.

001_baseline.sql has already run (CREATE ... IF NOT EXISTS), so every table
exists. Databases created by older Orbit/PowerLayer versions (user_version 0)
may still have tables in an older shape:

  * events without io_bytes / on_ac, and with net_bytes DEFAULT 0
  * events_hourly without avg_battery_pct
  * user_corrections without `mode` and without COLLATE NOCASE on app_name
    (so 'Discord' and 'discord' could both exist)

This brings each table to EXACTLY the shape 001_baseline.sql creates (same
columns, types, defaults, NOT NULL, primary key, collations, UNIQUE
constraints) without losing rows. It replaces the ad-hoc `migrate()` that
older versions ran on every connection. On a fresh DB it changes nothing.
Runs inside the migration's transaction; it must never COMMIT.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

_SQL = Path(__file__).with_suffix(".sql")


def _split(text: str) -> list[str]:
    from storage.migrations import split_sql
    return split_sql(text)


def _shape(conn: sqlite3.Connection, table: str) -> tuple:
    cols = tuple((r[1], (r[2] or "").upper(), r[3], r[4], r[5])
                 for r in conn.execute(f'PRAGMA table_info("{table}")'))
    sql = (conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                        (table,)).fetchone() or [""])[0] or ""
    collations = tuple(sorted(re.findall(r"COLLATE\s+(\w+)", sql.upper())))
    uniques = []
    for idx in conn.execute(f'PRAGMA index_list("{table}")'):
        if idx[3] in ("u", "pk"):
            uniques.append(tuple(r[2] for r in conn.execute(f'PRAGMA index_info("{idx[1]}")')))
    return cols, collations, tuple(sorted(uniques))


def _column_decl(col: tuple) -> str:
    name, ctype, notnull, dflt, _pk = col
    decl = f'"{name}" {ctype}'.rstrip()
    if notnull:
        decl += " NOT NULL"
    if dflt is not None:
        decl += f" DEFAULT {dflt}"
    return decl


def _rebuild(conn: sqlite3.Connection, table: str, create_sql: str, want_cols: list[str]) -> None:
    old = f"{table}__pre_v1"
    have = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
    common = [c for c in want_cols if c in have]
    conn.execute(f'ALTER TABLE "{table}" RENAME TO "{old}"')
    conn.execute(create_sql)
    cols = ", ".join(f'"{c}"' for c in common)
    if table == "user_corrections":
        # Names become case-insensitive: keep the most recently updated row
        # per lower-cased name (later rows REPLACE earlier ones).
        exprs = ", ".join("lower(app_name)" if c == "app_name" else f'"{c}"' for c in common)
        order = " ORDER BY COALESCE(last_updated_ts, 0) ASC" if "last_updated_ts" in common else ""
        conn.execute(f'INSERT OR REPLACE INTO "{table}" ({cols}) SELECT {exprs} FROM "{old}"{order}')
    else:
        conn.execute(f'INSERT INTO "{table}" ({cols}) SELECT {cols} FROM "{old}"')
    # Keep the AUTOINCREMENT counter, so ids of deleted rows are never reused.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone():
        seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (old,)).fetchone()
        if seq is not None:
            conn.execute("DELETE FROM sqlite_sequence WHERE name=?", (table,))
            conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, seq[0]))
    conn.execute(f'DROP TABLE "{old}"')        # also drops the old table's indexes


def upgrade(conn: sqlite3.Connection) -> None:
    statements = _split(_SQL.read_text())
    ref = sqlite3.connect(":memory:")
    try:
        for stmt in statements:
            ref.execute(stmt)
        tables = {name: sql for name, sql in ref.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        want = {t: _shape(ref, t) for t in tables}
    finally:
        ref.close()

    for table, create_sql in tables.items():
        have = _shape(conn, table)
        if have == want[table]:
            continue
        want_cols, have_cols = want[table][0], have[0]
        only_missing_trailing = (have_cols == want_cols[:len(have_cols)]
                                 and have[1:] == want[table][1:])
        if only_missing_trailing:
            for col in want_cols[len(have_cols):]:
                conn.execute(f'ALTER TABLE "{table}" ADD COLUMN {_column_decl(col)}')
        else:
            _rebuild(conn, table, create_sql, [c[0] for c in want_cols])

    # Rebuilt tables lost their indexes; the baseline statements are idempotent.
    for stmt in statements:
        conn.execute(stmt)

    # Legacy factor-only overrides → explicit hard-rule modes.
    conn.execute(
        """UPDATE user_corrections SET mode = CASE
               WHEN correction_factor >= 2.0 THEN 'always-allow'
               WHEN correction_factor <= 0.5 THEN 'always-throttle'
               ELSE NULL END
           WHERE mode IS NULL AND observation_count > 0 AND correction_factor != 1.0""")
