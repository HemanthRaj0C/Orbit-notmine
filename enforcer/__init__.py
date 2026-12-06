"""
enforcer/__init__.py
────────────────────
Unified, crash-safe enforcer facade.  Works on *apps* (see collector/appid.py),
not on single PIDs.

Backends, chosen per app:
  1. systemd  — `systemctl --user set-property --runtime <unit> CPUWeight= IOWeight=`
                on the app's own unit (no root, exact undo).   [preferred]
  2. cgroup   — move PIDs into Orbit's cgroup and back to their ORIGINAL
                cgroup on release (root / non-systemd setups).
  3. network  — optional per-app egress shaping via the root helper.

Apps that live in a root-owned cgroup (e.g. everything started directly by a
compositor into session-N.scope) cannot be throttled without root; they are
reported as "not throttleable" instead of failing every cycle.  Launch apps
with `uwsm app --`, `app2unit`, `systemd-run --user --scope` or a desktop
launcher that creates app-*.scope units to make them throttleable.

Crash safety:
  Every restriction is written to the `active_restrictions` table BEFORE it is
  applied and deleted after it is undone.  `reconcile()` (called at startup)
  and `cleanup_database()` (systemd ExecStopPost / `--cleanup`) undo whatever a
  previous run left behind — even after SIGKILL or a power cut.

Windows (enforcer/ecoqos.py): `EcoQoSEnforcer` subclasses this facade and
reuses its persistence, audit, release, shadow and reconcile logic; it only
replaces the backend hooks (_init_backends, setup, can_throttle, throttle,
_undo, the shadow/CPU-accounting hooks). The Linux backend modules
(systemd_scope, cgroup, network) are imported lazily, so importing this
package on Windows loads none of them.

Audit trail (enforcer/audit.py):
  The same transaction that persists a restriction opens its
  `restriction_events` row; every release path closes it exactly once with
  one reason (foreground, audio, fullscreen, mode_change, manual,
  crash_cleanup, shutdown, unit_gone, policy).  Audit failures are logged and
  never block a release.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from enforcer.audit import PowerSnapshot, RestrictionLog, cpu_usage_usec, unit_cgroups
from orbit_platform.base import Target  # noqa: F401  (re-exported: enforcer.Target)
from storage.db import transaction

logger = logging.getLogger(__name__)


def _user_cgroup_root() -> str:
    uid = os.getuid() if hasattr(os, "getuid") else 0     # (no uids on Windows: tests only)
    return (f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/"
            f"app.slice/orbit-throttle.scope" if uid else "/sys/fs/cgroup/orbit")


class Enforcer:
    def __init__(self, config: dict[str, Any], db_conn: sqlite3.Connection | None = None) -> None:
        self._conn = db_conn
        self._init_backends(config)
        self._active: dict[str, Target] = {}      # app key → target currently throttled
        self._unthrottleable: dict[str, str] = {} # app key → reason (logged once)
        regret_min = float(config.get("policy", {}).get("regret_window_minutes", 5))
        self._audit = RestrictionLog(db_conn, regret_min * 60) if db_conn is not None else None
        # app key → (restriction_events id, cpu usage_usec at apply, cgroup paths)
        self._events: dict[str, tuple[int | None, int | None, list[str]]] = {}
        self._shadow_events: dict[str, tuple[int | None, int | None, list[str]]] = {}

    def _init_backends(self, config: dict[str, Any]) -> None:
        """Linux: systemd user units, raw cgroup fallback, optional network helper."""
        from enforcer.cgroup import CgroupEnforcer
        from enforcer.network import NetworkEnforcer
        ecfg = config.get("enforcer", {})
        self._cpu_weight = int(ecfg.get("cpu_throttle_weight", 20))
        self._io_weight = int(ecfg.get("io_throttle_weight", 20))
        root = ecfg.get("cgroup_root", "auto")
        cg_cfg = {"enforcer": {"cgroup_root": _user_cgroup_root() if root in (None, "auto") else root,
                               "cpu_throttle_weight": self._cpu_weight}}
        self._systemd = False
        self._cpu = CgroupEnforcer(cg_cfg)
        self._cpu_raw_ready = False
        self._net = NetworkEnforcer(config)

    def set_regret_window(self, minutes: float) -> None:
        if self._audit is not None:
            self._audit.regret_window_s = float(minutes) * 60

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def setup(self, net_iface: str | None = None) -> dict[str, Any]:
        from enforcer import systemd_scope
        self._systemd = systemd_scope.available()
        # The raw cgroup backend is only useful when we can actually move
        # processes (root, or a delegated subtree on non-systemd systems).
        if os.geteuid() == 0 or not self._systemd:
            self._cpu_raw_ready = self._cpu.setup()
        net_ok = self._net.setup(iface=net_iface)
        caps = self.capabilities()
        logger.info("Enforcer ready: cpu/io=%s  network=%s", caps["cpu"], caps["network"])
        return caps

    def capabilities(self) -> dict[str, str]:
        cpu = ("systemd-user-units" if self._systemd
               else "raw-cgroup" if self._cpu_raw_ready else "unavailable")
        net = self._net.status()
        return {"cpu": cpu, "network": "ready" if net["ready"] else net["reason"]}

    def teardown(self, reason: str = "shutdown", snap: PowerSnapshot | None = None) -> None:
        self.release_all(reason, snap)
        self.shadow_release_all(reason, snap)
        self._net.teardown()
        if self._cpu_raw_ready:
            self._cpu.teardown()
        logger.info("Enforcer teardown complete.")

    # ── Throttle / release ────────────────────────────────────────────────────

    def can_throttle(self, target: Target) -> str | None:
        """None if throttleable, else a human-readable reason."""
        if target.units and self._systemd:
            return None
        if self._cpu_raw_ready and target.pids:
            return None
        return ("runs in a root-owned session cgroup (not its own app unit); "
                "launch it via `uwsm app --`, `app2unit` or `systemd-run --user --scope` "
                "to make it throttleable")

    def throttle(self, target: Target, snap: PowerSnapshot | None = None) -> str | None:
        """Apply a restriction. Returns the command string for the audit log, or None."""
        from enforcer import systemd_scope
        from enforcer.cgroup import _find_user_cgroup, pid_starttime
        if target.key in self._active:
            return None
        reason = self.can_throttle(target)
        if reason:
            if self._unthrottleable.get(target.key) != reason:
                logger.info("Cannot throttle %s: %s", target.name, reason)
                self._unthrottleable[target.key] = reason
            return None

        cmds: list[str] = []
        applied_units: list[str] = []
        event: list[int | None] = []      # filled by the first _persist (same transaction)
        cg_paths: list[str] = []
        cpu_start: int | None = None
        if target.units and self._systemd:
            cg_paths = unit_cgroups(sorted(target.units), target.cgroups)
            cpu_start = cpu_usage_usec(cg_paths) if cg_paths else None
            for unit in sorted(target.units):
                row = f"unit:{unit}"
                self._persist(row, "systemd", target, {"unit": unit, "props": None},
                              open_event=None if event else (event, snap, "systemd"))
                undo, cmd = systemd_scope.throttle_unit(unit, self._cpu_weight, self._io_weight)
                if undo is None:
                    self._unpersist(row)
                    continue
                self._persist(row, "systemd", target, {"unit": unit, "props": undo})
                applied_units.append(unit)
                cmds.append(cmd)
        elif self._cpu_raw_ready:
            # Shared Orbit cgroup: no per-app CPU accounting (cpu_seconds stays NULL).
            for pid in target.pids:
                start = pid_starttime(pid)
                origin = _find_user_cgroup(pid)
                row = f"pid:{pid}:{start}"
                self._persist(row, "cgroup", target,
                              {"pid": pid, "start": start, "origin": str(origin) if origin else None},
                              open_event=None if event else (event, snap, "cgroup"))
                cmd = self._cpu.throttle(pid, target.name)
                if cmd:
                    cmds.append(cmd)
                else:
                    self._unpersist(row)

        if not cmds:
            if event and event[0] is not None:
                self._audit_call(self._audit.delete, event[0])
            return None

        net_cmd = self._net.throttle_app(target.key, target.cgroups)
        if net_cmd:
            self._persist(f"net:{target.key}", "net", target,
                          {"cgroups": target.cgroups, "iface": self._net.status()["interface"]})
            cmds.append(net_cmd)

        target.units = applied_units or target.units
        self._active[target.key] = target
        self._events[target.key] = (event[0] if event else None, cpu_start, cg_paths)
        return " | ".join(cmds)

    def release(self, key: str, reason: str = "policy", snap: PowerSnapshot | None = None) -> bool:
        """Undo the app's restriction. Its audit row is closed (once) with `reason`."""
        target = self._active.get(key)
        if target is None:
            return False
        ok = True
        for row, kind, undo in self._rows_for(key):
            if self._undo(kind, undo):
                self._unpersist(row)
            else:
                ok = False
        if ok:
            self._active.pop(key, None)
            self._close_event(self._events.pop(key, None), reason, snap)
        return ok

    def release_all(self, reason: str = "shutdown", snap: PowerSnapshot | None = None) -> int:
        n = 0
        for key in list(self._active):
            n += int(self.release(key, reason, snap))
        return n

    # ── Shadow mode: audit rows for restrictions that WOULD have been applied ──

    def shadow_throttle(self, target: Target, snap: PowerSnapshot | None = None) -> bool:
        """
        Record (only) a would-be restriction while in shadow mode; nothing on
        the system is touched. Mirrors live mode: an app live mode could not
        throttle gets no row. Returns True if a row is open for the app.
        """
        if target.key in self._shadow_events:
            return True
        if self._audit is None or self._shadow_blocked(target):
            return False
        kind, units, cg_paths = self._shadow_kind(target)
        try:
            with transaction(self._conn):
                eid = self._audit.open(app_name=target.name, app_key=target.key,
                                       units=units, kind=kind, snap=snap, shadow=True)
        except sqlite3.Error as exc:
            logger.warning("Audit: could not record shadow restriction of %s: %s", target.name, exc)
            return False
        self._shadow_events[target.key] = (eid, self._cpu_now(cg_paths) if cg_paths else None,
                                           cg_paths)
        return True

    # Backend hooks for shadow rows and CPU accounting (EcoQoSEnforcer overrides them).

    def _shadow_blocked(self, target: Target) -> bool:
        """True if live mode could not throttle this app (then shadow mode records nothing)."""
        return self.can_throttle(target) is not None

    def _shadow_kind(self, target: Target) -> tuple[str, list[str], list[str]]:
        """(target_kind, units for the audit row, CPU-accounting ids) of a would-be restriction."""
        kind = "systemd" if target.units and self._systemd else "cgroup"
        cg_paths = unit_cgroups(sorted(target.units), target.cgroups) if kind == "systemd" else []
        return kind, sorted(target.units) if kind == "systemd" else [], cg_paths

    def _cpu_now(self, ids: list[str]) -> int | None:
        """CPU µs used so far by the restricted app (cgroup paths here); None = unknown."""
        return cpu_usage_usec(ids)

    def shadow_release(self, key: str, reason: str, snap: PowerSnapshot | None = None) -> bool:
        ev = self._shadow_events.pop(key, None)
        if ev is None:
            return False
        self._close_event(ev, reason, snap)
        return True

    def shadow_release_all(self, reason: str, snap: PowerSnapshot | None = None) -> int:
        return sum(int(self.shadow_release(k, reason, snap)) for k in list(self._shadow_events))

    def shadow_keys(self) -> list[str]:
        return list(self._shadow_events)

    def throttled_keys(self) -> list[str]:
        return list(self._active)

    def throttled_names(self) -> list[str]:
        return sorted({t.name for t in self._active.values()})

    # ── Crash recovery ────────────────────────────────────────────────────────

    def reconcile(self) -> int:
        """Undo every restriction recorded by a previous run. Returns rows undone."""
        if self._conn is None:
            return 0
        rows = self._conn.execute(
            "SELECT target, kind, undo FROM active_restrictions").fetchall()
        done = 0
        for target, kind, undo in rows:
            try:
                data = json.loads(undo or "{}")
            except ValueError:
                data = {}
            if self._undo(kind, data):
                self._unpersist(target)
                done += 1
        if rows:
            logger.info("Recovered %d/%d leftover restrictions from a previous run.", done, len(rows))
        # Close the audit rows a crashed run left open (live and shadow), except
        # apps whose undo failed above: they are closed when a later try succeeds.
        if self._audit is not None:
            try:
                still = {json.loads(u or "{}").get("key") for (u,) in self._conn.execute(
                    "SELECT undo FROM active_restrictions").fetchall()}
                keep = still | set(self._active) | set(self._shadow_events)
                with transaction(self._conn):
                    closed = self._audit.close_orphans("crash_cleanup", keep_keys=keep)
                if closed:
                    logger.info("Closed %d restriction audit row(s) left open by a previous run.",
                                closed)
            except (sqlite3.Error, ValueError) as exc:
                logger.warning("Audit: crash cleanup of restriction_events failed: %s", exc)
        return done

    # ── Internals ─────────────────────────────────────────────────────────────

    def _undo(self, kind: str, data: dict[str, Any]) -> bool:
        from enforcer import systemd_scope
        from enforcer.cgroup import pid_starttime
        try:
            if kind == "systemd":
                return systemd_scope.restore_unit(data["unit"], data.get("props"))
            if kind == "cgroup":
                pid, start = int(data["pid"]), data.get("start")
                if pid_starttime(pid) != start:
                    return True               # process gone / PID recycled: nothing to undo
                if pid not in self._cpu.throttled_pids:
                    self._cpu.adopt(pid, start, data.get("origin"))
                return self._cpu.release(pid) or pid_starttime(pid) != start
            if kind == "net":
                return self._net.release_app(data.get("key", ""), data.get("cgroups") or [])
        except Exception as exc:
            logger.warning("Undo %s %s failed: %s", kind, data, exc)
            return False
        return True

    def _rows_for(self, key: str) -> list[tuple[str, str, dict]]:
        if self._conn is None:
            t = self._active.get(key)
            return [(f"unit:{u}", "systemd", {"unit": u, "props": {}}) for u in (t.units if t else [])]
        out = []
        for target, kind, undo in self._conn.execute(
                "SELECT target, kind, undo FROM active_restrictions").fetchall():
            data = json.loads(undo or "{}")
            if data.get("key") == key:
                out.append((target, kind, data))
        return out

    def _persist(self, row: str, kind: str, target: Target, undo: dict[str, Any],
                 open_event: tuple[list, PowerSnapshot | None, str] | None = None) -> None:
        """
        Upsert an active_restrictions row. With `open_event=(out, snap, kind)`
        the app's restriction_events row is inserted in the SAME transaction
        and its id appended to `out`.
        """
        if self._conn is None:
            return
        undo = {**undo, "key": target.key}
        with transaction(self._conn):
            if open_event is not None and self._audit is not None:
                out, snap, ev_kind = open_event
                try:
                    out.append(self._audit.open(
                        app_name=target.name, app_key=target.key,
                        units=sorted(target.units) if ev_kind == "systemd" else [],
                        kind=ev_kind, snap=snap, shadow=False))
                except sqlite3.Error as exc:      # the audit must never block the restriction's own bookkeeping
                    logger.warning("Audit: could not record restriction of %s: %s", target.name, exc)
                    out.append(None)
            self._conn.execute(
                """INSERT INTO active_restrictions (target, kind, app_name, applied_ts, undo)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(target) DO UPDATE SET undo = excluded.undo""",
                (row, kind, target.name, int(time.time()), json.dumps(undo)),
            )

    def _close_event(self, ev: tuple[int | None, int | None, list[str]] | None, reason: str,
                     snap: PowerSnapshot | None) -> None:
        if ev is None or ev[0] is None or self._audit is None:
            return
        eid, cpu_start, cg_paths = ev
        cpu_s = None
        if cpu_start is not None and cg_paths:
            end = self._cpu_now(cg_paths)
            if end is not None and end >= cpu_start:
                cpu_s = (end - cpu_start) / 1e6
        try:
            with transaction(self._conn):
                self._audit.close(eid, reason, snap, cpu_s)
        except (sqlite3.Error, ValueError) as exc:
            logger.warning("Audit: could not close restriction event %s (%s): %s", eid, reason, exc)

    def _audit_call(self, fn, *args) -> None:
        try:
            with transaction(self._conn):
                fn(*args)
        except sqlite3.Error as exc:
            logger.warning("Audit: %s failed: %s", getattr(fn, "__name__", fn), exc)

    def _unpersist(self, row: str) -> None:
        if self._conn is None:
            return
        with transaction(self._conn):
            self._conn.execute("DELETE FROM active_restrictions WHERE target = ?", (row,))

    def status(self) -> dict[str, Any]:
        return {
            "capabilities": self.capabilities(),
            "throttled": {k: {"name": t.name, "units": t.units} for k, t in self._active.items()},
            "network": self._net.status(),
        }


def cleanup_database(db_path: str | Path, config: dict[str, Any] | None = None) -> int:
    """Undo all persisted restrictions (used by ExecStopPost and `--cleanup`)."""
    from enforcer import systemd_scope
    db_path = Path(db_path)
    if not db_path.exists():
        return 0
    from storage.db import get_connection
    conn = get_connection(db_path)
    try:
        cfg = config or {"enforcer": {}}
        enf = Enforcer(cfg, conn)
        enf._systemd = systemd_scope.available()
        if os.geteuid() == 0 or not enf._systemd:
            enf._cpu_raw_ready = enf._cpu.setup()
        n = enf.reconcile()
        if cfg.get("enforcer", {}).get("network", {}).get("enabled"):
            enf._net.setup()
            enf._net.teardown()
        return n
    finally:
        conn.close()
