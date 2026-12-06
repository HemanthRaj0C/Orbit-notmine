# ORBIT — Phase 2 Notes (review-fix pass, 2026-12-05)

> Hand-off note for Phase 2. Read with `PROJECT_CONTEXT.md` (current architecture),
> `PHASE2_CODE_REVIEW.md` (the original 34 findings) and `ORBIT_Phase_2_Development_Plan.pdf`.
> All code changes are on the local git branch **`review-fixes`** in `powerlayer/`
> (not committed/pushed unless the user asks). Test status: **162/162 pass** (7 suites), also inside Kali + Ubuntu containers.

---

## 1. What changed, item by item

Legend: ✅ fixed & verified · 🟡 partly / mitigated · ⏭ deferred to Phase 2 (by design)

### Critical (review §1)

| # | Problem | Status | How it was fixed |
|---|---|---|---|
| 1 | No foreground detection on Wayland | ✅ | `collector/desktop.py`: providers for Hyprland, sway/i3, niri, KDE (`kdotool`), GNOME (Window Calls ext / Introspect), X11 (`xdotool` or `xprop`). Finds compositor sockets in `$XDG_RUNTIME_DIR` so it works as a systemd service. Unknown ⇒ never throttle. Verified live on Hyprland with session env removed. |
| 2 | Battery hard-coded to BAT2; fake 100 % | ✅ | `collector/battery.py`: any `type=Battery` (skips peripheral batteries), energy/charge-based fractional %, AC detection; `None` when no battery. Used by daemon, monitor, benchmark. |
| 3 | `--always-allow` could still be throttled | ✅ | Overrides are **hard rules** (`user_corrections.mode`, checked by PolicyEngine before the model). Old factor rows migrated automatically (≥2 → allow, ≤0.5 → throttle). |
| 4 | Flapping (cooldown → skip → release) + notification spam | ✅ | PID cooldown removed. `policy/state_machine.py`: per-app hysteresis (3 throttle votes to throttle, 2 allow votes to release, instant release on foreground/audio/override). Notifications only on real per-app transitions. |
| 5 | SIGTERM skipped teardown; crash left apps throttled | ✅ | Signal handlers (TERM/INT/HUP); `active_restrictions` table written **before** applying; `reconcile()` at startup; `--cleanup` + systemd `ExecStopPost`; `run_local.sh stop` waits then cleans up. Verified: SIGTERM restored; after `kill -9`, `--cleanup` restored. |
| 6 | Tray shadow toggle did nothing | ✅ | Mode lives in `data/runtime/state.json` (atomic); precedence state > `--live/--shadow` > config. Switching to shadow/pause releases everything. `orbit mode` CLI added. Network enforcer no longer has its own stale flag. |
| 7 | Network throttling broken / whole-Wi-Fi TBF | ✅ (opt-in) | Interface-wide TBF and net_cls removed; never deletes a user qdisc. New design: root helper (`scripts/orbit-net-helper`, validated args, sudoers for that one file) using nftables `socket cgroupv2` marks + `tc` HTB/fw filter. Disabled by default; **not tested on real hardware** (needs sudo) — commands unit-tested only. |
| 8 | Release moved PID into the daemon's cgroup | ✅ | Primary backend no longer moves PIDs (`systemctl --user set-property --runtime <unit>`; exact undo). Raw cgroup fallback records original cgroup + start time and moves back; keeps tracking on failure. |
| 9 | Model never confident on real data | 🟡 | Root cause found: **train/serve skew**. Live `time_since_last_foreground` was capped at 7200 s and `sync_freq_ratio` fixed at 1.0, while synthetic `background_unused` rows have 3600–48000 s and ratio ≈0.15. Fixed the live definitions (real monotonic time since focus / first-seen; I/O-burst proxy for sync ratio). Label leakage in training removed. **Real fix = real-data labels + calibration (Phase 2).** |
| 10 | Whitelist missed desktop processes | ✅ | Built-in whitelist (~80 entries: compositors, bars, portals, audio, `systemd*`, …) always applied; config list is additive; globs; case-insensitive. Plus cgroup-based protection (system.slice, session.slice, init.scope), other UIDs, kernel threads, Orbit itself. |
| 11 | Browser tabs / Electron helpers throttled separately | ✅ | `collector/appid.py`: one app = its systemd unit, or its top-level process tree. Verified: zen + 16 helper/tab processes = one app "zen". |

### Medium (review §2)

| # | Status | Note |
|---|---|---|
| 12 SQLite `with conn:` not a transaction | ✅ | `storage/db.transaction()`; BatchedWriter + aggregator atomic (verified by test). |
| 13 4 queries + commit per process per cycle | ✅ | In-memory per-app history seeded once from DB; one transaction per cycle; busy_timeout; WAL. |
| 14 Suspend/resume makes everything stale | ✅ | CLOCK_MONOTONIC for durations + resume detection (BOOTTIME−MONOTONIC jump) → grace period. |
| 15 `9 <= hour <= 18` | ✅ | `[start, end)` from `policy.active_hours`, wraps midnight. (Learned hours = PDF P1.) |
| 16 PID-keyed dicts never pruned / PID reuse | ✅ | State keyed by app; pruned each cycle; pid+starttime in raw backend. |
| 17 `"cpu" in "cpuset"` | ✅ | Token split; regression test. |
| 18 Benchmark stops wrong unit, relative paths | ✅ | One unit name `orbit.service`; absolute paths; refuses if daemon can't be stopped. |
| 19 Benchmark uses 1 % capacity steps, no AC check | ✅ | Energy-counter slope (W) + %/h; refuses on AC; aborts phase if charger plugged. Warns if shadow. |
| 20 No single-instance lock | ✅ | flock on `data/runtime/daemon.lock` (shared by systemd and run_local). |
| 21 Tray "Active" when daemon dead | ✅ | `daemon_health` heartbeat + pid check. |
| 22 Tray 0.5 s timer forever | ✅ | One-shot. |
| 23 Tray rewrote config.yaml (comments lost, non-atomic) | ✅ | Writes state.json atomically; config.yaml read-only. |
| 24 Restart/logs only for systemd | ✅ | Works for systemd unit or `run_local.sh restart-daemon` / `tail -F` log; real error notifications. |
| 25 `DISPLAY=:0` in tray unit | ✅ | Removed; XDG autostart entry imports session env; Hyprland/sway exec-once hint. |
| 26 Config errors swallowed; missing whitelist = empty | ✅ | `core/config.py` validation + logged problems; last good config kept. |
| 27 `net_bytes` was disk I/O | ✅ | Now `io_bytes`; `net_bytes` NULL (= not measured). Per-app network = Phase 2. |
| 28 `avg_battery_drain` stored the level | ✅ | Drain = first−last in hour; level in `avg_battery_pct`. |
| 29 Case-sensitive overrides | ✅ | COLLATE NOCASE + lower-case storage; migration merges duplicates (newest wins). |
| 30 Journal spam, no log rotation | ✅ | Console warnings only (`--verbose` for table); RotatingFileHandler (daemon + tray). |
| 31 Tried to throttle root/other users | ✅ | Filtered by UID before grouping. |
| 32 `NOPASSWD: tc *`; sudo install into root's home | ✅ | Installer refuses root, removes old rule; helper-only sudoers with visudo check. Also fixed unbound `$PKG_MANAGER` crash, PEP 668 pip failure (venv), StartLimit keys in wrong section. |
| 33 Label leakage in training | ✅ | Trend generated from the row's own CPU, not the label (importance 7.7 % → 1.6 %). |
| 34 No tests for daemon/tray/benchmark | 🟡 | New `tests/test_core.py` (38 tests incl. a real daemon cycle). Tray/benchmark/installer still only smoke-tested manually. |

Other fixes found while running it: collector test failure (negative idle from backlight-mtime heuristic → removed; idle clamped ≥0); app names now come from the real binary, not `bwrap`; Orbit's own test runner process was excluded correctly; decisions are logged on change/transition/10 min instead of every process every 7 s (DB growth).

### Round 2 — any-distro setup + tray (2026-12-05)

| Problem | Fix |
|---|---|
| Missing packages on other distros broke the tray (Kali report) | `scripts/bootstrap.sh`: detects distro family from `/etc/os-release` (ID + ID_LIKE: debian/kali/ubuntu/mint/pop, fedora/rhel, arch/manjaro/endeavour, suse, void, alpine, solus), checks python venv, PyGObject/GTK3, (Ayatana)AppIndicator typelib, libnotify + notify-send, Adwaita/hicolor icons, emoji font, pactl, X11 tools, GNOME AppIndicator extension. Shows the exact command, asks once, `sudo -v` (one password), installs; one follow-up round for gaps revealed by the install; per-package retry on failure. Declines are remembered. |
| Root / sudo usage | `install.sh` refuses root with instructions; sudo only via the bootstrap after a clear prompt; non-TTY never prompts (prints the command); not-in-sudoers → clear error, optional deps skipped, required deps abort. |
| Re-checking every start | `data/runtime/.setup-state` fingerprint (requirements.txt + bootstrap.sh); fast path ≈0.1 s. |
| Model pickle vs. pip's scikit-learn version | Bootstrap loads the model with `InconsistentVersionWarning` as error + a test predict; retrains if needed (log in `data/runtime/train.log`, previous model restored on failure). |
| Tray icon missing on some hosts (XFCE/Kali) | Icons installed into `~/.local/share/icons/hicolor/32x32/apps/orbit-*.png` and referenced by *name* (hosts ignore absolute paths); Ayatana preferred; detects a StatusNotifier host over D-Bus → AppIndicator, else X11 → Gtk.StatusIcon; Wayland without host → hint notification. `Gtk.init_check` instead of crashing without a display. |
| Tofu boxes in the menu | Emoji only if fontconfig has an emoji font (and the bootstrap installs one). |
| Status/Report/Logs did not open a terminal on Kali (qterminal parses `-e` differently) | Command written to a self-deleting script; every terminal gets ONE argument; a terminal that exits immediately with an error falls through to the next. Paths are shell-quoted. |
| `run_local.sh start` reported "Tray started" even when it crashed | Checks the process after 1.5 s and prints the last log lines. |
| Self-detection hid unrelated processes | Only Orbit's entry points (`tools/ cli/ evaluation/ tests/ scripts/ run_local.sh install.sh`) count as "self"; an editor opened on the repo or a `.venv` python is a normal app. |
| `sh -c prog` app named "sh" | Process trees whose top ancestor is a wrapper are named after the real program (terminals like kitty keep their name). |
| Whitelisted apps showed `idle_likely 1.00` | Logged as label `protected`. |
| Removed unused heavy deps | `matplotlib`, `typer` dropped from requirements.txt. |
| Found by testing | `grep -q` + `pipefail` false negatives (SIGPIPE); wrong openSUSE package name (`google-noto-coloremoji-fonts`); `xprintidle` not packaged on Fedora. |

### Round 3 — tray redesign (2026-12-05)
- New icon set (`scripts/render_icons.py` → `assets/icons/hicolor/{scalable,16…256}/apps/`): planet + tilted orbit ring + satellite; state by colour (teal active, amber saving, indigo shadow, slate paused/stopped), dark halo for light AND dark panels, simplified glyph ≤24 px, plus an `orbit` app icon (autostart entry, notifications). Old `powerlayer-*.png` removed.
- Menu: plain text (identical on every theme, no emoji/font dependency → emoji font dropped from bootstrap), status block (state · battery · slowed apps), Dashboard / Battery Report, **Mode radio Live / Shadow / Paused** (writes state.json), Restart Orbit, View Logs, Quit. Middle-click opens the dashboard where the host supports it; tooltip/title carry the status.
- Verified: real waybar tray on Hyprland (screenshot), menu rendered on Kali's stock GTK theme in Xvfb for all states.
- Finding: Kali Rolling/Debian testing gdk-pixbuf uses *glycin* (image decoders sandboxed with bwrap). Where unprivileged user namespaces are blocked (containers, hardened kernels) every GTK icon load aborts — affects all GTK apps, not only Orbit. Real desktops are fine.

Not testable in containers: `install.sh` service setup (needs a systemd user session) and real tray hosts (XFCE panel, KDE, GNOME) — verified only on Hyprland+waybar (AppIndicator) and Xvfb (StatusIcon fallback).

## 2. Verification evidence (dev laptop, Hyprland/Wayland, Fedora 43)
- `./run_local.sh test` → 162 passed, 0 failed (cli 25, collector 15, core 40, enforcer 22, model 20, policy 31, storage 9).
- `tools/e2e_flow_test.py` and the mentor demo (`start --demo`) still work.
- Real enforcement on a throwaway `systemd-run --user --scope` CPU burner with `always-throttle`: CPUWeight `[not set]` → `50` → `[not set]` after SIGTERM; with SIGKILL it stayed 50 until `--cleanup` restored it; a second daemon instance was refused.
- Shadow soak on a copy of the real DB: foreground=hyprland, idle=input IRQs, audio=pactl, cpu backend=systemd user units; desktop components protected; 0 cycle errors.
- Benchmark refuses on AC (correct; laptop was plugged in, so no drain numbers were measured).

## 3. Things Phase 2 must know (gotchas)
1. **Don't name a package `platform/`** (as the PDF's folder list suggests): it shadows Python's stdlib `platform` module (`import platform` is used by numpy/sklearn/pip). Use `orbit_platform/` or `platforms/`.
2. Enforcement on Linux = **systemd user units**. Apps launched without a unit (Hyprland `exec` without uwsm → `session-N.scope`, root-owned) are *not throttleable* without root; Orbit reports this. Recommend uwsm / app2unit / `systemd-run --user --scope` in docs. The Windows port needs its own enforcer (Job Objects / EcoQoS / process priority) behind the same `Target`/`Enforcer` interface.
3. The model's synthetic accuracy (~99 %) is meaningless: personas are trivially separable. Evaluate only on real labelled data. Real confidence on this laptop is 0.5–0.9 → with 0.90/0.97 thresholds almost nothing is throttled yet (safe, but no savings).
4. Every new feature must have **the same definition at training and inference** (the skew in #9 came from the daemon inventing its own defaults).
5. Keep the safety contract: unknown context ⇒ no throttle; persist-before-apply; instant release on user-facing signals; per-app identity everywhere (history, overrides, notifications, PDF "app priority" & modes).
6. `config.yaml` is read-only; any new runtime toggle (profiles, Focus/Meeting/Gaming modes from PDF §4D) goes into `state.json` via `core/state.py`.
7. The daemon's cycle is in `core/daemon.py::run_cycle` — the natural hook points for PDF features: context signals (§4B) next to `fg/idle/audio`; power profiles (§4C) as config presets selected by battery/AC in `_apply_mode`; memory/I-O (§4E) = add `MemoryHigh=` to `systemd_scope.throttle_unit`; recovery/simulation (§4F) = `active_restrictions` + `--once --verbose`; dashboard health (§4G) = `daemon_health`.

## 4. Remaining work (suggested order before/with PDF stage 2)
1. **Shadow-mode data collection on real use for 3–7 days**, then: implicit labels (would-throttle decision followed by the app being focused within N minutes = false positive), `CalibratedClassifierCV`, thresholds from a precision/recall curve. (PDF "learning" + §8 prediction-quality metric.)
2. PDF P1 items still open: PSI as a feature, learned active hours, automatic feedback loop (`reverted`, `battery_after`), real `sync_freq_ratio` (inotify/network bursts) to replace the I/O proxy.
3. Per-app network bytes (eBPF/cgroup socket accounting) — `net_bytes` is honest NULL until then.
4. Test the network helper on hardware (`./install.sh --with-network`, enable, throttle a scope, check `tc -s class show dev wlo1`).
5. Engineering hygiene: commit the branch, pyproject + pytest conversion, CI, finish the powerlayer → orbit rename (files, `powerlayer.db`, icons, class names).
6. A real A/B benchmark on battery (≥15 min per phase, live mode, same workload).

## 5. Phase 2 progress

### G0: Test foundation (2026-12-06, branch `phase2/g0`, gate PASSED)

**What changed**
- The 162 old tests were converted to pytest one-to-one. Their assert expressions were checked by AST and match exactly.
- New tests were added:
  - `test_tray.py` (40)
  - `test_benchmark.py` (28)
  - `test_bootstrap.py` (52)
  - `test_g0_acceptance.py` (15), written by the independent tester
- New build and CI files:
  - `pyproject.toml` and `requirements-dev.txt` (pytest is not an end-user dependency).
  - `./run_local.sh test [pytest args]` now runs pytest.
  - CI is `.github/workflows/tests.yml`: Ubuntu with Python 3.12, plus a Fedora container that runs pytest as a non-root user.
- Production code: `cli/tray.py` gained a pure `tray_view()`, checked against main's code over more than 1,000 states. `bootstrap.sh` reads `ORBIT_OS_RELEASE`, a test-only override.

**Results**
- Local: 294 passed, 4 strict xfails. Ubuntu and Fedora were simulated in podman and are green.
- Coverage is 54 %. The lowest modules are `collector/monitor.py` (27 %) and `cli/tray.py` (37 %, the GTK UI).

**Strict xfails (known bugs; each test fails on purpose once its bug is fixed)**
- `evaluation/benchmark.py` `generate_report`:
  - It crashes with ZeroDivisionError when the active drain is 0.
  - It crashes with TypeError when a drain is None.
  - It crashes with ValueError when a phase has fewer than 2 samples, so a short benchmark always crashes at the report step.
- `bootstrap.sh`: an os-release without ID or PRETTY_NAME gives an empty distro name.

**Notes for G1**
- About 800 ResourceWarnings come from unclosed SQLite connections in the tests; close them in fixtures.
- Importing `cli/tray.py` creates `data/runtime/` and opens `tray_debug.log`, a side effect at import time.
- The default cgroup weight (50) has no test, so a mutation that changes it is not caught.

### G1: Data layer (2026-12-06, branch `phase2/g1`, gate PASSED, left uncommitted for the user)

**What changed**
- **Migrations:** `storage/migrations/` uses `PRAGMA user_version`.
  - 001 is the baseline. It reshapes DBs from before versioning and replaces the old ad-hoc `migrate()`.
  - 002 adds `restriction_events` and `daemon_health.config_error`.
  - Before migrating a DB with data it saves `.bak-v<N>` with the backup API and keeps 2. Each migration is one BEGIN IMMEDIATE transaction that re-checks the version inside it.
  - It refuses a DB with a newer schema. Daemon exit codes: 2 = bad config, 3 = DB problem.
- **Config validation:** `core/config.py` has a declarative schema.
  - Startup is strict (the daemon exits 2). On reload, an invalid file keeps the previous config and the error shows in status and the tray.
  - In review I made it accept everything main accepted: empty sections, quoted numbers, integer-valued floats and `WARN`.
- **Restriction audit:** `enforcer/audit.py` writes one row per restriction (live and shadow) and closes it exactly once with a reason: foreground, audio, fullscreen, manual, policy, mode_change, shutdown, unit_gone or crash_cleanup.
  - Each row records battery and watts, CPU seconds while restricted and a regret flag.
  - `orbit history` shows them. In review I changed the battery delta to show negative = drop.
- **Rename:** the production DB is now `orbit.db`; `powerlayer.db` is copied to it and kept as `.migrated`.
  - `tools/orbit_daemon.py` is the entry point, with `tools/powerlayer_daemon.py` kept as a shim.
  - Stop logic (`core/paths.is_daemon_cmdline`, `scripts/orbit-procs.sh`) recognises both names. The log file is now `orbit.log`.
- **Carry-over bugs fixed:** the 3 benchmark report crashes and the bootstrap empty distro name.

**Evidence**
- 442 tests pass with 0 xfail and 0 ResourceWarnings.
- The tester caught 30 of 32 mutations. The missed one (the migration race) now has a test.
- Copies of 4 real DBs migrated v0 → v2. Per-table checksums are identical and integrity is ok.
- The old main daemon kept writing while the new CLI migrated its DB, with no errors.
- A 30-minute shadow soak had 0 errors. A live throwaway scope went through apply, release, crash and cleanup correctly.

**Known follow-ups**
- Shadow rows for apps below 0.1 % CPU stay open until the app becomes relevant again.
- A "fullscreen" release reason can't occur in practice; that release is recorded as foreground.
- Reloading `regret_window_minutes` has no test.
- If a migration takes longer than 10 s on a huge DB, the daemon exits 3 and isn't auto-restarted.
- The raw cgroup path `/sys/fs/cgroup/powerlayer` is not renamed.

### G2: Signals, observe only (2026-12-06, branch `phase2/g2`, gate PASSED, left uncommitted for the user)

**What changed**
- **Migration 003** adds `focus_events` and `context_samples`. `simulation_runs` therefore becomes 004.
- **New package `context/`:**
  - `signals.py`: a frozen Context built per cycle from /sys and /proc reads only (no new subprocess), with PSI, battery W, network, lock state and hour-of-week.
  - `focus.py`: FocusTracker, which writes only on transitions.
  - `store.py`: at most 1 context sample per minute.
- **New commands:** `orbit context`, plus a pressure line in `orbit status`.
- **Retention:** `storage.focus_retention_days` (180) and `storage.context_retention_days` (30), both covered by purge.
- **New setting:** `learning.idle_gap_seconds` (120).
- **New tool:** `tools/replay_decisions.py` replays a DB copy through the full daemon path with fakes. It is reusable for G3's "no behaviour change" gate.

**Evidence**
- Replay of real data, main vs this branch, in 4 variants (shadow, live, seeded, perturbed; about 11.6k decisions each): **0 differences**. The tester confirmed `--compare` really detects a single changed decision.
- Daemon CPU went from 3.737 % to 3.785 % of a core (+0.05 points).
- A real DB copy migrated v2 → v3 with identical rows. 498 tests pass.
- The tester caught all 7 of 7 mutations.

**Review fixes (by me)**
- **Suspend gap:** a gap between cycles longer than `idle_gap_seconds` with recent input now (resume resets the idle clock) ends the stint at the previous cycle. Previously 8 h of suspend counted as focus time.
- **Crash recovery:** it now drops 0-second rows.

**Decisions recorded**
- **sync_freq_ratio:** it is really an I/O-burst ratio. It is 5th in importance (0.153), and forcing it to 1.0 flips 8.2 % of labels. **In G6, rename it `io_burst_ratio` and retrain on real labels. Keep it only if the held-out permutation importance is ≥ 0.01; otherwise drop it.**
- **Model `n_jobs=-1`:** it spins up a thread pool on every single-row predict. Set `n_jobs=1` in G6, which gives identical predictions.

**Rollback note**
- main (≤ v2 code) refuses a v3 DB through `SchemaTooNewError`. To go back, run `sqlite3 <db> "PRAGMA user_version=2"`; 003 is all CREATE IF NOT EXISTS, so it re-applies cleanly. The alternative is restoring `.bak-v2`, which loses newer rows.
- Consider making the guard tolerant of additive migrations later.

**Known limits**
- GNOME's built-in lock screen is not detected (it isn't a separate process).
- The optional network helper (1.4) was skipped. It is a root-only bash script, so it needs a test hook first.
- The plan text says "Context logged every cycle". It is built every cycle but stored at most once a minute, which is deliberate.

**Incident**
- The implementer's first replay harness used MagicMock for `time.time`, at 4.5 GB per process, and ran 8 at once. That most likely caused the user's laptop crashes on 2026-12-06. It is fixed: about 180 MB per process, runs are sequential, and `ulimit -v` is set.
- **Rule for future agents:** run one heavy job at a time, use nice, and set a memory ulimit.

### G3: Platform abstraction, Linux (2026-12-06, branch `phase2/g3`, gate PASSED, left uncommitted for the user)

**What changed**
- **`orbit_platform/`** contains:
  - `base.py`: the Protocols (ProcessSource, ForegroundSource, IdleSource, AudioSource, BatterySource, PressureSource, EnforcerBackend, SingleInstance, ServiceHost), `Capabilities` (every False must carry a reason) and `Platform`. Stateful parts are factories built once per daemon. `Target` moved here and is re-exported by `enforcer`.
  - `linux/`: thin adapters over `collector/` and `enforcer/`. `processes.py` is the old `_snapshot`, AST-identical. `lock.py` is the old flock lock.
  - `windows/`: a stub. It raises NotImplementedError, and the daemon now exits **4** with a clear message (added in review; `orbit.service` doesn't restart on 4).
- **`core/daemon.py`:** no fcntl, psutil, collector or Enforcer imports any more. Signals are portable.
- **`core/paths.py`:** has a Windows branch, `%LOCALAPPDATA%\Orbit`, falling back to `~/AppData/Local/Orbit`.
- **Tray and benchmark:** both go through ServiceHost.
- **`orbit status` and `orbit context`:** gained a Capabilities block.
- **`./run_local.sh context`:** added.
- **Import-guard test:** shared code imports nothing Linux-only. A subprocess with win32 patched blocks fcntl and the Linux modules. The tester confirmed it goes red on violations.

**Evidence**
- Replay of real data (about 14.8k decisions × 2 variants), main vs this branch: 0 differences, including focus and context rows.
- The tester's mutant (battery −1 %) was detected by `--compare`.
- CLI status, context, explain and history are identical to main apart from the new block. Newer-schema errors give the same messages and exit codes.
- 551 tests pass.

**Known limits, for G4**
- The replay fakes sit at the adapter level, so `processes.py` and DesktopProbe internals are covered only by unit tests.
- `enforcer/__init__` still eagerly imports systemd_scope, cgroup and network. They are stdlib-only, but should be made lazy for Windows.
- `context/signals.py` reads /sys directly. Route it through PressureSource and BatterySource on Windows.
- The CLI `current_context()` and `notify-send` are still Linux-direct.
- The import guard only catches imports at module top level, not lazy imports inside functions.
- Spec 2.1 wanted capabilities shown in the tray too; that was deferred, because the tray output had to stay unchanged.

### G4: Windows (2026-12-06, branch `phase2/g4`, gate PASSED except the hardware-only items, left uncommitted for the user)

Built and tested on a real Windows 11 machine. Progress log: `docs/phase2/G4_PROGRESS.md`.

**What changed**
- **`orbit_platform/windows/`:** every Protocol, with all Win32 calls behind small functions in `win32.py` (imports on Linux; tests mock it).
  - Processes via psutil, current user only, `.exe` stripped, reused-PID parents ignored.
  - Foreground via GetForegroundWindow, fullscreen via SHQueryUserNotificationState, idle via GetLastInputInfo (wraparound-safe).
  - Audio: WASAPI sessions through plain ctypes COM (no pycaw / comtypes).
  - Battery via GetSystemPowerStatus, psutil fallback; watts unavailable. Pressure: unavailable, with a reason (no PDH approximation).
  - Single instance: a named mutex + PID file. Graceful stop: a named stop event per runtime dir (`orbit_daemon.py --stop`) and a console control handler.
  - ServiceHost over Task Scheduler (`schtasks`, tasks "Orbit" and "Orbit Tray").
  - Capabilities: io_throttle, net_limit, net_bytes and pressure are False with reasons; cpu_throttle is False with a reason while enforcement is disabled.
- **`enforcer/ecoqos.py`: `EcoQoSEnforcer`** subclasses the Enforcer facade, so persistence, audit, shadow rows, release and reconcile are shared with Linux.
  - Apply = EcoQoS (SetProcessInformation, execution-speed throttling) + BELOW_NORMAL, the priority lowered only from NORMAL / ABOVE_NORMAL.
  - Row `win:<pid>:<creation time>` with the original priority and power-throttling state, written before the process is touched.
  - Undo restores each setting only if it still has Orbit's value; reused or exited PIDs are never "restored".
  - Never touched: HIGH / REALTIME, Windows shell/session processes (CRITICAL_NAMES), Orbit itself, pid ≤ 4.
  - Behind `enforcer.windows.enabled` (default false). Undo and `--cleanup` work regardless of the switch.
- **G3 leftovers:** Linux backend imports in `enforcer/__init__.py` are lazy (new backend hooks `_init_backends`, `_shadow_blocked`, `_shadow_kind`, `_cpu_now`); context pressure / network-online come from the platform on non-Linux (Linux path returns `{}`, unchanged); CLI `current_context()` goes through the platform; notifications on Windows use the tray balloon.
- **Tray:** `PystrayTrayApp` in `cli/tray.py`, same `tray_view()`, same PNG icons. GTK path unchanged.
- **Scripts:** `install.ps1` (venv, logon tasks with an HKCU Run fallback, `orbit.cmd` shim + user PATH, `-Uninstall` = stop, cleanup, remove) and `run_local.ps1` (setup, start, stop, restart, status, context, report, history, cleanup, test). No admin rights.
- **Packaging / CI:** pystray + pillow with `sys_platform == "win32"` markers; `orbit_platform*` added to the pyproject package list (it was missing); `windows-latest` job (Python 3.12) in `tests.yml`.
- **Tests:** `test_windows_platform.py` (46), `test_windows_enforcer.py` (26), and the tester's `test_g4_acceptance.py` (47). A `linux_only(reason)` marker; on Windows, `conftest.py` pins `ORBIT_PLATFORM=linux` for the pre-G4 suite so the Linux logic still runs there with its OS calls faked.

**Bug found on the way**
- On Windows `os.kill(pid, 0)` is not an existence check: signal 0 is CTRL_C_EVENT and hits the whole console group. That was the KeyboardInterrupt that aborted the first Windows test run. `cli/commands._pid_alive`, `cli/tray._pid_alive` and `evaluation/benchmark._local_pid` use `psutil.pid_exists` on win32. **Never use `os.kill(pid, 0)` on a Windows path.**

**Evidence**
- Windows, full suite: **574 passed, 100 skipped, 0 failed** (baseline before G4: 103 failed, 14 errors, then aborted). The 100 skips are Linux-only (bash, `/proc`, fcntl, cgroups, gi, Fedora DBs), each with a reason.
- The Windows test files also pass with Win32 blocked (tester's plugin: `ctypes.WinDLL` raises, `sys.platform` = linux): they will run on the Linux CI jobs.
- Linux replay (`tools/replay_decisions.py --compare`, this tree vs `01d91c5`, 3,839 decisions, 4 variants): **0 differences**. It ran on Windows through the Linux code paths with a shim, not natively on Linux.
- EcoQoS on a dummy `python -c "while True: pass"`, read back with an independent ctypes reader: NORMAL, power 0/0 → BELOW_NORMAL, 1/1. Applying process hard-killed → still throttled → `--cleanup` → NORMAL, 0/0, row gone, event `crash_cleanup`. Graceful `--stop` → restored, event `shutdown`. A priority changed by the user after the throttle was left alone.
- Shadow: a 4-minute run, 33 cycles, 0 errors; shell processes protected; a second instance refused by the mutex.
- Mutations: 18 mutants, all caught by the combined suites.

**Review fixes (by me)**
- **Re-throttle overwrote the recorded original** (tester): after a failed or partial undo, throttling the same process again stored Orbit's own EcoQoS state as "original". `_apply_one` now keeps the original values from an existing row for the same `win:<pid>:<created>`.
- **Non-OSError after apply was only half-contained** (tester): any exception after SetProcessInformation now undoes on the spot (the row stays for reconcile if that undo fails too).
- **Live mode while enforcement is disabled recorded nothing** (implementer's open issue): the daemon now runs as shadow when the platform's enforcer is switched off (`_enforcement_off()`, always False on Linux), and logs why. Test added.

**Known limits / follow-ups**
- No ExecStopPost equivalent: leftovers are undone by the next start's reconcile, `run_local.ps1 stop` or uninstall.
- `ServiceHost.is_active` parses the English "Running" status from `schtasks` (locale-dependent).
- The benchmark can't find or stop a Windows daemon (`_pid_cmdline` reads `/proc`); it is Linux-only for now. If that changes, `os.kill(pid, 15)` there must become `--stop`.
- `run_local.ps1 start` lowers the priority of the venv launcher only; the real daemon (its child) keeps Normal.
- `install.ps1` rewrites the user PATH via `[Environment]::SetEnvironmentVariable`, which expands `%VAR%` entries permanently.
- Windows names were added to `DEFAULT_WHITELIST` / `SESSION_ROOT_NAMES` (e.g. `explorer`, `svchost`); on Linux they only match processes with exactly those names.
- `enforcer.windows.enabled` is read when the enforcer is built; changing it needs a daemon restart.
- The upsert of `active_restrictions.undo` on conflict also exists on Linux (pre-G4); only the Windows path keeps the original now.

**Still to do on the hardware (developer)**
- 1-day shadow run on Windows.
- Foreground while switching windows, idle, battery reading, tray icon and menu on the real taskbar.
- Whether Task Manager labels the process "Efficiency mode" (it may expect the IDLE priority class as well).
- `install.ps1` install and `-Uninstall` (does the logon task register without admin?).
- The `windows-latest` CI run, and the Linux CI jobs on this branch.
