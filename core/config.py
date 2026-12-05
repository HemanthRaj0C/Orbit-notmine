"""
core/config.py
──────────────
Load and validate config.yaml.

* Deep-merges the user's file over DEFAULTS, so a missing key never turns into
  an empty whitelist or a crash.
* Validates types/ranges and returns a list of human-readable problems instead
  of silently swallowing them (the daemon logs every problem once).
* `ConfigWatcher` reloads only when the file's mtime changes, and keeps the
  last good config when the new file is invalid YAML.

config.yaml is treated as READ-ONLY by Orbit. Runtime toggles (shadow mode,
pause) live in core/state.py so the user's comments are never rewritten.
"""

from __future__ import annotations

import copy
import logging
from pathlib import Path
from typing import Any

import yaml

from core.paths import CONFIG_PATH

logger = logging.getLogger(__name__)

# Desktop-critical processes. Matching is case-insensitive; entries ending in
# "*" are prefix matches (e.g. "systemd*" protects systemd-journald, …).
DEFAULT_WHITELIST = [
    # init / system
    "systemd*", "dbus*", "sshd", "polkitd", "udisksd", "upowerd", "NetworkManager",
    "wpa_supplicant", "iwd", "bluetoothd", "chronyd", "systemd-timesyncd",
    # audio / video plumbing
    "pipewire*", "wireplumber", "pulseaudio", "jackd",
    # display servers & compositors
    "Xorg", "Xwayland", "gnome-shell", "mutter*", "kwin*", "plasmashell", "Hyprland",
    "sway", "niri", "river", "wayfire", "labwc", "weston", "cosmic-comp", "xfwm4",
    "xfce4-panel", "openbox", "i3", "bspwm", "awesome", "qtile", "dwm",
    # session helpers, bars, notifications, portals, lockers, idle daemons
    "xdg-desktop-portal*", "xdg-document-portal", "xdg-permission-store",
    "gnome-session*", "ksmserver", "kded*", "lxsession", "waybar", "polybar", "eww",
    "ags", "quickshell", "swaync", "mako", "dunst", "fnott", "hypridle", "hyprlock",
    "hyprpaper", "swaybg", "swayidle", "swaylock", "xss-lock", "gsd-*", "at-spi*",
    "ibus*", "fcitx*", "gvfsd*", "gnome-keyring-daemon", "kwalletd*", "ssh-agent",
    "gpg-agent", "sddm*", "gdm*", "lightdm*", "greetd", "uwsm*",
    # input methods / accessibility / power
    "tlp", "power-profiles-daemon", "thermald", "auto-cpufreq",
]

DEFAULTS: dict[str, Any] = {
    "storage": {
        "db_path": "data/runtime/sandbox.db",
        "flush_interval_seconds": 30,
        "flush_batch_size": 100,
        "raw_retention_hours": 48,
        "hourly_retention_days": 30,
        "action_log_retention_days": 90,
    },
    "collector": {
        "poll_interval_idle": 45,
        "poll_interval_active": 7,
        "battery_path": "auto",
        "network_interface": "auto",
        "watch_dirs": ["~/.config"],
        "foreground_provider": "auto",   # auto | hyprland | sway | niri | kde | gnome | x11 | none
        "idle_provider": "auto",         # auto | mutter | screensaver | xprintidle | interrupts | none
    },
    "policy": {
        "whitelist": list(DEFAULT_WHITELIST),
        "extra_whitelist": [],
        "confidence_threshold": 0.90,
        "fresh_start_confidence_threshold": 0.97,
        "min_observations_for_personalization": 20,
        "active_hours": [9, 18],          # [start, end) in local hours
        "require_foreground_detection": True,
        "protect_audio": True,
        "protect_fullscreen": True,
        "throttle_votes": 3,              # consecutive throttle decisions before acting
        "release_votes": 2,               # consecutive allow decisions before releasing
        "resume_grace_seconds": 120,      # no new throttles right after suspend/resume
    },
    "shadow_mode": True,
    "notifications": True,
    "enforcer": {
        "cgroup_root": "auto",
        "cpu_throttle_weight": 20,        # systemd CPUWeight / cgroup cpu.weight (default 100)
        "io_throttle_weight": 20,         # systemd IOWeight (default 100)
        "network": {
            "enabled": False,             # opt-in; needs the root helper from install.sh --with-network
            "rate": "500kbit",
        },
        "network_throttle_rate": "500kbit",  # legacy key, used if network.rate missing
    },
    "logging": {
        "level": "INFO",
        "log_file": "data/runtime/orbit.log",
        "max_bytes": 2_000_000,
        "backup_count": 3,
    },
}

_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return base updated recursively with override (neither is mutated)."""
    out = copy.deepcopy(base)
    for key, val in (override or {}).items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], val)
        else:
            out[key] = copy.deepcopy(val)
    return out


def _num(cfg: dict, section: str, key: str, lo: float, hi: float, cast, problems: list[str]) -> None:
    sec = cfg.get(section, {})
    try:
        v = cast(sec.get(key))
        if not (lo <= v <= hi):
            raise ValueError
        sec[key] = v
    except (TypeError, ValueError):
        problems.append(f"{section}.{key}={sec.get(key)!r} invalid (expected {lo}..{hi}); "
                        f"using default {DEFAULTS[section][key]!r}")
        sec[key] = DEFAULTS[section][key]


def validate(cfg: dict[str, Any]) -> list[str]:
    """Coerce/repair cfg in place. Returns a list of problems found."""
    problems: list[str] = []
    for section in ("storage", "collector", "policy", "enforcer", "logging"):
        if not isinstance(cfg.get(section), dict):
            problems.append(f"'{section}' must be a mapping; using defaults")
            cfg[section] = copy.deepcopy(DEFAULTS[section])

    _num(cfg, "policy", "confidence_threshold", 0.0, 1.0, float, problems)
    _num(cfg, "policy", "fresh_start_confidence_threshold", 0.0, 1.0, float, problems)
    _num(cfg, "policy", "min_observations_for_personalization", 0, 10**6, int, problems)
    _num(cfg, "policy", "throttle_votes", 1, 100, int, problems)
    _num(cfg, "policy", "release_votes", 1, 100, int, problems)
    _num(cfg, "policy", "resume_grace_seconds", 0, 3600, int, problems)
    _num(cfg, "collector", "poll_interval_active", 1, 3600, int, problems)
    _num(cfg, "collector", "poll_interval_idle", 1, 3600, int, problems)
    _num(cfg, "enforcer", "cpu_throttle_weight", 1, 10000, int, problems)
    _num(cfg, "enforcer", "io_throttle_weight", 1, 10000, int, problems)
    _num(cfg, "storage", "raw_retention_hours", 1, 24 * 365, int, problems)

    # The built-in desktop whitelist ALWAYS applies; config entries are added to
    # it, so a short user list (or a deleted key) can never unprotect the desktop.
    wl = cfg["policy"].get("whitelist")
    if wl is not None and not isinstance(wl, list):
        problems.append("policy.whitelist must be a list; ignoring it")
        wl = []
    merged = list(DEFAULT_WHITELIST)
    for name in wl or []:
        if str(name).lower() not in {m.lower() for m in merged}:
            merged.append(str(name))
    cfg["policy"]["whitelist"] = merged
    extra = cfg["policy"].get("extra_whitelist") or []
    if not isinstance(extra, list):
        problems.append("policy.extra_whitelist must be a list; ignoring it")
        extra = []
    cfg["policy"]["extra_whitelist"] = [str(x) for x in extra]

    ah = cfg["policy"].get("active_hours")
    if not (isinstance(ah, list) and len(ah) == 2 and all(isinstance(h, int) and 0 <= h <= 24 for h in ah)):
        problems.append(f"policy.active_hours={ah!r} invalid; expected [start, end) hours")
        cfg["policy"]["active_hours"] = list(DEFAULTS["policy"]["active_hours"])

    if not isinstance(cfg.get("shadow_mode"), bool):
        problems.append(f"shadow_mode={cfg.get('shadow_mode')!r} must be true/false; using true")
        cfg["shadow_mode"] = True

    net = cfg["enforcer"].get("network")
    if not isinstance(net, dict):
        net = {"enabled": False}
    net.setdefault("enabled", False)
    net.setdefault("rate", cfg["enforcer"].get("network_throttle_rate", "500kbit"))
    cfg["enforcer"]["network"] = net

    lvl = str(cfg["logging"].get("level", "INFO")).upper()
    if lvl not in _LOG_LEVELS:
        problems.append(f"logging.level={lvl!r} invalid; using INFO")
        lvl = "INFO"
    cfg["logging"]["level"] = lvl
    return problems


def load_config(path: Path | str = CONFIG_PATH) -> tuple[dict[str, Any], list[str]]:
    """Load, merge and validate. Never raises; returns (config, problems)."""
    path = Path(path)
    problems: list[str] = []
    user: dict[str, Any] = {}
    if path.exists():
        try:
            user = yaml.safe_load(path.read_text()) or {}
            if not isinstance(user, dict):
                problems.append(f"{path} is not a YAML mapping; using defaults")
                user = {}
        except yaml.YAMLError as exc:
            problems.append(f"{path}: YAML error: {exc}")
            user = {}
    else:
        problems.append(f"{path} not found; using defaults")
    cfg = deep_merge(DEFAULTS, user)
    problems += validate(cfg)
    return cfg, problems


class ConfigWatcher:
    """Reload config.yaml when its mtime changes; keep the last good config on YAML errors."""

    def __init__(self, path: Path | str = CONFIG_PATH) -> None:
        self.path = Path(path)
        self._mtime: float | None = None
        self.config, problems = load_config(self.path)
        self._mtime = self._stat()
        for p in problems:
            logger.warning("config: %s", p)

    def _stat(self) -> float | None:
        try:
            return self.path.stat().st_mtime
        except OSError:
            return None

    def poll(self) -> bool:
        """Return True if the config was reloaded."""
        m = self._stat()
        if m == self._mtime:
            return False
        self._mtime = m
        try:
            text = self.path.read_text() if m is not None else ""
            yaml.safe_load(text)
        except (OSError, yaml.YAMLError) as exc:
            logger.error("config: %s is invalid, keeping previous config: %s", self.path, exc)
            return False
        self.config, problems = load_config(self.path)
        for p in problems:
            logger.warning("config: %s", p)
        logger.info("config reloaded from %s", self.path)
        return True
