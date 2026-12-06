"""
context/
────────
Observation-only signals (Phase 2, group G2):

  * signals.py  `Context` built once per daemon cycle (power, idle, focus,
                audio, PSI, network, hour of week, lock state) + cheap readers
                and the per-unit cgroup pressure helper
  * focus.py    `FocusTracker` → focus_events (foreground stints)
  * store.py    `ContextLog`   → context_samples (≤ 1 row per minute)

Nothing here is consumed by PolicyEngine or the model yet.
"""

from context.focus import FocusTarget, FocusTracker
from context.signals import (Context, build_context, cgroup_pressure, hour_of_week, net_online,
                             read_psi, session_locked, unit_cgroup_path)
from context.store import ContextLog

__all__ = ["Context", "ContextLog", "FocusTarget", "FocusTracker", "build_context",
           "cgroup_pressure", "hour_of_week", "net_online", "read_psi", "session_locked",
           "unit_cgroup_path"]
