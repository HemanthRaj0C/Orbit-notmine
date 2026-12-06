"""
orbit_platform/windows/enforcement.py
─────────────────────────────────────
EnforcerBackend for Windows: `enforcer.ecoqos.EcoQoSEnforcer` (EcoQoS +
BELOW_NORMAL priority class; the shared `enforcer.Enforcer` facade does the
persistence, audit trail, release and reconcile). Applying needs
`enforcer.windows.enabled: true`; cleanup always works.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any


def new_enforcer(config: dict[str, Any], db_conn: sqlite3.Connection | None = None) -> Any:
    from enforcer.ecoqos import EcoQoSEnforcer
    return EcoQoSEnforcer(config, db_conn)


def cleanup_restrictions(db_path: str | Path, config: dict[str, Any] | None = None) -> int:
    """Undo every persisted restriction (`--cleanup`, run_local.ps1 stop, uninstall)."""
    from enforcer.ecoqos import cleanup_database
    return cleanup_database(db_path, config)
