"""
enforcer/ecoqos.py
──────────────────
Windows backend of the enforcer facade: EcoQoS ("Efficiency mode") plus the
BELOW_NORMAL priority class, per process, no admin rights, fully reversible.

  apply   SetProcessInformation(ProcessPowerThrottling,
              {Version 1, ControlMask EXECUTION_SPEED, StateMask EXECUTION_SPEED})
          SetPriorityClass(BELOW_NORMAL)   only from NORMAL / ABOVE_NORMAL
  undo    the power-throttling state and the priority class recorded before
          the change, each restored only if it still is what Orbit set (an app
          or the user that changed it since is left alone)

Same contract as Linux (it IS the `enforcer.Enforcer` facade, only the backend
hooks differ): one `active_restrictions` row per process, written BEFORE the
process is touched, keyed `win:<pid>:<creation time>` so a reused PID is never
"restored"; one restriction_events row per app; reconcile / `--cleanup` undo
whatever a killed daemon left; every Win32 error is contained.

Never touched: processes Windows won't let us open, HIGH / REALTIME priority
processes, Windows' own shell / session processes (CRITICAL_NAMES), Orbit
itself. Applying needs `enforcer.windows.enabled: true`; undoing never does.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
from typing import Any

from enforcer import Enforcer, Target
from enforcer.audit import PowerSnapshot

logger = logging.getLogger(__name__)

KIND = "ecoqos"
DISABLED_REASON = "Windows enforcement is disabled (enforcer.windows.enabled: false)"
NET_REASON = "per-app network limiting is not supported on Windows"

# Lower-case names (".exe" stripped) that are never touched, whatever the policy says.
CRITICAL_NAMES = frozenset({
    "system", "registry", "smss", "csrss", "wininit", "winlogon", "services", "lsass", "lsaiso",
    "svchost", "dwm", "explorer", "sihost", "fontdrvhost", "ctfmon", "audiodg", "conhost",
    "runtimebroker", "taskhostw", "shellexperiencehost", "startmenuexperiencehost", "searchhost",
    "searchapp", "textinputhost", "lockapp", "logonui", "userinit", "dllhost", "msmpeng",
    "securityhealthsystray", "securityhealthservice", "applicationframehost", "taskmgr",
    "openconsole", "windowsterminal",
})


def _api() -> Any:
    from orbit_platform.windows import win32
    return win32


def _proc_name(pid: int) -> str:
    try:
        import psutil
        n = psutil.Process(pid).name()
    except Exception:
        return ""
    n = n.lower()
    return n[:-4] if n.endswith(".exe") else n


class EcoQoSEnforcer(Enforcer):
    """EnforcerBackend for Windows. See the module docstring."""

    def _init_backends(self, config: dict[str, Any]) -> None:
        wcfg = (config.get("enforcer", {}) or {}).get("windows", {}) or {}
        self._enabled = bool(wcfg.get("enabled", False))
        self._available: bool | None = None      # decided in setup()
        self._own = {os.getpid(), os.getppid()}

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def setup(self, net_iface: str | None = None) -> dict[str, Any]:
        self._available = self._probe()
        caps = self.capabilities()
        logger.info("Enforcer ready: cpu=%s  network=%s", caps["cpu"], caps["network"])
        return caps

    @staticmethod
    def _probe() -> bool:
        if sys.platform != "win32":
            return False
        try:
            import ctypes
            ctypes.WinDLL("kernel32").SetProcessInformation      # Windows 8+; EcoQoS needs 10 21H2+
            return True
        except (OSError, AttributeError):
            return False

    def capabilities(self) -> dict[str, str]:
        if not self._enabled:
            cpu = "disabled"
        elif self._available is False:
            cpu = "unavailable"
        else:
            cpu = KIND
        return {"cpu": cpu, "network": NET_REASON}

    def teardown(self, reason: str = "shutdown", snap: PowerSnapshot | None = None) -> None:
        self.release_all(reason, snap)
        self.shadow_release_all(reason, snap)
        logger.info("Enforcer teardown complete.")

    def status(self) -> dict[str, Any]:
        return {"capabilities": self.capabilities(),
                "throttled": {k: {"name": t.name, "pids": t.pids} for k, t in self._active.items()},
                "network": {"ready": False, "reason": NET_REASON}}

    # ── Throttle ──────────────────────────────────────────────────────────────

    def _eligible(self, target: Target) -> str | None:
        """Why this app can never be throttled here (None = it could be)."""
        if self._available is False:
            return "EcoQoS is not available on this Windows version"
        pids = [p for p in target.pids if p not in self._own and p > 4]
        if not pids:
            return "no processes Orbit may touch"
        if target.name.lower().removesuffix(".exe") in CRITICAL_NAMES:
            return f"{target.name} is part of Windows' shell/session (never throttled)"
        return None

    def can_throttle(self, target: Target) -> str | None:
        if not self._enabled:
            return DISABLED_REASON
        return self._eligible(target)

    def throttle(self, target: Target, snap: PowerSnapshot | None = None) -> str | None:
        """EcoQoS + BELOW_NORMAL on each process of the app. Returns the audit string or None."""
        if target.key in self._active:
            return None
        reason = self.can_throttle(target) or (
            "no database to record the restriction in" if self._conn is None else None)
        if reason:
            if self._unthrottleable.get(target.key) != reason:
                logger.info("Cannot throttle %s: %s", target.name, reason)
                self._unthrottleable[target.key] = reason
            return None

        api = _api()
        event: list[int | None] = []
        applied: list[int] = []
        changes: list[str] = []
        cpu_ids: list[str] = []
        cpu_start = 0
        for pid in sorted(set(target.pids)):
            if pid in self._own or pid <= 4 or _proc_name(pid) in CRITICAL_NAMES:
                continue
            try:
                h = api.open_process(pid, api.PROCESS_QUERY_LIMITED_INFORMATION
                                     | api.PROCESS_SET_INFORMATION)
            except OSError as exc:
                logger.debug("EcoQoS: cannot open pid %d (%s): %s", pid, target.name, exc)
                continue
            try:
                res = self._apply_one(api, h, pid, target, snap, event)
            except Exception as exc:          # contained: never into the daemon cycle
                logger.warning("EcoQoS: pid %d (%s) failed: %s", pid, target.name, exc)
                res = None
            finally:
                api.close_handle(h)
            if res is not None:
                created, cpu, change = res
                applied.append(pid)
                changes.append(change)
                cpu_ids.append(f"{pid}:{created}")
                cpu_start += cpu

        if not applied:
            if event and event[0] is not None:
                self._audit_call(self._audit.delete, event[0])
            return None
        self._active[target.key] = target
        self._events[target.key] = (event[0] if event else None, cpu_start // 10, cpu_ids)
        summary = sorted(set(changes))
        return f"ecoqos {target.name}: {len(applied)} process(es) [{'; '.join(summary)}]"

    def _apply_one(self, api: Any, h: int, pid: int, target: Target, snap: PowerSnapshot | None,
                   event: list) -> tuple[int, int, str] | None:
        created, cpu = api.process_times(h)
        prio = api.get_priority_class(h)
        if prio in (api.HIGH_PRIORITY_CLASS, api.REALTIME_PRIORITY_CLASS):
            logger.debug("EcoQoS: %s pid %d runs at %s priority — left alone", target.name, pid,
                         api.PRIORITY_NAMES.get(prio, prio))
            return None
        power = api.get_power_throttling(h)
        eco = api.PROCESS_POWER_THROTTLING_EXECUTION_SPEED
        # Lower the priority only from normal / above normal; idle and below
        # normal are already at or under what Orbit would set.
        new_prio = (api.BELOW_NORMAL_PRIORITY_CLASS
                    if prio in (api.NORMAL_PRIORITY_CLASS, api.ABOVE_NORMAL_PRIORITY_CLASS) else None)
        if new_prio is None and power is not None and power[0] & eco and power[1] & eco:
            return None                       # already in efficiency mode and low priority
        row = f"win:{pid}:{created}"
        undo = {"pid": pid, "created": created, "priority": prio, "set_priority": new_prio,
                "power": list(power) if power is not None else None, "set_power": [eco, eco]}
        # A row left by an earlier failed undo / partial apply of this same process
        # holds the TRUE original state; what we read now may be Orbit's own.
        prev = self._recorded_undo(row)
        if prev is not None:
            undo["priority"] = prev.get("priority", prio)
            undo["power"] = prev.get("power")
            if new_prio is None and prev.get("set_priority"):
                undo["set_priority"] = prev["set_priority"]
        # Persist BEFORE touching the process (and open the app's audit row with it).
        self._persist(row, KIND, target, undo,
                      open_event=None if event else (event, snap, KIND))
        try:
            api.set_power_throttling(h, eco, eco)
            if new_prio is not None:
                api.set_priority_class(h, new_prio)
        except Exception as exc:              # any error: undo what was applied, here
            logger.info("EcoQoS: could not restrict %s pid %d: %s", target.name, pid, exc)
            try:
                if self._restore(api, h, undo):
                    self._unpersist(row)
            except Exception as exc2:         # row stays: reconcile / --cleanup retry
                logger.warning("EcoQoS: undo after failed apply of pid %d failed: %s", pid, exc2)
            return None
        old = api.PRIORITY_NAMES.get(prio, str(prio))
        new = api.PRIORITY_NAMES.get(new_prio, old) if new_prio else old
        return created, cpu, f"EcoQoS on, priority {old}→{new}" if new_prio else f"EcoQoS on, priority {old}"

    def _recorded_undo(self, row: str) -> dict[str, Any] | None:
        """The undo data already persisted for this process row, if any."""
        if self._conn is None:
            return None
        try:
            r = self._conn.execute("SELECT undo FROM active_restrictions WHERE target = ?",
                                   (row,)).fetchone()
            return json.loads(r[0] or "{}") if r else None
        except (sqlite3.Error, ValueError):
            return None

    # ── Undo ──────────────────────────────────────────────────────────────────

    @staticmethod
    def _restore(api: Any, h: int, data: dict[str, Any]) -> bool:
        """Put back what Orbit changed on an open process handle. True = nothing left to undo."""
        eco = api.PROCESS_POWER_THROTTLING_EXECUTION_SPEED
        ok = True
        orig_power = data.get("power")
        target_power = tuple(orig_power) if orig_power else (0, 0)     # (0, 0) = Windows decides
        cur_power = api.get_power_throttling(h)
        if cur_power is None or tuple(cur_power) == tuple(data.get("set_power") or (eco, eco)):
            try:
                api.set_power_throttling(h, *target_power)
            except OSError as exc:
                logger.warning("EcoQoS undo (power) pid %s failed: %s", data.get("pid"), exc)
                ok = False
        else:
            logger.info("pid %s changed its own power throttling since; left as is", data.get("pid"))
        set_prio = data.get("set_priority")
        if set_prio:
            try:
                cur = api.get_priority_class(h)
                if cur == set_prio:
                    api.set_priority_class(h, int(data["priority"]))
                else:
                    logger.info("pid %s priority was changed since (now %s); left as is",
                                data.get("pid"), api.PRIORITY_NAMES.get(cur, cur))
            except OSError as exc:
                logger.warning("EcoQoS undo (priority) pid %s failed: %s", data.get("pid"), exc)
                ok = False
        return ok

    def _undo(self, kind: str, data: dict[str, Any]) -> bool:
        if kind != KIND:
            logger.warning("Undo: %s restriction recorded on Windows (from another OS?); dropped", kind)
            return True
        api = _api()
        try:
            pid, created = int(data["pid"]), int(data["created"])
        except (KeyError, TypeError, ValueError):
            logger.warning("Undo: malformed EcoQoS row %s; dropped", data)
            return True
        try:
            h = api.open_process(pid, api.PROCESS_QUERY_LIMITED_INFORMATION
                                 | api.PROCESS_SET_INFORMATION)
        except OSError as exc:
            if not _pid_exists(pid):
                return True                   # process gone: nothing to undo
            logger.warning("Undo EcoQoS pid %d: cannot open it: %s", pid, exc)
            return False
        try:
            if not api.process_alive(h) or api.process_times(h)[0] != created:
                return True                   # exited, or the PID now belongs to another process
            return self._restore(api, h, data)
        except Exception as exc:
            logger.warning("Undo EcoQoS pid %d failed: %s", pid, exc)
            return False
        finally:
            api.close_handle(h)

    # ── Shadow rows + CPU accounting ──────────────────────────────────────────

    def _shadow_blocked(self, target: Target) -> bool:
        # Shadow mode records what live mode WOULD do once enabled, so the
        # enforcer.windows.enabled switch itself does not block shadow rows.
        return self._eligible(target) is not None

    def _shadow_kind(self, target: Target) -> tuple[str, list[str], list[str]]:
        return KIND, [], self._cpu_ids(target.pids)

    def _cpu_ids(self, pids: list[int]) -> list[str]:
        api = _api()
        out = []
        for pid in sorted(set(pids)):
            try:
                h = api.open_process(pid, api.PROCESS_QUERY_LIMITED_INFORMATION)
            except OSError:
                continue
            try:
                out.append(f"{pid}:{api.process_times(h)[0]}")
            except OSError:
                pass
            finally:
                api.close_handle(h)
        return out

    def _cpu_now(self, ids: list[str]) -> int | None:
        """CPU µs of the given processes; None if any of them is gone (like an unreadable cgroup)."""
        api = _api()
        total = 0
        for ident in ids:
            try:
                pid, created = (int(x) for x in ident.split(":"))
                h = api.open_process(pid, api.PROCESS_QUERY_LIMITED_INFORMATION)
            except (OSError, ValueError):
                return None
            try:
                c, cpu = api.process_times(h)
            except OSError:
                return None
            finally:
                api.close_handle(h)
            if c != created:
                return None
            total += cpu
        return total // 10 if ids else None


def _pid_exists(pid: int) -> bool:
    try:
        import psutil
        return psutil.pid_exists(pid)
    except Exception:
        return True                           # unsure → keep the row, retry later


def cleanup_database(db_path: Any, config: dict[str, Any] | None = None) -> int:
    """Undo every persisted EcoQoS restriction (`--cleanup`, uninstall). Works with enforcement disabled."""
    from pathlib import Path

    from storage.db import get_connection
    db_path = Path(db_path)
    if not db_path.exists():
        return 0
    conn = get_connection(db_path)
    try:
        enf = EcoQoSEnforcer(config or {"enforcer": {}}, conn)
        return enf.reconcile()
    except sqlite3.Error as exc:
        logger.error("Cleanup failed: %s", exc)
        raise
    finally:
        conn.close()
