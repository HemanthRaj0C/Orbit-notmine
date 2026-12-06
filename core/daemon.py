"""
core/daemon.py
──────────────
The Orbit daemon: collect → group into apps → predict → decide → enforce.

One cycle:
  1. reload config.yaml if it changed; resolve shadow/live from state.json
  2. detect suspend/resume (CLOCK_BOOTTIME vs CLOCK_MONOTONIC) → grace period
  3. read battery, focused window (+fullscreen), idle time, audio streams
  4. snapshot processes and group them into apps (collector/appid.py)
  5. per app: features from in-memory history → PolicyEngine vote →
     ThrottleStateMachine (hysteresis) → Enforcer transition
  6. write events / decisions / heartbeat in ONE transaction
     (+ observation only: focus_events transitions and a context_samples row
     at most once a minute, in a savepoint so they can never break the cycle)
  7. run the aggregator once an hour

Safety properties:
  * single instance (flock / named mutex); SIGTERM/SIGINT/SIGHUP (Windows:
    SIGINT/SIGBREAK, console control events, a named stop event) → clean teardown
  * restrictions are persisted before being applied and undone at startup
    (`reconcile`) and by `--cleanup` (systemd ExecStopPost)
  * unknown foreground / unknown context → never throttle
  * switching to shadow/paused releases everything immediately
  * every restriction has one restriction_events row, closed exactly once
    with the reason it ended (enforcer/audit.py); in shadow mode the same rows
    are written for the restrictions that WOULD have been applied (shadow=1)
"""

from __future__ import annotations

import collections
import json
import logging
import logging.handlers
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from collector.appid import App, ProcInfo, app_of_pid, group_apps
from context import Context, ContextLog, FocusTarget, FocusTracker, build_context, session_locked
from context.signals import flatten_pressure
from core.config import ConfigWatcher
from core.paths import DAEMON_PID, MODEL_PATH, PROJECT_ROOT, RUNTIME_DIR, resolve
from core.state import effective_shadow, read_state
from enforcer.audit import PowerSnapshot, release_reason_for
from model.correction_layer import CorrectionLayer
from orbit_platform import Platform, Target, get_platform
from policy.engine import Decision, PolicyEngine
from policy.state_machine import ThrottleStateMachine
from storage import aggregator
from storage.db import get_connection, transaction

if TYPE_CHECKING:                      # OS-specific types: annotations only
    from collector.battery import BatteryReading
    from collector.desktop import Foreground
    from orbit_platform.base import SingleInstance

logger = logging.getLogger("orbit.daemon")

_MAX_FG_SECONDS = 172_800.0        # cap time-since-foreground at 48 h
_IO_BURST_BYTES = 64 * 1024         # ≥64 KiB of disk I/O in a cycle counts as a burst
_IO_LONG_ALPHA = 0.02               # long-term EMA weight (~50 cycles)
_DECISION_LOG_EVERY = 600           # re-log an unchanged decision at most every 10 min
_AGGREGATE_EVERY = 3600


def app_category(app_name: str) -> str:
    n = app_name.lower()
    table = [
        ("browser", ("chrome", "chromium", "firefox", "zen", "librewolf", "brave", "opera",
                     "vivaldi", "epiphany", "falkon", "qutebrowser", "browser", "isolated web")),
        ("cloud_sync", ("dropbox", "rclone", "nextcloud", "owncloud", "megasync", "syncthing",
                        "insync", "onedrive", "maestral", "sync")),
        ("communication", ("zoom", "slack", "discord", "teams", "telegram", "wechat", "signal",
                           "element", "skype", "thunderbird", "evolution", "whatsapp", "vesktop")),
        ("streaming", ("spotify", "vlc", "mpv", "mpd", "rhythmbox", "audacious", "youtube",
                       "celluloid", "totem", "elisa", "strawberry", "obs")),
        ("development_tool", ("code", "codium", "python", "git", "make", "gcc", "g++", "clang",
                              "rustc", "cargo", "node", "java", "idea", "pycharm", "nvim", "vim",
                              "emacs", "kitty", "alacritty", "foot", "konsole", "terminal",
                              "wezterm", "bash", "zsh", "fish", "docker", "podman")),
    ]
    for cat, keys in table:
        if any(k in n for k in keys):
            return cat
    return "system_utility"


@dataclass
class AppHistory:
    count: int = 0
    cpu_sum: float = 0.0
    recent_rel: collections.deque = field(default_factory=lambda: collections.deque(maxlen=3))
    last_fg_mono: float | None = None
    first_seen_mono: float | None = None
    # I/O-burst rate tracking for the sync_freq_ratio feature
    io_recent: collections.deque = field(default_factory=lambda: collections.deque(maxlen=10))
    io_rate_long: float | None = None

    @property
    def avg_cpu(self) -> float:
        return self.cpu_sum / self.count if self.count else 0.0

    def time_since_foreground(self, mono: float, is_fg: bool) -> float:
        """
        Seconds since the app last owned the focused window.  Uses CLOCK_MONOTONIC,
        which does not advance during suspend, so a night of sleep doesn't make
        every app look abandoned.  Apps never seen in the foreground count from
        when Orbit first observed them (never from a fake constant).
        """
        if is_fg:
            return 0.0
        ref = self.last_fg_mono if self.last_fg_mono is not None else self.first_seen_mono
        if ref is None:
            return 0.0
        return min(_MAX_FG_SECONDS, max(0.0, mono - ref))

    def observe_io(self, io_bytes: int) -> float:
        """
        Update the I/O-burst statistics and return sync_freq_ratio: the share of
        recent cycles with an I/O burst divided by the app's long-term share
        (1.0 = usual, <1 = quieter than usual, >1 = busier).  A proxy for the
        "sync frequency" feature of the training data until Phase 2 adds real
        sync detection.
        """
        burst = 1.0 if io_bytes >= _IO_BURST_BYTES else 0.0
        self.io_recent.append(burst)
        self.io_rate_long = burst if self.io_rate_long is None else (
            (1 - _IO_LONG_ALPHA) * self.io_rate_long + _IO_LONG_ALPHA * burst)
        if len(self.io_recent) < self.io_recent.maxlen or not self.io_rate_long:
            return 1.0
        short = sum(self.io_recent) / len(self.io_recent)
        return max(0.0, min(3.0, short / self.io_rate_long))


def _boottime() -> float:
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return time.monotonic()


def in_active_hours(hour: int, window: list[int]) -> bool:
    start, end = int(window[0]), int(window[1])
    if start == end:
        return True
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end          # wraps midnight, e.g. [22, 6]


def InstanceLock(pid_path: Path = DAEMON_PID) -> SingleInstance:      # noqa: N802 (was a class)
    """The platform's single-instance guard (flock on Linux); also writes our PID."""
    return get_platform().new_instance_lock(pid_path)


def stop_signals() -> list[signal.Signals]:
    """Signals that stop the daemon cleanly: SIGHUP only where it exists, SIGBREAK on Windows."""
    names = ("SIGTERM", "SIGINT", "SIGHUP", "SIGBREAK")
    return [getattr(signal, n) for n in names if hasattr(signal, n)]


def setup_logging(cfg: dict[str, Any], verbose: bool = False) -> None:
    lcfg = cfg.get("logging", {})
    log_file = resolve(lcfg.get("log_file", "data/runtime/orbit.log"))
    log_file.parent.mkdir(parents=True, exist_ok=True)
    fh = logging.handlers.RotatingFileHandler(
        log_file, maxBytes=int(lcfg.get("max_bytes", 2_000_000)),
        backupCount=int(lcfg.get("backup_count", 3)), encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    sh = logging.StreamHandler(sys.stderr)
    # journald already timestamps; keep the console quiet unless --verbose
    sh.setLevel(logging.DEBUG if verbose else logging.WARNING)
    sh.setFormatter(logging.Formatter("[%(levelname)s] %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [fh, sh]
    root.setLevel(getattr(logging, lcfg.get("level", "INFO"), logging.INFO))


# Orbit's own entry points. Matching the whole project folder would also hide
# unrelated processes (an editor opened on the repo, a python from .venv).
_SELF_MARKERS = [str(PROJECT_ROOT / rel) for rel in (
    "tools/", "cli/", "evaluation/", "tests/", "scripts/", "run_local.sh", "install.sh")]


class OrbitDaemon:
    def __init__(self, db_path: Path, *, cli_shadow: bool | None = None,
                 interval: int | None = None, verbose: bool = False,
                 config_watcher: ConfigWatcher | None = None,
                 model: Any = None, probe: Any = None,
                 platform: Platform | None = None) -> None:
        self.watcher = config_watcher or ConfigWatcher()
        self.cfg = self.watcher.config
        self.db_path = db_path
        self.cli_shadow = cli_shadow
        self.interval_override = interval
        self.verbose = verbose
        self.stop_event = threading.Event()
        self.stopped_event = threading.Event()     # set once teardown has finished
        # Everything OS-specific (collectors, enforcer, lock) comes from here.
        self.platform = platform or get_platform()

        self.conn = get_connection(db_path)
        if model is None:
            from model.base_model import OrbitModel
            model = OrbitModel(MODEL_PATH)
            model.load()
        self.model = model
        self.corrector = CorrectionLayer(str(db_path))
        self.shadow = effective_shadow(self.cfg, cli_default=cli_shadow)
        self.engine = PolicyEngine(config=self.cfg["policy"], shadow=self.shadow,
                                   db_conn=self.conn, model=self.model, corrector=self.corrector)
        pcfg = self.cfg["policy"]
        self.sm = ThrottleStateMachine(pcfg["throttle_votes"], pcfg["release_votes"])
        # Shadow mode: the same hysteresis on the same votes, only to record the
        # restrictions live mode WOULD have applied (audit rows, shadow=1).
        self.shadow_sm = ThrottleStateMachine(pcfg["throttle_votes"], pcfg["release_votes"])
        self.enforcer = self.platform.new_enforcer(self.cfg, self.conn)
        if not self.shadow and self._enforcement_off():
            # Live mode with enforcement switched off would neither apply nor
            # record anything: run as shadow so the would-be decisions are kept.
            logger.warning("Live mode requested but enforcement is disabled in config.yaml "
                           "(enforcer.windows.enabled: false): running in shadow mode.")
            self.shadow = True
            self.engine._shadow = True
        ccfg = self.cfg["collector"]
        # ForegroundSource (+ fullscreen on the Foreground it returns) and IdleSource
        self.probe = probe or self.platform.new_desktop(ccfg.get("foreground_provider", "auto"),
                                                        ccfg.get("idle_provider", "auto"))
        self.battery = self.platform.battery
        self.audio = self.platform.audio
        self.procs = self.platform.new_process_source()
        self.batteries = self.battery.discover(ccfg.get("battery_path"))

        self.history: dict[str, AppHistory] = {}
        self._last_logged: dict[str, tuple[str, str, float]] = {}
        self._names: dict[str, str] = {}
        self._last_aggregate = 0.0
        self._last_suspend_gap = _boottime() - time.monotonic()
        self.cycle = 0
        self.errors = 0
        self.started_ts = int(time.time())
        self.caps: dict[str, Any] = {}
        # Observation only (G2): never read by the policy engine or the model.
        self.focus = FocusTracker(self.conn, self.cfg["learning"]["idle_gap_seconds"])
        self.context_log = ContextLog(self.conn)
        self.context: Context | None = None

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def install_signal_handlers(self) -> None:
        def _stop(sig, _frame):
            logger.info("Signal %s received — shutting down.", signal.Signals(sig).name)
            self.stop_event.set()
        for sig in stop_signals():
            signal.signal(sig, _stop)
        # Platforms without POSIX signals for a background daemon (Windows: a
        # named stop event + console close/logoff/shutdown events) hook in here.
        watch = getattr(getattr(self, "platform", None), "watch_stop", None)
        if watch is not None:
            try:
                watch(self.stop_event, DAEMON_PID, self.stopped_event)
            except Exception as exc:
                logger.warning("Could not install the platform stop handler: %s", exc)

    def setup(self) -> None:
        caps = self.enforcer.setup()
        recovered = self.enforcer.reconcile()
        if recovered:
            logger.warning("Undid %d restriction(s) left by a previous run.", recovered)
        self._seed_history()
        self._recover_focus()
        self._snapshot()          # prime psutil's per-process cpu_percent (first call is 0)
        self.caps = {**caps}
        logger.info("Orbit daemon started (pid=%d, db=%s, shadow=%s, batteries=%s).",
                    os.getpid(), self.db_path, self.shadow, [b.name for b in self.batteries])

    def _snap(self) -> PowerSnapshot:
        return PowerSnapshot.from_reading(getattr(self, "_last_bat", None))

    def teardown(self) -> None:
        try:
            self.enforcer.teardown("shutdown", self._snap())
        except Exception as exc:
            logger.error("Enforcer teardown failed: %s", exc)
        try:
            with transaction(self.conn):
                self.focus.close(int(time.time()))
        except Exception as exc:
            logger.warning("Could not close the focus history row: %s", exc)
        try:
            self._write_health("stopped", getattr(self, "_last_bat", None))
        except Exception:
            pass
        self.conn.close()
        logger.info("Orbit daemon stopped.")
        self.stopped_event.set()

    def run(self) -> None:
        self.setup()
        try:
            while not self.stop_event.is_set():
                t0 = time.monotonic()
                user_active = True
                try:
                    user_active = self.run_cycle()
                except Exception as exc:          # one bad cycle must not kill the daemon
                    self.errors += 1
                    logger.exception("Cycle %d failed: %s", self.cycle, exc)
                ccfg = self.cfg["collector"]
                interval = self.interval_override or (
                    ccfg["poll_interval_active"] if user_active else ccfg["poll_interval_idle"])
                self.stop_event.wait(max(0.5, interval - (time.monotonic() - t0)))
        finally:
            self.teardown()

    # ── History ───────────────────────────────────────────────────────────────

    def _seed_history(self) -> None:
        """
        Load per-app counts/averages/foreground times from the DB once at startup.

        Foreground history is only trusted from the first recorded foreground
        event onwards: databases written while foreground detection was broken
        (e.g. Wayland before this fix) have no foreground rows at all, and
        treating that as "never used since July" would mark every app stale.
        """
        now_wall, now_mono = time.time(), time.monotonic()
        to_mono = lambda ts: now_mono - max(0.0, now_wall - float(ts))   # noqa: E731
        try:
            fg_start = self.conn.execute(
                "SELECT MIN(timestamp) FROM events WHERE event_type = 'foreground'").fetchone()[0]
            rows = self.conn.execute(
                """SELECT lower(app_name), COUNT(*), AVG(cpu_pct), MIN(timestamp),
                          MAX(CASE WHEN event_type = 'foreground' THEN timestamp END)
                   FROM events GROUP BY lower(app_name)""").fetchall()
            hourly = dict(((r[0], (r[1], r[2])) for r in self.conn.execute(
                """SELECT lower(app_name), SUM(event_count), SUM(avg_cpu_pct * event_count)
                   FROM events_hourly GROUP BY lower(app_name)""").fetchall()))
        except sqlite3.Error as exc:
            logger.warning("History seed failed: %s", exc)
            return
        for name, cnt, avg, first_ts, last_fg in rows:
            h = self.history.setdefault(name, AppHistory())
            h.count += int(cnt or 0)
            h.cpu_sum += float(avg or 0.0) * int(cnt or 0)
            if last_fg:
                h.last_fg_mono = to_mono(last_fg)
            if fg_start and first_ts:
                h.first_seen_mono = to_mono(max(float(first_ts), float(fg_start)))
        for name, (cnt, cpu_total) in hourly.items():
            h = self.history.setdefault(name, AppHistory())
            h.count += int(cnt or 0)
            h.cpu_sum += float(cpu_total or 0.0)

    # ── One cycle ─────────────────────────────────────────────────────────────

    def _apply_config(self) -> None:
        if self.watcher.poll():
            self.cfg = self.watcher.config
            self.engine.update_config(self.cfg["policy"])
            self.sm.configure(self.cfg["policy"]["throttle_votes"], self.cfg["policy"]["release_votes"])
            self.shadow_sm.configure(self.cfg["policy"]["throttle_votes"],
                                     self.cfg["policy"]["release_votes"])
            self.enforcer.set_regret_window(self.cfg["policy"]["regret_window_minutes"])
            self.focus.idle_gap_s = float(self.cfg["learning"]["idle_gap_seconds"])
            logging.getLogger().setLevel(getattr(logging, self.cfg["logging"]["level"], logging.INFO))
            self.corrector.invalidate()

    def _enforcement_off(self) -> bool:
        """True when the platform's enforcer is switched off by config (Windows:
        enforcer.windows.enabled false). Linux has no such switch: always False."""
        if self.platform.name == "linux":
            return False
        try:
            return self.enforcer.capabilities().get("cpu") == "disabled"
        except Exception:
            return False

    def _apply_mode(self) -> None:
        shadow = (effective_shadow(self.cfg, read_state(), cli_default=self.cli_shadow)
                  or self._enforcement_off())
        if shadow != self.shadow:
            logger.info("Mode changed: %s → %s", "shadow" if self.shadow else "live",
                        "shadow" if shadow else "live")
            if shadow:
                n = self.enforcer.release_all("mode_change", self._snap())
                for key in self.sm.throttled():
                    self.sm.commit(key, "release")
                logger.info("Shadow mode on: released %d app(s).", n)
            else:
                self.enforcer.shadow_release_all("mode_change", self._snap())
                self.shadow_sm.reset()
            self.shadow = shadow
            self.engine._shadow = shadow

    def _check_resume(self) -> None:
        gap = _boottime() - time.monotonic()
        slept = gap - self._last_suspend_gap
        self._last_suspend_gap = gap
        if slept > 5:
            grace = self.cfg["policy"]["resume_grace_seconds"]
            self.sm.block_new_throttles(grace)
            self.shadow_sm.block_new_throttles(grace)
            logger.info("Resumed after %.0fs of suspend — no new throttles for %ds.", slept, grace)

    def _snapshot(self) -> list[ProcInfo]:
        return self.procs.snapshot()

    def _self_pids(self) -> set[int]:
        pids = {os.getpid(), os.getppid()}
        for f in (RUNTIME_DIR / "tray.pid",):
            try:
                pids.add(int(f.read_text().strip()))
            except (OSError, ValueError):
                pass
        return pids

    def run_cycle(self) -> bool:
        """Run one cycle. Returns True if the user seems active (fast polling)."""
        self.cycle += 1
        self._apply_config()
        self._apply_mode()
        self._check_resume()
        pcfg = self.cfg["policy"]
        now = int(time.time())
        mono = time.monotonic()

        bat: BatteryReading = self.battery.read(self.batteries)
        self._last_bat = bat
        snap = PowerSnapshot.from_reading(bat)
        fg: Foreground | None = self.probe.foreground()
        idle = self.probe.idle_ms()
        playing = self.audio.playing_pids(self.probe.env) if pcfg.get("protect_audio", True) else set()

        procs = self._snapshot()
        apps = group_apps(
            procs,
            whitelist=list(pcfg["whitelist"]) + list(pcfg.get("extra_whitelist", [])),
            self_pids=self._self_pids(),
            self_markers=_SELF_MARKERS,
        )
        fg_app = app_of_pid(apps, fg.pid) if fg else None
        if fg_app:
            fg_app.foreground = True
            fg_app.fullscreen = bool(fg and fg.fullscreen and pcfg.get("protect_fullscreen", True))
        for pid in playing:
            a = app_of_pid(apps, pid)
            if a:
                a.audio = True
        fg_known = fg is not None
        active_hours = in_active_hours(datetime.now().hour, pcfg["active_hours"])

        events: list[dict[str, Any]] = []
        decisions_to_log: list[tuple[Decision, str | None]] = []
        present = set()
        for app in apps.values():
            key = app.key
            present.add(key)
            self._names[key] = app.name
            hist_key = app.name.lower()
            hist = self.history.setdefault(hist_key, AppHistory())
            if hist.first_seen_mono is None:
                hist.first_seen_mono = mono
            if app.foreground:
                hist.last_fg_mono = mono
            sync_ratio = hist.observe_io(app.io_bytes)
            throttled_now = self.sm.state(key) == "throttled"
            relevant = app.cpu_pct >= 0.1 or app.foreground or throttled_now or app.audio
            if not relevant:
                continue

            rel = (app.cpu_pct / hist.avg_cpu) if hist.count >= 10 and hist.avg_cpu > 0 else 1.0
            hist.count += 1
            hist.cpu_sum += app.cpu_pct
            hist.recent_rel.append(rel)
            tsf = hist.time_since_foreground(mono, app.foreground)

            event = {
                "app_name": app.name,
                "pid": app.main_pid,
                "time_since_last_foreground": tsf,
                "sync_freq_ratio": sync_ratio,     # I/O-burst proxy (Phase 2: real sync detection)
                "within_typical_active_hours": active_hours,
                "cpu_pct_relative": rel,
                "app_category": app_category(app.name),
                "protected": app.protected,
                "foreground": app.foreground,
                "audio": app.audio,
                "fullscreen": app.fullscreen,
                "foreground_known": fg_known,
            }
            d = self.engine.decide(event, cpu_history=list(hist.recent_rel),
                                   history_count=hist.count, log=False)
            transition = self.sm.observe(key, d.vote)
            cmd = None
            if transition == "throttle" and not self.shadow:
                target = Target(key=key, name=app.name, units=sorted(app.units),
                                pids=list(app.pids), cgroups=sorted(app.cgroups))
                cmd = self.enforcer.throttle(target, snap)
                if cmd:
                    self.sm.commit(key, "throttle")
                    self._notify(f"Orbit: throttled {app.name}",
                                 f"Lowered CPU/IO priority of {app.name} (not used recently).")
                    logger.info("THROTTLE %s (%s) — %s", app.name, key, d.reason)
            elif transition == "release":
                if self.enforcer.release(key, release_reason_for(d.reason), snap) \
                        or key not in self.enforcer.throttled_keys():
                    self.sm.commit(key, "release")
                    cmd = "release"
                    self._notify(f"Orbit: released {app.name}",
                                 f"Restored normal priority for {app.name} ({d.reason}).")
                    logger.info("RELEASE %s (%s) — %s", app.name, key, d.reason)
            if self.shadow:
                self._shadow_audit(app, key, d, snap)

            if self._should_log(key, d, cmd):
                decisions_to_log.append((d, cmd))
            events.append({
                "timestamp": now, "app_name": app.name, "pid": app.main_pid,
                "event_type": "foreground" if app.foreground else "idle",
                "cpu_pct": app.cpu_pct, "net_bytes": None,
                "battery_pct": bat.percent, "io_bytes": app.io_bytes,
                "on_ac": None if bat.on_ac is None else int(bat.on_ac),
            })
            if self.verbose:
                print(f"  {app.name[:20]:<20} cpu={app.cpu_pct:6.1f} {d.action:<8} vote={d.vote:<8} "
                      f"{d.label:<17} {d.confidence:.2f}  {d.reason[:60]}")

        # Apps that exited while throttled: undo (unit may still exist briefly)
        for key in self.sm.forget_missing(present):
            self.enforcer.release(key, "unit_gone", snap)
        for key in self.shadow_sm.forget_missing(present):
            self.enforcer.shadow_release(key, "unit_gone", snap)
        for key in list(self._last_logged):
            if key not in present:
                del self._last_logged[key]

        self.caps = {**self.enforcer.capabilities(), **self.probe.capabilities(),
                     "audio": self.audio.backend()}
        observed = self._observe(now, bat, fg, fg_app, idle, playing, procs)
        with transaction(self.conn):
            self.conn.executemany(
                """INSERT INTO events (timestamp, app_name, pid, event_type, cpu_pct, net_bytes,
                                       battery_pct, io_bytes, on_ac)
                   VALUES (:timestamp, :app_name, :pid, :event_type, :cpu_pct, :net_bytes,
                           :battery_pct, :io_bytes, :on_ac)""", events)
            for d, cmd in decisions_to_log:
                self.engine.log_decision(d, enforcer_cmd=cmd if cmd and cmd != "release" else None,
                                         battery_before=bat.percent)
            self._write_health(None, bat)
            self._write_observations(*observed)

        if time.time() - self._last_aggregate >= _AGGREGATE_EVERY:
            self._last_aggregate = time.time()
            s = self.cfg["storage"]
            try:
                aggregator.run(self.conn, retention_hours=s["raw_retention_hours"],
                               hourly_retention_days=s["hourly_retention_days"],
                               action_log_retention_days=s["action_log_retention_days"],
                               focus_retention_days=s["focus_retention_days"],
                               context_retention_days=s["context_retention_days"])
            except sqlite3.Error as exc:
                logger.error("Aggregation failed: %s", exc)

        if self.verbose:
            print(f"[{datetime.now():%H:%M:%S}] cycle {self.cycle}: {len(apps)} apps, "
                  f"fg={fg_app.name if fg_app else None} idle={idle} "
                  f"throttled={self.enforcer.throttled_names()} shadow={self.shadow}\n")
        return idle is None or idle < 60_000

    # ── Observation only (G2): focus history + context samples ───────────────
    # Runs after every decision of the cycle has been made and uses only values
    # the cycle already collected (+ a few sysfs reads), so it cannot change a
    # decision. Any failure is logged and swallowed.

    def _recover_focus(self) -> None:
        """Close focus rows a crashed run left open, at its last heartbeat."""
        try:
            row = self.conn.execute(
                "SELECT last_cycle_ts FROM daemon_health WHERE id = 1").fetchone()
            with transaction(self.conn):
                self.focus.recover(row[0] if row else None, int(time.time()))
        except Exception as exc:
            logger.warning("Focus history recovery failed: %s", exc)

    def _observe(self, now: int, bat: BatteryReading, fg: Foreground | None, fg_app: App | None,
                 idle: int | None, playing: set[int], procs: list[ProcInfo]
                 ) -> tuple[Context | None, FocusTarget | None, bool]:
        try:
            locked = session_locked(p.name for p in procs)
            target = None
            if fg is not None:
                if fg_app is not None:
                    target = FocusTarget(fg_app.name, fg_app.key, fg.pid, bool(fg.fullscreen),
                                         fg.provider or None)
                else:      # focused window of an app Orbit doesn't manage (other uid, …)
                    pname = next((p.name for p in procs if p.pid == fg.pid), None)
                    target = FocusTarget(fg.app_class or pname or f"pid {fg.pid}", f"pid:{fg.pid}",
                                         fg.pid, bool(fg.fullscreen), fg.provider or None)
            ctx = build_context(now=now, battery=bat, idle_ms=idle,
                                fg_app=target.app_name if target else None,
                                fullscreen=bool(target and target.fullscreen),
                                audio_count=len(playing), locked=locked,
                                **self._platform_signals())
            self.context = ctx
            return ctx, target, locked
        except Exception as exc:
            logger.warning("Context build failed (observation only): %s", exc)
            return None, None, False

    def _platform_signals(self) -> dict[str, Any]:
        """Linux: {} (context/signals reads /sys itself, unchanged). Elsewhere the
        platform's PressureSource and network check replace those sysfs reads."""
        if self.platform.name == "linux":
            return {}
        out: dict[str, Any] = {"pressure": flatten_pressure(None)}
        try:
            out["pressure"] = flatten_pressure(self.platform.pressure.read())
        except Exception as exc:
            logger.debug("Pressure read failed: %s", exc)
        online = getattr(self.platform, "net_online", None)
        try:
            out["online"] = online() if online is not None else None
        except Exception:
            out["online"] = None
        return out

    def _write_observations(self, ctx: Context | None, target: FocusTarget | None,
                            locked: bool) -> None:
        """Inside the cycle transaction, in a savepoint: a failure here rolls back only itself."""
        if ctx is None:
            return
        try:
            with transaction(self.conn):
                change = self.focus.observe(ctx.ts, target, idle_s=ctx.idle_s, locked=locked)
                if change:
                    logger.debug("focus: %s", change)
                self.context_log.maybe_write(ctx)
        except Exception as exc:
            logger.warning("Could not record focus/context (observation only): %s", exc)
            self.focus.forget()                # a fresh row is opened next cycle

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _shadow_audit(self, app: App, key: str, d: Decision, snap: PowerSnapshot) -> None:
        """Shadow mode: record the restriction live mode would apply/release now."""
        vt = self.shadow_sm.observe(key, d.vote)
        if vt == "throttle":
            target = Target(key=key, name=app.name, units=sorted(app.units),
                            pids=list(app.pids), cgroups=sorted(app.cgroups))
            if self.enforcer.shadow_throttle(target, snap):
                self.shadow_sm.commit(key, "throttle")
        elif vt == "release":
            self.enforcer.shadow_release(key, release_reason_for(d.reason), snap)
            self.shadow_sm.commit(key, "release")

    def _should_log(self, key: str, d: Decision, cmd: str | None) -> bool:
        prev = self._last_logged.get(key)
        now = time.time()
        if cmd or prev is None or prev[0] != d.action or prev[1] != d.label \
                or now - prev[2] >= _DECISION_LOG_EVERY:
            self._last_logged[key] = (d.action, d.label, now)
            return True
        return False

    def _write_health(self, message: str | None, bat: BatteryReading | None = None) -> None:
        self.conn.execute(
            """INSERT INTO daemon_health (id, pid, started_ts, last_cycle_ts, cycle, shadow_mode,
                                          capabilities, throttled_apps, battery_pct, on_ac,
                                          errors, message, config_error)
               VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 pid=excluded.pid, started_ts=excluded.started_ts,
                 last_cycle_ts=excluded.last_cycle_ts, cycle=excluded.cycle,
                 shadow_mode=excluded.shadow_mode, capabilities=excluded.capabilities,
                 throttled_apps=excluded.throttled_apps, battery_pct=excluded.battery_pct,
                 on_ac=excluded.on_ac, errors=excluded.errors, message=excluded.message,
                 config_error=excluded.config_error""",
            (os.getpid(), self.started_ts, int(time.time()), self.cycle, int(self.shadow),
             json.dumps(self.caps), json.dumps(self.enforcer.throttled_names()),
             bat.percent if bat else None,
             None if not bat or bat.on_ac is None else int(bat.on_ac),
             self.errors, message, self.watcher.error))

    def _notify(self, title: str, body: str) -> None:
        if not self.cfg.get("notifications", True) or not shutil.which("notify-send"):
            return
        try:
            subprocess.Popen(["notify-send", "--urgency", "low", "--app-name", "Orbit", "--icon", "orbit", title, body],
                             env=self.probe.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass
