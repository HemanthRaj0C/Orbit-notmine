"""
tests/test_rename.py
────────────────────
Rename + hygiene (task 1.5):
  * powerlayer.db → orbit.db (WAL-safe copy, old file kept as .migrated)
  * tools/orbit_daemon.py with tools/powerlayer_daemon.py as a shim, and every
    stop/self-detection path recognising BOTH names (matching functions only;
    no real Orbit process is signalled)
  * cli/tray.py has no import-time side effects
  * the raw-cgroup default weight (50) is pinned
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from core.paths import DAEMON_SCRIPTS, LEGACY_PROD_DB, PROD_DB, is_daemon_cmdline
from storage.db import get_connection, legacy_db_path, migrate_legacy_db_name, schema_version

ROOT = Path(__file__).resolve().parent.parent
def needs_bash(fn):
    """bash + Linux process tools (on Windows `bash` may even be WSL's launcher)."""
    fn = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")(fn)
    return pytest.mark.linux_only("scripts/orbit-procs.sh / run_local.sh are bash + /proc")(fn)


# ── powerlayer.db → orbit.db ─────────────────────────────────────────────────

def test_production_db_is_orbit_db():
    assert PROD_DB.name == "orbit.db" and LEGACY_PROD_DB.name == "powerlayer.db"
    assert PROD_DB.parent == LEGACY_PROD_DB.parent
    for unit in ("orbit.service", "orbit-tray.service"):
        text = (ROOT / "scripts" / unit).read_text(encoding="utf-8")
        assert "orbit.db" in text and "powerlayer.db" not in text
    svc = (ROOT / "scripts" / "orbit.service").read_text(encoding="utf-8")
    assert "tools/orbit_daemon.py --db" in svc and "tools/orbit_daemon.py --cleanup" in svc
    assert "RestartPreventExitStatus=2 3" in svc
    inst = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert 'data/runtime/orbit.db" "\\$@"' in inst and "$PROJECT_ROOT/tools/powerlayer_daemon.py" not in inst


@pytest.mark.linux_only("renames powerlayer.db while a writer still has it open: POSIX allows that, "
                        "Windows does not (and Windows installs never had a powerlayer.db)")
def test_legacy_db_is_copied_with_uncheckpointed_wal_and_old_file_kept(tmp_path):
    old = tmp_path / "powerlayer.db"
    w = sqlite3.connect(old, isolation_level=None)
    w.execute("PRAGMA journal_mode=WAL")
    w.execute("PRAGMA wal_autocheckpoint=0")
    w.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, app_name TEXT)")
    w.executemany("INSERT INTO events (app_name) VALUES (?)", [(f"a{i}",) for i in range(500)])
    assert (tmp_path / "powerlayer.db-wal").stat().st_size > 0     # rows only in the WAL
    new = tmp_path / "orbit.db"

    moved = migrate_legacy_db_name(new)
    w.close()
    assert moved == (old, tmp_path / "powerlayer.db.migrated")
    assert new.exists() and not old.exists()
    assert (tmp_path / "powerlayer.db.migrated").exists()          # never deleted
    c = sqlite3.connect(new)
    assert c.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 500
    c.close()
    kept = sqlite3.connect(tmp_path / "powerlayer.db.migrated")
    assert kept.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 500
    kept.close()
    assert migrate_legacy_db_name(new) is None                     # one-time


def test_legacy_rename_only_for_an_absent_orbit_db(tmp_path):
    (tmp_path / "powerlayer.db").write_bytes(b"")
    assert migrate_legacy_db_name(tmp_path / "sandbox.db") is None   # other names: never
    assert legacy_db_path(tmp_path / "sandbox.db") is None
    (tmp_path / "orbit.db").write_bytes(b"")
    assert migrate_legacy_db_name(tmp_path / "orbit.db") is None     # orbit.db exists: keep both
    assert (tmp_path / "powerlayer.db").exists()
    assert migrate_legacy_db_name(tmp_path / "x" / "orbit.db") is None


def test_daemon_start_migrates_the_old_db_then_opens_orbit_db(tmp_path):
    import tools.orbit_daemon as d
    old = tmp_path / "powerlayer.db"
    get_connection(old).close()
    c = sqlite3.connect(old)
    c.execute("INSERT INTO events (timestamp, app_name, event_type) VALUES (1, 'zen', 'idle')")
    c.commit()
    c.close()
    seen = {}

    def fake_daemon(db_path, **kw):
        seen["db"] = db_path
        seen["exists"] = Path(db_path).exists()
        m = MagicMock()
        m.stop_event.wait.return_value = None
        return m

    class Lock:
        def acquire(self):
            return True

        def release(self):
            pass

    with patch("core.daemon.InstanceLock", Lock), patch("core.daemon.setup_logging"), \
            patch("core.daemon.OrbitDaemon", side_effect=fake_daemon):
        assert d.main(["--shadow", "--once", "--db", str(tmp_path / "orbit.db")]) == 0
    assert seen == {"db": tmp_path / "orbit.db", "exists": True}
    assert (tmp_path / "powerlayer.db.migrated").exists() and not old.exists()
    conn = get_connection(tmp_path / "orbit.db")
    assert conn.execute("SELECT app_name FROM events").fetchall() == [("zen",)]
    assert schema_version(conn) >= 2
    conn.close()


def test_cleanup_uses_the_old_db_when_orbit_db_does_not_exist_yet(tmp_path):
    import tools.orbit_daemon as d
    get_connection(tmp_path / "powerlayer.db").close()
    with patch("enforcer.cleanup_database", return_value=0) as cd, \
            patch("core.daemon.setup_logging"):
        assert d.main(["--cleanup", "--db", str(tmp_path / "orbit.db")]) == 0
    assert cd.call_args[0][0] == tmp_path / "powerlayer.db"
    assert not (tmp_path / "orbit.db").exists()              # cleanup never renames


# ── Both daemon names ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("argv, expected", [
    (["/home/u/orbit/.venv/bin/python", "/home/u/orbit/tools/orbit_daemon.py", "--live"], True),
    (["/home/u/orbit/.venv/bin/python", "/home/u/orbit/tools/powerlayer_daemon.py", "--live",
      "--db", "/x/sandbox.db"], True),
    (["python3", "-u", "tools/orbit_daemon.py"], True),
    (["/usr/bin/python3.14", "tools/powerlayer_daemon.py", "--cleanup"], True),
    (["vim", "tools/orbit_daemon.py"], False),
    (["python3", "cli/tray.py", "--db", "orbit_daemon.py"], False),
    (["bash", "-c", "python tools/orbit_daemon.py"], False),
    (["python3", "tools/orbit_daemon.pyc"], False),
    ([], False),
])
def test_daemon_cmdline_matching_accepts_both_names(argv, expected):
    assert is_daemon_cmdline(argv) is expected
    assert is_daemon_cmdline(" ".join(argv)) is expected


@needs_bash
@pytest.mark.parametrize("argv, expected", [
    (["/x/.venv/bin/python", "/x/tools/orbit_daemon.py", "--live"], 0),
    (["/x/.venv/bin/python", "/x/tools/powerlayer_daemon.py", "--live"], 0),
    (["python3", "-u", "tools/orbit_daemon.py"], 0),
    (["vim", "tools/orbit_daemon.py"], 1),
    (["python3", "cli/tray.py", "orbit_daemon.py"], 1),
])
def test_run_local_matching_accepts_both_names(argv, expected):
    r = subprocess.run(["bash", "-c", 'source "$0"; orbit_args_are_daemon "$@"',
                        str(ROOT / "scripts" / "orbit-procs.sh"), *argv])
    assert r.returncode == expected


@pytest.fixture
def fake_daemons(tmp_path):
    """Two harmless sleeping python processes whose script names are the daemon names."""
    procs = []
    for name in DAEMON_SCRIPTS:
        script = tmp_path / "tools" / name
        script.parent.mkdir(exist_ok=True)
        script.write_text("import time\ntime.sleep(60)\n")
        procs.append(subprocess.Popen([sys.executable, str(script), "--live"]))
    time.sleep(0.2)
    yield procs
    for p in procs:          # only our own dummy children
        p.terminate()
        p.wait(timeout=10)


@needs_bash
def test_pid_matching_on_live_processes_with_either_name(fake_daemons):
    procs = fake_daemons
    for p in procs:
        r = subprocess.run(["bash", "-c", 'source "$0"; orbit_pid_is_daemon "$1"',
                            str(ROOT / "scripts" / "orbit-procs.sh"), str(p.pid)])
        assert r.returncode == 0, p.args
    r = subprocess.run(["bash", "-c", 'source "$0"; orbit_pid_is_daemon "$1"',
                        str(ROOT / "scripts" / "orbit-procs.sh"), str(os.getpid())])
    assert r.returncode == 1                                   # pytest itself is not a daemon


@pytest.mark.linux_only("evaluation/benchmark reads /proc/<pid>/cmdline (the benchmark is Linux-only)")
def test_benchmark_local_pid_recognises_both_names_but_not_a_recycled_pid(fake_daemons, tmp_path):
    from evaluation import benchmark
    pidfile = tmp_path / "daemon.pid"
    with patch.object(benchmark, "DAEMON_PID", pidfile):
        for p in fake_daemons:
            pidfile.write_text(f"{p.pid}\n")
            assert benchmark._local_pid() == p.pid
        pidfile.write_text(f"{os.getpid()}\n")                  # stale PID file, reused PID
        assert benchmark._local_pid() is None


def test_run_local_uses_the_new_entry_point_and_checks_the_pid():
    text = (ROOT / "run_local.sh").read_text(encoding="utf-8")
    assert "tools/powerlayer_daemon.py" not in text
    assert text.count("tools/orbit_daemon.py") == 2
    assert 'source "$PROJECT_ROOT/scripts/orbit-procs.sh"' in text
    assert 'orbit_pid_is_daemon "$(cat "$DAEMON_PID")"' in text


def test_self_detection_hides_both_daemon_names():
    from collector.appid import ProcInfo, group_apps
    from core.daemon import _SELF_MARKERS
    from core.paths import PROJECT_ROOT as R
    s = "/user.slice/user-1000.slice/session-3.scope"
    procs = [ProcInfo(10, 1, "python3", 1000, 1.0, cgroup=s, cmdline=f"python3 {R}/tools/orbit_daemon.py"),
             ProcInfo(11, 1, "python3", 1000, 1.0, cgroup=s,
                      cmdline=f"python3 {R}/tools/powerlayer_daemon.py --live"),
             ProcInfo(12, 1, "dropbox", 1000, 1.0, cgroup=s)]
    apps = group_apps(procs, my_uid=1000, self_markers=_SELF_MARKERS)
    assert [a.name for a in apps.values()] == ["dropbox"]


def test_old_entry_point_is_a_working_shim():
    shim = ROOT / "tools" / "powerlayer_daemon.py"
    assert len(shim.read_text().strip().splitlines()) <= 3
    r = subprocess.run([sys.executable, str(shim), "--help"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "Orbit adaptive battery daemon" in r.stdout


def test_shim_propagates_the_exit_code(tmp_path):
    cfg = tmp_path / "bad.yaml"
    cfg.write_text("policy:\n  throttle_votes: 0\n")
    r = subprocess.run([sys.executable, str(ROOT / "tools" / "powerlayer_daemon.py"), "--once"],
                       env={**os.environ, "ORBIT_CONFIG": str(cfg), "ORBIT_RUNTIME_DIR": str(tmp_path)},
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and "policy.throttle_votes: 0 is out of range 1..100" in r.stderr


def test_orbit_model_is_the_class_and_old_name_is_an_alias():
    from model.base_model import OrbitModel, PowerLayerModel
    assert PowerLayerModel is OrbitModel and OrbitModel.__name__ == "OrbitModel"


def test_gitignore_ignores_agent_worktrees():
    assert ".claude/" in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()


# ── Hygiene ──────────────────────────────────────────────────────────────────

def test_importing_the_tray_creates_no_files(tmp_path):
    """cli/tray.py used to create data/runtime/ and open tray_debug.log at import time."""
    code = ("import sys, logging; sys.path.insert(0, sys.argv[1]); import cli.tray as t; "
            "print(t._DEBUG_LOG); "
            "print(any(isinstance(h, logging.FileHandler) for h in t.logger.handlers))")
    fake_root = tmp_path / "proj"
    shutil.copytree(ROOT / "cli", fake_root / "cli")
    shutil.copytree(ROOT / "core", fake_root / "core")
    r = subprocess.run([sys.executable, "-c", code, str(fake_root)], capture_output=True, text=True,
                       timeout=60, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert r.returncode == 0, r.stderr
    log_path, has_file_handler = r.stdout.split()
    assert has_file_handler == "False"
    assert not (fake_root / "data").exists()
    assert Path(log_path) == fake_root / "data" / "runtime" / "tray_debug.log"


def test_tray_logging_is_attached_once_when_started(tmp_path):
    import cli.tray as t
    with patch.object(t, "_LOG_DIR", tmp_path / "rt"), patch.object(t, "_DEBUG_LOG", tmp_path / "rt" / "d.log"):
        before = list(t.logger.handlers)
        try:
            t._setup_logging()
            t._setup_logging()
            added = [h for h in t.logger.handlers if h not in before]
            assert len(added) == 2 and (tmp_path / "rt" / "d.log").exists()
        finally:
            for h in t.logger.handlers[:]:
                if h not in before:
                    t.logger.removeHandler(h)
                    h.close()


def test_raw_cgroup_backend_default_weight_is_50(tmp_path):
    """Pins the raw-cgroup fallback's default throttle weight (half of the kernel's 100)."""
    from enforcer import cgroup
    assert cgroup._THROTTLED_CPU_WEIGHT == 50
    enf = cgroup.CgroupEnforcer({"enforcer": {"cgroup_root": str(tmp_path / "orbit")}})
    assert enf._cpu_weight == 50
    enf2 = cgroup.CgroupEnforcer({"enforcer": {"cgroup_root": str(tmp_path / "o"),
                                               "cpu_throttle_weight": 30}})
    assert enf2._cpu_weight == 30


def test_shipped_config_uses_weight_50_and_the_orbit_log():
    from core.config import load_config
    cfg, _ = load_config(ROOT / "config.yaml")
    assert cfg["enforcer"]["cpu_throttle_weight"] == 50
    assert cfg["logging"]["log_file"] == "data/runtime/orbit.log"
