# Orbit 2.0: Phase 2 Implementation Plan

This plan is based on `ORBIT_Phase_2_Development_Plan.pdf`. It maps the PDF to the real code as of **2026-12-05** (branch `main`, commit `eb1032e`).

- **Companions:** `PROJECT_CONTEXT.md` (what Orbit is) and `PHASE2_NOTES.md` (what the review fixes changed and the evidence).
- **Guardrails from the PDF:** these apply to every task below.
  - Never kill a process.
  - Whitelisted apps are always protected.
  - New apps need stricter confidence thresholds.
  - Every new signal runs in shadow mode before it is allowed to enforce anything.
  - Every action is logged.
  - An enforcer failure is contained and never crashes the daemon.

---

## 0. Baseline check (done on 2026-12-05)

| Check | Result |
| :--- | :--- |
| Unit and integration tests | **162 / 162 pass** (cli 25, collector 15, core 40, enforcer 22, model 20, policy 31, storage 9). The PDF baseline was 110 / 111. |
| `run_local.sh e2e` | All 6 pipeline steps pass (6,064 events, 39 apps). |
| `start` → `status` → `stop` | Daemon running, cycle every ~7 s, mode LIVE. The tray uses `appindicator` (SNI host found). 0 errors or tracebacks in the log. The stop was clean. |
| Leftover throttles | None. Every `app-*` scope shows `CPUWeight=[not set]`. |
| `install.sh` / `--uninstall` | It was run at 23:15–23:16. The service started on `powerlayer.db` and stopped cleanly. No unit files or CLI were left behind. |
| Git | Working tree clean. `main` is **1 commit ahead of `origin/main`** (not pushed yet). |

**Known limits carried into Phase 2:**
- The model was trained on synthetic data, so it rarely becomes confident enough to throttle.
- Apps that live in `session-N.scope` can't be throttled without root.
- The network helper hasn't been tested on hardware.
- No battery A/B numbers have been measured yet.

---

## 1. PDF §3 "required improvements": where each one stands

The review-fix round already closed most of the P0 items. Only the rows marked **TODO** or **Partial** need new work.

| Prio | PDF gap | Status | What remains |
| :--- | :--- | :--- | :--- |
| P0 | Negative idle time | **Done** | The backlight heuristic was removed and the value is clamped ≥ 0. Tests exist. |
| P0 | Daemon bypasses BatchedWriter / aggregator | **Done** | The daemon writes through BatchedWriter. The aggregator runs hourly with retention from `config.yaml → storage:`. |
| P0 | `net_bytes` always 0 | **Partial** | It is now honestly NULL ("not measured"). Real per-app bytes come in **task 1.4**. |
| P0 | Interface-wide network fallback | **Done** | Removed. Per-app limiting goes through the opt-in helper only. |
| P0 | Hard-coded enforcer values | **Done** | Weights come from config, and config.yaml hot-reloads. Still to add: validation with readable errors (**task 1.2**). |
| P1 | PSI imported but unused | TODO | **Task 3.2** (context), then **4.3** (policy). |
| P1 | Active hours hard-coded | **Partial** | The hours are configurable and wrap past midnight. Learning them is **task 3.1**. |
| P1 | `sync_freq_ratio` placeholder | **Partial** | An I/O-burst proxy replaced the constant 1.0. **Task 3.4** decides between "real" and "marked unavailable". |
| P1 | No automatic feedback loop | TODO | **Task 3.3**. |
| P1 | `battery_after` / `reverted` unused | TODO | **Task 1.3** (record) and **3.3** (use). |
| P2 | Benchmark limited | **Partial** | It measures energy-counter watts and refuses on AC. Multi-run statistics are **task 5.3**. |
| P2 | PowerLayer / Orbit naming | **Partial** | User-facing names, services and icons say Orbit. Files, `powerlayer.db` and class names don't yet (**task 1.5**). |

---

## Stage 1: Finish stabilization (weeks 1–2)

**Exit criteria:**
- Schema migrations work.
- Config errors are readable.
- Every restriction records its before/after state and the reason it was released.
- CI is green on two distros.
- A first real A/B benchmark has been run.

### 1.1 Schema versioning and migrations *(must come first, because every later stage adds tables)*
- **Where:** `storage/db.py`, plus a new `storage/migrations/`.
- **How:**
  - Use `PRAGMA user_version`.
  - Each migration is a numbered `NNN_name.sql` file applied inside `db.transaction()`.
  - Today's `schema.sql` becomes migration 001.
  - The DB is backed up (`*.bak-vN`) before migrating.
- **Tests:**
  - A fresh DB lands at the latest version.
  - A v1 DB with data migrates without losing rows.
  - A failed migration rolls back.

### 1.2 Config validation
- **Where:** `core/config.py`.
- **How:**
  - Use a small schema (ranges, types, allowed values) with no new dependency.
  - On startup, an invalid config means a readable error and exit.
  - On hot reload, an invalid config is logged, the old config is kept, and the tray shows a warning.
- **Tests:**
  - A bad weight (0 or 10001), an unknown key and a wrong type each fail on startup.
  - A bad config on reload leaves the old config running.

### 1.3 Restriction audit trail (`battery_after`, `reverted`)
- **Where:** `enforcer/__init__.py` and `core/daemon.py`, plus a new `restriction_events` table (migration 002).
- **Recorded fields:**
  - `app`, `unit`, `applied_at`, `released_at`
  - `release_reason`: `foreground | audio | fullscreen | mode_change | max_duration | pressure | manual | crash_cleanup`
  - Battery % and watts at apply and at release
  - CPU seconds the app used while restricted
  - `regret`: the app was refocused within N minutes
- **Caveat:** label battery deltas as **observational, not causal**, as the PDF requires.
- **Tests:** every release path writes exactly one closed row, including the crash-cleanup path.

### 1.4 Per-app network bytes (observation only)
- **Root-free first:** read `/sys/fs/cgroup/<unit>/` for anything usable.
  - cgroup v2 has no net counters, so the realistic options are:
    - **(a)** nftables counters `socket cgroupv2 level N "<path>" counter`, added by the existing root helper (opt-in, part of `--with-network`).
    - **(b)** eBPF `cgroup_skb` (needs root and bcc/libbpf). This is too heavy and is a stretch goal.
- **Plan:** implement (a) inside `orbit-net-helper` as `count-add` / `count-read` commands. Without the helper, `net_bytes` stays NULL, and status says "network bytes: not measured (helper not installed)".
- **Tests:** unit-test the helper's argument validation and the parsing of `nft -j` output. Do a manual hardware test.

### 1.5 Hygiene
- Rename the leftovers:
  - `powerlayer.db` → `orbit.db`, with a migration that renames the file if the old one exists.
  - `tools/powerlayer_daemon.py` → `tools/orbit_daemon.py`, keeping a shim for one release.
  - The log name and the `PowerLayer*` class names.
- Add `pyproject.toml`.
- Convert the custom test runner to **pytest**, keeping the `run_local.sh test` entry point.
- **CI:** GitHub Actions running pytest on `ubuntu-latest` and in a `fedora:latest` container. In Stage 2, add `windows-latest` for the shared and Windows unit tests.

### 1.6 First real benchmark
- Run on battery, live mode, at least 15 minutes per phase, 3 runs.
- Use a scripted workload: a browser with N tabs and a background build or sync loop.
- This gives the **baseline numbers** the PDF asks for before any new feature. Store them in `data/runtime/evaluation_report.md` and copy them to `docs/`.

---

## Stage 2: Platform foundation and Windows (weeks 3–5)

**Exit criteria:**
- The Linux daemon runs unchanged through the new interfaces, with all tests green.
- On Windows the daemon collects processes, foreground app, idle, battery and audio, makes decisions, and runs in **shadow mode**.
- A capability report is shown on both systems.
- Windows enforcement is behind a flag.

### 2.1 Platform interfaces
- **Package name:** call it **`orbit_platform/`**, not `platform/`. A package named `platform/` would shadow Python's stdlib `platform` module.

```
orbit_platform/
  __init__.py          get_platform() -> Platform   (detects linux | windows)
  base.py              Protocols + Capabilities dataclass
  linux/               adapters around today's code (no rewrite)
  windows/             new
```

- **Protocols:** these are wrappers around existing code.

| Protocol | Linux implementation (exists) | Windows implementation (new) |
| :--- | :--- | :--- |
| `ProcessSource` | `collector/proc_reader.py`, `appid.py` | `psutil` (already a dependency) plus exe name / AppUserModelID |
| `ForegroundSource` | `collector/desktop.py` (`DesktopProbe`) | `GetForegroundWindow` → `GetWindowThreadProcessId` (ctypes) |
| `IdleSource` | `desktop.py` (`_InterruptIdle`, Mutter, …) | `GetLastInputInfo` |
| `FullscreenSource` | `desktop.py` (per compositor) | `SHQueryUserNotificationState` |
| `AudioSource` | `collector/media.py` (`pactl`) | WASAPI session enumeration (`pycaw`) |
| `BatterySource` | `collector/battery.py` | `GetSystemPowerStatus`, plus `psutil.sensors_battery()` |
| `PressureSource` | `collector/psi_reader.py` | Processor queue length / memory-commit ratio (PDH counters). These are coarse, so the source is marked "approximate". |
| `Enforcer` backend | `enforcer/systemd_scope.py`, `cgroup.py` | see 2.3 |
| `ServiceHost` | systemd user units | Task Scheduler "at logon" task |
| `SingleInstance` | `flock` | named mutex |

- **Capabilities:** report something like `cpu_throttle=True, io_throttle=False, net_limit=False, net_bytes=False, reason={...}`.
- **Where it shows:** the same table appears in `orbit status`, the tray and the dashboard health panel (PDF §4A, last bullet).
- **Rule:** shared code (`model/`, `policy/`, `storage/`, the correction layer) must not import anything OS-specific. A test enforces this by importing these modules with `sys.platform` patched.

### 2.2 Make the daemon OS-neutral
- **Where:** `core/daemon.py`.
- **How:**
  - Replace direct collector and enforcer imports with `get_platform()`.
  - Make signals portable. Windows has no SIGHUP, so use `SetConsoleCtrlHandler` / a shutdown event there.
  - Make paths portable: `%LOCALAPPDATA%\Orbit` on Windows, unchanged on Linux.
- The `run_cycle` logic stays the same.

### 2.3 Windows enforcement (behind `enforcer.windows.enabled`, default off)
- **v1 mechanism:** both parts are per-process, need no admin rights, and are fully reversible.
  - **EcoQoS** (`SetProcessInformation(ProcessPowerThrottling)`), the same mechanism as Windows' "Efficiency mode".
  - Priority class `BELOW_NORMAL`.
- Store the original priority class in `active_restrictions`, the same safety contract as Linux. Startup reconcile restores it.
- **Job Objects** with weight-based CPU rate are a stretch goal. Browsers already use jobs, so nesting must be tested first.
- **Network on Windows:** reported as unsupported (PDF §4A).

### 2.4 Windows tray, installer and setup
- **Tray:** a `pystray` backend in `cli/tray.py`, chosen by platform. It reuses the same icon PNGs and the same menu model.
- **Installer:** `install.ps1` does the following:
  - Creates the venv and installs the Python packages.
  - Registers the logon task.
  - Puts an `orbit.cmd` shim on PATH.
  - Uninstalls with `-Uninstall`.
- **Bootstrap:** reuse the `.setup-state` fingerprint idea.

### 2.5 Testing
- Unit tests with mocked Win32 calls run on `windows-latest` CI.
- Manual soak in a Windows 11 VM or on a real Windows laptop: shadow mode for one day, then enforcement on one dummy app.

---

## Stage 3: Intelligence (weeks 6–7)

**Exit criteria:**
- The model is retrained on **real labelled data** from Orbit's own logs.
- The model is calibrated and evaluated on held-out days.
- Learned active hours and the "needed soon" estimate run in shadow mode.
- The feedback loop adjusts correction factors only within limits.

### 3.1 Learned usage windows
- **New:** `learning/usage.py`, plus a `focus_events` table (migration 003). It records foreground transitions (app, start, end), which the daemon already observes every cycle.
- **How:**
  - Build a per-app hour-of-week histogram of focus time.
  - Compute P(focused in next 30 min | hour-of-week, minutes since last focus).
  - Use a Beta prior for cold start, so new apps default to "might be needed" (safe).
- **Use:** a **veto only**. If P(needed soon) > `learning.needed_soon_veto` (default 0.3), don't throttle. It is never a reason to throttle.
- Global active hours = hours where any focus happens on most days. This replaces `policy.active_hours` when enough data exists (≥ 7 days); otherwise the config value is kept.

### 3.2 Context object
- **New:** `context/` with a `Context` dataclass built once per cycle:
  - `on_ac`, `battery_pct`, `drain_w`, `idle_s`, `fg_app`, `audio_pids`, `fullscreen`
  - `psi_cpu/mem/io (avg10, avg60)`, `net_online`, `profile`
- `PolicyEngine.decide(app, features, ctx)` takes it instead of loose arguments.
- **Shadow-first:** the first version only logs ctx-based "would change decision" notes. That lets the impact be checked before it influences anything.

### 3.3 Feedback loop
- **Signals:**
  - **Explicit:** `orbit override`, the tray "Don't slow this app", and manual release.
  - **Implicit:** a `regret` event from task 1.3 (the user refocused a throttled app within 5 minutes).
- **Update:** adjust the correction factor in `model/correction_layer.py` (which already exists) by a small step, with these limits:
  - A minimum number of observations (≥ 3) before the first change.
  - The factor stays within ±0.2 in total.
  - Decay back toward 0 over 14 days.
- Explicit feedback weighs 3× more than implicit feedback.
- **Tests:**
  - The limits hold.
  - A single noisy event does nothing.
  - Decay works.

### 3.4 Real-data training *(the most important item: it fixes the "rarely throttles" weakness)*
- **Labels from Orbit's own shadow logs:** for each decision snapshot, the label is:
  - `active_needed` if the app was focused within 30 minutes afterwards;
  - `background_unused` if not focused for ≥ 2 hours and it used CPU;
  - `idle_likely` otherwise.
- **Training:** `scripts/train_base_model.py --from-db sandbox.db` trains offline (as the PDF requires, no runtime retraining).
  - Wrap the model in `CalibratedClassifierCV` so the 0.90 confidence threshold means something.
  - **Split by day**, not by row, to avoid leakage.
- **Report:** precision, recall, confusion matrix and the **false-throttle rate** (PDF §8).
- **`sync_freq_ratio`:** if its feature importance is ≈ 0 on real data, drop it rather than fake it.
- **Needs:** about 1–2 weeks of shadow logging on your laptop. **Start collecting now.**

---

## Stage 4: Optimization and safety (weeks 8–9)

**Exit criteria:**
- Profiles, priority groups, max duration, emergency restore and `orbit simulate` all work.
- Memory limits are applied only under memory pressure and are tested on a dummy app.

### 4.1 Power profiles
- **Where:** `config.yaml → profiles:`, with presets in `policy/profiles.py`.

| Profile | conf / fresh threshold | votes | CPUWeight / IOWeight | Auto-select |
| :--- | :--- | :--- | :--- | :--- |
| Performance | no throttling (shadow-like) | — | — | manual |
| Balanced | 0.90 / 0.97 | 3 | 50 / 20 | on AC |
| Battery Saver | 0.85 / 0.95 | 2 | 30 / 15 | battery < 50 % |
| Critical | 0.85 / 0.95 | 2 | 20 / 10, only the reversible controls already tested | battery < 15 % |

- `orbit profile auto|performance|balanced|saver|critical`, plus a tray submenu. The choice is stored in `state.json`, like the mode.
- **Estimated runtime:** the remaining energy (Wh) divided by the 10-minute moving average of watts. Show a range and label it "estimate".

### 4.2 Application priority
- Groups in config are `critical` (never throttled, like the whitelist), `important` (needs an extra vote and a higher threshold) and `low` (lower threshold).
- `orbit priority <app> critical|important|low|clear` and `orbit boost <app> 30m` (a temporary critical rule stored with an expiry).
- **Modes:** Meeting protects zoom, teams, discord and the webcam user. Gaming = a fullscreen app plus the Performance profile. Focus throttles everything except the focused app and its group. These are **stretch goals**: config presets on top of the priority groups.

### 4.3 Pressure-aware and broader controls
- **PSI in policy:**
  - High CPU or I/O pressure makes `background_unused` apps throttle one vote sooner.
  - If the throttled app's **own** cgroup `cpu.pressure` is high, the throttle is hurting it, so it is released with reason `pressure` (PDF §4F, automatic recovery).
- **Memory:** `MemoryHigh=` on the systemd scope.
  - It applies only when system memory PSI avg60 is above a threshold, and only to `background_unused` apps.
  - The limit is set to the current RSS + 20 %, never below that.
  - It is released with everything else.
  - This is risky because it causes reclaim. It is shadow-only until tested.
- **Dynamic CPU weight:** weight = the profile weight, scaled by pressure, within [20, 80].

### 4.4 Recovery
- A per-app **maximum restriction time** (default 2 h). After it, the app is released and gets a cooldown.
- Per-app cooldowns are recorded in the decision log.
- **Emergency restore:** `orbit restore-all`, a tray item "Restore all apps now" and a global hotkey hint. It reuses `cleanup_database()` plus pause mode.
- Every release reason goes to `restriction_events` (task 1.3), which covers PDF §4F "why it was reversed".

### 4.5 What-if simulator
- `orbit simulate --hours 24 [--profile saver]` replays the stored events and focus history through the **current** policy and model.
- **Output:**
  - Which apps would have been throttled, and for how long.
  - The CPU-seconds deprioritized.
  - How many would have been regrets (the app was refocused shortly after).
- Nothing is enforced. Results are stored in a `simulation_runs` table (migration 004), not in `action_log` (PDF §5).

---

## Stage 5: Dashboard and evaluation (weeks 10–11)

**Exit criteria:**
- A dashboard with all five PDF views runs from stored data.
- The A/B benchmark has ≥ 3 runs per arm with confidence intervals.
- The report and demo are ready.

### 5.1 Dashboard
- **Recommendation:** a **local read-only web dashboard**. Use stdlib `http.server` on `127.0.0.1` with a static page and a vendored chart library.
  - It works the same on Linux and Windows.
  - It looks good in a demo.
  - It adds no daemon dependency.
  - The tray's "Open Dashboard" opens it.
- **Views:**
  - **Overview:** battery, estimated runtime, CPU, memory, network, tracked apps, profile.
  - **Apps:** prediction, confidence, priority, action, and a plain-language explanation (reuses `orbit explain`).
  - **Timeline:** focus changes and throttle/release bands per app.
  - **Reports:** baseline vs optimized runs and drain trends.
  - **Health:** daemon heartbeat, enforcement failures, DB size and version, capabilities table.
- Keep the TUI `--demo` for terminals.

### 5.2 Evaluation (PDF §8)
| Metric | How Orbit will measure it |
| :--- | :--- |
| Prediction quality | Held-out-day precision, recall and confusion matrix from task 3.4 |
| False throttling | Regrets + explicit corrections per 100 throttles (`restriction_events`) |
| Battery | Matched A/B, ≥ 3 runs per arm, mean ± 95 % CI of watts. Report the device, workload and brightness. |
| Responsiveness | Restore latency (focus → weight restored, logged) plus the workload completion time of a throttled job |
| Network | Per-app bytes where the helper is installed; otherwise system-wide only, labelled as such |
| Reliability | 24 h soak: uptime, DB growth/day, crash → `kill -9` → restore test |
| Portability | Capability table per OS, plus CI results on Linux and Windows |

### 5.3 Benchmark upgrade
- `evaluation/benchmark.py --runs 3 --alternate` (ABAB ordering to cancel battery-level drift).
- It produces a CSV, a markdown report with CIs, and charts for the dashboard and the report.
- **Never quote a percentage** before the measurements exist (PDF §8).

---

## Schedule summary

| Week | Stage | Key deliverable |
| :--- | :--- | :--- |
| 0 (now) | — | Start shadow logging for real labels. Push `main`. Tag `phase1-baseline`. |
| 1–2 | Stabilization | Migrations, config validation, restriction audit, pytest + CI, first real benchmark |
| 3–5 | Platform + Windows | `orbit_platform/`, Linux adapters, Windows collectors + shadow daemon, tray, `install.ps1` |
| 6–7 | Intelligence | Focus history, needed-soon veto, Context, feedback loop, **real-data retrain + calibration** |
| 8–9 | Optimization + safety | Profiles, priority, PSI policy, MemoryHigh (shadow), max duration, restore-all, simulator |
| 10–11 | Dashboard + evaluation | Web dashboard, multi-run A/B, final report + demo |

- **Buffer:** Windows enforcement (2.3) and per-app network (1.4) are the parts most likely to slip. Both are behind flags, so slipping doesn't block the rest.
- **Order of new DB migrations:**
  - 001 baseline
  - 002 `restriction_events`
  - 003 `focus_events`
  - 004 `simulation_runs`
  - 005 profiles and priority (or keep these in `state.json` / config)

## Execution groups (run one at a time, each ends with a test gate)

The task numbers refer to the sections above. A group starts only after the previous group's gate passes.

**Order and dependencies:**
- **Group 0 → 1 → 2 → 3** run one after another.
- **Group 4 (Windows)** can run in parallel after Group 3, if someone has a Windows machine.
- **Group 5 → 6 → 7.**
- **Intelligence (Group 6) moved after Safety (Group 5)** because it needs about 2 weeks of collected data first. Collection started on 2026-12-05.

| Group | Name | Tasks | Gate (all must pass) | Needs you for |
| :--- | :--- | :--- | :--- | :--- |
| **G0** | Test foundation | 1.5 (pytest, pyproject, CI); tests for the untested parts (tray menu logic, benchmark maths, bootstrap distro mapping) | All 162 old tests pass under pytest. New tests are green. CI is green on Ubuntu and Fedora. | Pushing to GitHub for CI |
| **G1** | Data layer | 1.1 migrations, 1.2 config validation, 1.3 `restriction_events`, rename `powerlayer.db` → `orbit.db` | A copy of the **real** `sandbox.db` migrates with no row loss. A bad config gives a readable error. Every release path writes one row. Shadow daemon runs for 30 min with 0 errors. | — |
| **G2** | Signals (observe only) | `focus_events` table (from 3.1), 3.2 `Context` + PSI logging, 3.4 `sync_freq_ratio` decision, 1.4 net-bytes helper *(optional)* | Focus events match a scripted window-switch test. Context is logged every cycle. Daemon CPU overhead is under 1 %. Decisions are **unchanged** versus before. | Hardware test of the net helper (sudo) |
| **G3** | Platform abstraction (Linux) | 2.1, 2.2: `orbit_platform/` + Linux adapters, OS-neutral daemon | No behaviour change: same decisions on a replay of stored events. All tests pass. An import-guard test passes. | — |
| **G4** | Windows *(parallel track)* | 2.3, 2.4, 2.5 | Mocked Win32 tests pass on `windows-latest`. Shadow daemon runs for 1 day on Windows. EcoQoS is applied and undone on a dummy app. | A Windows machine |
| **G5** | Safety + optimization | 4.4 recovery, 4.5 simulator, 4.1 profiles, 4.2 priority, 4.3 PSI policy (memory limit stays shadow-only) | Every release reason is tested. `restore-all` works after `kill -9`. The simulator is deterministic on a fixed DB. Profile switching is tested. The burner-scope throttle test passes in each profile. | — |
| **G6** | Intelligence | 3.1 needed-soon veto, 3.3 feedback loop, 3.4 real-data retrain + calibration | Held-out-day report exists. The false-throttle rate is ≤ the old model's. The feedback limits hold. A 2-day shadow run shows sensible "would throttle" decisions. | Live use for 2 weeks (data) |
| **G7** | Dashboard + evaluation | 5.1, 5.2, 5.3, 1.6 benchmark | The dashboard loads from a real DB with all five views. A/B ≥ 3 runs per arm with CI. The report is written. | **Unplugged laptop** for the benchmarks |

### How each group runs (implementer + tester agents)

1. **Implementer agent:**
   - Works in an isolated git worktree on branch `phase2/gN`.
   - Builds the group's tasks.
   - Adds unit tests for its own code.
2. **Tester agent:**
   - Starts fresh, without seeing how the code was written.
   - Gets only the task spec and the gate from this table.
   - Writes acceptance and edge-case tests and runs the full suite.
   - Smoke-tests the daemon (start, status, burner scope, stop, cleanup).
   - Reports failures.
3. **Fix loop:** failures go back to the implementer, then the tester runs again, until the gate passes. At most 3 rounds; after that, the problem comes to you.
4. **Main session (me):**
   - Reviews the diff against the guardrails (no killing, whitelist, shadow first, contained failures).
   - Runs the gate myself.
   - Updates `PHASE2_NOTES.md`.
5. **You:** do the hardware-only checks, then merge `phase2/gN` into `main` yourself.

## Decisions needed before starting

1. **Windows test machine:** is a real Windows laptop available, or only a VM? A VM has no real battery, so drain can't be measured there.
2. **Team size and split:** with 2 or more people, Stage 2 (Windows) can run in parallel with Stages 3–4.
3. **Dashboard:** local web (recommended) or GTK/TUI only?
4. **Network:** is per-app byte counting with the root helper in scope, or should it stay a stretch goal?
