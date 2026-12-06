"""
orbit_platform/linux/enforcement.py
───────────────────────────────────
EnforcerBackend for Linux: the `enforcer.Enforcer` facade (systemd user units,
raw cgroup fallback, optional network helper, restriction audit) already is
the backend, so the adapter only constructs it. Names are looked up at call
time, so tests that patch `enforcer.Enforcer` / `enforcer.cleanup_database`
still work.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import enforcer as _enforcer


def new_enforcer(config: dict[str, Any], db_conn: sqlite3.Connection | None = None) -> Any:
    return _enforcer.Enforcer(config, db_conn)


def cleanup_restrictions(db_path: str | Path, config: dict[str, Any] | None = None) -> int:
    """Undo every persisted restriction (systemd ExecStopPost / `--cleanup`)."""
    return _enforcer.cleanup_database(db_path, config)
