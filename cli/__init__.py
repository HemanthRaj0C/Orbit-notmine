"""
cli/__init__.py
───────────────
Orbit command-line interface.

Usage:
  python -m orbit status                       # live dashboard
  python -m orbit explain dropbox              # why was dropbox throttled?
  python -m orbit override spotify --always-allow
  python -m orbit override updater --always-throttle
  python -m orbit override dropbox --reset
  python -m orbit report                       # last 24h summary
  python -m orbit report --hours 48

Can also be called directly:
  python cli/__init__.py status
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from cli.commands import (cmd_status, cmd_explain, cmd_override, cmd_report, cmd_mode, cmd_purge,
                          cmd_history, cmd_context)


from core.paths import resolve  # noqa: E402

# <project>/data/runtime/sandbox.db; on Windows %LOCALAPPDATA%\Orbit\sandbox.db (core.paths.resolve)
DEFAULT_DB = resolve("data/runtime/sandbox.db")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orbit",
        description="Orbit — Adaptive Linux Battery Manager",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  orbit status
  orbit explain dropbox
  orbit override spotify --always-allow
  orbit override updater --always-throttle
  orbit override dropbox --reset
  orbit report
  orbit report --hours 48
  orbit history
  orbit history zen --limit 50
  orbit context
        """,
    )

    parser.add_argument(
        "--db", type=Path, default=DEFAULT_DB,
        help=f"Path to SQLite database (default: {DEFAULT_DB})",
        metavar="PATH",
    )

    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    # ── status ────────────────────────────────────────────────────────────────
    p_status = sub.add_parser(
        "status",
        help="Live dashboard: running processes, model decisions, system health",
    )
    p_status.add_argument(
        "--limit", type=int, default=15,
        help="Max rows to show per section (default: 15)",
    )

    # ── explain ───────────────────────────────────────────────────────────────
    p_explain = sub.add_parser(
        "explain",
        help="Show full reasoning for every decision made about an app",
    )
    p_explain.add_argument(
        "app", metavar="APP_NAME",
        help="Process name to explain (e.g. dropbox, spotify, code)",
    )
    p_explain.add_argument(
        "--limit", type=int, default=10,
        help="Max decisions to show (default: 10)",
    )

    # ── override ──────────────────────────────────────────────────────────────
    p_override = sub.add_parser(
        "override",
        help="Set a per-app user preference (takes effect immediately)",
    )
    p_override.add_argument(
        "app", metavar="APP_NAME",
        help="Process name to configure",
    )
    mode_group = p_override.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--always-allow", dest="mode", action="store_const", const="always-allow",
        help="Never throttle this app (hard rule, beats the model)",
    )
    mode_group.add_argument(
        "--always-throttle", dest="mode", action="store_const", const="always-throttle",
        help="Throttle this app whenever it is in the background (hard rule)",
    )
    mode_group.add_argument(
        "--reset", dest="mode", action="store_const", const="reset",
        help="Remove override — let the model decide again",
    )

    # ── report ────────────────────────────────────────────────────────────────
    p_report = sub.add_parser(
        "report",
        help="Battery savings and throttle activity summary",
    )
    p_report.add_argument(
        "--hours", type=int, default=24,
        help="Time window to summarise (default: 24h)",
    )

    # ── history ───────────────────────────────────────────────────────────────
    p_hist = sub.add_parser("history", help="Restriction history: when each app was slowed, "
                                            "for how long, and why it was released")
    p_hist.add_argument("app", nargs="?", default=None, metavar="APP_NAME",
                        help="only this app (case-insensitive)")
    p_hist.add_argument("--limit", type=int, default=20, help="Max rows (default: 20)")

    # ── context ───────────────────────────────────────────────────────────────
    sub.add_parser("context", help="Debug: current signals (power, idle, focus, PSI, network) "
                                   "and cgroup pressure of restricted units (observation only)")

    # ── mode ──────────────────────────────────────────────────────────────────
    p_mode = sub.add_parser("mode", help="Show or set enforcement mode (shadow/live/pause/resume)")
    p_mode.add_argument("mode", nargs="?", choices=["shadow", "live", "pause", "resume"])

    # ── purge ─────────────────────────────────────────────────────────────────
    p_purge = sub.add_parser("purge", help="Delete recorded usage history: events, decisions, "
                                           "restriction, focus and context records (privacy)")
    p_purge.add_argument("--older-than", type=int, default=None, metavar="DAYS",
                         help="Only delete data older than DAYS days")
    p_purge.add_argument("--yes", action="store_true", help="Confirm deletion")

    # ── benchmark ─────────────────────────────────────────────────────────────
    p_bench = sub.add_parser(
        "benchmark",
        help="Run A/B battery benchmark test comparing baseline and Orbit active states",
    )
    p_bench.add_argument(
        "--duration", type=int, default=10,
        help="Duration of each phase in minutes (default: 10)",
    )
    p_bench.add_argument(
        "--sample-interval", type=int, default=30,
        help="Battery sampling interval in seconds (default: 30)",
    )
    p_bench.add_argument(
        "--skip-baseline", action="store_true",
        help="Skip baseline phase (only measure Orbit active phase)",
    )
    p_bench.add_argument(
        "--report-only", action="store_true",
        help="Re-generate report from saved JSON results (no new measurement)",
    )

    return parser


def main(argv: list[str] | None = None) -> None:
    if sys.platform == "win32":
        # Piped / redirected output on Windows defaults to the ANSI code page,
        # which can't encode the box-drawing and ✓/✗ characters.
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError):
                pass
    parser = build_parser()
    args   = parser.parse_args(argv)
    db     = args.db

    if args.command == "status":
        cmd_status(db, limit=args.limit)
    elif args.command == "explain":
        cmd_explain(db, app_name=args.app, limit=args.limit)
    elif args.command == "override":
        cmd_override(db, app_name=args.app, mode=args.mode)
    elif args.command == "report":
        cmd_report(db, hours=args.hours)
    elif args.command == "history":
        cmd_history(db, app_name=args.app, limit=args.limit)
    elif args.command == "context":
        cmd_context(db)
    elif args.command == "mode":
        cmd_mode(args.mode)
    elif args.command == "purge":
        cmd_purge(db, args.older_than, args.yes)
    elif args.command == "benchmark":
        # Call benchmark's main with custom parameter array
        from evaluation.benchmark import main as run_bench
        bench_args = ["--db", str(db)]
        bench_args += ["--duration", str(args.duration)]
        bench_args += ["--sample-interval", str(args.sample_interval)]
        if args.skip_baseline:
            bench_args.append("--skip-baseline")
        if args.report_only:
            bench_args.append("--report-only")
        run_bench(bench_args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
