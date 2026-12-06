# G4 (Windows) progress file

Kept in the worktree so the work survives a crash. Update after every step.
Branch: `phase2/g4` (worktree `.claude/worktrees/phase2-g4-windows-178751`). **Never commit.**

## Machine
- Windows 11 Pro 26340, 8 logical CPUs, 16 GB RAM.
- venv: `.venv` (Python 3.13.x; 3.14 is also installed). Deps: requirements-dev.txt + pystray + pillow.
- Run tests one job at a time, at low priority, e.g.:
  `$p = Start-Process .\.venv\Scripts\python.exe -ArgumentList '-m pytest -q -p no:cacheprovider -m "not systemd_user"' -NoNewWindow -PassThru; $p.PriorityClass='BelowNormal'; $p.WaitForExit()`
  No pytest-xdist, no parallel heavy jobs, no MagicMock in hot loops (see the G2 incident in PHASE2_NOTES.md).

## Baseline on Windows before any G4 change (2026-12-06)
`pytest -m "not systemd_user"` on this machine: **103 failed, 324 passed, 9 skipped, 14 errors**, then the
run was aborted by a KeyboardInterrupt raised inside `subprocess` right after `tests/test_rename.py`
(probably a test that sends SIGINT / a console Ctrl+C to a child, which on Windows hits the whole console group).

Failures per file: bootstrap 51 (bash), platform 17, rename 10, enforcer 6+5 errors, g0_acceptance 5,
core 4, config_validation 3, g1_acceptance 2, g2_signals 7 errors, g2_acceptance 2 errors, benchmark 1,
cli 1, collector 1, g3_acceptance 1, migrations 1. Most are Linux-only tests (bash, fcntl, /proc, /sys, signals)
that must be skipped on win32 with a reason, or code paths that need a Windows branch.

## Steps
- [x] Docs read, branch `phase2/g4` created, venv set up, baseline recorded
- [x] Implementer: Windows platform package, enforcer, G3 leftovers, tray, install.ps1/run_local.ps1, tests, CI job
- [x] Tester: independent gate check (mocked Win32 tests, EcoQoS dummy-app apply/undo/kill+cleanup, mutations)
- [x] Main session review + PHASE2_NOTES.md §5 G4 entry (3 fixes; full suite 574 passed / 100 skipped / 0 failed)
- [ ] Developer: hardware checks (1-day shadow run, tray, install.ps1, Task Manager "Efficiency mode") and commit

## Log
- 2026-12-06: baseline recorded.
- 2026-12-06 (implementer): orbit_platform/windows/ written (win32.py ctypes wrappers, processes, sources
  incl. WASAPI audio via ctypes COM, lock = named mutex + named stop event, service = schtasks, capabilities),
  enforcer/ecoqos.py (EcoQoSEnforcer subclasses the Enforcer facade; Linux backend imports made lazy;
  hooks _init_backends/_shadow_blocked/_shadow_kind/_cpu_now), config enforcer.windows.enabled (default
  false) + Windows names in DEFAULT_WHITELIST / SESSION_ROOT_NAMES, daemon watch_stop + platform pressure/
  online for non-Linux context, `orbit_daemon.py --stop`, CLI current_context via platform, UTF-8 CLI output.
  FOUND: os.kill(pid, 0) on Windows = CTRL_C_EVENT to the console group → the baseline KeyboardInterrupt.
  Fixed in cli/commands._pid_alive, cli/tray._pid_alive, evaluation/benchmark._local_pid (psutil on win32).
  Smoke: `orbit_daemon.py --shadow --once --verbose` OK (fg, idle, battery, 60 apps, no traceback).
  NEXT: tray (pystray), install.ps1 / run_local.ps1, tests + skips, CI job, EcoQoS dummy smoke.
- EcoQoS dummy smoke PASS (scratch ecoqos_smoke.py): normal,(0,0) → below_normal,(1,1); helper ("daemon")
  killed → row kept, state kept; `orbit_daemon.py --cleanup` → normal,(0,0), row gone, event crash_cleanup.
- Tray (pystray backend in cli/tray.py: PystrayTrayApp, pystray_menu_model) smoke OK. run_local.ps1 written:
  start (shadow) → daemon heartbeat, caps ✓fg ✓idle ✓audio ✓fullscreen ✓battery; stop → named stop event →
  "Orbit daemon stopped", then --cleanup. NEXT: install.ps1, tests, CI.
- install.ps1 written (venv via run_local.ps1 setup, logon tasks "Orbit"/"Orbit Tray" via Register-ScheduledTask with
  HKCU Run fallback, orbit.cmd shim in %LOCALAPPDATA%\Orbit\bin + user PATH, -Uninstall = --stop, --cleanup, remove all).
  Parse-checked only (not run: it changes persistent user config; developer hardware check).
- Tests in progress: conftest pins ORBIT_PLATFORM=linux on Windows for the pre-G4 suite (except test_windows_*.py /
  native_platform marker), `linux_only(reason)` marker registered; bash/bootstrap/orbit-procs/proc tests marked.
- (machine restart here) resumed.
- Tests: tests/test_windows_enforcer.py (26) + tests/test_windows_platform.py (48) written, mocked Win32, pass on
  Windows. Full suite run 3: 5 failed / 522 passed / 98 skipped → fixed (benchmark UTF-8, self-marker path
  normalisation on Windows in collector/appid, 2 more linux_only). Pending: final full run, CI job, replay.
- Full suite on Windows (run 4): **525 passed, 100 skipped, 0 failed** (1 deselected systemd_user), no KeyboardInterrupt.
- CI: `windows` job (windows-latest, Python 3.12, `pytest -m "not systemd_user"`) added to .github/workflows/tests.yml.
- Linux no-change replay (on Windows, Linux platform code paths via scratch replay_shim.py: fake uid/euid + empty
  fcntl; base tree = `git worktree add --detach <scratch>/base 01d91c5`; input = seed_demo_db + rotating
  foreground, 480 cycles / 3839 decisions): shadow → 0 differences (running the other 3 variants).
- Replay round 2: shadow 0 diffs; live / shadow-seeded / live-perturbed differed by ONE missing decision, randomly in
  base or new (alternating): input PIDs are real recorded PIDs and Windows reuses small PIDs, so one event PID equalled
  the replay process's own PID/parent PID → filtered as Orbit itself (_self_pids). Harness artifact; rerunning with
  input PIDs remapped to odd numbers ≥ 9,000,001 (never a Windows PID).
- Replay round 3 (PIDs remapped): shadow / live / shadow-seeded / live-perturbed → **0 differences in all 4**
  (3839 decisions, 403 / 371 throttle decisions in live variants, 14–40 restriction rows). Temp worktree removed.
- EcoQoS smoke re-run on final code: PASS (normal,(0,0) → below_normal,(1,1); helper killed; --cleanup →
  normal,(0,0), event crash_cleanup; dummy terminated).
- Implementer done; handed back to the main session. Next: tester gate check, PHASE2_NOTES §5, developer hardware checks.
