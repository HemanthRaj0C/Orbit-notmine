"""
storage/migrations
──────────────────
Versioned schema migrations for Orbit's SQLite databases.

* The schema version lives in `PRAGMA user_version` (0 = created before
  versioning existed).
* A migration is `NNN_name.sql`, `NNN_name.py` (with `upgrade(conn)`), or both
  with the same number (the SQL runs first, then `upgrade`). Numbers start at
  001 and must be contiguous.
* Each migration runs inside ONE `BEGIN IMMEDIATE` transaction together with
  the `PRAGMA user_version = N` that stamps it. The version is re-read inside
  the transaction, so the daemon, the CLI and the tray can open the same DB at
  the same moment: whoever gets the write lock first migrates, the others see
  the new version and skip.
* A failed migration rolls back completely and leaves user_version unchanged
  (`MigrationError`).
* A DB whose version is newer than the newest migration this code knows is
  refused (`SchemaTooNewError`): an old Orbit must never write to it.
* Before migrating a DB that already holds data, a consistent copy is taken
  with the SQLite backup API (safe while other processes write in WAL mode):
  `<db>.bak-v<from>`. Only the newest `BACKUPS_KEPT` backups per DB are kept.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent
BACKUPS_KEPT = 2
_NAME_RE = re.compile(r"^(\d{3})_([a-z0-9_]+)\.(sql|py)$")


class MigrationError(RuntimeError):
    """A migration failed (rolled back) or the migration set is broken."""


class SchemaTooNewError(MigrationError):
    """The DB was written by a newer Orbit than this one (downgrade protection)."""


@dataclass
class Migration:
    version: int
    name: str
    sql: Path | None = None
    py: Path | None = None
    func: Callable[[sqlite3.Connection], None] | None = None   # tests: in-memory migrations

    @property
    def label(self) -> str:
        return f"{self.version:03d}_{self.name}"

    def apply(self, conn: sqlite3.Connection) -> None:
        """Run the migration on `conn` (caller owns the transaction)."""
        if self.sql is not None:
            for stmt in split_sql(self.sql.read_text()):
                conn.execute(stmt)
        if self.py is not None:
            spec = importlib.util.spec_from_file_location(f"orbit_migration_{self.label}", self.py)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)          # type: ignore[union-attr]
            mod.upgrade(conn)
        if self.func is not None:
            self.func(conn)


def split_sql(text: str) -> list[str]:
    """
    Split a SQL script into single statements.

    `executescript()` can't be used: it COMMITs any open transaction first,
    which would break the one-transaction-per-migration guarantee. Uses
    sqlite3.complete_statement, so semicolons inside comments/strings are fine.
    """
    out: list[str] = []
    buf = ""
    for line in text.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            out.append(buf.strip())
            buf = ""
    rest = "\n".join(l for l in buf.splitlines() if not l.strip().startswith("--")).strip()
    if rest:
        raise MigrationError(f"incomplete SQL statement at end of script: {rest[:80]!r}")
    return out


def discover(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    """All migrations in `directory`, ordered by version (contiguous from 1)."""
    found: dict[int, Migration] = {}
    for f in sorted(directory.iterdir()):
        m = _NAME_RE.match(f.name)
        if not m:
            continue
        version, name, ext = int(m.group(1)), m.group(2), m.group(3)
        mig = found.setdefault(version, Migration(version, name))
        if mig.name != name:
            raise MigrationError(f"two migrations numbered {version:03d}: {mig.name} and {name}")
        setattr(mig, ext, f)
    versions = sorted(found)
    if versions != list(range(1, len(versions) + 1)):
        raise MigrationError(f"migration numbers must be contiguous from 001, got {versions}")
    return [found[v] for v in versions]


def latest_version(migrations: list[Migration] | None = None) -> int:
    migs = discover() if migrations is None else migrations
    return migs[-1].version if migs else 0


def schema_version(conn: sqlite3.Connection) -> int:
    """The DB's schema version (PRAGMA user_version; 0 = unversioned)."""
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


# ── Backups ──────────────────────────────────────────────────────────────────

def _has_data(conn: sqlite3.Connection) -> bool:
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    for t in tables:
        if conn.execute(f'SELECT 1 FROM "{t}" LIMIT 1').fetchone():
            return True
    return False


def backup_path(db_path: Path, version: int) -> Path:
    return db_path.with_name(f"{db_path.name}.bak-v{version}")


def _list_backups(db_path: Path) -> list[Path]:
    pat = re.compile(re.escape(db_path.name) + r"\.bak-v\d+$")
    return [p for p in db_path.parent.iterdir() if pat.match(p.name)]


def backup_database(conn: sqlite3.Connection, db_path: Path, keep: int = BACKUPS_KEPT,
                    latest: int | None = None, expect: int | None = None) -> Path | None:
    """
    Consistent copy of the DB behind `conn` → `<db>.bak-v<version of the copy>`.

    The version is read from the COPY, not from `conn` before copying, so a
    second process that races us can never store an already-migrated copy
    under the old version's name. Returns None (and keeps nothing) if the copy
    is already at the latest version, or is not at `expect` (another process
    started migrating meanwhile; it made its own backup of the old version).
    """
    db_path = Path(db_path)
    tmp = db_path.with_name(f".{db_path.name}.bak-{os.getpid()}.tmp")
    dst = sqlite3.connect(str(tmp))
    try:
        conn.backup(dst)
        version = schema_version(dst)
    finally:
        dst.close()
    if version >= (latest_version() if latest is None else latest) or \
            (expect is not None and version != expect):
        tmp.unlink(missing_ok=True)
        return None
    final = backup_path(db_path, version)
    os.replace(tmp, final)
    # Rotation: keep only the newest `keep` backups of this DB.
    backups = sorted(_list_backups(db_path), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in backups[keep:]:
        try:
            old.unlink()
        except OSError as exc:
            logger.warning("Could not remove old backup %s: %s", old, exc)
    logger.info("Backed up %s (schema v%d) to %s", db_path, version, final)
    return final


# ── Runner ───────────────────────────────────────────────────────────────────

def migrate(conn: sqlite3.Connection, db_path: Path | str | None = None,
            migrations: list[Migration] | None = None) -> tuple[int, int]:
    """
    Bring the DB behind `conn` (an autocommit connection) to the latest schema.
    Returns (version_before, version_after). Raises SchemaTooNewError or
    MigrationError; on failure nothing of the failed migration is kept.
    """
    migs = discover() if migrations is None else migrations
    latest = latest_version(migs)
    where = str(db_path) if db_path else "database"
    before = schema_version(conn)
    if before > latest:
        raise SchemaTooNewError(
            f"{where} has schema v{before}, but this Orbit only knows schemas up to v{latest}. "
            f"It was written by a newer Orbit; refusing to open it so it is not damaged. "
            f"Update Orbit, or restore an older backup ({Path(where).name}.bak-v*).")
    if before == latest:
        return before, before

    if db_path is not None and _has_data(conn):
        try:
            backup_database(conn, Path(db_path), latest=latest, expect=before)
        except (OSError, sqlite3.Error) as exc:
            raise MigrationError(f"could not back up {where} before migrating: {exc}") from exc

    for mig in migs:
        if mig.version <= before:
            continue
        conn.execute("BEGIN IMMEDIATE")
        current = schema_version(conn)
        try:
            if current >= mig.version:           # another process got here first
                conn.execute("COMMIT")
                continue
            mig.apply(conn)
            conn.execute(f"PRAGMA user_version = {int(mig.version)}")
            conn.execute("COMMIT")
        except BaseException as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise MigrationError(
                f"schema migration {mig.label} failed on {where}: {exc}. "
                f"Nothing was changed; the database is still at schema v{current}.") from exc
        logger.info("Migrated %s to schema v%d (%s)", where, mig.version, mig.label)
    return before, schema_version(conn)
