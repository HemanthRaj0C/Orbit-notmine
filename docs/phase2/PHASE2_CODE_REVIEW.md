# ORBIT — Full Code Review & Additions to the Phase 2 Plan

> Companion to `ORBIT_Phase_2_Development_Plan.pdf`. Everything in that PDF stays as it is.
> This document lists **only what the PDF does not cover**: bugs, edge cases, and extra improvements
> found by reading the whole codebase and testing it on the dev laptop (Fedora 43, **Hyprland on Wayland**, battery `BAT0`).
> Reviewed: 2026-12-04. Line numbers refer to `powerlayer/`.

---

## 0. The headline finding: Orbit has never acted on real data

The real-usage database (`data/runtime/sandbox.db`, 4,852 events from 19 Jul to 4 Aug) shows:

| Check | Result |
|---|---|
| Events with `event_type = 'foreground'` | **0 of 4,852**. The foreground app was never detected. |
| Decisions that were `throttle` or `allow` | **0 of 4,849**. Every decision was `skip`. |
| Why skipped | 4,708 were "confidence too low" and the rest were whitelisted. |
| Model confidence on real data | Mostly **0.56–0.77**. The threshold is 0.85–0.97, so it is never reached. |
| Hourly aggregates | 0. Raw events from July are still in `events`. |
| User corrections / enforcer commands logged | 0 / 0 |

The demo looks good because it runs on **simulated** data (`demo.db`). On the real laptop the pipeline runs but never makes a decision. Bugs 1, 2 and 9 below explain why. **Fix these before any Phase 2 feature**, because Phase 2's evaluation depends on real decisions happening.

---

## 1. Critical bugs (not in the PDF)

### 1. Foreground-app detection doesn't work on Wayland
`collector/proc_reader.py:151` `get_active_window_pid()` only supports `xdotool`, which is X11-only. The `wmctrl` branch reads data and then throws it away. On Hyprland, GNOME-Wayland and KDE-Wayland it always returns `None`. As a result:
- No app is ever "foreground", so `time_since_last_foreground` defaults to 7200 s for every app (daemon line ~285).
- That is the model's **most important feature (27% importance)**, so every app looks like a stale background app.

**Fix:** add a foreground provider for each compositor:
- Hyprland: `hyprctl activewindow -j` returns the `pid`.
- Sway: `swaymsg -t get_tree`.
- GNOME: a Shell extension or `org.gnome.Shell.Introspect`.
- KDE: KWin scripting/D-Bus.
- Keep X11 `xdotool` as the last fallback.

**Safety rule:** if the foreground app can't be determined, treat the system as "unknown context" and do **not** throttle.

### 2. The battery path is hard-coded to `BAT2`
`collector/monitor.py:101` `detect_battery_path()` and `evaluation/benchmark.py:63` `_find_battery()` only check `/sys/class/power_supply/BAT2`. This laptop has **`BAT0`**, and most laptops use BAT0 or BAT1. Two consequences:
- The daemon falls back to a **fake `battery_pct = 100.0`** (`tools/powerlayer_daemon.py:240`). 4,167 of 4,852 stored rows are exactly 100.0. That fake value pollutes the reports, and the tray shows "Battery: 100%".
- The benchmark can't find a battery on this machine at all.

`config.yaml` says `battery_path: "auto"` (scan `BAT*`), but nothing implements that. **Fix:** scan every `/sys/class/power_supply/*` entry with `type == Battery`, and store `NULL`, not 100, when there is no battery.

### 3. `override --always-allow` does not protect the app
`model/correction_layer.py:87` only multiplies the `active_needed` probability. I verified this by running the real class:

| Override | Model output | After correction | Result |
|---|---|---|---|
| `--always-allow` (×3.0) | background_unused 0.99 | background_unused **0.98** | **Still throttled** |
| `--always-allow` (×3.0) | idle_likely 0.95 | idle_likely **0.90** | **Still throttled** |
| `--always-throttle` (×0.1) | active_needed 0.90 | active_needed 0.47 | Never throttled |

The user's explicit choice is overridden whenever the model is confident. **Fix:** treat always-allow and always-throttle as **hard rules in the PolicyEngine**, checked before the model runs, the same way the whitelist is. Use the soft factor only for automatic feedback (PDF §3, "feedback loop").

### 4. Throttling flaps on and off every cycle
Cooldown (`policy/engine.py`, step 6) returns `skip`. For anything that is not `throttle`, the daemon calls `enforcer.release()` (`powerlayer_daemon.py:339`). So the sequence is:
- Cycle 1: throttle.
- Cycle 2 (7 s later): cooldown → skip → **release**.
- Repeat every ~30 s.

The app is only throttled for about 1 cycle out of every 5. Each switch also sends a desktop notification. Notification state is keyed by **app name** (`:337`, `:346`) while decisions are made **per PID**, so an app with many processes (browsers, Electron) produces "Throttled X / Released X" spam every cycle.

**Fix:** keep the throttle lifecycle as a per-app state machine with **hysteresis**: N throttle votes before throttling and M allow votes before releasing. A cooldown should mean "keep the current state", not "release".

### 5. Stopping the daemon leaves apps throttled
`powerlayer_daemon.py:350` only catches `KeyboardInterrupt` (SIGINT). `systemctl stop`, the tray's restart, and `run_local.sh stop` (`kill`) all send **SIGTERM**, which kills Python without running the `finally:` block, so `enforcer.teardown()` never runs. Processes stay inside the throttle cgroup and any tc qdisc stays on the network card. A crash or SIGKILL has the same effect.

**Fix:**
1. Add a SIGTERM/SIGHUP handler.
2. Add **startup reconciliation**: on start, release every PID still in the Orbit cgroup and remove stale qdiscs.
3. Add a systemd `ExecStopPost=` cleanup as a safety net.
4. Persist active restrictions in a DB table so recovery knows what to undo. This ties into PDF §4F.

### 6. The tray's shadow-mode toggle does nothing
`run_local.sh` and both service files always start the daemon with `--live`, and `--live` forces `shadow = False` every cycle (`powerlayer_daemon.py:218-219`). So the tray checkbox writes `config.yaml` and nothing changes. Two more issues:
- When shadow mode is switched on mid-run, `Enforcer.release()` returns early in shadow mode (`enforcer/__init__.py:136`), so **already-throttled apps are never released**.
- `NetworkEnforcer` keeps its own shadow flag from startup and is never updated.

**Fix:**
- Use one source of truth for the mode, such as a runtime state file or DB setting.
- Let `--live` set only the initial value.
- When shadow mode turns on, release everything first.

### 7. Network throttling is broken in four separate ways
`enforcer/network.py`:
1. `_run()` (`:236`) calls `tc` **without `sudo`**, so the sudoers rule from `install.sh` is never used. The log shows `RTNETLINK answers: Operation not permitted`.
2. The HTB setup (`:173`) creates a throttle class but **never adds a `tc filter`**, so no packet ever reaches it.
3. `net_cls` (`:61`, `:227`) is a **cgroup v1** controller. It never appears on cgroup v2, and the path `/sys/fs/cgroup/net_cls/<pid>` doesn't exist. Per-app shaping therefore can never work as written.
4. **This is the most dangerous one.** The TBF fallback (`:205`) replaces the root qdisc, so the **whole Wi-Fi** is limited, and it never adds the PID to `_throttled`. `release()` (`:151`) then returns `False`, so the limit **stays until a clean teardown**. Combined with bug 5, the user's internet can stay at 300 kbit even after Orbit is stopped. This is hidden today only because `tc` fails without root.

In addition, `_setup_qdisc()` deletes any existing root qdisc at startup (`:176`), which wipes the user's own network configuration.

**Fix:**
- Disable the interface-wide fallback by default. The PDF agrees.
- For per-app shaping on cgroup v2, mark packets with nftables `socket cgroupv2` and match them with a `tc fw` filter, or use eBPF.
- Report the capability as unsupported when neither is available.

### 8. Releasing an app puts it in the wrong cgroup
`enforcer/cgroup.py:221` moves the released PID into the **daemon's own** cgroup (`/proc/self/cgroup`), not the app's original scope (for example `app-firefox-xxx.scope`). That has two effects:
- The app loses its systemd scope.
- If the daemon's cgroup has controllers enabled, the write fails because of cgroup v2's "no internal processes" rule. The PID is then dropped from tracking (`:233`) **while still throttled**.

**Fix:** record each PID's original cgroup when throttling and move it back there. A simpler alternative is in §3.

### 9. On real data the model never reaches the confidence threshold
The model is trained only on synthetic personas. Live features are out of distribution (foreground is always 7200 s, `sync_freq_ratio` is always 1.0, active hours are fixed). The result is probabilities of about 0.6, so nothing is ever decided. The PDF lists the placeholder features but not this outcome.

**Fix:**
- Collect **real labelled data** in shadow mode. Implicit labels: if the user brings an app to the foreground within X minutes of a "would throttle" decision, that was a false positive.
- Calibrate the probabilities (`CalibratedClassifierCV`).
- Choose thresholds from a precision–recall curve on real data.

### 10. The whitelist misses desktop-critical processes
These processes appear in the real data and are **not** protected:
- `Hyprland` (the compositor) and `waybar` (the bar)
- `kitty` (the terminal)
- `pipewire-pulse` (audio; only `pipewire` is protected), plus `wireplumber` and `xdg-desktop-portal*`
- `gnome-shell`, `kwin_wayland` and `plasmashell` on other desktops
- **Orbit's own `python3` daemon, tray and CLI**

Matching is by exact name, so `systemd` does not cover `systemd-journald` or `systemd-logind`. Kernel threads such as `irq/9-acpi` also get through the filter.

**Fix:** protect by **cgroup/slice** (`system.slice`, `session-*.scope`, the compositor), skip root-owned and other users' processes, never throttle Orbit itself, and drop kernel threads (PPID 2).

### 11. Browser tabs would be throttled while you're using them
Zen and Firefox tab processes are called `Isolated Web Co` (278 rows in the data). Their name differs from the browser's, so they are **never foreground** and get categorised as `system_utility`. Once Orbit starts acting, the tab playing your video is a throttle candidate. Electron apps have the same problem.

**Fix:** add an **app identity layer** that groups PIDs by systemd scope (`app-*.scope`), `.desktop` ID, or process tree, and makes one decision per app rather than per PID.

---

## 2. Medium bugs and edge cases

| # | Where | Problem |
|---|---|---|
| 12 | `storage/db.py:50` + `BatchedWriter.flush`, `aggregator.run` | The connection uses `isolation_level=None` (autocommit), so `with conn:` **is not a transaction**. I verified that a failed batch leaves partial rows behind. If the aggregator crashes between INSERT and DELETE, data is **double-counted** on the next run. Use explicit `BEGIN`/`COMMIT`. |
| 13 | `powerlayer_daemon.py:262-313` | For every process on every cycle, the daemon runs 4 queries, including a full-history `COUNT(*)` and `AVG()`, and commits each row separately. It gets slower as the DB grows. A fresh DB isn't put in WAL mode, so the CLI and tray can hit "database is locked". |
| 14 | daemon `time_since_last_fg` | Uses wall-clock time. After **suspend/resume** every app suddenly looks stale and gets mass-throttled the moment you open the lid. NTP clock jumps cause the same thing. Detect resume (logind `PrepareForSleep`) and pause decisions for a grace period. |
| 15 | `powerlayer_daemon.py:295` | `9 <= hour <= 18` covers until 18:59, and this feature carries **16% of the model's weight**. Every evening the whole system changes behaviour regardless of what you're doing. |
| 16 | `policy/engine.py` `_last_throttled`, `cgroup._throttled` | Keyed by PID and never pruned, so memory grows and a **reused PID** inherits another app's cooldown. A reused PID can also get "released" into the wrong cgroup. |
| 17 | `enforcer/cgroup.py:96` | `"cpu" not in current` matches the substring inside `cpuset`, so when the parent only has `cpuset` enabled, the `cpu` controller is never turned on and throttling silently does nothing. Split the string into tokens before comparing. |
| 18 | `evaluation/benchmark.py:328-410` | It stops and starts the **`orbit`** unit, but the installer enables **`powerlayer`**. The baseline phase therefore runs **with Orbit still active**, and Phase B starts a **second daemon**. Paths like `data/runtime/daemon.pid` and `./run_local.sh` are relative, so it only works from the project root. |
| 19 | benchmark method | It measures integer `capacity` (1% steps). A 10-minute phase often moves 0–2%, which is mostly noise. Use `energy_now`/`charge_now` (µWh), check the `status == Discharging`, and refuse to run on AC power. |
| 20 | daemon | There is no single-instance lock, so `run_local.sh start`, the systemd service and the benchmark can run daemons side by side, fighting over the same cgroup and DB. Use `flock` on the pid file. |
| 21 | `cli/tray.py:305` | Shows "Orbit — Active" whenever the DB is readable, **even if the daemon is dead**. Use a heartbeat row or a pid check. |
| 22 | `cli/tray.py:579` | `GLib.timeout_add(500, …)` returns `True`, so it **repeats every 0.5 s forever**. A battery-saving app is waking the CPU twice a second. |
| 23 | `cli/tray.py:479` | The shadow toggle rewrites `config.yaml` with `yaml.safe_dump`. That **deletes every comment**, re-sorts keys, and the write isn't atomic, so the daemon may read a half-written file. |
| 24 | tray "Restart Daemon" / "Follow Logs" | These only work for the systemd service, not `run_local.sh`. "Daemon restarted." is shown even when the restart failed. |
| 25 | `scripts/*-tray.service:30` | `DISPLAY=:0` is hard-coded, which is wrong for Wayland sessions. Import the session environment instead (`systemctl --user import-environment`). |
| 26 | daemon config reload `:209-232` | Every exception is silently swallowed, so a YAML typo gives no feedback. If a user removes the `whitelist:` key, the whitelist becomes **empty**. |
| 27 | `collector/proc_reader.py:244` | `net_bytes` is actually **disk I/O** (`io_counters`), cumulative and not per cycle. It's mislabelled as network. |
| 28 | `storage/aggregator.py:76` | `avg_battery_drain` stores the average battery **level**, not the drain. Reports built on it will be wrong. |
| 29 | `user_corrections` | The primary key is case-sensitive while the cache is lower-cased. `Discord` and `discord` become two rows, and one of them wins at random. |
| 30 | daemon stdout | It prints a full process table every 7 s, which floods the systemd journal. `powerlayer.log` has no rotation. |
| 31 | enforcer | It tries to throttle root-owned and other users' processes, producing a permission warning every cycle. Filter by UID first. |
| 32 | `install.sh:178` | `NOPASSWD: tc *` gives passwordless **root control of networking**, and the code doesn't even use it. The service file comments say `sudo ./install.sh`, but the script must run as the user; with sudo, it installs into root's home. |
| 33 | `scripts/train_base_model.py` | `cpu_trend_last_3_cycles` is **generated from the label**, which leaks the answer into the training data and inflates the test accuracy. Its importance is only 7.7%, but the reported metrics are not real evidence. |
| 34 | `tests/` | Nothing tests the daemon loop, tray, benchmark or installer. Bugs 3–8 all live in untested code. |

---

## 3. Additions to strengthen the Phase 2 plan

These go beyond the PDF's feature list and directly reduce the risks above.

1. **Use systemd instead of moving PIDs around.** For user apps, run `systemctl --user set-property --runtime app-<x>.scope CPUWeight=20` (and `IOWeight=`, `MemoryHigh=`). That avoids cgroup moves entirely and makes release a one-line undo. It fixes bugs 8 and 16 and gives memory and I/O control (PDF §4E) almost for free.
2. **Per-app throttle state machine** (`normal → throttled → restoring`) with hysteresis, a maximum duration, and a persisted `active_restrictions` table. This is the backbone of the PDF's recovery and simulation features (§4F).
3. **Media and "do not disturb" signals:** never throttle an app that is playing audio (PipeWire/`pactl`), reporting "Playing" over MPRIS, holding an idle or sleep inhibitor (video calls, presentations), or running fullscreen. These are cheap, very reliable signals and power the PDF's Meeting/Gaming modes (§4D).
4. **Wayland-first foreground and idle providers** inside the PDF's `platform/` layer, with a capability report. For example: "foreground: hyprctl ✓, idle: ✗".
5. **App identity layer** (bug 11): one identity per app, using the desktop ID, scope or exe. Decisions, history, overrides and notifications should all use that identity.
6. **Real-data model pipeline:** shadow-mode logging → implicit labels → periodic offline retraining → calibration → a threshold chosen from the measured false-throttle rate. This turns the PDF's "Prediction quality" metric (§8) into something you can actually measure.
7. **Runtime state vs config:** keep `config.yaml` read-only and validated against a schema (e.g. pydantic). Put toggles (shadow mode, profile, pause) in a separate state file or DB table, written atomically.
8. **Health and heartbeat:** the daemon writes `last_cycle_ts`, enforcer capabilities and error counts every cycle. The tray, CLI and the PDF's health panel (§4G) read this instead of guessing.
9. **Engineering hygiene:**
   - `git init` (the project is not under version control).
   - A `pyproject.toml` and a venv.
   - pytest plus CI.
   - `RotatingFileHandler` for logs.
   - A single name (Orbit) everywhere.
10. **Privacy:** the DB is a log of your app usage. Document that it stays local, and add `orbit purge` and a retention setting.

---

## 4. Suggested order (fits PDF stage 1, weeks 1–2)

1. `git init` and freeze Phase 1 (PDF step 1).
2. **Safety first:** SIGTERM handling and startup reconciliation (5), disable the TBF fallback and stale qdiscs (7), restore apps to their original cgroup (8), a whitelist based on cgroups and UIDs (10).
3. **Make it see:** a Wayland foreground provider (1), battery autodetection (2), the PDF's P0 items.
4. **Make decisions correct:** hard overrides (3), hysteresis and the state machine (4), a mode toggle that works (6), app identity (11).
5. Run in **shadow mode on real data** for a few days. Check that decisions are actually produced, then fix calibration (9).
6. Only then move on to PDF stage 2 and later.
