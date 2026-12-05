"""
enforcer/network.py
───────────────────
Per-app outbound bandwidth limiting (OPTIONAL, disabled by default).

How it works (cgroup v2):
  * nftables `socket cgroupv2 level N "<app cgroup>"` marks the app's egress
    packets with fwmark 0x4f52;
  * an HTB root qdisc sends that mark (tc `fw` filter) to class 1:20, which is
    rate-limited; all other traffic uses the unlimited default class 1:10.

All privileged work goes through one small validated root helper
(scripts/orbit-net-helper, installed by `./install.sh --with-network` with a
sudoers rule for that single file).  Orbit never runs `tc` with a wildcard
sudo rule, never limits the whole interface, and never replaces a root qdisc
the user configured themselves.

Why the old design was removed:
  * `net_cls` is a cgroup v1 controller — it does not exist on cgroup v2;
  * the HTB class had no filter, so nothing ever reached it;
  * the "fallback" TBF throttled the WHOLE interface and was never undone;
  * `tc` was called without sudo and the startup deleted the user's qdisc.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

HELPER_INSTALLED = Path("/usr/local/libexec/orbit/orbit-net-helper")
_DEFAULT_RATE = "500kbit"


def _detect_default_iface() -> str | None:
    """Interface of the IPv4 default route (/proc/net/route), else first UP non-loopback."""
    try:
        with open("/proc/net/route") as f:
            next(f)
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[1] == "00000000":
                    return parts[0]
    except Exception:
        pass
    try:
        for iface in sorted(Path("/sys/class/net").iterdir()):
            if iface.name == "lo":
                continue
            if (iface / "operstate").read_text().strip() == "up":
                return iface.name
    except Exception:
        pass
    return None


class NetworkEnforcer:
    """
    Parameters
    ----------
    config : full config dict (reads enforcer.network.{enabled,rate},
             collector.network_interface)
    """

    def __init__(self, config: dict[str, Any], helper: Path | None = None) -> None:
        ecfg = config.get("enforcer", config)
        ncfg = ecfg.get("network") if isinstance(ecfg.get("network"), dict) else {}
        ccfg = config.get("collector", {})
        self._enabled: bool = bool(ncfg.get("enabled", False))
        self._rate: str = str(ncfg.get("rate") or ecfg.get("network_throttle_rate", _DEFAULT_RATE))
        self._iface_cfg: str = ccfg.get("network_interface", "auto")
        self._iface: str | None = None
        self._helper = helper or HELPER_INSTALLED
        self._ready = False
        self._reason = "disabled in config (enforcer.network.enabled: false)"
        self._throttled: dict[str, set[str]] = {}   # app key → cgroup paths marked

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def setup(self, iface: str | None = None) -> bool:
        if not self._enabled:
            return False
        if not self._helper.exists():
            self._reason = f"helper not installed ({self._helper}); run ./install.sh --with-network"
            logger.warning("Network throttling unavailable: %s", self._reason)
            return False
        self._iface = iface or self._iface_cfg
        if self._iface == "auto":
            self._iface = _detect_default_iface()
        if not self._iface:
            self._reason = "no active network interface"
            return False
        ok, err = self._helper_run("setup", self._iface, self._rate)
        self._ready = ok
        self._reason = "ready" if ok else f"helper setup failed: {err}"
        if ok:
            logger.info("Network shaping ready on %s (per-app rate=%s)", self._iface, self._rate)
        else:
            logger.warning("Network throttling unavailable: %s", self._reason)
        return ok

    def teardown(self) -> None:
        if not self._iface or not self._enabled:
            return
        for key in list(self._throttled):
            self.release_app(key)
        self._helper_run("teardown", self._iface)
        self._ready = False

    # ── Per-app ───────────────────────────────────────────────────────────────

    def throttle_app(self, key: str, cgroups: list[str]) -> str | None:
        if not self._ready or not cgroups:
            return None
        done: set[str] = set()
        for cg in cgroups:
            ok, _ = self._helper_run("add", self._iface or "", cg)
            if ok:
                done.add(cg)
        if not done:
            return None
        self._throttled.setdefault(key, set()).update(done)
        return f"net: mark {len(done)} cgroup(s) → {self._rate} on {self._iface}"

    def release_app(self, key: str, cgroups: list[str] | None = None) -> bool:
        cgs = set(cgroups or []) | self._throttled.pop(key, set())
        ok_all = True
        for cg in cgs:
            ok, _ = self._helper_run("del", self._iface or "", cg)
            ok_all &= ok
        return ok_all

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _helper_run(self, *args: str) -> tuple[bool, str]:
        cmd = [str(self._helper), *args]
        if os.geteuid() != 0:
            if not shutil.which("sudo"):
                return False, "sudo not available"
            cmd = ["sudo", "-n", *cmd]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, str(exc)
        if r.returncode != 0:
            err = (r.stderr or r.stdout).strip()
            logger.debug("net helper %s failed: %s", " ".join(args), err)
            return False, err
        return True, ""

    @property
    def is_ready(self) -> bool:
        return self._ready

    def status(self) -> dict:
        return {
            "enabled":   self._enabled,
            "ready":     self._ready,
            "reason":    self._reason,
            "interface": self._iface,
            "rate":      self._rate,
            "throttled_apps": sorted(self._throttled),
        }
