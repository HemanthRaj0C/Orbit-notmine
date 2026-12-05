"""
core/state.py
─────────────
Runtime state shared between the daemon, tray and CLI (data/runtime/state.json).

Holds user toggles that change at runtime — currently `shadow_mode` and
`paused` — so that config.yaml stays read-only (and keeps its comments).

Writes are atomic (temp file + os.replace) so a reader never sees half a file.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from core.paths import STATE_PATH


def read_state(path: Path = STATE_PATH) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(updates: dict[str, Any], path: Path = STATE_PATH) -> dict[str, Any]:
    """Merge `updates` into the state file atomically and return the new state."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    state = read_state(path)
    state.update(updates)
    fd, tmp = tempfile.mkstemp(prefix=".state-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return state


def effective_shadow(config: dict[str, Any], state: dict[str, Any] | None = None,
                     cli_default: bool | None = None) -> bool:
    """
    Resolve the enforcement mode.

    Precedence: state.json toggle (tray / `orbit mode`) > CLI flag (--live/--shadow)
    > config.yaml shadow_mode.  `paused` always means "enforce nothing".
    """
    state = read_state() if state is None else state
    if state.get("paused"):
        return True
    if isinstance(state.get("shadow_mode"), bool):
        return state["shadow_mode"]
    if cli_default is not None:
        return cli_default
    return bool(config.get("shadow_mode", True))
