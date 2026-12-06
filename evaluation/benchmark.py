"""
evaluation/benchmark.py
─────────────────────────────────────────────────────────────────────────────
Orbit A/B Battery Drain Benchmark

Measures the actual battery drain rate with and without Orbit active,
then produces a Markdown report with:
  • Drain rate (% per hour) in each phase
  • Estimated extra runtime gained per full charge
  • Throttle / release event counts
  • Most impactful apps (most throttling time saved)

How it works
────────────
Phase A (baseline)  — run for --duration-minutes with Orbit STOPPED
                       and collect raw battery readings from sysfs.
Phase B (active)    — restart Orbit, run for same duration, collect.

Both phases sample /sys/class/power_supply/BAT*/capacity every
--sample-interval seconds, then compute a linear regression slope
(% per second) to get a stable drain rate estimate free of short-term
noise.

Usage
─────
    python evaluation/benchmark.py                    # 10-min each phase
    python evaluation/benchmark.py --duration 20      # 20-min phases
    python evaluation/benchmark.py --skip-baseline    # only measure active phase
    python evaluation/benchmark.py --report-only      # just re-generate the report

Output
──────
    data/runtime/evaluation_report.md    (written automatically)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# ── Project root ───────────────────────────────────────────────────────────────
_HERE = Path(__file__).resolve().parent
_PROJECT_ROOT = _HERE.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from collector.battery import find_batteries, read_battery  # noqa: E402
from core.paths import DAEMON_PID, DAEMON_UNIT, is_daemon_cmdline  # noqa: E402
_REPORT_PATH = _PROJECT_ROOT / "data" / "runtime" / "evaluation_report.md"
_RESULTS_JSON = _PROJECT_ROOT / "data" / "runtime" / "benchmark_results.json"


# ─────────────────────────────────────────────────────────────────────────────
# Battery helpers
# ─────────────────────────────────────────────────────────────────────────────

def _find_battery() -> Optional[Path]:
    """First system battery (BAT0/BAT1/…); see collector/battery.py."""
    bats = find_batteries()
    return bats[0] if bats else None


def _read_battery_pct(bat_path: Path) -> Optional[float]:
    return read_battery([bat_path]).percent


# ─────────────────────────────────────────────────────────────────────────────
# Linear regression (least-squares slope)
# ─────────────────────────────────────────────────────────────────────────────

def _linreg_slope(xs: list[float], ys: list[float]) -> float:
    """Return dy/dx via ordinary least squares."""
    n = len(xs)
    if n < 2:
        return 0.0
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    num = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    den = sum((x - mean_x) ** 2 for x in xs)
    return num / den if den else 0.0


# ─────────────────────────────────────────────────────────────────────────────
# Measurement phase
# ─────────────────────────────────────────────────────────────────────────────

class ChargerConnected(RuntimeError):
    pass


def measure_phase(
    phase_name: str,
    duration_s: int,
    sample_interval: int,
    bat_path: Path,
    allow_ac: bool = False,
) -> dict:
    """
    Sample the battery every `sample_interval` s for `duration_s` s.

    Drain is the least-squares slope of the ENERGY counter (Wh) when the
    battery exposes energy_now/charge_now — far more precise than the integer
    `capacity` file, which moves in 1 % steps (a 10-minute phase often shows
    0–2 %, i.e. mostly quantisation noise).  Percent slope is reported too.
    Raises ChargerConnected if AC power appears mid-phase (unless allow_ac).
    """
    logger.info("[%s] Measuring for %ds (sample every %ds)…", phase_name, duration_s, sample_interval)

    samples: list[tuple[float, float]] = []        # (elapsed_s, percent)
    energy: list[tuple[float, float]] = []         # (elapsed_s, Wh)
    power_samples: list[float] = []                # W
    start = time.monotonic()
    deadline = start + duration_s

    while True:
        elapsed = time.monotonic() - start
        r = read_battery([bat_path])
        if r.on_ac and not allow_ac:
            raise ChargerConnected(f"{phase_name}: charger connected — measurement aborted")
        if r.percent is not None:
            samples.append((elapsed, r.percent))
        if r.energy_wh is not None:
            energy.append((elapsed, r.energy_wh))
        if r.power_w:
            power_samples.append(r.power_w)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(sample_interval, remaining))

    if len(samples) < 2:
        logger.warning("[%s] Too few samples (%d) — results unreliable.", phase_name, len(samples))
        return {"phase": phase_name, "drain_rate_pct_per_hour": None, "samples": samples}

    slope_pct = _linreg_slope([x for x, _ in samples], [y for _, y in samples])
    drain_pct_h = max(0.0, -slope_pct * 3600)
    drain_w = None
    if len(energy) >= 2:
        slope_wh = _linreg_slope([x for x, _ in energy], [y for _, y in energy])
        drain_w = max(0.0, -slope_wh * 3600)                   # Wh/s × 3600 = W
    avg_power_w = (sum(power_samples) / len(power_samples)) if power_samples else drain_w

    return {
        "phase":                   phase_name,
        "duration_s":              duration_s,
        "n_samples":               len(samples),
        "start_pct":               samples[0][1],
        "end_pct":                 samples[-1][1],
        "drain_rate_pct_per_hour": drain_pct_h,
        "drain_w":                 drain_w,
        "avg_power_w":             avg_power_w,
        "samples":                 samples,
        "ts":                      datetime.now().isoformat(),
    }


# ─────────────────────────────────────────────────────────────────────────────
# DB query helpers
# ─────────────────────────────────────────────────────────────────────────────

def _get_throttle_stats(db_path: Path, since_ts: int) -> dict:
    """Return throttle event counts and top apps from the action_log."""
    if not db_path.exists():
        return {}
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3)
        total = conn.execute(
            "SELECT COUNT(*) FROM action_log WHERE timestamp > ? AND action_taken='throttle'",
            (since_ts,),
        ).fetchone()[0]

        released = conn.execute(
            "SELECT COUNT(*) FROM action_log WHERE timestamp > ? AND action_taken='allow'",
            (since_ts,),
        ).fetchone()[0]

        top_rows = conn.execute(
            """SELECT app_name, COUNT(*) as cnt
               FROM action_log WHERE timestamp > ? AND action_taken='throttle'
               GROUP BY app_name ORDER BY cnt DESC LIMIT 5""",
            (since_ts,),
        ).fetchall()

        conn.close()
        return {
            "throttle_events": total,
            "allow_events":    released,
            "top_throttled":   [(r[0], r[1]) for r in top_rows],
        }
    except Exception as exc:
        logger.debug("DB query failed: %s", exc)
        return {}
    finally:
        if conn is not None:
            conn.close()          # also on errors (was leaked before)


# ─────────────────────────────────────────────────────────────────────────────
# Report generator
# ─────────────────────────────────────────────────────────────────────────────

def _fmt(value, spec: str = ".1f", missing: str = "?") -> str:
    """Format a number, or `missing` when it is None / not a number (short phases)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return missing
    return format(value, spec)


def generate_report(
    baseline: Optional[dict],
    active: Optional[dict],
    throttle_stats: dict,
) -> str:
    """Render the Markdown evaluation report."""

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [
        "# ⚡ Orbit — Evaluation Report",
        "",
        f"Generated: {now_str}",
        "",
        "---",
        "",
    ]

    # ── Summary banner ────────────────────────────────────────────────────────
    if baseline and active:
        b = baseline["drain_rate_pct_per_hour"]
        a = active["drain_rate_pct_per_hour"]

        if b and b > 0 and a is not None:
            improvement_pct = (b - a) / b * 100
            saved_pph = b - a
            # Estimate extra runtime from full charge (100%). A measured drain of
            # exactly 0 (short phase, 1 % capacity steps) has no finite runtime.
            extra_min = (100 / a - 100 / b) * 60 if a > 0 else None
            runtime_a = f"{100 / a:.1f}h" if a > 0 else "n/a (no measurable drain)"
            extra_str = f"**+{extra_min:.0f} min**" if extra_min is not None else "n/a"

            lines += [
                "## 🏆 Summary",
                "",
                f"| Metric | Baseline (no Orbit) | Active (Orbit ON) | Improvement |",
                f"|--------|---------------------|-------------------|-------------|",
                f"| Drain rate | **{b:.2f}% / hr** | **{a:.2f}% / hr** | **{improvement_pct:+.1f}%** |",
                f"| Est. runtime (full charge) | {100/b:.1f}h | {runtime_a} | {extra_str} |",
            ]

            if baseline.get("drain_w") and active.get("drain_w"):
                bw = baseline["drain_w"]
                aw = active["drain_w"]
                lines.append(
                    f"| Avg power draw | {bw:.2f}W | {aw:.2f}W | **{(bw-aw)/bw*100:.1f}%** |"
                )

            if extra_min is not None:
                lines += ["", f"**Battery life extended by approximately {extra_min:.0f} minutes per charge.**", ""]
            else:
                lines += ["", "**Phase B showed no measurable drain — run longer phases for a runtime estimate.**", ""]
        else:
            lines += [
                "## ⚠ Summary",
                "",
                "Could not compute improvement — one or both drain rates are zero or missing.",
                "This may mean the device is on AC power or the measurement period was too short.",
                "",
            ]
    else:
        lines += [
            "## ℹ Single-phase measurement",
            "",
            "Only one phase was measured. Run without `--skip-baseline` for a full A/B comparison.",
            "",
        ]

    # ── Phase details ─────────────────────────────────────────────────────────
    lines += ["---", "", "## 📊 Phase Details", ""]
    for phase in [baseline, active]:
        if not phase:
            continue
        pname = phase["phase"]
        lines += [f"### {pname}", ""]
        dur = phase.get("duration_s")
        lines += [
            f"- **Duration**: {_fmt(dur, 'd')}s "
            f"({_fmt(dur // 60 if isinstance(dur, int) else None, 'd')} min)",
            f"- **Start battery**: {_fmt(phase.get('start_pct'))}%",
            f"- **End battery**: {_fmt(phase.get('end_pct'))}%",
            f"- **Drain rate**: {_fmt(phase.get('drain_rate_pct_per_hour'), '.3f', 'not measured (too few samples)')}"
            + ("% / hr" if isinstance(phase.get("drain_rate_pct_per_hour"), (int, float)) else ""),
            f"- **Samples**: {phase.get('n_samples', len(phase.get('samples') or []))}",
        ]
        if phase.get("avg_power_w"):
            lines.append(f"- **Avg power**: {phase['avg_power_w']:.2f}W")
        lines.append("")

    # ── Throttle stats ────────────────────────────────────────────────────────
    if throttle_stats:
        lines += ["---", "", "## 🚦 Throttle Activity", ""]
        lines += [
            f"- **Total throttle events**: {throttle_stats.get('throttle_events', 0)}",
            f"- **Total allow events**: {throttle_stats.get('allow_events', 0)}",
            "",
        ]
        top = throttle_stats.get("top_throttled", [])
        if top:
            lines += ["**Most throttled apps:**", ""]
            lines += ["| App | Throttle Events |", "|-----|----------------|"]
            for app, cnt in top:
                lines.append(f"| {app} | {cnt} |")
            lines.append("")

    # ── Footer ────────────────────────────────────────────────────────────────
    lines += [
        "---",
        "",
        "> **Methodology**: Drain = least-squares slope of the battery energy counter (W) and of",
        "> the capacity percentage (%/h), sampled from sysfs. Both phases must run on battery.",
        "> Short measurement windows and AC power may reduce accuracy.",
        "> Run for at least 10 minutes per phase for reliable results.",
    ]

    return "\n".join(lines) + "\n"


# ─────────────────────────────────────────────────────────────────────────────
# Daemon control helpers
# ─────────────────────────────────────────────────────────────────────────────

def _systemd_active() -> bool:
    try:
        from orbit_platform import get_platform
        return get_platform().service_host.is_active(DAEMON_UNIT, timeout=5)
    except Exception:
        return False


def _systemd_installed() -> bool:
    try:
        from orbit_platform import get_platform
        return get_platform().service_host.is_installed(DAEMON_UNIT, timeout=5)
    except Exception:
        return False


def _pid_cmdline(pid: int) -> list[str]:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0")
    except OSError:
        return []


def _local_pid() -> Optional[int]:
    """PID of the run_local.sh daemon, only if that PID really runs an Orbit daemon
    (orbit_daemon.py or the old powerlayer_daemon.py), never a recycled PID."""
    try:
        pid = int(DAEMON_PID.read_text().strip())
        if sys.platform == "win32":
            # os.kill(pid, 0) on Windows sends CTRL_C_EVENT (0) to a console group
            import psutil
            if not psutil.pid_exists(pid):
                return None
        else:
            os.kill(pid, 0)
    except Exception:
        return None
    return pid if is_daemon_cmdline(_pid_cmdline(pid)) else None


def _daemon_running() -> bool:
    return _systemd_active() or _local_pid() is not None


def _daemon_stop() -> bool:
    """Stop whichever Orbit daemon runs (systemd unit or run_local.sh). True if stopped."""
    logger.info("Stopping Orbit daemon...")
    if _systemd_active():
        subprocess.run(["systemctl", "--user", "stop", DAEMON_UNIT], capture_output=True, timeout=30)
    pid = _local_pid()
    if pid:
        os.kill(pid, 15)        # SIGTERM: the daemon releases everything on exit
        for _ in range(50):
            time.sleep(0.2)
            if _local_pid() is None:
                break
    stopped = not _daemon_running()
    if not stopped:
        logger.error("Orbit daemon is still running — the baseline would be invalid.")
    return stopped


def _daemon_start() -> bool:
    logger.info("Starting Orbit daemon...")
    if _systemd_installed():
        subprocess.run(["systemctl", "--user", "start", DAEMON_UNIT], timeout=30)
    else:
        subprocess.run([str(_PROJECT_ROOT / "run_local.sh"), "restart-daemon"],
                       capture_output=True, timeout=60)
    time.sleep(3)
    return _daemon_running()


# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Orbit battery drain benchmark (A/B test)"
    )
    parser.add_argument(
        "--duration", type=int, default=10,
        help="Duration of each phase in minutes (default: 10)"
    )
    parser.add_argument(
        "--sample-interval", type=int, default=30,
        help="Battery sampling interval in seconds (default: 30)"
    )
    parser.add_argument(
        "--db", default=str(_PROJECT_ROOT / "data" / "runtime" / "sandbox.db"),
        help="Path to Orbit runtime DB for throttle stats"
    )
    parser.add_argument(
        "--skip-baseline", action="store_true",
        help="Skip baseline phase (only measure Orbit active phase)"
    )
    parser.add_argument(
        "--report-only", action="store_true",
        help="Re-generate report from saved JSON results (no new measurement)"
    )
    parser.add_argument("--allow-ac", action="store_true",
                        help="measure even on AC power (results are meaningless; for testing)")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    _PROJECT_ROOT.joinpath("data/runtime").mkdir(parents=True, exist_ok=True)

    # ── Report-only mode ──────────────────────────────────────────────────────
    if args.report_only:
        if not _RESULTS_JSON.exists():
            logger.error("No results file found at %s. Run the benchmark first.", _RESULTS_JSON)
            sys.exit(1)
        with open(_RESULTS_JSON, encoding="utf-8") as f:
            saved = json.load(f)
        report = generate_report(
            saved.get("baseline"),
            saved.get("active"),
            saved.get("throttle_stats", {}),
        )
        _REPORT_PATH.write_text(report, encoding="utf-8")
        print(f"\nReport written to: {_REPORT_PATH}")
        print(report)
        return

    # ── Battery check ─────────────────────────────────────────────────────────
    bat = _find_battery()
    if not bat:
        logger.error(
            "No battery detected (running on desktop or battery sysfs missing). "
            "Battery benchmarking is only meaningful on a laptop."
        )
        sys.exit(1)

    logger.info("Battery found: %s  (%.0f%%)", bat.name, _read_battery_pct(bat) or 0)
    if read_battery([bat]).on_ac and not args.allow_ac:
        logger.error("The charger is connected. Unplug it and re-run "
                     "(drain cannot be measured on AC power).")
        sys.exit(1)
    try:
        from core.config import load_config
        from core.state import effective_shadow
        if effective_shadow(load_config()[0]):
            logger.warning("Orbit is in SHADOW mode — Phase B will not enforce anything, "
                           "so both phases measure the same thing. Run `orbit mode live` first.")
    except Exception:
        pass

    duration_s = args.duration * 60
    db_path = Path(args.db)

    # Dynamically select db path if default is used and systemd is installed
    if args.db == str(_PROJECT_ROOT / "data" / "runtime" / "sandbox.db"):
        if _systemd_installed():
            db_path = _PROJECT_ROOT / "data" / "runtime" / "orbit.db"
            logger.info("Systemd service detected. Benchmarking on production DB: %s", db_path)
        else:
            logger.info("Local environment detected. Benchmarking on test DB: %s", db_path)

    # ── Phase A: Baseline ──────────────────────────────────────────────────────
    baseline_result = None
    if not args.skip_baseline:
        logger.info("=" * 60)
        logger.info("PHASE A — Baseline (Orbit OFF)")
        logger.info("Stopping Orbit daemon…")
        if not _daemon_stop():
            sys.exit(1)

        print(f"\n{'='*60}")
        print(f"  PHASE A — Baseline  ({args.duration} min, Orbit OFF)")
        print(f"  Unplug charger now if plugged in.")
        print(f"  Starting in 10 seconds…")
        print(f"{'='*60}\n")
        time.sleep(10)

        try:
            baseline_result = measure_phase(
                "Phase A — Baseline (Orbit OFF)", duration_s, args.sample_interval, bat,
                allow_ac=args.allow_ac)
        except ChargerConnected as exc:
            logger.error("%s", exc)
            _daemon_start()
            sys.exit(1)
        logger.info("Phase A done. Drain: %s%%/hr", _fmt(baseline_result.get("drain_rate_pct_per_hour"), ".3f"))

    # ── Phase B: Active ────────────────────────────────────────────────────────
    logger.info("=" * 60)
    logger.info("PHASE B — Active (Orbit ON)")
    logger.info("Starting Orbit daemon…")
    if not _daemon_start():
        logger.error("Could not start the Orbit daemon for Phase B.")
        sys.exit(1)

    since_ts = int(time.time())

    print(f"\n{'='*60}")
    print(f"  PHASE B — Orbit Active  ({args.duration} min)")
    print(f"  Starting in 5 seconds…")
    print(f"{'='*60}\n")
    time.sleep(5)

    try:
        active_result = measure_phase(
            "Phase B — Orbit Active", duration_s, args.sample_interval, bat,
            allow_ac=args.allow_ac)
    except ChargerConnected as exc:
        logger.error("%s", exc)
        sys.exit(1)
    logger.info("Phase B done. Drain: %s%%/hr", _fmt(active_result.get("drain_rate_pct_per_hour"), ".3f"))

    # ── Throttle stats from DB ────────────────────────────────────────────────
    throttle_stats = _get_throttle_stats(db_path, since_ts)

    # ── Save raw results ──────────────────────────────────────────────────────
    results = {
        "baseline":      baseline_result,
        "active":        active_result,
        "throttle_stats": throttle_stats,
        "generated_at":  datetime.now().isoformat(),
    }
    with open(_RESULTS_JSON, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)
    logger.info("Raw results saved to %s", _RESULTS_JSON)

    # ── Generate report ───────────────────────────────────────────────────────
    report = generate_report(baseline_result, active_result, throttle_stats)
    _REPORT_PATH.write_text(report, encoding="utf-8")

    print("\n" + "=" * 60)
    print(report)
    print("=" * 60)
    print(f"\nFull report written to: {_REPORT_PATH}")


if __name__ == "__main__":
    main()
