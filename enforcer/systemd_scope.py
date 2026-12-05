"""
enforcer/systemd_scope.py
─────────────────────────
CPU / IO throttling through the user's systemd manager — no root, no cgroup moves.

Desktop apps on modern distros run in their own transient unit under
user@UID.service/app.slice (app-firefox-1234.scope, app-flatpak-….scope,
app-gnome-org.gnome.Nautilus-….scope, kitty-3975-0.scope …).  The user owns
those units, so

    systemctl --user set-property --runtime <unit> CPUWeight=20 IOWeight=20

lowers the app's CPU and disk share instantly, and

    systemctl --user set-property --runtime <unit> CPUWeight= IOWeight=

restores the previous value exactly (empty = back to default).  `--runtime`
means nothing is written to disk: a reboot or `systemctl --user daemon-reload`
also undoes it.

Why this beats moving PIDs into our own cgroup:
  * The app keeps its own scope (no "lost" processes, no cgroup v2
    no-internal-process conflicts, children spawned later are covered).
  * Release is a single exact undo, keyed by unit name, so PID reuse can't
    release the wrong process.
"""

from __future__ import annotations

import logging
import shutil
import subprocess

logger = logging.getLogger(__name__)

_PROPS = ("CPUWeight", "IOWeight")


def _systemctl(*args: str, timeout: float = 5.0) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["systemctl", "--user", *args],
                              capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("systemctl --user %s failed: %s", " ".join(args), exc)
        return None


def available() -> bool:
    """True if a systemd user manager is reachable."""
    if not shutil.which("systemctl"):
        return False
    r = _systemctl("show", "--property=Version", "--value", timeout=3)
    return bool(r and r.returncode == 0 and r.stdout.strip())


def unit_active(unit: str) -> bool:
    r = _systemctl("is-active", unit, timeout=3)
    return bool(r and r.stdout.strip() in ("active", "activating", "reloading"))


def get_properties(unit: str) -> dict[str, str]:
    r = _systemctl("show", unit, *[f"--property={p}" for p in _PROPS])
    out: dict[str, str] = {}
    if r and r.returncode == 0:
        for line in r.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                out[k] = "" if v in ("[not set]", "18446744073709551615") else v
    return out


def set_properties(unit: str, props: dict[str, str | int]) -> tuple[bool, str]:
    """Apply runtime properties. Returns (ok, command string for the audit log)."""
    assigns = [f"{k}={v}" for k, v in props.items()]
    cmd = f"systemctl --user set-property --runtime {unit} {' '.join(assigns)}"
    r = _systemctl("set-property", "--runtime", unit, *assigns)
    if r is None:
        return False, cmd
    if r.returncode != 0:
        err = (r.stderr or r.stdout).strip()
        # A unit that already exited is not an error worth shouting about.
        level = logging.DEBUG if "not loaded" in err or "not found" in err else logging.WARNING
        logger.log(level, "%s failed: %s", cmd, err)
        return False, cmd
    return True, cmd


def throttle_unit(unit: str, cpu_weight: int, io_weight: int) -> tuple[dict[str, str] | None, str]:
    """
    Throttle one unit. Returns (undo, cmd); undo is None on failure.
    The undo dict holds the previous property values ('' = default).
    """
    prev = get_properties(unit)
    undo = {p: prev.get(p, "") for p in _PROPS}
    ok, cmd = set_properties(unit, {"CPUWeight": cpu_weight, "IOWeight": io_weight})
    return (undo if ok else None), cmd


def restore_unit(unit: str, undo: dict[str, str] | None) -> bool:
    props = {p: (undo or {}).get(p, "") for p in _PROPS}
    ok, _ = set_properties(unit, props)
    if not ok and not unit_active(unit):
        return True     # unit is gone → nothing left to restore
    return ok
