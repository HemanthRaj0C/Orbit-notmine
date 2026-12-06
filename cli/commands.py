"""
cli/commands.py
───────────────
Implementations of the Orbit CLI commands.

Commands:
  status   — live dashboard: running processes, throttle state, model confidence
  explain  — "why did you throttle X?" — reads action_log with full reasoning
  override — "always allow spotify" / "reset dropbox" — writes correction_factor
  report   — battery savings summary over a time window
  history  — restriction audit trail (restriction_events): apply → release
  context  — debug: the current Context + PSI of restricted units (observation only)
  mode / purge
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

# ── Project imports ────────────────────────────────────────────────────────────

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from cli.display import (
    header, section, kv, table, bar, rule,
    green, yellow, red, blue, cyan, bold, dim, magenta,
    fmt_time, fmt_datetime, fmt_age, terminal_width,
)
from storage.db import MigrationError, get_connection, schema_version
from storage import aggregator


# ── Helpers ───────────────────────────────────────────────────────────────────

def _open_db(db_path: Path) -> sqlite3.Connection:
    if not db_path.exists():
        print(red(f"  ✗ Database not found: {db_path}"))
        print(dim("  Run the daemon first: python tools/orbit_daemon.py --live"))
        sys.exit(1)
    try:
        return get_connection(str(db_path))
    except MigrationError as exc:
        print(red(f"  ✗ Database problem: {exc}"))
        sys.exit(1)


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if sys.platform == "win32":
        # Never os.kill(pid, 0) on Windows: signal 0 is CTRL_C_EVENT there and
        # would interrupt every process on the console.
        import psutil
        try:
            return psutil.pid_exists(int(pid))
        except (ValueError, TypeError):
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False


def daemon_health(conn: sqlite3.Connection) -> dict | None:
    """Return the daemon heartbeat row (or None)."""
    try:
        r = conn.execute(
            """SELECT pid, started_ts, last_cycle_ts, cycle, shadow_mode, capabilities,
                      throttled_apps, battery_pct, on_ac, errors, message, config_error
               FROM daemon_health WHERE id = 1""").fetchone()
    except sqlite3.Error:
        return None
    if not r:
        return None
    keys = ["pid", "started_ts", "last_cycle_ts", "cycle", "shadow_mode", "capabilities",
            "throttled_apps", "battery_pct", "on_ac", "errors", "message", "config_error"]
    h = dict(zip(keys, r))
    for k in ("capabilities", "throttled_apps"):
        try:
            h[k] = json.loads(h[k] or ("{}" if k == "capabilities" else "[]"))
        except ValueError:
            h[k] = {} if k == "capabilities" else []
    return h


# ─────────────────────────────────────────────────────────────────────────────
# status
# ─────────────────────────────────────────────────────────────────────────────

def cmd_status(db_path: Path, limit: int = 20) -> None:
    """
    Show a live snapshot of recent process events, model decisions, and
    system health.

    orbit status [--limit N]
    """
    conn = _open_db(db_path)
    now  = int(time.time())

    header("Orbit  —  Status", f"DB: {db_path}  |  {fmt_datetime(now)}")

    # ── Storage stats ─────────────────────────────────────────────────────────
    section("Storage")
    stats = aggregator.get_stats(conn)
    kv("Raw events",        str(stats.get("raw_events", 0)))
    kv("Hourly buckets",    str(stats.get("hourly_buckets", 0)))
    kv("Action log entries",str(stats.get("action_log_entries", 0)))
    kv("Apps personalised", str(stats.get("apps_with_personalization", 0)))
    kv("DB schema",         f"v{schema_version(conn)}")

    # ── Daemon health + mode ──────────────────────────────────────────────────
    section("Daemon")
    health = daemon_health(conn)
    if health is None:
        print(red("  ✗ No heartbeat — the daemon has never run against this database."))
    else:
        age = now - (health["last_cycle_ts"] or 0)
        alive = health["message"] != "stopped" and age < 180 and _pid_alive(health["pid"])
        kv("state", green(f"running (pid {health['pid']}, last cycle {fmt_age(health['last_cycle_ts'])})")
           if alive else red(f"NOT running (last seen {fmt_age(health['last_cycle_ts'])})"))
        kv("mode", yellow("SHADOW  (decisions logged, nothing enforced)") if health["shadow_mode"]
           else green("LIVE  (enforcement active)"))
        caps = health["capabilities"] or {}
        kv("foreground", caps.get("foreground") or red("not detected — Orbit will not throttle"))
        kv("idle", caps.get("idle") or dim("unknown"))
        kv("cpu/io throttling", caps.get("cpu", "—"))
        kv("network throttling", caps.get("network", "—"))
        kv("throttled now", ", ".join(health["throttled_apps"]) or dim("none"))
        if health["battery_pct"] is not None:
            kv("battery", f"{health['battery_pct']:.1f}%" + (dim("  (on AC)") if health["on_ac"] else ""))
        kv("pressure", pressure_line())
        if health["errors"]:
            kv("cycle errors", red(str(health["errors"])))
        if alive and health.get("config_error"):
            kv("config", red(health["config_error"]))

    capabilities_section(health)

    # ── Recent events ─────────────────────────────────────────────────────────
    section("Recent Collector Events")
    now_ts  = int(time.time())
    rows = []
    try:
        cutoff = now_ts - 300   # last 5 minutes
        raw = conn.execute(
            """
            SELECT timestamp, app_name, cpu_pct, battery_pct, event_type
            FROM   events
            WHERE  timestamp > ?
            ORDER  BY timestamp DESC
            LIMIT  ?
            """,
            (cutoff, limit),
        ).fetchall()
        rows = [
            {
                "timestamp":   fmt_age(int(r[0])),
                "app_name":    r[1] or "",
                "cpu_pct":     f"{r[2]:.1f}" if r[2] else "0.0",
                "battery_pct": f"{r[3]:.1f}" if r[3] else "—",
                "event_type":  r[4] or "",
            }
            for r in raw
        ]
    except Exception:
        pass

    if not rows:
        print(dim("  (no events in last 5 minutes — is the collector running?)"))
    else:
        cols = [
            ("app_name",    "APP",      18),
            ("cpu_pct",     "CPU%",      6),
            ("battery_pct", "BAT%",      6),
            ("event_type",  "EVENT",    10),
            ("timestamp",   "AGO",       8),
        ]
        table(rows, cols)

    # ── Recent policy decisions ───────────────────────────────────────────────
    section("Recent Policy Decisions")
    try:
        decision_rows = conn.execute(
            """
            SELECT timestamp, app_name, predicted_label, confidence,
                   action_taken, reason
            FROM   action_log
            ORDER  BY timestamp DESC
            LIMIT  ?
            """,
            (limit,),
        ).fetchall()
    except Exception:
        decision_rows = []

    if not decision_rows:
        print(dim("  (no decisions yet)"))
    else:
        dcols = [
            ("time",       "TIME",   8),
            ("app_name",   "APP",   16),
            ("label",      "LABEL", 20),
            ("conf",       "CONF",   6),
            ("action",     "ACTION", 9),
        ]
        drows = []
        for r in decision_rows:
            drows.append({
                "time":     fmt_time(r[0]),
                "app_name": r[1] or "",
                "label":    r[2] or "",
                "conf":     f"{r[3]:.2f}" if r[3] else "—",
                "action":   r[4] or "",
                "reason":   r[5] or "",
            })
        table(drows, dcols)

    # ── App leaderboard (top CPU consumers last hour) ─────────────────────────
    section("Top Apps  (last hour by avg CPU)")
    try:
        hour_ago = now - 3600
        top = conn.execute(
            """
            SELECT app_name, AVG(cpu_pct) as avg_cpu, COUNT(*) as events,
                   AVG(battery_pct) as avg_bat
            FROM   events
            WHERE  timestamp > ?
            GROUP  BY app_name
            ORDER  BY avg_cpu DESC
            LIMIT  10
            """,
            (hour_ago,),
        ).fetchall()
    except Exception:
        top = []

    if not top:
        print(dim("  (no data — run collector for a while first)"))
    else:
        for row in top:
            name, cpu, evts, bat = row
            cpu_bar = bar(min(cpu / 100.0, 1.0), width=16,
                          color_fn=red if cpu > 50 else yellow if cpu > 20 else green)
            print(f"  {bold(f'{name:<20}')}  {cpu_bar}  {cpu:5.1f}%  "
                  f"{dim(f'({int(evts)} events)')}")

    print()
    conn.close()


# ─────────────────────────────────────────────────────────────────────────────
# explain
# ─────────────────────────────────────────────────────────────────────────────

def cmd_explain(db_path: Path, app_name: str, limit: int = 10) -> None:
    """
    Show the reasoning behind every decision made for a specific app.

    orbit explain <app_name> [--limit N]
    """
    conn = _open_db(db_path)

    header(f"Explain  —  {app_name}",
           "Full reasoning for every policy decision on this app")

    # ── Decision history ──────────────────────────────────────────────────────
    try:
        rows = conn.execute(
            """
            SELECT timestamp, pid, predicted_label, confidence,
                   action_taken, reason, shadow_mode, enforcer_cmd
            FROM   action_log
            WHERE  app_name = ? COLLATE NOCASE
            ORDER  BY timestamp DESC, id DESC
            LIMIT  ?
            """,
            (app_name, limit),
        ).fetchall()
    except Exception as exc:
        print(red(f"  Query failed: {exc}"))
        conn.close()
        return

    if not rows:
        print(yellow(f"\n  No decisions found for '{app_name}'."))
        print(dim("  Either the app hasn't been seen yet, or the collector isn't running."))
        conn.close()
        return

    section(f"Decision history for  {bold(app_name)}  (last {len(rows)})")
    for r in rows:
        ts, pid, label, conf, action, reason, shadow, enforcer_cmd = r
        conf = conf or 0.0

        # Action badge
        if action == "throttle":   badge = red(f"[THROTTLE]")
        elif action == "allow":    badge = green(f"[ALLOW   ]")
        else:                      badge = dim(f"[SKIP    ]")

        shadow_note = dim(" [shadow]") if shadow else ""

        print(f"\n  {bold(fmt_datetime(ts))}  {badge}{shadow_note}")
        print(f"  {dim('PID:')}      {pid or '—'}")
        print(f"  {dim('Label:')}    {label or '—'}", end="")
        if conf:
            conf_bar = bar(conf, width=12,
                           color_fn=green if conf > 0.9 else yellow if conf > 0.7 else red)
            print(f"    {conf_bar}  {conf:.3f}", end="")
        print()
        print(f"  {dim('Reason:')}   {reason or '—'}")
        if enforcer_cmd:
            print(f"  {dim('Cmd:')}      {cyan(enforcer_cmd)}")

    # ── Historical resource usage ─────────────────────────────────────────────
    section(f"Historical usage  (hourly aggregates)")
    try:
        hist = conn.execute(
            """
            SELECT hour_bucket, avg_cpu_pct, total_net_bytes, event_count
            FROM   events_hourly
            WHERE  app_name = ? COLLATE NOCASE
            ORDER  BY hour_bucket DESC
            LIMIT  24
            """,
            (app_name,),
        ).fetchall()
    except Exception:
        hist = []

    if not hist:
        print(dim("  (no hourly data yet)"))
    else:
        print(f"  {'TIME':<16}  {'AVG CPU':>8}  {'NET (KB)':>10}  {'EVENTS':>7}")
        print(dim("  " + "─" * 50))
        for bucket, cpu, net, evts in hist:
            t  = fmt_datetime(bucket)
            mb = f"{(net or 0) / 1024:.1f}"
            print(f"  {t:<16}  {cpu:>7.1f}%  {mb:>10}  {evts:>7}")

    # ── Correction factor ─────────────────────────────────────────────────────
    section("User corrections")
    try:
        corr = conn.execute(
            "SELECT correction_factor, observation_count, last_updated_ts, mode "
            "FROM user_corrections WHERE app_name = ? COLLATE NOCASE",
            (app_name,),
        ).fetchone()
    except Exception:
        corr = None

    if corr:
        factor, obs, ts, mode = corr
        factor_desc = (
            green("ALWAYS ALLOW (hard rule — never throttled)") if mode == "always-allow" else
            red("ALWAYS THROTTLE (hard rule)") if mode == "always-throttle" else
            green("Protected (harder to throttle)")    if factor > 1.2 else
            red("Aggressive (easier to throttle)") if factor < 0.8 else
            dim("Default (no override)")
        )
        kv("override", factor_desc)
        kv("correction_factor", f"{factor:.2f}")
        kv("observations",      str(obs))
        kv("last_updated",      fmt_datetime(ts) if ts else "—")
    else:
        print(dim("  No corrections set. Use:"))
        print(dim(f"    orbit override {app_name} --always-allow"))
        print(dim(f"    orbit override {app_name} --always-throttle"))
        print(dim(f"    orbit override {app_name} --reset"))

    print()
    conn.close()


# ─────────────────────────────────────────────────────────────────────────────
# override
# ─────────────────────────────────────────────────────────────────────────────

_FACTOR_ALWAYS_ALLOW    = 3.0   # boost active_needed probability
_FACTOR_ALWAYS_THROTTLE = 0.1   # suppress active_needed probability
_FACTOR_RESET           = 1.0   # back to default


def cmd_override(
    db_path: Path,
    app_name: str,
    mode: str,   # "always-allow" | "always-throttle" | "reset"
) -> None:
    """
    Set a per-app user correction.

    orbit override <app>  --always-allow      # protect from throttling
    orbit override <app>  --always-throttle   # be aggressive
    orbit override <app>  --reset             # back to model default
    """
    conn = _open_db(db_path)

    factor_map = {
        "always-allow":    (_FACTOR_ALWAYS_ALLOW,    green("Protected"), "↑ harder to throttle"),
        "always-throttle": (_FACTOR_ALWAYS_THROTTLE, red("Aggressive"),  "↓ easier to throttle"),
        "reset":           (_FACTOR_RESET,            dim("Default"),    "model decides"),
    }

    if mode not in factor_map:
        print(red(f"  Unknown mode '{mode}'. Use: always-allow | always-throttle | reset"))
        conn.close()
        sys.exit(1)

    factor, label_str, desc = factor_map[mode]

    try:
        conn.execute(
            """
            INSERT INTO user_corrections (app_name, correction_factor, observation_count,
                                          last_updated_ts, mode)
            VALUES (?, ?, 1, ?, ?)
            ON CONFLICT(app_name) DO UPDATE SET
                correction_factor = excluded.correction_factor,
                observation_count = observation_count + 1,
                last_updated_ts   = excluded.last_updated_ts,
                mode              = excluded.mode
            """,
            (app_name.lower(), factor, int(time.time()),
             None if mode == "reset" else mode),
        )
        print()
        print(green("  ✓") + bold(f"  Override saved for  {app_name}"))
        kv("Mode",   f"{label_str}  ({desc})")
        kv("Factor", f"{factor}")
        print()
        print(dim("  Takes effect within a minute (no restart needed). Names are case-insensitive."))
        print(dim(f"  To view: orbit explain {app_name}"))

    except Exception as exc:
        print(red(f"  ✗ Failed to save override: {exc}"))
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────────
# report
# ─────────────────────────────────────────────────────────────────────────────

def cmd_report(db_path: Path, hours: int = 24) -> None:
    """
    Battery savings and throttle activity report.

    orbit report [--hours N]
    """
    conn = _open_db(db_path)
    now  = int(time.time())
    since = now - hours * 3600

    header("Orbit  —  Report", f"Last {hours} hours  |  {fmt_datetime(since)} → now")

    # ── Throttle activity ─────────────────────────────────────────────────────
    section("Throttle Activity")
    try:
        totals = conn.execute(
            """
            SELECT
                COUNT(*)                                           AS total,
                SUM(CASE WHEN action_taken='throttle' THEN 1 ELSE 0 END) AS throttled,
                SUM(CASE WHEN action_taken='allow'    THEN 1 ELSE 0 END) AS allowed,
                SUM(CASE WHEN action_taken='skip'     THEN 1 ELSE 0 END) AS skipped,
                SUM(CASE WHEN shadow_mode=1           THEN 1 ELSE 0 END) AS shadow
            FROM action_log
            WHERE timestamp > ?
            """,
            (since,),
        ).fetchone()
    except Exception:
        totals = (0, 0, 0, 0, 0)

    total, throttled, allowed, skipped, shadow = totals
    total = total or 0
    kv("Total decisions",   str(total))
    kv("Throttled",         yellow(str(throttled or 0)))
    kv("Allowed",           green(str(allowed or 0)))
    kv("Skipped (low conf)",dim(str(skipped or 0)))
    kv("In shadow mode",    dim(str(shadow or 0)))

    if total > 0:
        throttle_rate = (throttled or 0) / total
        print(f"\n  Throttle rate:  {bar(throttle_rate, 24, yellow)}  {throttle_rate*100:.1f}%")

    # ── Most throttled apps ───────────────────────────────────────────────────
    section("Most Throttled Apps")
    try:
        top_throttled = conn.execute(
            """
            SELECT app_name, COUNT(*) as cnt
            FROM   action_log
            WHERE  timestamp > ? AND action_taken = 'throttle'
            GROUP  BY app_name
            ORDER  BY cnt DESC
            LIMIT  10
            """,
            (since,),
        ).fetchall()
    except Exception:
        top_throttled = []

    if not top_throttled:
        print(dim("  (no throttle actions in this window)"))
    else:
        max_cnt = top_throttled[0][1] if top_throttled else 1
        for app, cnt in top_throttled:
            b = bar(cnt / max_cnt, width=14, color_fn=yellow)
            print(f"  {bold(f'{app:<20}')}  {b}  {cnt} times")

    # ── Battery drain estimate ────────────────────────────────────────────────
    section("Battery Drain Estimate")
    try:
        b_start_row = conn.execute(
            "SELECT battery_pct FROM events WHERE timestamp > ? AND battery_pct IS NOT NULL ORDER BY timestamp ASC LIMIT 1",
            (since,)
        ).fetchone()
        b_end_row = conn.execute(
            "SELECT battery_pct FROM events WHERE timestamp > ? AND battery_pct IS NOT NULL ORDER BY timestamp DESC LIMIT 1",
            (since,)
        ).fetchone()
        cnt = conn.execute(
            "SELECT COUNT(*) FROM events WHERE timestamp > ?",
            (since,)
        ).fetchone()[0]

        b_start = b_start_row[0] if b_start_row else None
        b_end = b_end_row[0] if b_end_row else None
    except Exception:
        b_start, b_end, cnt = None, None, 0

    if b_start is not None and b_end is not None and cnt > 0:
        drain = b_start - b_end
        rate  = drain / hours if hours > 0 else 0
        kv("Starting battery",  f"{b_start:.1f}%")
        kv("Ending battery",    f"{b_end:.1f}%")
        if drain > 0:
            kv("Total drain",    yellow(f"{drain:.1f}%"))
            kv("Avg drain/hour", f"{rate:.2f}%/h")
        else:
            kv("Total drain",    green("0% (charging/stable)"))
            kv("Avg drain/hour", "0.00%/h")
        kv("Events recorded",   str(cnt))
    else:
        print(dim("  (not enough battery data in this window)"))

    # ── Top resource hogs ─────────────────────────────────────────────────────
    section("Top CPU Consumers (avg, last window)")
    try:
        cpu_top = conn.execute(
            """
            SELECT app_name, AVG(cpu_pct) AS avg_cpu, COUNT(*) AS evts
            FROM   events
            WHERE  timestamp > ?
            GROUP  BY app_name
            ORDER  BY avg_cpu DESC
            LIMIT  8
            """,
            (since,),
        ).fetchall()
    except Exception:
        cpu_top = []

    if not cpu_top:
        print(dim("  (no data)"))
    else:
        for app, cpu, evts in cpu_top:
            b = bar(min(cpu / 100.0, 1.0), 16,
                    red if cpu > 60 else yellow if cpu > 25 else green)
            print(f"  {bold(f'{app:<20}')}  {b}  {cpu:5.1f}%  "
                  f"{dim(f'({int(evts)} samples)')}")

    # ── User corrections active ───────────────────────────────────────────────
    section("Active User Overrides")
    try:
        overrides = conn.execute(
            """
            SELECT app_name, correction_factor, observation_count, last_updated_ts, mode
            FROM   user_corrections
            WHERE  observation_count > 0 AND (mode IS NOT NULL OR correction_factor != 1.0)
            ORDER  BY last_updated_ts DESC
            """,
        ).fetchall()
    except Exception:
        overrides = []

    if not overrides:
        print(dim("  (no overrides set)"))
    else:
        for app, factor, obs, ts, mode in overrides:
            badge = (green("always-allow") if mode == "always-allow" else
                     red("always-throttle") if mode == "always-throttle" else
                     green("protected") if factor > 1.2 else
                     red("aggressive") if factor < 0.8 else
                     dim("default"))
            print(f"  {bold(f'{app:<20}')}  factor={factor:.2f}  [{badge}]  "
                  f"{dim(fmt_age(ts) if ts else '')}")

    print()
    conn.close()


# ─────────────────────────────────────────────────────────────────────────────
# mode
# ─────────────────────────────────────────────────────────────────────────────

def cmd_mode(mode: str | None) -> None:
    """
    Show or change the enforcement mode (written to data/runtime/state.json;
    config.yaml is never rewritten).

    orbit mode            # show
    orbit mode shadow     # log decisions only (releases everything)
    orbit mode live       # enforce
    orbit mode pause      # temporarily enforce nothing
    orbit mode resume     # undo pause
    """
    from core.config import load_config
    from core.state import effective_shadow, read_state, write_state
    if mode == "shadow":
        write_state({"shadow_mode": True})
    elif mode == "live":
        write_state({"shadow_mode": False, "paused": False})
    elif mode == "pause":
        write_state({"paused": True})
    elif mode == "resume":
        write_state({"paused": False})
    cfg, _ = load_config()
    st = read_state()
    shadow = effective_shadow(cfg, st)
    state = ("PAUSED" if st.get("paused") else "SHADOW" if shadow else "LIVE")
    print(f"  Orbit mode: {bold(state)}" + (dim("  (applies within one daemon cycle)") if mode else ""))


# ─────────────────────────────────────────────────────────────────────────────
# purge
# ─────────────────────────────────────────────────────────────────────────────

def cmd_purge(db_path: Path, older_than_days: int | None, yes: bool) -> None:
    """
    Delete recorded usage history (privacy). Overrides are kept.

    orbit purge --yes                 # delete all events, decisions, focus + context history
    orbit purge --older-than 7 --yes  # keep the last 7 days
    """
    if not yes:
        print(yellow("  Refusing without --yes. This deletes Orbit's usage history."))
        sys.exit(2)
    from storage.db import transaction
    conn = _open_db(db_path)
    cutoff = int(time.time()) - older_than_days * 86400 if older_than_days else 2**62
    with transaction(conn):
        n1 = conn.execute("DELETE FROM events WHERE timestamp < ?", (cutoff,)).rowcount
        n2 = conn.execute("DELETE FROM events_hourly WHERE hour_bucket < ?", (cutoff,)).rowcount
        n3 = conn.execute("DELETE FROM action_log WHERE timestamp < ?", (cutoff,)).rowcount
        # Closed restriction history only: open rows belong to live restrictions.
        n4 = conn.execute("DELETE FROM restriction_events WHERE released_at IS NOT NULL "
                          "AND applied_at < ?", (cutoff,)).rowcount
        # Focus history: closed stints only (the open one belongs to the running
        # daemon, which closes it); --older-than keeps stints that ended later.
        n5 = conn.execute("DELETE FROM focus_events WHERE ended_at IS NOT NULL "
                          "AND ended_at < ?", (cutoff,)).rowcount
        n6 = conn.execute("DELETE FROM context_samples WHERE ts < ?", (cutoff,)).rowcount
    conn.execute("VACUUM")
    conn.close()
    print(green("  ✓") + f"  Deleted {n1} events, {n2} hourly buckets, {n3} decisions, "
                         f"{n4} restriction records, {n5} focus records, {n6} context samples.")


# ─────────────────────────────────────────────────────────────────────────────
# history
# ─────────────────────────────────────────────────────────────────────────────

def _fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    s = int(max(0, seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def history_rows(conn: sqlite3.Connection, app_name: str | None = None,
                 limit: int = 20, now: int | None = None) -> list[dict[str, Any]]:
    """Recent restriction_events as display-ready dicts (newest first)."""
    now = int(now or time.time())
    sql = """SELECT applied_at, released_at, app_name, release_reason, battery_pct_applied,
                    battery_pct_released, cpu_seconds_while_restricted, regret, shadow
             FROM restriction_events"""
    args: list[Any] = []
    if app_name:
        sql += " WHERE app_name = ? COLLATE NOCASE"
        args.append(app_name)
    sql += " ORDER BY applied_at DESC, id DESC LIMIT ?"
    args.append(max(1, int(limit)))
    out = []
    for (applied, released, app, reason, b0, b1, cpu_s, regret, shadow) in conn.execute(sql, args):
        delta = None if b0 is None or b1 is None else b1 - b0   # negative = battery dropped
        out.append({
            "applied":  fmt_datetime(applied),
            "app":      app,
            "duration": _fmt_duration((released or now) - applied) + ("" if released else " (open)"),
            "reason":   (reason or "— still restricted") + (" · regret" if regret else ""),
            "battery":  "—" if delta is None else f"{delta:+.1f}%".replace("+-", "-"),
            "cpu":      "—" if cpu_s is None else f"{cpu_s:.1f}s",
            "kind":     "shadow" if shadow else "live",
        })
    return out


def cmd_history(db_path: Path, app_name: str | None = None, limit: int = 20) -> None:
    """
    Show the restriction audit trail.

    orbit history [app] [--limit N]
    """
    conn = _open_db(db_path)
    title = f"History  —  {app_name}" if app_name else "History"
    header(title, "Restrictions from apply to release (restriction_events)")
    try:
        rows = history_rows(conn, app_name, limit)
    except sqlite3.Error as exc:
        print(red(f"  Query failed: {exc}"))
        conn.close()
        return
    conn.close()
    if not rows:
        print(dim("\n  No restrictions recorded yet" + (f" for '{app_name}'." if app_name else ".")))
        print()
        return
    section(f"Last {len(rows)} restriction(s)")
    table(rows, [
        ("applied",  "APPLIED",            16),
        ("app",      "APP",                16),
        ("kind",     "MODE",                6),
        ("duration", "DURATION",           14),
        ("reason",   "RELEASED BECAUSE",   24),
        ("battery",  "BATTERY Δ*",         10),
        ("cpu",      "CPU USED",            9),
    ])
    print(dim("\n  * Battery drop while restricted is OBSERVATIONAL, not causal: the whole"))
    print(dim("    system's drain changes for many reasons. shadow = would have been restricted."))
    print()


# ─────────────────────────────────────────────────────────────────────────────
# context (debug, observation only)
# ─────────────────────────────────────────────────────────────────────────────

def _pct(v: float | None) -> str:
    return "—" if v is None else f"{v:.1f}%"


def pressure_line(root: Path | None = None) -> str:
    """One line of system PSI (some, avg10) for `orbit status`."""
    from context.signals import CGROUP_ROOT, read_psi
    if root is None:
        from orbit_platform import get_platform
        try:
            P = get_platform()
        except Exception:
            P = None
        if P is not None and P.name != "linux" and not P.pressure.available():
            return dim(f"unavailable ({getattr(P.pressure, 'reason', 'no pressure source')})")
    psi = read_psi(CGROUP_ROOT if root is None else root)
    if all(psi[k] is None for k in ("psi_cpu_some_avg10", "psi_mem_some_avg10", "psi_io_some_avg10")):
        return dim("unavailable (kernel without PSI)")
    return (f"cpu {_pct(psi['psi_cpu_some_avg10'])}  mem {_pct(psi['psi_mem_some_avg10'])}  "
            f"io {_pct(psi['psi_io_some_avg10'])}  " + dim("(some, avg10)"))


def platform_capabilities(health: dict | None) -> Any:
    """This machine's Capabilities, from the daemon's last heartbeat (None = none yet)."""
    from orbit_platform import get_platform
    return get_platform().capabilities(
        (health or {}).get("capabilities") or None,
        battery_pct=(health or {}).get("battery_pct"))


def capability_lines(caps: Any) -> list[str]:
    """Compact ✓/✗ lines: every supported capability on one line, then one line per ✗ with its reason."""
    items = list(caps.items())
    lines = []
    ok = [n for n, supported, _ in items if supported]
    row: list[str] = []
    for n in ok:                         # wrap the ✓ row to the terminal width
        if row and len("  " + "  ".join(f"✓ {x}" for x in row + [n])) > terminal_width():
            lines.append("  " + "  ".join(f"{green('✓')} {x}" for x in row))
            row = []
        row.append(n)
    if row:
        lines.append("  " + "  ".join(f"{green('✓')} {x}" for x in row))
    missing = [(n, why) for n, supported, why in items if not supported]
    width = max((len(n) for n, _ in missing), default=0)
    lines += [f"  {red('✗')} {n:<{width}}  {dim(why)}" for n, why in missing]
    return lines


def capabilities_section(health: dict | None) -> None:
    section("Capabilities")
    try:
        caps = platform_capabilities(health)
    except Exception as exc:          # e.g. a platform without an implementation yet
        print(dim(f"  (unavailable: {exc})"))
        return
    for line in capability_lines(caps):
        print(line)


def restricted_units(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """
    (unit, app, mode) of every unit restricted right now: live restrictions
    (active_restrictions) and open shadow / live audit rows (restriction_events).
    """
    out: dict[str, tuple[str, str, str]] = {}
    try:
        for target, app in conn.execute(
                "SELECT target, app_name FROM active_restrictions WHERE target LIKE 'unit:%'"):
            unit = target.split(":", 1)[1]
            out[unit] = (unit, app or "?", "live")
    except sqlite3.Error:
        pass
    try:
        for units, app, shadow in conn.execute(
                "SELECT unit, app_name, shadow FROM restriction_events "
                "WHERE released_at IS NULL AND unit IS NOT NULL ORDER BY applied_at"):
            for unit in (units or "").split(","):
                if unit and unit not in out:
                    out[unit] = (unit, app or "?", "shadow" if shadow else "live")
    except sqlite3.Error:
        pass
    return list(out.values())


def current_context(probe: Any = None) -> tuple[Any, str | None]:
    """Build a Context right now (the CLI's own view). Returns (ctx, idle note)."""
    import psutil
    from context.signals import build_context, flatten_pressure, session_locked
    from orbit_platform import get_platform
    P = get_platform()
    extra: dict[str, Any] = {}
    if P.name == "linux":          # unchanged: the Linux collectors directly
        from collector.battery import read_battery
        from collector.desktop import DesktopProbe
        from collector.media import audio_pids
        probe = probe or DesktopProbe()
    else:                          # everything through the platform (Windows)
        read_battery = lambda: P.battery.read(P.battery.discover("auto"))      # noqa: E731
        audio_pids = P.audio.playing_pids
        probe = probe or P.new_desktop()
        extra["pressure"] = flatten_pressure(P.pressure.read())
        extra["online"] = P.net_online() if P.net_online else None
    fg = probe.foreground()
    fg_name = None
    if fg is not None:
        try:
            fg_name = psutil.Process(fg.pid).name()
            if P.name != "linux" and fg_name.lower().endswith(".exe"):
                fg_name = fg_name[:-4]        # the daemon's app names drop ".exe" too
        except (psutil.Error, OSError):
            fg_name = fg.app_class or f"pid {fg.pid}"
    idle = probe.idle_ms()
    note = None
    if probe.capabilities().get("idle") == "interrupts":
        # The interrupt-counter estimate needs a running sampler (the daemon's).
        idle, note = None, "the daemon's estimate is in the last sample below"
    names = []
    for p in psutil.process_iter(["name"]):
        try:
            names.append(p.info.get("name") or "")
        except psutil.Error:
            continue
    try:
        playing = audio_pids(probe.env)
    except Exception:
        playing = set()
    ctx = build_context(now=time.time(), battery=read_battery(), idle_ms=idle, fg_app=fg_name,
                        fullscreen=bool(fg and fg.fullscreen), audio_count=len(playing),
                        locked=session_locked(names), **extra)
    return ctx, note


def print_context(ctx: Any, idle_note: str | None = None) -> None:
    d = ctx.as_dict()
    yn = lambda v: "—" if v is None else ("yes" if v else "no")      # noqa: E731
    kv("power", ("AC" if d["on_ac"] else "battery" if d["on_ac"] is False else "unknown")
       + (f"  {d['battery_pct']:.1f}%" if d["battery_pct"] is not None else "  (no battery)")
       + (f"  {d['power_w']:.2f} W" if d["power_w"] is not None else ""))
    kv("idle", "—" + (dim(f"  ({idle_note})") if idle_note else "") if d["idle_s"] is None
       else f"{d['idle_s']:.0f}s")
    kv("focused app", (d["fg_app"] or dim("unknown")) + ("  [fullscreen]" if d["fullscreen"] else ""))
    kv("session locked", yn(d["session_locked"]))
    kv("audio streams", str(d["audio_pids"]))
    kv("network online", yn(d["net_online"]))
    kv("hour of week", f"{d['hour_of_week']}  ({['Mon','Tue','Wed','Thu','Fri','Sat','Sun'][d['hour_of_week'] // 24]} "
       f"{d['hour_of_week'] % 24:02d}h)")
    kv("PSI cpu some", f"{_pct(d['psi_cpu_some_avg10'])} avg10   {_pct(d['psi_cpu_some_avg60'])} avg60")
    kv("PSI mem some", f"{_pct(d['psi_mem_some_avg10'])} avg10   {_pct(d['psi_mem_some_avg60'])} avg60"
       f"   full {_pct(d['psi_mem_full_avg10'])} avg10")
    kv("PSI io some", f"{_pct(d['psi_io_some_avg10'])} avg10   {_pct(d['psi_io_some_avg60'])} avg60")


def cmd_context(db_path: Path, probe: Any = None) -> None:
    """
    Debug view of the signals Orbit observes (nothing here changes decisions).

    orbit context
    """
    from context.signals import cgroup_pressure, unit_cgroup_path
    header("Orbit  —  Context", "observation only: not used by the policy yet")
    section("Now")
    ctx, note = current_context(probe)
    print_context(ctx, note)

    if not db_path.exists():
        capabilities_section(None)
        print(dim(f"\n  (no database at {db_path}: no logged samples or restrictions)\n"))
        return
    conn = _open_db(db_path)
    try:
        capabilities_section(daemon_health(conn))

        section("Last logged sample (context_samples, ≤ 1 per minute)")
        try:
            row = conn.execute("SELECT ts, idle_s, fg_app, session_locked, COUNT(*) OVER () "
                               "FROM context_samples ORDER BY ts DESC LIMIT 1").fetchone()
        except sqlite3.Error:
            row = None
        if row is None:
            print(dim("  (none yet: the daemon writes one per minute)"))
        else:
            ts, idle_s, fg_app, locked, n = row
            kv("time", f"{fmt_datetime(ts)}  ({fmt_age(ts)}; {n} samples kept)")
            kv("idle", "—" if idle_s is None else f"{idle_s:.0f}s")
            kv("focused app", fg_app or dim("unknown"))
            kv("session locked", "yes" if locked else "no")

        section("Restricted units: cgroup pressure (some avg10 / avg60)")
        units = restricted_units(conn)
        if not units:
            print(dim("  (no app is restricted right now, live or shadow)"))
        for unit, app, mode in units:
            path = unit_cgroup_path(unit)
            if path is None:
                kv(f"{app} [{mode}]", dim(f"{unit}: cgroup not found (unit gone?)"))
                continue
            p = cgroup_pressure(path)
            kv(f"{app} [{mode}]",
               f"cpu {_pct(p['psi_cpu_some_avg10'])}/{_pct(p['psi_cpu_some_avg60'])}  "
               f"mem {_pct(p['psi_mem_some_avg10'])}/{_pct(p['psi_mem_some_avg60'])}  "
               f"io {_pct(p['psi_io_some_avg10'])}/{_pct(p['psi_io_some_avg60'])}  " + dim(unit))
    finally:
        conn.close()
    print()
