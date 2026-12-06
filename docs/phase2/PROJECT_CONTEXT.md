# PROJECT CONTEXT — Orbit (formerly "PowerLayer")

> Paste this whole file into a new conversation to give it full context.
> Last verified against the code: 2026-12-05 (after the review-fix pass on branch `review-fixes`).
> Companion docs in this folder: `PHASE2_CODE_REVIEW.md` (the 34-item review),
> `PHASE2_NOTES.md` (what was fixed, how, what is left, guidance for Phase 2),
> `ORBIT_Phase_2_Development_Plan.pdf` lives in ~/Downloads.

---

## 1. What the project is

**Orbit** is a battery-aware adaptive background-app manager for **Linux laptops**. It
watches running apps, uses a small ML model (RandomForest) to guess whether each app is
needed right now, and **lowers the CPU/IO priority** of apps it thinks are unused, using
native Linux mechanisms (systemd user units / cgroups v2; optional per-app `tc` shaping).

- Working title **PowerLayer**; user-facing name **Orbit**. Service units and the CLI are
  now `orbit` everywhere; some file/class names still say powerlayer (e.g.
  `tools/powerlayer_daemon.py`, `PowerLayerModel`, `powerlayer.db`, icons).
- Academic/mentor project (folder `Ccp_CSBS`, README has a "mentor demo").
- **Phase 1 = Linux.** Phase 2 (PDF) = Windows port + context learning + profiles etc.
- Fully local, SQLite, no cloud, no deep learning.

## 2. Location & environment

- Root `/home/hemanth/Ccp_CSBS/`; code in `powerlayer/` (**all commands run from there**).
- `powerlayer/` **is a git repo** (remote `origin` = github HemanthRaj0C/Orbit-notmine, branch
  `main`). Review fixes are on local branch **`review-fixes`** (uncommitted unless the user asked).
- Dev machine: Fedora 43, **Hyprland on Wayland** (no uwsm; apps launched by Hyprland land in
  root-owned `session-3.scope`), zsh, Python 3.14, Wi-Fi `wlo1`, battery **BAT0** (HP; reports
  `charge_*` in µAh, `current_now` empty), adapter `ADP1`, cgroups v2, systemd user manager.

## 3. Architecture / pipeline

```
psutil + /proc ─► collector/appid.py ─► per-APP features ─► RandomForest ─► PolicyEngine ─► ThrottleStateMachine ─► Enforcer
 (cgroup, ppid)    (group PIDs into apps:   (core/daemon.py    (3 classes)   (protection,     (hysteresis: N votes   (systemd set-property on the
collector/desktop.py  unit or process tree;  in-memory history)              hard overrides,  to throttle, M to      app's unit; raw cgroup fallback;
 (focused pid,        protected apps)                                         fg/audio/fullscr, release; instant      optional net helper; every
  fullscreen, idle)  collector/media.py (audio pids)                          conf gate, shadow) release on fg/audio)  restriction persisted first)
collector/battery.py                         SQLite: events, events_hourly, action_log, user_corrections,
                                                     active_restrictions, daemon_health
                          CLI (status/explain/override/report/mode/purge/benchmark) + GTK tray (reads heartbeat)
```
Labels: `active_needed` | `idle_likely` | `background_unused`. Actions: `allow` | `throttle` | `skip`.
Each Decision also has a **vote**: `throttle` | `allow` | `release` (immediate) | `hold` (keep state).

## 4. Directory map (`powerlayer/`)

| Path | Purpose |
|---|---|
| `config.yaml` | Read-only, validated config (storage, collector, policy, shadow_mode, notifications, enforcer, logging). Reloaded on mtime change. |
| `core/paths.py` | All absolute paths (runtime dir overridable with `ORBIT_RUNTIME_DIR`, config with `ORBIT_CONFIG`), unit names `orbit.service`/`orbit-tray.service`. |
| `core/config.py` | `DEFAULTS`, built-in `DEFAULT_WHITELIST` (always applied; config whitelist is additive, globs allowed), `load_config()` (deep-merge + validate, returns problems), `ConfigWatcher` (mtime reload, keeps last good config). |
| `core/state.py` | `data/runtime/state.json` (atomic): `shadow_mode`, `paused`. `effective_shadow()`: state > `--live/--shadow` > config. |
| `core/daemon.py` | `OrbitDaemon` (cycle logic), `AppHistory` (monotonic fg time, first-seen, I/O-burst sync proxy), `InstanceLock` (flock), `setup_logging` (rotating), `in_active_hours`, `app_category`. |
| `tools/powerlayer_daemon.py` | Entry point: `--live/--shadow`, `--interval`, `--db`, `--verbose`, `--once`, `--cleanup`. |
| `collector/desktop.py` | Foreground providers: hyprland, sway/i3, niri, kde (kdotool), gnome (Window Calls ext / Introspect), x11 (xdotool/xprop); idle: mutter, screensaver, xprintidle, `/proc/interrupts` input IRQs. Discovers compositor sockets when run as a service. Unknown → None. |
| `collector/appid.py` | `group_apps()`: app = first ancestor in a user unit (app.slice/background.slice) else top-level ancestor below session roots; leader name skips wrappers (bwrap, sh…); protects system/session.slice, init.scope, compositor/session roots, whitelist (app name only); drops other UIDs, kernel threads, Orbit itself. |
| `collector/media.py` | `audio_pids()` via `pactl -f json list sink-inputs` (non-corked) or `pw-dump`. |
| `collector/battery.py` | Generic battery discovery (type=Battery, skips scope=Device), energy/charge-based fractional %, power, status, `on_ac_power()`. No battery → None. |
| `collector/proc_reader.py` | Legacy API (`snapshot_processes`, `get_active_window_pid`, `get_idle_ms` ≥0) now delegating to desktop.py. `io_bytes` = disk I/O; `net_bytes`=0. |
| `collector/monitor.py`, `collector/psi_reader.py` | Monitor class (used by `tools/demo_live.py`, not production); PSI reader (not yet a feature). |
| `storage/schema.sql` + `storage/db.py` | Tables below; `get_connection()` (WAL, busy_timeout, schema + `migrate()`), `transaction()` (real BEGIN/COMMIT on autocommit conns, savepoints when nested), `BatchedWriter` (atomic flush, re-queues on failure). |
| `storage/aggregator.py` | One transaction: hourly buckets (whole hours only), `avg_battery_drain` = first−last % in the hour, `avg_battery_pct`; deletes raw >48 h; retention for hourly/action_log; WAL checkpoint. Run hourly by the daemon. |
| `model/features.py`, `model/base_model.py` | 13 engineered features; RF (200 trees, depth 12, balanced). |
| `model/correction_layer.py` | Soft per-app factor (no longer forces conf=1.0) + `get_mode()` hard rules (`always-allow`/`always-throttle`), case-insensitive, keeps cache on DB errors. |
| `policy/engine.py` | `decide(event, cpu_history, history_count, log=True)`; order: whitelist/protected → always-allow → foreground/audio/fullscreen → always-throttle → unknown fg (skip) → model+factor → confidence gate → shadow → throttle. No PID cooldown. |
| `policy/state_machine.py` | `ThrottleStateMachine` (per app key): throttle after `throttle_votes`, release after `release_votes` or instantly on `release`; `block_new_throttles()` for resume grace; `forget_missing()`. |
| `enforcer/__init__.py` | `Enforcer` facade over `Target(key,name,units,pids,cgroups)`: `setup`, `can_throttle`, `throttle`, `release`, `release_all`, `reconcile`, `teardown`, `status`; `cleanup_database()`. Persists `active_restrictions` before applying. |
| `enforcer/systemd_scope.py` | `systemctl --user set-property --runtime UNIT CPUWeight= IOWeight=`; records previous values; restore exact. |
| `enforcer/cgroup.py` | Raw cgroup fallback (root/non-systemd): token-split controller check, records original cgroup + pid starttime, moves back on release, keeps tracking on failure. |
| `enforcer/network.py` + `scripts/orbit-net-helper` | Optional per-app egress shaping via root helper (nftables `socket cgroupv2` mark → tc HTB class 1:20 via fw filter); disabled by default; never touches a custom root qdisc. |
| `cli/` | argparse CLI: `status` (heartbeat, mode, capabilities), `explain`, `override` (hard modes), `report`, `mode [shadow|live|pause|resume]`, `purge --yes [--older-than D]`, `benchmark`. Tray: heartbeat-based status, toggle writes state.json, restart/logs for systemd or local. |
| `evaluation/benchmark.py` | A/B benchmark: generic battery, energy-counter drain (W) + %/h, refuses on AC, aborts phase if charger plugged, controls `orbit.service` or local daemon, warns if shadow. |
| `scripts/` | `orbit.service` (ExecStopPost=--cleanup, WantedBy=default.target), `orbit-tray.service`, `orbit-tray.desktop` (XDG autostart imports session env), `orbit-net-helper`, `train_base_model.py` (label leakage removed). |
| `assets/icons/hicolor/` + `scripts/render_icons.py` | Orbit icon set (planet + orbit ring; teal active, amber saving, indigo shadow, slate paused/stopped; SVG + PNG 16–256), installed to ~/.local/share/icons by tray/installer. |
| `scripts/bootstrap.sh` | Any-distro dependency setup used by run_local.sh + install.sh: distro detection, missing-package check, one prompt + one sudo password, .venv, pip, model compatibility/retrain, `.setup-state` fast path. `./run_local.sh setup` forces it. |
| `install.sh` | User-only installer: venv (`--system-site-packages`), `~/.local/bin/orbit`, units + autostart, migrates old powerlayer units, removes old wildcard tc sudoers, `--with-network`, `--system-deps`, `--uninstall`. |
| `tests/` | 7 plain-Python suites (run each with python3; `./run_local.sh test`): cli 25, collector 15, core 40, enforcer 22, model 20, policy 31, storage 9 = **162 pass**. |

## 5. Database schema
- **events**: id, timestamp, app_name (APP name now, e.g. `zen`), pid (main pid), event_type ('foreground'|'idle'), cpu_pct (summed over the app), net_bytes (NULL = not measured), battery_pct (NULL when no battery), io_bytes (disk bytes this cycle), on_ac.
- **events_hourly**: hour_bucket, app_name, avg_cpu_pct, total_net_bytes, avg_battery_drain (% lost in the hour), event_count, avg_battery_pct.
- **user_corrections**: app_name PK COLLATE NOCASE (stored lower-case), correction_factor, observation_count, last_updated_ts, **mode**.
- **action_log**: as before (+ enforcer_cmd, battery_before now filled). Logged on change / transition / every 10 min per app (not every cycle).
- **active_restrictions**: target PK (`unit:…`, `pid:PID:START`, `net:KEY`), kind, app_name, applied_ts, undo JSON.
- **daemon_health**: single row heartbeat (pid, last_cycle_ts, cycle, shadow_mode, capabilities JSON, throttled_apps JSON, battery, on_ac, errors, message='stopped' on exit).

## 6. Key behaviours
- Live features: `time_since_last_foreground` = monotonic seconds since last focus (suspend doesn't count), or since first observed if never focused (DB history before the first recorded foreground event is ignored); `sync_freq_ratio` = I/O-burst proxy (recent burst rate ÷ long-term EMA, 1.0 until warmed up); `cpu_pct_relative` = app CPU ÷ app mean (after 10 obs); active hours `[start,end)` from config.
- Suspend/resume detected via CLOCK_BOOTTIME − CLOCK_MONOTONIC jump → `resume_grace_seconds` without new throttles.
- Only apps with CPU ≥ 0.1 %, foreground, audio or currently throttled are evaluated each cycle.
- Notifications only on actual transitions, per app.
- Adaptive interval: 7 s when input seen in last 60 s or idle unknown, else 45 s (`--interval` overrides).

## 7. How to run
```bash
./run_local.sh test | e2e | start | start --demo | stop | restart | cleanup
./run_local.sh status | report | explain <app> | override <app> --always-allow|--always-throttle|--reset
python3 cli/__init__.py --db data/runtime/sandbox.db mode shadow|live|pause|resume
python3 tools/powerlayer_daemon.py --shadow --once --verbose     # one diagnostic cycle
./run_local.sh benchmark --duration 15                           # on battery only
./install.sh [--with-network] [--system-deps] [--uninstall]      # never with sudo
```

## 8. Status (2026-12-05)
- Any-distro setup + tray hardening done (Kali, Ubuntu 24.04, Debian 13, Fedora 43, Arch, openSUSE verified in containers).
- All 11 critical review bugs and most medium ones fixed (see PHASE2_NOTES.md for the item-by-item table and verification evidence). 162/162 tests pass.
- Verified live on the dev laptop: Hyprland foreground detection works even without session env; zen + tab processes grouped into one app; real systemd throttling of a test scope applied (CPUWeight=50) and restored on SIGTERM; after SIGKILL, `--cleanup` restored it; second daemon instance refused.
- Remaining big item: **the model is trained only on synthetic personas** (≈99 % synthetic accuracy is meaningless); real confidence on live apps is ~0.5–0.8, so with thresholds 0.90/0.97 it rarely throttles — by design until real labelled data exists (Phase 2 "learning").
- `config.yaml` has `shadow_mode: false` (user's choice); recommended to run shadow for a few days first.

## 9. Known gaps / TODO candidates
1. Real-data model pipeline (implicit labels from shadow decisions, calibration, thresholds from measured false-throttle rate).
2. Per-app network bytes (needs eBPF / nethogs-like accounting); PSI not used as a feature; learned active hours; feedback loop / `battery_after` / `reverted`.
3. Apps in root-owned `session-N.scope` (compositor `exec` without uwsm) cannot be throttled without root.
4. GNOME Wayland needs the Window Calls extension; KDE needs `kdotool` for foreground detection.
5. Naming leftovers (powerlayer file/class names, `powerlayer.db`, icons).
6. Tests are plain scripts (no pytest/CI yet); no plots for the benchmark.

## 10. Design principles to keep
- Relative features; safe cold-start defaults; **unknown context ⇒ never throttle**.
- Never retrain at runtime; personalization via corrections. User overrides are **hard rules**.
- Decide **per app**, not per PID. Hysteresis for throttling, instant release for user-facing signals.
- **Every restriction is persisted before it is applied and is always undoable** (startup reconcile, ExecStopPost, `--cleanup`).
- config.yaml is read-only; runtime toggles live in state.json.
- Enforcers never crash the daemon; every action + command is logged for `explain`.
- No process killing; no interface-wide network throttling; no wildcard sudo.
