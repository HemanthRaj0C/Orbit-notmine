# Orbit Phase 2: Handoff for a new Claude session

Read this first, then the other files in this folder in this order:
1. `PROJECT_CONTEXT.md`: what Orbit is and how it works. It was written at the end of Phase 1; Phase 2 changes are listed in `PHASE2_NOTES.md` §5.
2. `PHASE2_PLAN.md`: the stage-by-stage plan, the task numbers, and the **Execution groups** table (G0–G7) with each group's gate.
3. `PHASE2_NOTES.md`: what has been done. §5 has one section per finished group, with evidence, review fixes and known limits.
4. `PHASE2_CODE_REVIEW.md`: the original 34-item bug review (background only).

These are copies. The originals live outside the repo, on the developer's Fedora install at `/home/hemanth/Ccp_CSBS/`. Absolute paths in them like `/home/hemanth/...` refer to that machine.

## Status (2026-12-06)

| Group | State |
| :--- | :--- |
| G0 Test foundation (pytest, CI) | merged |
| G1 Data layer (migrations, config validation, restriction audit, orbit.db) | merged |
| G2 Signals, observe only (focus_events, context_samples, PSI, `orbit context`) | merged; DB schema v3 |
| G3 Platform abstraction (`orbit_platform/`, Linux adapters, capabilities) | merged; 551 tests pass |
| **G4 Windows** | **built on branch `phase2/g4` (uncommitted); hardware checks pending, see PHASE2_NOTES.md §5 G4** |
| G5 Safety + optimization | after G4 (can run on Linux) |
| G6 Intelligence (retrain on real data) | needs about 2 weeks of shadow data, collected on Fedora since 2026-12-05 |
| G7 Dashboard + evaluation | last |

## Working rules (agreed with the developer: follow them)

- **Never `git commit` or `git push`.** Make the changes and leave them uncommitted on a branch (e.g. `phase2/g4`). The developer reviews and commits personally. This also applies to subagents and to review fixes.
- **Process for each group:**
  1. An implementer agent builds the group.
  2. A separate tester agent verifies it against the gate without seeing how it was built: mutation checks, edge cases.
  3. The main session reviews, makes small fixes and updates `PHASE2_NOTES.md`.
  4. The developer commits.
- **Resource limits.** An agent's memory blow-up (about 4.5 GB × 8 processes) crashed the laptop twice. So:
  - run one heavy job at a time;
  - use low priority and a memory cap;
  - keep a progress file in the worktree so the work survives a crash.
- **Safety contract (never break it):**
  - never kill processes;
  - whitelist and protected apps are never touched;
  - unknown context means no throttling;
  - every restriction is persisted before it is applied and is undone at crash, reconcile or cleanup;
  - shadow mode comes before enforcement;
  - enforcer failures are contained.
- Don't name a package `platform/`, because it shadows the stdlib. The platform layer is `orbit_platform/`.

## G4: Windows (PHASE2_PLAN.md tasks 2.3–2.5, G4 row)

**Where it plugs in:**
- `orbit_platform/windows/__init__.py` is currently a stub. It raises `NotImplementedError`, so the daemon exits with code 4 and the message "not supported yet".
- Implement the same Protocols that `orbit_platform/linux/` implements, as defined in `orbit_platform/base.py`:

| Protocol | Windows implementation |
| :--- | :--- |
| ProcessSource | psutil |
| ForegroundSource | `GetForegroundWindow` + `GetWindowThreadProcessId` via ctypes. Fullscreen comes from `SHQueryUserNotificationState`. |
| IdleSource | `GetLastInputInfo` |
| AudioSource | WASAPI sessions (pycaw), or report it unavailable |
| BatterySource | `GetSystemPowerStatus` / `psutil.sensors_battery()`. Watts are probably unavailable. |
| PressureSource | approximate, or unavailable with a reason |
| SingleInstance | a named mutex |
| ServiceHost | Task Scheduler "at logon" task |
| EnforcerBackend | see below |

- **Capabilities:** every unsupported capability must be `False` with a reason.

**Enforcement** (behind `enforcer.windows.enabled`, default **off**):
- Mechanism: **EcoQoS**, i.e. `SetProcessInformation(ProcessPowerThrottling)` (Windows' "Efficiency mode"), plus the `BELOW_NORMAL` priority class. This works per process, needs no admin rights and is reversible.
- **Recording and restoring:** store the original priority class in `active_restrictions` (same contract as Linux), so that reconcile and cleanup restore it.
- **Not in G4:** network limiting (report it unsupported) and Job Objects (a stretch goal).

**Other pieces:**
- **Tray:** `cli/tray.py` uses GTK and AppIndicator on Linux. Add a `pystray` backend on Windows that reuses the icon PNGs in `assets/icons/hicolor/` and the pure `tray_view()` function.
- **Install:** `install.ps1` creates a venv and installs requirements, registers the logon task, adds an `orbit.cmd` shim, and supports `-Uninstall`.
  - On Windows, `run_local.sh` and `scripts/bootstrap.sh` are bash, so either use Git Bash or add a small `run_local.ps1` with the core commands (setup, start, stop, status, test).
- **Paths:** `core/paths.py` already maps the runtime directory to `%LOCALAPPDATA%\Orbit` on win32.
- **Known leftovers from G3:**
  - `enforcer/__init__.py` eagerly imports the Linux backends (stdlib-only, but make them lazy).
  - `context/signals.py` reads /sys directly. Route it through the platform's Battery and Pressure sources.
  - The CLI's `current_context()` and `notify-send` are Linux-direct.
- **Tests:**
  - Unit tests with mocked Win32 calls must also pass on Linux (CI runs Ubuntu and Fedora).
  - Add a `windows-latest` job to `.github/workflows/tests.yml`.
  - Linux behaviour must stay unchanged: `tools/replay_decisions.py` compares decisions between two code trees.
- **Gate (G4 row):**
  - the mocked Win32 tests pass on `windows-latest`;
  - a 1-day shadow daemon run on Windows;
  - EcoQoS applied and undone on a dummy app (e.g. a `python -c "while True: pass"` process), with the original priority restored after `kill` + cleanup.

**Things to check on the real Windows machine (they can't be checked on Linux):**
- foreground detection while switching windows;
- idle time;
- the battery reading;
- the tray icon and menu;
- EcoQoS showing as "Efficiency mode" in Task Manager;
- restore after the daemon is stopped or killed;
- `install.ps1` / uninstall.

## Starting prompt for the new session

> Read docs/phase2/HANDOFF.md, then docs/phase2/PROJECT_CONTEXT.md, PHASE2_PLAN.md and PHASE2_NOTES.md. Follow the working rules in HANDOFF.md (never commit; implementer + tester agents; resource limits). Then start G4 (Windows) on a new branch phase2/g4.
