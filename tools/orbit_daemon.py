"""
tools/orbit_daemon.py
─────────────────────
Orbit daemon entry point (systemd runs this; see scripts/orbit.service).
(`tools/powerlayer_daemon.py` is a compatibility shim for one release.)

Usage:
  python tools/orbit_daemon.py                    # mode from state.json / config.yaml
  python tools/orbit_daemon.py --live             # default to enforcement
  python tools/orbit_daemon.py --shadow           # default to shadow (log only)
  python tools/orbit_daemon.py --verbose          # print per-app decisions
  python tools/orbit_daemon.py --once             # one cycle, then exit
  python tools/orbit_daemon.py --cleanup          # undo leftover restrictions and exit
  python tools/orbit_daemon.py --stop             # Windows: ask the running daemon to stop
                                                  # (it undoes its restrictions first)

Mode precedence: the tray / `orbit mode` toggle (data/runtime/state.json)
> --live/--shadow > config.yaml `shadow_mode`.

Exit codes: 0 ok · 1 already running / no model / --stop found no daemon ·
2 invalid config.yaml · 3 database schema problem (failed migration, or DB from
a newer Orbit) · 4 platform not supported.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.config import ConfigError, ConfigWatcher          # noqa: E402
from core.paths import DAEMON_PID, MODEL_PATH, resolve      # noqa: E402

logger = logging.getLogger("orbit.daemon")

EXIT_OK, EXIT_BUSY, EXIT_CONFIG, EXIT_DB, EXIT_UNSUPPORTED = 0, 1, 2, 3, 4


def _db_error(exc: Exception) -> int:
    logger.error("Database problem, not starting: %s", exc)
    print(f"Orbit: database problem, not starting:\n  {exc}", file=sys.stderr)
    return EXIT_DB


def _stop_daemon(timeout: float) -> int:
    """--stop: signal the platform's stop request and wait for the daemon to exit."""
    import time
    from orbit_platform import get_platform
    request = get_platform().request_stop
    if request is None:
        print("Orbit: --stop is for Windows; use `systemctl --user stop orbit` or "
              "`./run_local.sh stop`.", file=sys.stderr)
        return EXIT_BUSY
    if not request(DAEMON_PID):
        print("Orbit: no running daemon to stop.")
        return EXIT_BUSY
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        if not DAEMON_PID.exists():
            print("Orbit daemon stopped.")
            return EXIT_OK
        time.sleep(0.25)
    print(f"Orbit: the daemon did not stop within {timeout:.0f}s.", file=sys.stderr)
    return EXIT_BUSY


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Orbit adaptive battery daemon")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="default to enforcement")
    mode.add_argument("--shadow", action="store_true", help="default to shadow mode (log only)")
    ap.add_argument("--interval", type=int, default=None,
                    help="fixed poll interval in seconds (default: adaptive from config)")
    ap.add_argument("--db", default=None, help="SQLite database path")
    ap.add_argument("--verbose", "-v", action="store_true", help="print per-app decisions")
    ap.add_argument("--once", action="store_true", help="run a single cycle and exit")
    ap.add_argument("--cleanup", action="store_true",
                    help="undo all restrictions recorded in the DB and exit")
    ap.add_argument("--stop", action="store_true",
                    help="ask the running daemon to stop gracefully and wait (Windows; on Linux "
                         "use systemctl --user stop orbit / ./run_local.sh stop)")
    ap.add_argument("--timeout", type=float, default=20.0,
                    help="seconds --stop waits for the daemon to exit (default 20)")
    args = ap.parse_args(argv)

    from storage.db import MigrationError, legacy_db_path, migrate_legacy_db_name

    # Fail fast and readably on a platform that has no implementation yet
    # (e.g. Windows before Group 4) — before any log, lock or DB file is created.
    from orbit_platform import get_platform
    try:
        get_platform()
    except NotImplementedError as exc:
        print(f"Orbit: this platform is not supported yet ({exc}).", file=sys.stderr)
        return EXIT_UNSUPPORTED

    if args.stop:
        return _stop_daemon(args.timeout)

    if args.cleanup:
        # Undoing restrictions must work even with a broken config.yaml.
        watcher = ConfigWatcher()
        cfg = watcher.config
        db_path = resolve(args.db or cfg["storage"]["db_path"])
        from core.daemon import setup_logging
        setup_logging(cfg, verbose=args.verbose)
        from orbit_platform import get_platform
        legacy = legacy_db_path(db_path)
        if not db_path.exists() and legacy is not None and legacy.exists():
            db_path = legacy          # not migrated to orbit.db yet: clean the old file in place
        try:
            n = get_platform().cleanup_restrictions(db_path, cfg)
        except MigrationError as exc:
            return _db_error(exc)
        print(f"Orbit cleanup: undid {n} restriction(s).")
        return EXIT_OK

    try:
        watcher = ConfigWatcher(strict=True)
    except ConfigError as exc:
        print(f"Orbit: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    cfg = watcher.config
    db_path = resolve(args.db or cfg["storage"]["db_path"])

    from core.daemon import InstanceLock, OrbitDaemon, setup_logging
    setup_logging(cfg, verbose=args.verbose)

    if not MODEL_PATH.exists():
        print(f"Error: model not found at {MODEL_PATH}. Run scripts/train_base_model.py first.",
              file=sys.stderr)
        return EXIT_BUSY

    lock = InstanceLock()
    if not lock.acquire():
        held = getattr(lock, "name", None) or DAEMON_PID.with_suffix('.lock')
        print(f"Orbit daemon is already running ({held} is held).", file=sys.stderr)
        return EXIT_BUSY
    try:
        try:
            # We hold the single-instance lock, so nobody else writes the old file now.
            moved = migrate_legacy_db_name(db_path)
            if moved:
                logger.warning("Renamed database: copied %s to %s; the old file is kept as %s.",
                               moved[0], db_path, moved[1])
            cli_shadow = False if args.live else True if args.shadow else None
            daemon = OrbitDaemon(db_path, cli_shadow=cli_shadow, interval=args.interval,
                                 verbose=args.verbose, config_watcher=watcher)
        except MigrationError as exc:
            return _db_error(exc)
        daemon.install_signal_handlers()
        if args.once:
            daemon.setup()
            try:
                daemon.stop_event.wait(2.0)      # let cpu_percent accumulate a sample
                daemon.run_cycle()
            finally:
                daemon.teardown()
        else:
            daemon.run()
    finally:
        lock.release()
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
