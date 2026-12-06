"""
core/config.py
──────────────
Load and validate config.yaml.

* Deep-merges the user's file over DEFAULTS, so a missing key never turns into
  an empty whitelist or a crash.
* Validates every known key against a small declarative SCHEMA (types,
  ranges, allowed values; no extra dependency). Each problem names its key
  path, e.g. `enforcer.cpu_throttle_weight: 0 is out of range 1..10000`.
  Unknown keys are only warnings, with a "did you mean" hint.
* The daemon refuses to start on an invalid file (ConfigWatcher(strict=True)
  raises ConfigError, printed as a readable multi-line message).
* `ConfigWatcher` reloads only when the file's mtime changes; an invalid file
  on reload is logged and the previous config stays active.

config.yaml is treated as READ-ONLY by Orbit. Runtime toggles (shadow mode,
pause) live in core/state.py so the user's comments are never rewritten.
"""

from __future__ import annotations

import copy
import difflib
import logging
import re
from dataclasses import dataclass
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
    # Windows shell and session (process names without ".exe"; exact names only,
    # so nothing on Linux matches them)
    "explorer", "sihost", "ctfmon", "csrss", "winlogon", "wininit", "services", "lsass",
    "svchost", "fontdrvhost", "audiodg", "conhost", "RuntimeBroker", "taskhostw", "dllhost",
    "ShellExperienceHost", "StartMenuExperienceHost", "SearchHost", "SearchApp",
    "TextInputHost", "LockApp", "LogonUI", "ApplicationFrameHost", "SecurityHealthSystray",
    "Taskmgr", "OpenConsole", "WindowsTerminal",
]

DEFAULTS: dict[str, Any] = {
    "storage": {
        "db_path": "data/runtime/sandbox.db",
        "flush_interval_seconds": 30,
        "flush_batch_size": 100,
        "raw_retention_hours": 48,
        "hourly_retention_days": 30,
        "action_log_retention_days": 90,
        "focus_retention_days": 180,      # focus_events (foreground history); kept at least as long as raw events
        "context_retention_days": 30,     # context_samples (≤ 1 row per minute)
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
        "regret_window_minutes": 5,       # released for foreground within this long after being applied = "regret" (audit trail)
    },
    "learning": {
        "idle_gap_seconds": 120,          # no input for this long = user away: the focus stint ends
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
        "windows": {
            "enabled": False,             # EcoQoS + below-normal priority on Windows; off = observe only
        },
    },
    "logging": {
        "level": "INFO",
        "log_file": "data/runtime/orbit.log",
        "max_bytes": 2_000_000,
        "backup_count": 3,
    },
}

_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_FG_PROVIDERS = ("auto", "hyprland", "sway", "niri", "kde", "gnome", "x11", "none")
_IDLE_PROVIDERS = ("auto", "mutter", "screensaver", "xprintidle", "interrupts", "none")
_TC_RATE = re.compile(r"^[0-9]{1,7}(bit|kbit|mbit|gbit)$")     # same rule as scripts/orbit-net-helper


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return base updated recursively with override (neither is mutated)."""
    out = copy.deepcopy(base)
    for key, val in (override or {}).items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], val)
        else:
            out[key] = copy.deepcopy(val)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Declarative schema (no dependency): one rule per known key
# ─────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Problem:
    """One config problem. `level` is "error" (invalid) or "warning" (e.g. unknown key)."""
    path: str
    message: str
    level: str = "error"

    def __str__(self) -> str:
        return f"{self.path}: {self.message}"


class ConfigError(Exception):
    """config.yaml is invalid; `problems` lists every error (readable multi-line str())."""

    def __init__(self, path: Path | str, problems: list[Problem]) -> None:
        self.path = Path(path)
        self.problems = [p for p in problems if p.level == "error"]
        lines = [f"Invalid configuration in {self.path}:"]
        lines += [f"  - {p}" for p in self.problems]
        lines.append("Fix these keys (see the comments in config.yaml) and start Orbit again.")
        super().__init__("\n".join(lines))


def _type_name(v: Any) -> str:
    return "null" if v is None else {bool: "boolean", int: "integer", float: "number",
                                     str: "string", list: "list", dict: "mapping"}.get(type(v), type(v).__name__)


def _fmt_num(x: float) -> str:
    return f"{x:g}"


def _as_number(v: Any) -> Any:
    """Accept what main's lenient loader accepted: quoted numbers like '50' / '0.9'."""
    if isinstance(v, str):
        try:
            return float(v.strip()) if any(c in v for c in ".eE") else int(v.strip())
        except ValueError:
            return v
    return v


class Rule:
    nullable = False

    def check(self, v: Any) -> tuple[Any, str | None]:
        """Return (normalized value, error message or None)."""
        raise NotImplementedError


class Int(Rule):
    def __init__(self, lo: int, hi: int) -> None:
        self.lo, self.hi = lo, hi

    def check(self, v):
        v = _as_number(v)
        if isinstance(v, float) and v.is_integer():
            v = int(v)                      # 50.0 → 50 (main accepted it)
        if isinstance(v, bool) or not isinstance(v, int):
            return v, f"expected an integer, got {_type_name(v)} {v!r}"
        if not self.lo <= v <= self.hi:
            return v, f"{v} is out of range {self.lo}..{self.hi}"
        return v, None


class Float(Rule):
    def __init__(self, lo: float, hi: float) -> None:
        self.lo, self.hi = lo, hi

    def check(self, v):
        v = _as_number(v)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return v, f"expected a number, got {_type_name(v)} {v!r}"
        if not self.lo <= v <= self.hi:
            return v, f"{v} is out of range {_fmt_num(self.lo)}..{_fmt_num(self.hi)}"
        return float(v), None


class Bool(Rule):
    def check(self, v):
        if not isinstance(v, bool):
            return v, f"expected true or false, got {_type_name(v)} {v!r}"
        return v, None


class Str(Rule):
    def __init__(self, nullable: bool = False, pattern: re.Pattern | None = None,
                 hint: str = "") -> None:
        self.nullable, self.pattern, self.hint = nullable, pattern, hint

    def check(self, v):
        if not isinstance(v, str):
            return v, f"expected a string, got {_type_name(v)} {v!r}"
        if self.pattern is not None and not self.pattern.match(v):
            return v, f"{v!r} is not valid ({self.hint})"
        return v, None


class Enum(Rule):
    def __init__(self, choices: tuple[str, ...], upper: bool = False) -> None:
        self.choices, self.upper = choices, upper
        self.aliases = {"WARN": "WARNING", "FATAL": "CRITICAL"} if upper else {}

    def check(self, v):
        if not isinstance(v, str):
            return v, f"expected one of {', '.join(self.choices)}; got {_type_name(v)} {v!r}"
        norm = v.upper() if self.upper else v.lower()
        norm = self.aliases.get(norm, norm)
        if norm not in self.choices:
            return v, f"{v!r} is not one of: {', '.join(self.choices)}"
        return norm, None


class StrList(Rule):
    nullable = True        # `whitelist:` with nothing under it = empty list

    def check(self, v):
        if not isinstance(v, list):
            return v, f"expected a list, got {_type_name(v)} {v!r}"
        bad = [x for x in v if not isinstance(x, (str, int, float)) or isinstance(x, bool)]
        if bad:
            return v, f"list entries must be names, got {bad[0]!r}"
        return [str(x) for x in v], None


class Hours(Rule):
    def check(self, v):
        if not (isinstance(v, list) and len(v) == 2):
            return v, f"expected [start, end] hours, got {v!r}"
        for h in v:
            if isinstance(h, bool) or not isinstance(h, int) or not 0 <= h <= 24:
                return v, f"hours must be integers 0..24, got {v!r}"
        return list(v), None


SCHEMA: dict[str, Any] = {
    "storage": {
        "db_path": Str(),
        "flush_interval_seconds": Int(1, 3600),
        "flush_batch_size": Int(1, 1_000_000),
        "raw_retention_hours": Int(1, 24 * 365),
        "hourly_retention_days": Int(1, 3650),
        "action_log_retention_days": Int(1, 3650),
        "focus_retention_days": Int(1, 3650),
        "context_retention_days": Int(1, 3650),
    },
    "collector": {
        "poll_interval_idle": Int(1, 3600),
        "poll_interval_active": Int(1, 3600),
        "battery_path": Str(nullable=True),
        "network_interface": Str(nullable=True),
        "watch_dirs": StrList(),
        "foreground_provider": Enum(_FG_PROVIDERS),
        "idle_provider": Enum(_IDLE_PROVIDERS),
    },
    "policy": {
        "whitelist": StrList(),
        "extra_whitelist": StrList(),
        "confidence_threshold": Float(0.0, 1.0),
        "fresh_start_confidence_threshold": Float(0.0, 1.0),
        "min_observations_for_personalization": Int(0, 10**6),
        "active_hours": Hours(),
        "require_foreground_detection": Bool(),
        "protect_audio": Bool(),
        "protect_fullscreen": Bool(),
        "throttle_votes": Int(1, 100),
        "release_votes": Int(1, 100),
        "resume_grace_seconds": Int(0, 3600),
        "regret_window_minutes": Int(1, 1440),
    },
    "learning": {
        "idle_gap_seconds": Int(10, 86400),
    },
    "shadow_mode": Bool(),
    "notifications": Bool(),
    "enforcer": {
        "cgroup_root": Str(nullable=True),
        "cpu_throttle_weight": Int(1, 10000),
        "io_throttle_weight": Int(1, 10000),
        "network": {
            "enabled": Bool(),
            "rate": Str(pattern=_TC_RATE, hint="a tc rate like 500kbit or 2mbit"),
        },
        "network_throttle_rate": Str(pattern=_TC_RATE, hint="a tc rate like 500kbit or 2mbit"),
        "windows": {
            "enabled": Bool(),
        },
    },
    "logging": {
        "level": Enum(_LOG_LEVELS, upper=True),
        "log_file": Str(),
        "max_bytes": Int(1024, 10**10),
        "backup_count": Int(0, 100),
    },
}


def _check(schema: dict[str, Any], cfg: dict[str, Any], defaults: dict[str, Any],
           prefix: str, problems: list[Problem]) -> None:
    """Validate cfg against schema in place; invalid values are replaced by defaults."""
    for key in list(cfg):
        if key not in schema:
            path = f"{prefix}{key}"
            close = difflib.get_close_matches(str(key), list(schema), n=1, cutoff=0.6)
            hint = f" (did you mean '{prefix}{close[0]}'?)" if close else ""
            problems.append(Problem(path, f"unknown key, ignored{hint}", "warning"))
    for key, rule in schema.items():
        path = f"{prefix}{key}"
        if isinstance(rule, dict):
            if cfg.get(key) is None:
                # `policy:` with every key commented out → YAML null → use defaults
                # (main accepted this; refusing to start over it would be hostile).
                problems.append(Problem(path, "empty section, using defaults", "warning"))
                cfg[key] = copy.deepcopy(defaults[key])
            elif not isinstance(cfg.get(key), dict):
                problems.append(Problem(path, f"expected a section (mapping), got "
                                              f"{_type_name(cfg.get(key))} {cfg.get(key)!r}"))
                cfg[key] = copy.deepcopy(defaults[key])
            _check(rule, cfg[key], defaults[key], f"{path}.", problems)
            continue
        val = cfg.get(key)
        if val is None and rule.nullable:
            continue
        norm, err = rule.check(val)
        if err:
            problems.append(Problem(path, err))
            cfg[key] = copy.deepcopy(defaults[key])
        else:
            cfg[key] = norm


def validate(cfg: dict[str, Any]) -> list[Problem]:
    """
    Check cfg (already merged over DEFAULTS) against SCHEMA and normalize it in
    place. Invalid values are reported as errors AND replaced by their default,
    so lenient readers (tray, CLI) always get a usable config; the daemon
    refuses to start on errors instead (ConfigWatcher(strict=True)).
    Unknown keys are warnings, with a "did you mean" hint.
    """
    problems: list[Problem] = []
    _check(SCHEMA, cfg, DEFAULTS, "", problems)

    pol = cfg["policy"]
    # The built-in desktop whitelist ALWAYS applies; config entries are added to
    # it, so a short user list (or a deleted key) can never unprotect the desktop.
    merged = list(DEFAULT_WHITELIST)
    known = {m.lower() for m in merged}
    for name in pol.get("whitelist") or []:
        if name.lower() not in known:
            merged.append(name)
            known.add(name.lower())
    pol["whitelist"] = merged
    pol["extra_whitelist"] = list(pol.get("extra_whitelist") or [])
    cfg["collector"]["watch_dirs"] = list(cfg["collector"].get("watch_dirs") or [])
    st = cfg["storage"]
    if st["focus_retention_days"] * 24 < st["raw_retention_hours"]:
        # Not an error: the aggregator keeps focus history at least as long as raw events.
        problems.append(Problem(
            "storage.focus_retention_days",
            f"{st['focus_retention_days']} days is shorter than storage.raw_retention_hours "
            f"({st['raw_retention_hours']} h); focus history is kept as long as raw events",
            "warning"))
    return problems


def errors(problems: list[Problem]) -> list[Problem]:
    return [p for p in problems if p.level == "error"]


def load_config(path: Path | str = CONFIG_PATH) -> tuple[dict[str, Any], list[Problem]]:
    """
    Load, merge over DEFAULTS and validate. Never raises; returns
    (config, problems). Invalid values come back replaced by defaults; use
    errors(problems) / ConfigWatcher(strict=True) to refuse them instead.
    """
    path = Path(path)
    problems: list[Problem] = []
    user: dict[str, Any] = {}
    if path.exists():
        try:
            user = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if not isinstance(user, dict):
                problems.append(Problem(str(path), "the file is not a YAML mapping of sections"))
                user = {}
        except (OSError, yaml.YAMLError) as exc:
            problems.append(Problem(str(path), f"cannot be parsed: {exc}"))
            user = {}
    else:
        problems.append(Problem(str(path), "not found; using built-in defaults", "warning"))
    cfg = deep_merge(DEFAULTS, user)
    # Legacy: enforcer.network_throttle_rate is used when network.rate is not set.
    enet = (user.get("enforcer") or {}).get("network") if isinstance(user.get("enforcer"), dict) else None
    if isinstance(enet, dict) and "rate" not in enet and isinstance(cfg.get("enforcer"), dict):
        legacy = cfg["enforcer"].get("network_throttle_rate")
        if legacy is not None and isinstance(cfg["enforcer"].get("network"), dict):
            cfg["enforcer"]["network"]["rate"] = legacy
    problems += validate(cfg)
    return cfg, problems


class ConfigWatcher:
    """
    Reload config.yaml when its mtime changes.

    * strict=True (the daemon at startup): an invalid file raises ConfigError.
    * On reload, an invalid file (YAML error or any validation error) is
      logged, the PREVIOUS config stays active and `error` describes the
      problem (the daemon puts it in its heartbeat for `orbit status` / tray).
    """

    STALE_MSG = "config error — using previous config"

    def __init__(self, path: Path | str = CONFIG_PATH, strict: bool = False) -> None:
        self.path = Path(path)
        self.error: str | None = None
        self.config, problems = load_config(self.path)
        self._mtime = self._stat()
        if strict and errors(problems):
            raise ConfigError(self.path, problems)
        for p in problems:
            (logger.error if p.level == "error" else logger.warning)("config: %s", p)

    def _stat(self) -> float | None:
        try:
            return self.path.stat().st_mtime
        except OSError:
            return None

    def poll(self) -> bool:
        """Return True if a new (valid) config was loaded."""
        m = self._stat()
        if m == self._mtime:
            return False
        self._mtime = m
        cfg, problems = load_config(self.path)
        bad = errors(problems)
        if bad:
            for p in bad:
                logger.error("config: %s", p)
            logger.error("config: %s is invalid (%d problem(s)) — keeping the previous config.",
                         self.path, len(bad))
            more = f" (+{len(bad) - 1} more)" if len(bad) > 1 else ""
            self.error = f"{self.STALE_MSG}: {bad[0]}{more}"
            return False
        for p in problems:
            logger.warning("config: %s", p)
        self.config = cfg
        self.error = None
        logger.info("config reloaded from %s", self.path)
        return True
