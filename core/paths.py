"""
core/paths.py
─────────────
Single source of truth for filesystem locations.

Every path is absolute and derived from the project root, so scripts work no
matter which directory they are launched from (systemd, tray, cron, a shell
in another folder).  Override the runtime directory with $ORBIT_RUNTIME_DIR.
"""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

RUNTIME_DIR = Path(os.environ.get("ORBIT_RUNTIME_DIR", PROJECT_ROOT / "data" / "runtime"))
CONFIG_PATH = Path(os.environ.get("ORBIT_CONFIG", PROJECT_ROOT / "config.yaml"))
STATE_PATH = RUNTIME_DIR / "state.json"
DAEMON_PID = RUNTIME_DIR / "daemon.pid"
TRAY_PID = RUNTIME_DIR / "tray.pid"
DAEMON_LOG = RUNTIME_DIR / "orbit.log"
SANDBOX_DB = RUNTIME_DIR / "sandbox.db"
PROD_DB = RUNTIME_DIR / "powerlayer.db"
MODEL_PATH = PROJECT_ROOT / "model" / "artifacts" / "base_model.joblib"
SCHEMA_PATH = PROJECT_ROOT / "storage" / "schema.sql"

# systemd user unit names (one name everywhere; the old powerlayer*.service
# units are migrated away by install.sh).
DAEMON_UNIT = "orbit.service"
TRAY_UNIT = "orbit-tray.service"


def resolve(path: str | Path) -> Path:
    """Resolve a config path: absolute stays, relative is relative to PROJECT_ROOT."""
    p = Path(path).expanduser()
    return p if p.is_absolute() else PROJECT_ROOT / p
