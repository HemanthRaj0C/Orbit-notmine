"""
core/paths.py
─────────────
Single source of truth for filesystem locations.

Every path is absolute and derived from the project root, so scripts work no
matter which directory they are launched from (systemd, tray, cron, a shell
in another folder).  Override the runtime directory with $ORBIT_RUNTIME_DIR.

Linux (and any non-Windows OS): runtime data lives in <project>/data/runtime.
Windows: in %LOCALAPPDATA%\\Orbit (Group 4); relative config paths under
"data/runtime/" (db_path, log_file) are mapped there by `resolve`.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Mapping

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def default_runtime_dir(platform: str | None = None,
                        env: Mapping[str, str] | None = None) -> Path:
    """Runtime directory when $ORBIT_RUNTIME_DIR is not set."""
    platform = sys.platform if platform is None else platform
    env = os.environ if env is None else env
    if platform == "win32":
        base = env.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Orbit"
    return PROJECT_ROOT / "data" / "runtime"


RUNTIME_DIR = Path(os.environ.get("ORBIT_RUNTIME_DIR", default_runtime_dir()))
CONFIG_PATH = Path(os.environ.get("ORBIT_CONFIG", PROJECT_ROOT / "config.yaml"))
STATE_PATH = RUNTIME_DIR / "state.json"
DAEMON_PID = RUNTIME_DIR / "daemon.pid"
TRAY_PID = RUNTIME_DIR / "tray.pid"
DAEMON_LOG = RUNTIME_DIR / "orbit.log"
SANDBOX_DB = RUNTIME_DIR / "sandbox.db"
PROD_DB = RUNTIME_DIR / "orbit.db"             # installed service (install.sh)
LEGACY_PROD_DB = RUNTIME_DIR / "powerlayer.db"  # pre-rename name; the daemon migrates it once
MODEL_PATH = PROJECT_ROOT / "model" / "artifacts" / "base_model.joblib"
MIGRATIONS_DIR = PROJECT_ROOT / "storage" / "migrations"   # schema: NNN_name.sql/.py

# Daemon entry points: the current one and the pre-rename shim. Process
# matching (stop/status/self-detection) must accept both, because a daemon
# started before an upgrade still runs under the old name.
DAEMON_SCRIPTS = ("orbit_daemon.py", "powerlayer_daemon.py")


def is_daemon_cmdline(cmdline: list[str] | str) -> bool:
    """
    True if a process command line runs an Orbit daemon under either entry-point
    name: a python interpreter whose script argument (first non-option arg) is
    orbit_daemon.py or powerlayer_daemon.py. `vim tools/orbit_daemon.py` is not.
    Same rule as scripts/orbit-procs.sh.
    """
    args = cmdline.split() if isinstance(cmdline, str) else [a for a in cmdline if a]
    if not args or not Path(args[0]).name.startswith("python"):
        return False
    for a in args[1:]:
        if a.startswith("-"):
            continue
        return Path(a).name in DAEMON_SCRIPTS
    return False

# systemd user unit names (one name everywhere; the old powerlayer*.service
# units are migrated away by install.sh).
DAEMON_UNIT = "orbit.service"
TRAY_UNIT = "orbit-tray.service"


def resolve(path: str | Path) -> Path:
    """Resolve a config path: absolute stays, relative is relative to PROJECT_ROOT
    (on Windows, "data/runtime/…" goes to RUNTIME_DIR instead)."""
    p = Path(path).expanduser()
    if p.is_absolute():
        return p
    if sys.platform == "win32" and p.parts[:2] == ("data", "runtime"):
        return RUNTIME_DIR.joinpath(*p.parts[2:])
    return PROJECT_ROOT / p
