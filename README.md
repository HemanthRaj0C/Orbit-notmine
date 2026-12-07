# Orbit — How to Run Everything

Orbit is an adaptive Linux battery manager. It watches which apps you actually
use, predicts which background apps are safe to slow down, and lowers their
CPU/disk priority — then restores them the moment you come back to them.

All commands run from the repository root:
```bash
cd /home/hemanth/Ccp_CSBS/powerlayer
```

## Command reference

| Command | Action | Database |
| :--- | :--- | :--- |
| `./run_local.sh setup` | Check/install everything Orbit needs (asks before sudo) | — |
| `./run_local.sh test [pytest args]` | Run the pytest suite (e.g. `test -k policy`); installs `requirements-dev.txt` on first use | temporary |
| `./run_local.sh e2e` | Quick 6-step model/pipeline check | `sandbox.db` |
| `./run_local.sh start` | Start daemon + tray on real data (no install needed) | `sandbox.db` |
| `./run_local.sh start --demo` | Simulated TUI dashboard (mentor demo) | `demo.db` |
| `./run_local.sh stop` / `restart` | Stop / restart daemon + tray (waits for clean release) | — |
| `./run_local.sh cleanup` | Undo any throttling a crashed daemon left behind | `sandbox.db` |
| `./run_local.sh status` / `report` / `explain <app>` | CLI views | `sandbox.db` |
| `./run_local.sh override <app> --always-allow` | Hard rule: never throttle `<app>` | `sandbox.db` |
| `./run_local.sh context` | Debug: current signals (power, idle, focus, PSI, network), platform capabilities and pressure of restricted apps | `sandbox.db` |
| `./run_local.sh benchmark` | A/B battery benchmark (must be on battery) | `sandbox.db` / `orbit.db` |
| `./install.sh` | Install as systemd user service + `orbit` CLI | `orbit.db` |

## Windows

Windows 10/11, no administrator rights needed. Run everything in **PowerShell**
(not `cmd.exe`: it can't run `.ps1` files) from the repository root. If
script execution is blocked, use `powershell -ExecutionPolicy Bypass -File`
in front of the script, as below.

```powershell
cd G:\CCP_CSBS\Orbit-notmine
```

### Installed (starts at every logon, restarts on crash)

| Command | Action | Database |
| :--- | :--- | :--- |
| `powershell -ExecutionPolicy Bypass -File .\install.ps1` | Install for your user: `.venv`, "Orbit" + "Orbit Tray" logon tasks, `orbit` command on PATH; starts both in **shadow** mode | `orbit.db` |
| `... .\install.ps1 -Live` | Same, daemon defaults to **live** mode | `orbit.db` |
| `... .\install.ps1 -NoTray` | Install without the tray icon | `orbit.db` |
| `... .\install.ps1 -Uninstall` | Stop gracefully, undo every restriction, remove tasks + `orbit` command (data stays in `%LOCALAPPDATA%\Orbit`) | — |

After installing, open a **new** terminal and use `orbit status`, `orbit report`,
`orbit history`, `orbit context`, `orbit explain <app>`, `orbit mode shadow|live`.
Restart only the tray: `schtasks /end /tn "Orbit Tray"; schtasks /run /tn "Orbit Tray"`.

### Development runner (no install; stops when you log off)

`...` = `powershell -ExecutionPolicy Bypass -File`

| Command | Action | Database |
| :--- | :--- | :--- |
| `... .\run_local.ps1 setup` | Create `.venv`, install requirements (+ dev) | — |
| `... .\run_local.ps1 start` / `start -Live` | Start daemon (shadow by default) + tray in the background | `sandbox.db` |
| `... .\run_local.ps1 stop` / `restart` | Stop gracefully (then undo leftovers) / stop + start | — |
| `... .\run_local.ps1 restart-daemon` | Restart only the daemon (the "Orbit" task when installed) | — |
| `... .\run_local.ps1 status` / `context` / `report` / `history` | CLI views | `sandbox.db` |
| `... .\run_local.ps1 cleanup` | Undo restrictions a crashed daemon left behind | `sandbox.db` |
| `... .\run_local.ps1 test [pytest args]` | Test suite at below-normal priority | temporary |

Don't run the development runner while the installed Orbit is running: only one
daemon may run at a time (named mutex), the second one is refused.

**Live throttling** on Windows (EcoQoS "efficiency" + below-normal priority, never
killing anything) also needs this in `config.yaml`, then a daemon restart:
```yaml
enforcer:
  windows:
    enabled: true
```
With it off, live mode runs as shadow (logs what it would do). Per-app network
limiting and memory pressure are not available on Windows; `orbit context`
lists every capability with the reason. Logs: `%LOCALAPPDATA%\Orbit\orbit.log`
(tray: **View Logs**).

## Modes: shadow, live, pause

* **Shadow** — Orbit decides and logs ("would throttle …") but changes nothing.
* **Live** — Orbit applies its decisions.
* **Pause** — temporarily enforce nothing.

Switch with the tray checkbox or `orbit mode shadow|live|pause|resume`
(stored in `data/runtime/state.json`). Switching to shadow/pause releases every
throttled app immediately. `config.yaml → shadow_mode` is only the default
when no toggle has been set; Orbit never rewrites `config.yaml`.

## What Orbit will never throttle

* the **focused** app, an app **playing audio**, a **fullscreen** app;
* anything when the focused app **cannot be detected** (fail-safe);
* the desktop itself: compositor, bar, notifications, portals, audio stack,
  `systemd*`, … (built-in whitelist, extended by `policy.whitelist`);
* system services, your `session.slice` services, other users' processes,
  kernel threads, and Orbit itself;
* apps you marked with `orbit override <app> --always-allow` (a hard rule —
  the model cannot overrule it).

Throttling needs several consistent decisions in a row (`policy.throttle_votes`)
and is undone instantly when you return to the app. Right after resume from
suspend there is a grace period with no new throttles.

## How throttling works

On systemd desktops each app runs in its own unit
(`app-firefox-1234.scope`, `app-flatpak-….scope`, …). Orbit runs

```bash
systemctl --user set-property --runtime <unit> CPUWeight=50 IOWeight=20
```

and restores the previous values on release. No root needed, nothing written to
disk, and every restriction is recorded in the DB first, so a crash, `kill -9`
or power cut is undone at the next start (or by `ExecStopPost` / `run_local.sh cleanup`).

Apps started directly by a compositor without a unit (e.g. Hyprland `exec`
without uwsm) share the root-owned `session-N.scope` and **cannot** be throttled
without root. `orbit status` / `orbit explain` say so. Launch them with
`uwsm app -- <cmd>`, `app2unit`, or `systemd-run --user --scope <cmd>` to make
them throttleable.

Per-app **network** limiting is optional (`./install.sh --with-network`, then
`enforcer.network.enabled: true`). It uses a small validated root helper
(nftables `socket cgroupv2` mark + `tc` HTB/fw) and never limits the whole interface.

## Desktop support

| Session | Focused-app detection | Idle detection |
| :--- | :--- | :--- |
| Hyprland | `hyprctl` (built in) | input-IRQ counters |
| sway / i3 | `swaymsg` / `i3-msg` (built in) | input-IRQ counters |
| niri | `niri msg` (built in) | input-IRQ counters |
| KDE Plasma (X11/Wayland) | install `kdotool` | `org.freedesktop.ScreenSaver` |
| GNOME (Wayland) | install the *Window Calls* extension | Mutter IdleMonitor |
| Any X11 WM | `xdotool` or `xprop` | `xprintidle` / IRQ counters |

Without focused-app detection Orbit logs decisions but never throttles.

## Architecture / platform layer

The daemon (`core/daemon.py`) runs one cycle: collect → group into apps →
predict → decide → enforce. Everything OS-specific comes from
`orbit_platform.get_platform()` (cached; picked from `sys.platform`,
`ORBIT_PLATFORM=linux|windows` overrides it for tests):

| Piece | Protocol (`orbit_platform/base.py`) | Linux adapter wraps |
| :--- | :--- | :--- |
| process table | `ProcessSource` | psutil + `collector/appid.py` (cgroup) |
| focused app + fullscreen, idle | `ForegroundSource`, `IdleSource` | `collector/desktop.py` (`DesktopProbe`) |
| audio | `AudioSource` | `collector/media.py` |
| battery | `BatterySource` | `collector/battery.py` |
| pressure | `PressureSource` | `collector/psi_reader.py` |
| throttling | `EnforcerBackend` | `enforcer/` (systemd units, cgroup, network, audit) |
| single instance | `SingleInstance` | `flock` |
| service manager | `ServiceHost` | systemd user units (tray, benchmark) |

The adapters in `orbit_platform/linux/` only delegate; the logic stays in
`collector/`, `enforcer/` and `context/`. Shared code (`policy/`, `model/`,
`storage/`, `core/config.py`, `context/focus.py` + `store.py`) imports nothing
OS-specific; `tests/test_platform.py` enforces it. `orbit status` and
`orbit context` show a **Capabilities** block (✓/✗, with the reason for every
✗). `orbit_platform/windows/` is the Windows port (see [Windows](#windows));
there the runtime directory is `%LOCALAPPDATA%\Orbit` (`core/paths.py`).

## First run on any distro

```bash
./run_local.sh start        # or ./install.sh — run as your normal user, NOT with sudo
```
The first run checks what is missing (Python venv, PyGObject/GTK3, AppIndicator,
libnotify, icon theme, `pactl`, X11 window tools), shows the exact
package command for your distro (apt / dnf / pacman / zypper / xbps / apk / eopkg),
asks **once**, then asks for your sudo password **once** and installs it. It also
creates `.venv`, installs the Python packages and (re)trains the model if your
scikit-learn can't load it. Setup is then remembered (`data/runtime/.setup-state`):
later starts skip all checks. If you say no, Orbit still runs (without tray /
notifications) and won't ask again — run `./run_local.sh setup` to install later.

Tested in containers: Kali Rolling, Ubuntu 24.04, Debian 13, Fedora 43, Arch, openSUSE Tumbleweed.

**Tray:** uses AppIndicator (StatusNotifier) when a tray host is running (KDE,
XFCE ≥4.16, waybar `tray` module, GNOME + AppIndicator extension), otherwise the
classic X11 system tray (XFCE/LXDE/i3bar). Force one with
`ORBIT_TRAY_BACKEND=statusicon|appindicator`.

| Icon | Meaning |
| :--- | :--- |
| teal planet | **Active** — live, nothing slowed right now |
| amber planet | **Saving battery** — one or more apps are slowed down |
| indigo planet | **Shadow** — observing only, nothing is changed |
| grey planet | **Paused** or daemon not running |

The menu shows status, battery and slowed apps, opens the dashboard / battery
report, switches **Live / Shadow / Paused**, restarts Orbit and shows logs. It is
plain text, so it looks the same on every desktop theme. Icons are a standard
freedesktop `hicolor` set (SVG + PNG 16–256 px in `assets/icons/hicolor`,
generated by `scripts/render_icons.py`) installed to `~/.local/share/icons`.

## Running locally

```bash
./run_local.sh start          # daemon (defaults to live) + tray
./run_local.sh status         # heartbeat, mode, capabilities, throttled apps, decisions
./run_local.sh explain zen    # why was zen (not) throttled?
./run_local.sh history        # recent restrictions: duration, release reason, battery delta
./run_local.sh stop
```

## Benchmark

```bash
./run_local.sh benchmark --duration 15
```
Unplug the charger first (the benchmark refuses to run on AC and aborts a phase
if the charger is connected). Phase A stops whichever Orbit daemon is running
(systemd or local); Phase B starts it. Drain is measured from the battery's
energy counter (W), not only the 1 %-step capacity. Run Orbit in **live** mode,
otherwise both phases measure the same thing. Report: `data/runtime/evaluation_report.md`.

## Install (auto-start)

```bash
./install.sh                 # run as your normal user — never with sudo
./install.sh --system-deps   # install missing distro packages without the Y/n question
./install.sh --with-network  # also install the optional network helper (asks for sudo once)
./install.sh --uninstall
```
Creates a `.venv` (works on PEP 668 distros), installs `orbit.service` +
`orbit-tray.service` (user units) and an XDG autostart entry, and puts the
`orbit` CLI in `~/.local/bin`. Logs: `journalctl --user -u orbit -f`.

## Database, history and config checks

* **Schema versions.** Each database carries its schema version
  (`PRAGMA user_version`, shown as `DB schema: vN` in `orbit status`). Numbered
  migrations in `storage/migrations/` (`NNN_name.sql` / `.py`) are applied
  automatically when a database is opened, one transaction each. Before a
  database with data is migrated, a copy is saved next to it as
  `<db>.bak-v<old version>` (the newest two are kept). A database written by a
  newer Orbit is refused rather than modified.
* **`orbit.db`.** The installed service uses `data/runtime/orbit.db`. An older
  install's `powerlayer.db` is copied to `orbit.db` on the first start; the old
  file stays as `powerlayer.db.migrated` (delete it yourself once happy).
* **Restriction history.** Every throttle is recorded from apply to release, with
  the release reason (`foreground`, `audio`, `fullscreen`, `mode_change`,
  `manual`, `crash_cleanup`, `shutdown`, `unit_gone`, `policy`), battery and
  power at both ends, CPU time used while restricted, and `regret` (released
  because you came back to the app within `policy.regret_window_minutes`).
  Shadow mode records what it *would* have restricted. Show it with
  `orbit history [app] [--limit N]`. Battery deltas are **observational, not
  causal**.
* **Config validation.** Every key in `config.yaml` is checked (type, range,
  allowed values). The daemon refuses to start with a readable list such as
  `enforcer.cpu_throttle_weight: 0 is out of range 1..10000`; unknown keys are
  only warnings (with a "did you mean" hint). If you break the file while Orbit
  runs, it keeps the previous config and `orbit status` / the tray show
  "config error — using previous config".

## What Orbit records

Everything is stored locally in one SQLite file (`data/runtime/sandbox.db` when
run locally, `data/runtime/orbit.db` when installed). Nothing is sent anywhere.
Retention keys live under `storage:` in `config.yaml`; the aggregator applies
them once an hour.

| Table | What is in it | Kept for | Privacy note |
| :--- | :--- | :--- | :--- |
| `events` | One row per relevant app per cycle: app name, main pid, focused or not, CPU %, disk bytes, battery %, on AC. `net_bytes` stays NULL (not measured). | `raw_retention_hours` (default 48 h; the shipped config uses 504 h = 21 days for training), then folded into `events_hourly` | App names and when they ran. No window titles, URLs, file names or command lines. |
| `events_hourly` | Hourly per-app averages (CPU, battery level and drain, event count). | `hourly_retention_days` (30) | Aggregates of the above. |
| `action_log` | Policy decisions: app, label, confidence, action, reason, battery before/after. Written on changes (and every 10 min per app at most). | `action_log_retention_days` (90) | Explains why an app was (not) throttled. |
| `restriction_events` | Each restriction from apply to release (live and shadow): reason, battery/watts at both ends, CPU seconds while restricted, regret. | Until `orbit purge` (closed rows only) | App names and times. |
| `focus_events` | Foreground history: which app had the focused window, from when to when, fullscreen or not, detection provider. Written only when focus changes; idle (`learning.idle_gap_seconds`, default 120 s) or a lock screen ends a stint. | `focus_retention_days` (180), never shorter than raw events | App names and times only (no window titles). Used later to learn usage windows. |
| `context_samples` | At most one snapshot per minute: on AC, battery %, watts, idle seconds, focused app name, fullscreen, number of audio streams, PSI pressure (cpu/mem/io), network up, hour of week, screen locked. | `context_retention_days` (30) | Coarse system state; the focused app name is the only per-app field. |
| `user_corrections` | Your `orbit override` rules. | Until changed (`purge` keeps them) | — |
| `active_restrictions`, `daemon_health` | What is restricted right now (so it can always be undone) and the daemon heartbeat. | Live state only | — |

`focus_events` and `context_samples` are **observation only**: the policy and
the model do not read them yet. `orbit context` prints the current signals and
the cgroup pressure of restricted apps.

## Privacy

All data stays local in `data/runtime/*.db` (see the table above).
`orbit purge --yes` deletes events, hourly buckets, decisions, closed restriction
records, focus history and context samples (`--older-than DAYS` keeps the last
DAYS days); your overrides are kept. Retention is configured under `storage:`
in `config.yaml`.
