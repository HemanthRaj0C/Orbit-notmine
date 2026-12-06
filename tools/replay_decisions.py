"""
tools/replay_decisions.py
─────────────────────────
Decision replay harness: run the daemon code of ONE Orbit source tree over the
inputs recorded in a database's `events` table, with time, foreground, idle,
audio, battery, the process table and systemctl all mocked identically, and
dump every decision as JSON. Run it once per tree (e.g. `git archive main` and
this checkout) and compare the outputs to prove a change leaves decisions alone.

Nothing on the system is touched: systemctl is faked, other subprocesses and
notifications are blocked, and the input DB is opened read-only (copy it with
the SQLite backup API first anyway).

usage:
  python tools/replay_decisions.py CODE_ROOT INPUT_DB WORK_DIR VARIANT OUT_JSON
  python tools/replay_decisions.py --compare A.json B.json

VARIANT:
  shadow          fresh daemon DB, shadow mode
  live            fresh daemon DB, live mode (fake systemctl)
  shadow-seeded   daemon DB = copy of INPUT_DB (history seeded from real data)
  live-perturbed  live + seeded random unknown-foreground / fullscreen / idle /
                  lock-screen / audio inputs on top of the recording

Confidence thresholds are lowered (0.60 / 0.65) in the replay config so the
replay actually reaches throttle and release transitions.

Trees with the platform layer (orbit_platform/, G3+) are faked one level down,
at the collector functions and classes the Linux adapters delegate to, so the
replay goes through get_platform() → adapters → (fake) collectors. Older trees
are faked on core.daemon's own names, as before.
"""

from __future__ import annotations

import json
import sys


def compare(a_path: str, b_path: str) -> int:
    a, b = json.load(open(a_path)), json.load(open(b_path))
    bad = 0
    keys = ["decisions", "states", "action_log", "restriction_events"]
    # Row dumps of the observation tables (newer dumps only). context_samples
    # without the PSI / network columns: those are read live from /sys.
    keys += [k for k in ("focus_events", "context_samples") if k in a and k in b]
    for key in keys:
        xa, xb = a[key], b[key]
        diff = sum(1 for x, y in zip(xa, xb) if x != y) + abs(len(xa) - len(xb))
        bad += diff
        print(f"  {key:<20} {len(xa):>7} vs {len(xb):>7}   differing: {diff}")
    print(f"  observation rows: {a.get('observation_rows')} vs {b.get('observation_rows')}")
    return 1 if bad else 0


def main() -> int:
    if sys.argv[1:2] in (["-h"], ["--help"]) or len(sys.argv) < 2:
        print(__doc__)
        return 0
    if sys.argv[1:2] == ["--compare"]:
        return compare(sys.argv[2], sys.argv[3])

    import os
    import random
    import sqlite3
    import time as _time
    from collections import defaultdict
    from datetime import datetime as _dt
    from pathlib import Path
    from unittest.mock import patch

    code_root, input_db, work, variant, out_json = sys.argv[1:6]
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(Path(code_root).resolve()))
    os.environ["ORBIT_RUNTIME_DIR"] = str(work / "runtime")
    live = variant.startswith("live")
    cfg_path = work / "config.yaml"
    cfg_path.write_text(
        f"shadow_mode: {'false' if live else 'true'}\nnotifications: false\n"
        "storage:\n  raw_retention_hours: 504\n"
        "policy:\n  confidence_threshold: 0.60\n  fresh_start_confidence_threshold: 0.65\n"
        "  throttle_votes: 3\n  release_votes: 2\n")
    os.environ["ORBIT_CONFIG"] = str(cfg_path)

    src = sqlite3.connect(f"file:{input_db}?mode=ro", uri=True)
    cycles: dict[int, list] = defaultdict(list)
    for ts, name, pid, etype, cpu, bat, io, on_ac in src.execute(
            "SELECT timestamp, app_name, pid, event_type, cpu_pct, battery_pct, io_bytes, on_ac "
            "FROM events ORDER BY timestamp, id"):
        cycles[ts].append((name, pid or 0, etype, cpu or 0.0, bat, io or 0, on_ac))
    src.close()
    order = sorted(cycles)[:int(os.environ.get("REPLAY_MAX_CYCLES", "0")) or None]

    db = work / "daemon.db"
    for f in work.glob("daemon.db*"):
        f.unlink()
    if variant == "shadow-seeded":
        s = sqlite3.connect(f"file:{input_db}?mode=ro", uri=True)
        d = sqlite3.connect(db)
        s.backup(d)
        d.close()
        s.close()

    clock = {"t": float(order[0] - 10)}
    base = clock["t"]

    class FakeDT(_dt):
        @classmethod
        def now(cls, tz=None):
            return _dt.fromtimestamp(clock["t"], tz)

    def _blocked(*a, **k):
        raise OSError("blocked by replay")

    class Probe:
        """Plain object, not a MagicMock: mocks record every call (memory grows per cycle)."""
        env: dict = {}

        def foreground(self):
            return state["fg"]

        def idle_ms(self):
            return state["idle"]

        def capabilities(self):
            return {"foreground": "replay", "idle": "replay"}

    class Result:
        def __init__(self, rc, out="", err=""):
            self.returncode, self.stdout, self.stderr = rc, out, err

    class FakeSystemctl:
        def __init__(self):
            self.props: dict = {}

        def __call__(self, cmd, **kw):
            if cmd[:1] != ["systemctl"]:
                return Result(1, "", "blocked by replay")
            args, out = cmd[2:], ""
            if args[:1] == ["show"] and "--property=Version" in args:
                out = "257\n"
            elif args[:1] == ["show"]:
                p = self.props.get(args[1], {})
                out = "".join(f"{k}={p.get(k) or '[not set]'}\n" for k in ("CPUWeight", "IOWeight"))
            elif args[:2] == ["set-property", "--runtime"]:
                for a in args[3:]:
                    k, v = a.split("=", 1)
                    self.props.setdefault(args[2], {})[k] = v
            elif args[:1] == ["is-active"]:
                out = "active\n"
            return Result(0, out, "")

    rnd = random.Random(20261206)
    state: dict = {"procs": [], "fg": None, "idle": 0, "audio": set(), "bat": None}
    uid = os.getuid()

    from collector.appid import ProcInfo
    from collector.battery import BatteryReading
    from collector.desktop import Foreground

    def build_cycle(ts):
        rows = cycles[ts]
        procs, fg, playing = [], None, set()
        for name, pid, etype, cpu, bat, io, on_ac in rows:
            pid = pid or (sum(map(ord, name)) % 30000 + 1000)
            procs.append(ProcInfo(pid=pid, ppid=1, name=name, uid=uid, cpu_pct=cpu, io_bytes=io,
                                  cgroup=f"/user.slice/user-{uid}.slice/user@{uid}.service/"
                                         f"app.slice/app-{name}.scope"))
            if etype == "foreground":
                fg = Foreground(pid=pid, fullscreen=False, provider="replay")
        bat, on_ac = rows[0][4], rows[0][6]
        idle = 0 if fg else 90_000
        if variant == "live-perturbed":
            r = rnd.random()
            if r < 0.08:
                fg = None
            elif r < 0.16 and fg:
                fg = Foreground(pid=fg.pid, fullscreen=True, provider="replay")
            idle = rnd.choice([0, 0, 3_000, 150_000, 600_000, None])
            if rnd.random() < 0.1:
                procs.append(ProcInfo(pid=99999, ppid=1, name="hyprlock", uid=uid, cpu_pct=0.0))
            if rnd.random() < 0.1 and procs:
                playing = {rnd.choice(procs).pid}
        state.update(procs=procs, fg=fg, idle=idle, audio=playing,
                     bat=BatteryReading(bat, None, None, None, None if on_ac is None else bool(on_ac)))

    patches = [
        patch("time.time", new=lambda: clock["t"]),
        patch("time.monotonic", new=lambda: clock["t"] - base + 1000.0),
        patch("subprocess.run", new=FakeSystemctl()),
        patch("subprocess.Popen", new=_blocked),
        patch("enforcer.systemd_scope.shutil.which", new=lambda *a, **k: "/usr/bin/systemctl"),
        patch("enforcer.os.geteuid", new=lambda: 1000),
    ]
    for p in patches:
        p.start()
    import core.daemon as D
    from core.config import ConfigWatcher
    probe = Probe()
    platform_layer = (Path(code_root) / "orbit_platform" / "__init__.py").exists()
    common = [
        patch.object(D, "datetime", FakeDT),
        patch.object(D, "_boottime", new=lambda: clock["t"] - base + 1000.0),
        patch.object(D, "read_state", new=lambda *a, **k: {}),
    ]
    if platform_layer:
        from orbit_platform.linux.processes import LinuxProcessSource
        fakes = [
            patch("collector.battery.read_battery", new=lambda *a, **k: state["bat"]),
            patch("collector.media.audio_pids", new=lambda *a, **k: set(state["audio"])),
            patch.object(LinuxProcessSource, "snapshot", new=lambda self: list(state["procs"])),
            patch("collector.desktop.DesktopProbe", new=lambda *a, **k: probe),
        ]
    else:
        fakes = [
            patch.object(D, "read_battery", new=lambda *a, **k: state["bat"]),
            patch.object(D, "audio_pids", new=lambda *a, **k: set(state["audio"])),
            patch.object(D.OrbitDaemon, "_snapshot", new=lambda self: list(state["procs"])),
        ]
    for p in common + fakes:
        p.start()

    kwargs = {} if platform_layer else {"probe": probe}
    daemon = D.OrbitDaemon(db, cli_shadow=not live,
                           config_watcher=ConfigWatcher(cfg_path, strict=True), **kwargs)
    if platform_layer:
        assert daemon.probe is probe and type(daemon.procs) is LinuxProcessSource, \
            "replay did not go through the platform layer"
    # The forest was trained with n_jobs=-1; its per-predict thread pool waits on
    # time.monotonic, which is frozen here. One job gives identical predictions.
    clf = getattr(daemon.model, "_clf", None)
    if clf is not None and hasattr(clf, "n_jobs"):
        clf.n_jobs = 1
    trace: list = []
    orig = daemon.engine.decide

    def decide(ev, **kw):
        d = orig(ev, **kw)
        trace.append([int(clock["t"]), ev["app_name"], d.action, d.vote, d.label,
                      round(float(d.confidence), 9), d.reason,
                      round(float(ev["time_since_last_foreground"]), 6),
                      round(float(ev["sync_freq_ratio"]), 9),
                      round(float(ev["cpu_pct_relative"]), 9),
                      bool(ev["within_typical_active_hours"])])
        return d

    daemon.engine.decide = decide
    daemon.setup()
    states = []
    t0 = _time.process_time()
    for ts in order:
        clock["t"] = float(ts)
        build_cycle(ts)
        daemon.run_cycle()
        states.append([ts, sorted(daemon.sm.throttled()), sorted(daemon.shadow_sm.throttled()),
                       sorted(daemon.enforcer.throttled_keys())])
    cpu_s = _time.process_time() - t0
    clock["t"] += 7
    daemon.teardown()

    c = sqlite3.connect(db)
    action_log = [list(r) for r in c.execute(
        "SELECT timestamp, app_name, pid, predicted_label, round(confidence, 9), action_taken, "
        "reason, shadow_mode, battery_before, battery_after, reverted, enforcer_cmd "
        "FROM action_log ORDER BY id")]
    restr = [list(r) for r in c.execute(
        "SELECT app_name, app_key, unit, applied_at, released_at, release_reason, regret, shadow "
        "FROM restriction_events ORDER BY id")]
    obs, obs_rows = {}, {}
    for t, cols in (("focus_events", "app_name, app_key, pid, started_at, ended_at, fullscreen, source"),
                    ("context_samples", "ts, on_ac, battery_pct, power_w, idle_s, fg_app, fullscreen, "
                                        "audio_pids, hour_of_week, session_locked")):
        try:
            obs[t] = c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            obs_rows[t] = [list(r) for r in c.execute(f"SELECT {cols} FROM {t} ORDER BY id")]
        except sqlite3.Error:
            obs[t] = None
            obs_rows[t] = []
    c.close()
    json.dump({"cycles": len(order), "decisions": trace, "states": states,
               "action_log": action_log, "restriction_events": restr,
               "observation_rows": obs, **obs_rows, "cpu_s": cpu_s}, open(out_json, "w"))
    acts = {a: sum(1 for d in trace if d[2] == a) for a in ("allow", "throttle", "skip")}
    print(f"{variant}: {len(order)} cycles, {len(trace)} decisions {acts}, "
          f"{sum(1 for s in states if s[1] or s[2])} cycles with a throttled app, "
          f"{len(restr)} restriction rows, observation rows {obs}, cpu {cpu_s:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
