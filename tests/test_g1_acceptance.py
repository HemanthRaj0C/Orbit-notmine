"""
tests/test_g1_acceptance.py
───────────────────────────
Independent acceptance checks for G1 (data layer), written by the tester, not
the implementer. They target gaps found by mutation testing and merge-day risks:

  * a second migrator that read the version BEFORE another process migrated
    must skip the steps already applied (in-transaction user_version recheck)
  * a v2 DB stays usable by the pre-versioning code (old executescript + ALTERs)
  * copies of the real databases on this machine migrate without row loss
    (skipped when they are not present, e.g. in CI)
  * every config value shipped on main / used on this machine still validates
  * daemon process matching: both names, never editors / grep / pytest /
    a recycled PID running something else
  * every release reason used by the code is a known reason
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from storage import migrations as M
from storage.db import get_connection, schema_version

ROOT = Path(__file__).resolve().parent.parent
REAL_RUNTIME = Path("/home/hemanth/Ccp_CSBS/powerlayer/data/runtime")
REAL_CONFIG = Path("/home/hemanth/Ccp_CSBS/powerlayer/config.yaml")


# ── Migrations ────────────────────────────────────────────────────────────────

def test_late_migrator_skips_steps_another_process_already_applied(tmp_path, monkeypatch):
    """
    Process A reads user_version (0), then process B migrates the DB fully,
    then A takes the write lock. A must notice inside its transaction that the
    work is done; re-running a non-idempotent migration would fail or damage.
    """
    db = tmp_path / "race.db"
    calls = []

    def m1(conn):
        calls.append(1)
        conn.execute("CREATE TABLE t (x INTEGER)")          # NOT idempotent
        conn.execute("INSERT INTO t VALUES (1)")

    def m2(conn):
        calls.append(2)
        conn.execute("ALTER TABLE t ADD COLUMN y INTEGER")  # NOT idempotent

    migs = [M.Migration(1, "one", func=m1), M.Migration(2, "two", func=m2)]
    a = sqlite3.connect(db, isolation_level=None)
    a.execute("CREATE TABLE seed (v)")
    a.execute("INSERT INTO seed VALUES (1)")                # has data → backup path runs

    real_has_data = M._has_data

    def has_data_then_race(conn):
        # Runs after A read `before`; B migrates the whole DB right now.
        b = sqlite3.connect(db, isolation_level=None)
        try:
            M.migrate(b, None, migrations=migs)
        finally:
            b.close()
        return real_has_data(conn)

    monkeypatch.setattr(M, "_has_data", has_data_then_race)
    before, after = M.migrate(a, db, migrations=migs)
    assert (before, after) == (0, 2)
    assert calls == [1, 2], f"migrations applied twice: {calls}"
    assert a.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1
    a.close()
    # the backup (if any) is never an already-migrated copy under the old name
    for bak in tmp_path.glob("race.db.bak-v*"):
        c = sqlite3.connect(bak)
        assert c.execute("PRAGMA user_version").fetchone()[0] == 0
        c.close()


def test_v2_db_still_opens_with_the_pre_versioning_code_path(tmp_path):
    """Rollback safety: main's get_connection ran executescript(schema.sql) + ALTERs."""
    db = tmp_path / "v2.db"
    get_connection(db).close()
    old = sqlite3.connect(db, isolation_level=None)
    old.executescript((ROOT / "storage" / "migrations" / "001_baseline.sql").read_text(encoding="utf-8"))
    old.execute("""INSERT INTO daemon_health (id, pid, started_ts, last_cycle_ts, cycle, shadow_mode,
                       capabilities, throttled_apps, battery_pct, on_ac, errors, message)
                   VALUES (1, 1, 1, 1, 1, 1, '{}', '[]', 50, 0, 0, NULL)
                   ON CONFLICT(id) DO UPDATE SET cycle = excluded.cycle""")
    old.execute("INSERT INTO events (timestamp, app_name, event_type, net_bytes) VALUES (1, 'x', 'idle', NULL)")
    old.close()
    c = get_connection(db)
    assert schema_version(c) == M.latest_version()
    assert c.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    c.close()


def _table_digest(conn: sqlite3.Connection, table: str, cols: list[str]) -> tuple[int, str]:
    q = ", ".join(f'"{c}"' for c in cols)
    rows = conn.execute(f'SELECT {q} FROM "{table}" ORDER BY {q}').fetchall()
    return len(rows), hashlib.sha256(repr(rows).encode()).hexdigest()


@pytest.mark.parametrize("name", ["sandbox.db", "powerlayer.db", "demo.db",
                                  "sandbox.pre-review-fixes.db"])
def test_copy_of_a_real_db_migrates_without_row_loss(tmp_path, name):
    src = REAL_RUNTIME / name
    if not src.exists():
        pytest.skip(f"{src} not on this machine")
    db = tmp_path / name
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
    d = sqlite3.connect(db)
    s.backup(d)                                  # consistent copy of a live WAL DB
    s.close()
    tables = [r[0] for r in d.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    before = {t: _table_digest(d, t, [r[1] for r in d.execute(f'PRAGMA table_info("{t}")')])
              for t in tables}
    cols = {t: [r[1] for r in d.execute(f'PRAGMA table_info("{t}")')] for t in tables}
    seq_before = dict(d.execute("SELECT name, seq FROM sqlite_sequence").fetchall()) \
        if d.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone() else {}
    d.close()

    c = get_connection(db)
    try:
        assert schema_version(c) == M.latest_version()
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        for t in tables:
            assert _table_digest(c, t, cols[t]) == before[t], t
        seq_after = dict(c.execute("SELECT name, seq FROM sqlite_sequence").fetchall())
        for t, s_ in seq_before.items():
            assert seq_after.get(t) == s_, f"AUTOINCREMENT counter of {t} changed"
    finally:
        c.close()
    fresh = get_connection(tmp_path / "fresh.db")
    try:
        def shape(conn):
            return {r[0]: [tuple(x) for x in conn.execute(f'PRAGMA table_info("{r[0]}")')]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                          "AND name NOT LIKE 'sqlite_%'")}
        c = sqlite3.connect(db)
        assert shape(c) == shape(fresh)
        c.close()
    finally:
        fresh.close()


# ── Config ────────────────────────────────────────────────────────────────────

def _main_config_text() -> str | None:
    try:
        return subprocess.run(["git", "-C", str(ROOT), "show", "main:config.yaml"],
                              capture_output=True, text=True, timeout=10, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def test_mains_shipped_config_is_still_valid(tmp_path):
    from core.config import errors, load_config
    text = _main_config_text()
    if not text:
        pytest.skip("git/main not available")
    p = tmp_path / "config.yaml"
    p.write_text(text)
    _, problems = load_config(p)
    assert errors(problems) == []
    assert [str(x) for x in problems] == []          # not even unknown-key warnings


def test_this_machines_config_still_starts_the_daemon():
    from core.config import ConfigWatcher
    if not REAL_CONFIG.exists():
        pytest.skip("no local config.yaml")
    w = ConfigWatcher(REAL_CONFIG, strict=True)       # raises ConfigError if it would refuse
    assert w.error is None


# ── Process matching ──────────────────────────────────────────────────────────

@pytest.mark.linux_only("checks scripts/orbit-procs.sh (bash) against the Python rule")
@pytest.mark.parametrize("argv, expected", [
    (["/usr/bin/grep", "powerlayer_daemon"], False),
    (["grep", "-f", "tools/orbit_daemon.py"], False),
    (["python3", "-m", "pytest", "tests/test_rename.py"], False),
    (["python3", "-c", "print('tools/orbit_daemon.py')"], False),
    (["less", "/x/tools/powerlayer_daemon.py"], False),
    (["code", "tools/orbit_daemon.py"], False),
    (["python3", "tools/orbit_daemon.py.bak"], False),
    (["python3", "/x/tools/not_orbit_daemon.py"], False),
    (["/x/.venv/bin/python3.14", "-u", "/x/tools/powerlayer_daemon.py", "--live", "--db", "y"], True),
])
def test_daemon_matching_rejects_lookalikes(argv, expected):
    from core.paths import is_daemon_cmdline
    assert is_daemon_cmdline(argv) is expected
    r = subprocess.run(["bash", "-c", f'source "{ROOT}/scripts/orbit-procs.sh"; '
                                      'orbit_args_are_daemon "$@"', "_", *argv])
    assert (r.returncode == 0) is expected


@pytest.mark.linux_only("/proc/<pid>/cmdline + scripts/orbit-procs.sh (bash)")
def test_recycled_pid_running_something_else_is_not_a_daemon(tmp_path):
    """A stale daemon.pid whose PID now runs another python script must not be signalled."""
    from core.paths import is_daemon_cmdline
    script = tmp_path / "other.py"
    script.write_text("import time\ntime.sleep(30)\n")
    p = subprocess.Popen([sys.executable, str(script)])
    try:
        time.sleep(0.2)
        argv = Path(f"/proc/{p.pid}/cmdline").read_bytes().decode().split("\0")
        assert is_daemon_cmdline(argv) is False
        r = subprocess.run(["bash", "-c", f'source "{ROOT}/scripts/orbit-procs.sh"; '
                                          f'orbit_pid_is_daemon {p.pid}'])
        assert r.returncode == 1
        r = subprocess.run(["bash", "-c", f'source "{ROOT}/scripts/orbit-procs.sh"; '
                                          'orbit_pid_is_daemon 999999999'])
        assert r.returncode == 1
    finally:
        p.kill()
        p.wait()


# ── Release reasons ───────────────────────────────────────────────────────────

def test_every_release_reason_in_the_code_is_known():
    from enforcer.audit import RELEASE_REASONS, release_reason_for
    src = "\n".join((ROOT / f).read_text(encoding="utf-8") for f in
                    ("core/daemon.py", "enforcer/__init__.py", "tools/orbit_daemon.py"))
    used = set(re.findall(r'(?:release|release_all|shadow_release|shadow_release_all|teardown|'
                          r'close_orphans)\([^)]*?"([a-z_]+)"', src))
    assert used, "no release reasons found"
    assert used <= RELEASE_REASONS, used - RELEASE_REASONS
    for decision_reason, expected in [
        ("foreground app", "foreground"), ("playing audio", "audio"), ("fullscreen", "fullscreen"),
        ("user override: always-allow", "manual"), ("whitelisted: zen is always protected", "policy"),
        ("model: active_needed  conf=0.99", "policy"), (None, "policy"),
    ]:
        assert release_reason_for(decision_reason) == expected
