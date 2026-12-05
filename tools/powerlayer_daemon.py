"""
tools/powerlayer_daemon.py
──────────────────────────
Orbit daemon entry point (systemd runs this; see scripts/orbit.service).

Usage:
  python tools/powerlayer_daemon.py                    # mode from state.json / config.yaml
  python tools/powerlayer_daemon.py --live             # default to enforcement
  python tools/powerlayer_daemon.py --shadow           # default to shadow (log only)
  python tools/powerlayer_daemon.py --verbose          # print per-app decisions
  python tools/powerlayer_daemon.py --once             # one cycle, then exit
  python tools/powerlayer_daemon.py --cleanup          # undo leftover restrictions and exit

Mode precedence: the tray / `orbit mode` toggle (data/runtime/state.json)
> --live/--shadow > config.yaml `shadow_mode`.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from core.config import ConfigWatcher          # noqa: E402
from core.paths import MODEL_PATH, resolve      # noqa: E402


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
    args = ap.parse_args(argv)

    watcher = ConfigWatcher()
    cfg = watcher.config
    db_path = resolve(args.db or cfg["storage"]["db_path"])

    from core.daemon import InstanceLock, OrbitDaemon, setup_logging
    setup_logging(cfg, verbose=args.verbose)

    if args.cleanup:
        from enforcer import cleanup_database
        n = cleanup_database(db_path, cfg)
        print(f"Orbit cleanup: undid {n} restriction(s).")
        return 0

    if not MODEL_PATH.exists():
        print(f"Error: model not found at {MODEL_PATH}. Run scripts/train_base_model.py first.",
              file=sys.stderr)
        return 1

    lock = InstanceLock()
    if not lock.acquire():
        print("Orbit daemon is already running (data/runtime/daemon.lock is held).", file=sys.stderr)
        return 1
    try:
        cli_shadow = False if args.live else True if args.shadow else None
        daemon = OrbitDaemon(db_path, cli_shadow=cli_shadow, interval=args.interval,
                             verbose=args.verbose, config_watcher=watcher)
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
