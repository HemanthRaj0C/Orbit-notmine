"""
tests/test_config_validation.py
───────────────────────────────
Config validation (task 1.2): declarative schema, readable errors with key
paths, unknown-key warnings with hints, strict startup, reload keeps the
previous config and reports it in the heartbeat / tray.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from core.config import (DEFAULTS, ConfigError, ConfigWatcher, Problem, errors, load_config)

ROOT = Path(__file__).resolve().parent.parent


def _load(tmp_path, text: str):
    p = tmp_path / "c.yaml"
    p.write_text(text)
    return load_config(p)


def _errs(problems) -> list[str]:
    return [str(p) for p in errors(problems)]


# ── Each rule ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, expected", [
    ("enforcer:\n  cpu_throttle_weight: 0\n",
     "enforcer.cpu_throttle_weight: 0 is out of range 1..10000"),
    ("enforcer:\n  cpu_throttle_weight: 10001\n",
     "enforcer.cpu_throttle_weight: 10001 is out of range 1..10000"),
    ("enforcer:\n  io_throttle_weight: fifty\n",
     "enforcer.io_throttle_weight: expected an integer, got string 'fifty'"),
    ("policy:\n  throttle_votes: true\n",
     "policy.throttle_votes: expected an integer, got boolean True"),
    ("policy:\n  throttle_votes: 2.5\n",
     "policy.throttle_votes: expected an integer, got number 2.5"),
    ("policy:\n  confidence_threshold: 1.5\n",
     "policy.confidence_threshold: 1.5 is out of range 0..1"),
    ("policy:\n  protect_audio: yes please\n",
     "policy.protect_audio: expected true or false, got string 'yes please'"),
    ("collector:\n  foreground_provider: wayland\n",
     "collector.foreground_provider: 'wayland' is not one of: auto, hyprland, sway, niri, kde, gnome, x11, none"),
    ("logging:\n  level: LOUD\n",
     "logging.level: 'LOUD' is not one of: DEBUG, INFO, WARNING, ERROR, CRITICAL"),
    ("policy:\n  active_hours: [9]\n",
     "policy.active_hours: expected [start, end] hours, got [9]"),
    ("policy:\n  active_hours: [9, 25]\n",
     "policy.active_hours: hours must be integers 0..24, got [9, 25]"),
    ("policy:\n  whitelist: zen\n",
     "policy.whitelist: expected a list, got string 'zen'"),
    ("enforcer:\n  network:\n    rate: fast\n",
     "enforcer.network.rate: 'fast' is not valid (a tc rate like 500kbit or 2mbit)"),
    ("policy: 5\n",
     "policy: expected a section (mapping), got integer 5"),
    ("shadow_mode: maybe\n",
     "shadow_mode: expected true or false, got string 'maybe'"),
    ("storage:\n  db_path: null\n",
     "storage.db_path: expected a string, got null None"),
    ("policy:\n  regret_window_minutes: 0\n",
     "policy.regret_window_minutes: 0 is out of range 1..1440"),
])
def test_each_rule_reports_the_key_path_and_falls_back_to_the_default(tmp_path, text, expected):
    cfg, problems = _load(tmp_path, text)
    assert _errs(problems) == [expected]
    # lenient readers (tray/CLI) still get a usable value: the default
    key = expected.split(":")[0].split(".")
    node, default = cfg, DEFAULTS
    for k in key:
        node, default = node[k], default[k]
    if key[-1] == "whitelist":
        assert "Hyprland" in node
    elif key != ["policy"]:
        assert node == default


def test_valid_values_are_accepted_and_normalized(tmp_path):
    cfg, problems = _load(tmp_path, """
logging:
  level: debug
collector:
  foreground_provider: Hyprland
  battery_path: null
policy:
  confidence_threshold: 1
  whitelist:
  extra_whitelist: [steam, 123]
  regret_window_minutes: 10
enforcer:
  cgroup_root: null
  network: {enabled: true, rate: 2mbit}
""")
    assert errors(problems) == [], [str(p) for p in problems]
    assert cfg["logging"]["level"] == "DEBUG"
    assert cfg["collector"]["foreground_provider"] == "hyprland"
    assert cfg["policy"]["confidence_threshold"] == 1.0
    assert cfg["policy"]["extra_whitelist"] == ["steam", "123"]
    assert "Hyprland" in cfg["policy"]["whitelist"]
    assert cfg["enforcer"]["network"] == {"enabled": True, "rate": "2mbit"}
    assert cfg["policy"]["regret_window_minutes"] == 10


def test_regret_window_defaults_to_5_minutes(tmp_path):
    cfg, problems = _load(tmp_path, "shadow_mode: true\n")
    assert problems == [] and cfg["policy"]["regret_window_minutes"] == 5


def test_legacy_network_throttle_rate_still_used_when_network_rate_missing(tmp_path):
    cfg, problems = _load(tmp_path, "enforcer:\n  network_throttle_rate: 1mbit\n  network:\n    enabled: true\n")
    assert errors(problems) == []
    assert cfg["enforcer"]["network"]["rate"] == "1mbit"


def test_unknown_keys_are_warnings_with_a_did_you_mean_hint(tmp_path):
    cfg, problems = _load(tmp_path, "policy:\n  confidence_treshold: 0.5\nnotifcations: false\nfoo: 1\n")
    assert errors(problems) == []
    warns = {p.path: p.message for p in problems if p.level == "warning"}
    assert "did you mean 'policy.confidence_threshold'" in warns["policy.confidence_treshold"]
    assert "did you mean 'notifications'" in warns["notifcations"]
    assert warns["foo"] == "unknown key, ignored"
    assert cfg["policy"]["confidence_threshold"] == 0.90       # typo did not apply


def test_yaml_syntax_error_is_an_error(tmp_path):
    _, problems = _load(tmp_path, "policy: [unclosed\n")
    assert len(errors(problems)) == 1 and "cannot be parsed" in str(errors(problems)[0])


def test_missing_file_is_only_a_warning(tmp_path):
    cfg, problems = load_config(tmp_path / "nope.yaml")
    assert errors(problems) == [] and problems[0].level == "warning"
    assert cfg["shadow_mode"] is True


def test_the_shipped_config_yaml_validates_cleanly():
    _, problems = load_config(ROOT / "config.yaml")
    assert problems == [], [str(p) for p in problems]


# ── Startup: strict ───────────────────────────────────────────────────────────

def test_strict_watcher_raises_a_readable_multiline_error(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("enforcer:\n  cpu_throttle_weight: 0\npolicy:\n  throttle_votes: three\n  typo_key: 1\n")
    with pytest.raises(ConfigError) as e:
        ConfigWatcher(p, strict=True)
    msg = str(e.value)
    assert msg.splitlines()[0] == f"Invalid configuration in {p}:"
    assert "  - enforcer.cpu_throttle_weight: 0 is out of range 1..10000" in msg.splitlines()
    assert "  - policy.throttle_votes: expected an integer, got string 'three'" in msg.splitlines()
    assert "typo_key" not in msg                                 # warnings don't block startup
    assert len(e.value.problems) == 2


def test_daemon_refuses_to_start_with_an_invalid_config(tmp_path):
    cfg = tmp_path / "bad.yaml"
    cfg.write_text("enforcer:\n  cpu_throttle_weight: 0\n")
    env = {**os.environ, "ORBIT_CONFIG": str(cfg), "ORBIT_RUNTIME_DIR": str(tmp_path / "rt")}
    r = subprocess.run([sys.executable, str(ROOT / "tools" / "orbit_daemon.py"), "--shadow", "--once",
                        "--db", str(tmp_path / "x.db")],
                       env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 2, r.stderr
    assert "enforcer.cpu_throttle_weight: 0 is out of range 1..10000" in r.stderr
    assert not (tmp_path / "x.db").exists()          # refused before touching anything


def test_cleanup_still_works_with_an_invalid_config(tmp_path):
    """--cleanup must undo restrictions even when config.yaml is broken."""
    cfg = tmp_path / "bad.yaml"
    cfg.write_text("enforcer:\n  cpu_throttle_weight: 0\nlogging:\n  log_file: " + str(tmp_path / "l.log") + "\n")
    env = {**os.environ, "ORBIT_CONFIG": str(cfg), "ORBIT_RUNTIME_DIR": str(tmp_path / "rt")}
    r = subprocess.run([sys.executable, str(ROOT / "tools" / "orbit_daemon.py"), "--cleanup",
                        "--db", str(tmp_path / "none.db")],
                       env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert "undid 0 restriction" in r.stdout


# ── Hot reload ────────────────────────────────────────────────────────────────

def _touch_later(p: Path, text: str) -> None:
    p.write_text(text)
    t = time.time() + 5 + len(text) % 7
    os.utime(p, (t, t))


def test_reload_with_an_invalid_file_keeps_the_previous_config(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("enforcer:\n  cpu_throttle_weight: 40\n")
    w = ConfigWatcher(p, strict=True)
    assert w.error is None and w.config["enforcer"]["cpu_throttle_weight"] == 40

    _touch_later(p, "enforcer:\n  cpu_throttle_weight: 0\n  io_throttle_weight: -1\n")
    assert w.poll() is False
    assert w.config["enforcer"]["cpu_throttle_weight"] == 40          # old config kept
    assert w.error.startswith("config error — using previous config: "
                              "enforcer.cpu_throttle_weight: 0 is out of range 1..10000")
    assert "(+1 more)" in w.error
    assert w.poll() is False                                           # same mtime: no re-log

    _touch_later(p, "enforcer:\n  cpu_throttle_weight: 60\n")
    assert w.poll() is True
    assert w.config["enforcer"]["cpu_throttle_weight"] == 60 and w.error is None


def test_reload_with_broken_yaml_keeps_the_previous_config(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("policy:\n  throttle_votes: 4\n")
    w = ConfigWatcher(p)
    _touch_later(p, "policy: [unclosed\n")
    assert w.poll() is False
    assert w.config["policy"]["throttle_votes"] == 4 and "using previous config" in w.error


def test_daemon_keeps_running_config_and_reports_error_in_heartbeat(tmp_path):
    from core.daemon import OrbitDaemon
    p = tmp_path / "c.yaml"
    p.write_text("shadow_mode: true\npolicy:\n  throttle_votes: 4\n")
    probe = MagicMock()
    probe.env = dict(os.environ)
    with patch.dict(os.environ, {"ORBIT_RUNTIME_DIR": str(tmp_path)}), \
            patch("core.daemon.read_state", return_value={}):
        d = OrbitDaemon(tmp_path / "o.db", cli_shadow=True, model=MagicMock(), probe=probe,
                        config_watcher=ConfigWatcher(p, strict=True))
        try:
            _touch_later(p, "policy:\n  throttle_votes: 0\n")
            d._apply_config()
            assert d.cfg["policy"]["throttle_votes"] == 4 and d.sm.throttle_votes == 4
            d._write_health(None)
            err = d.conn.execute("SELECT config_error FROM daemon_health").fetchone()[0]
            assert err.startswith("config error — using previous config: policy.throttle_votes")

            from cli.commands import cmd_status
            buf = io.StringIO()
            with redirect_stdout(buf):
                cmd_status(tmp_path / "o.db")
            assert "config error — using previous config" in buf.getvalue()

            _touch_later(p, "policy:\n  throttle_votes: 5\n")
            d._apply_config()
            d._write_health(None)
            assert d.sm.throttle_votes == 5
            assert d.conn.execute("SELECT config_error FROM daemon_health").fetchone()[0] is None
        finally:
            d.conn.close()


def test_tray_headline_and_tooltip_show_the_config_error():
    from cli.tray import CONFIG_ERROR_NOTE, tray_view
    st = {"running": True, "active_procs": 3, "throttled_apps": [], "battery_pct": 50.0,
          "on_ac": False, "config_error": "config error — using previous config: x: bad"}
    v = tray_view(st, "live")
    assert v.headline == f"Orbit · Active  ·  {CONFIG_ERROR_NOTE}"
    assert CONFIG_ERROR_NOTE in v.tooltip
    assert tray_view({**st, "config_error": None}, "live").headline == "Orbit · Active"
    stopped = tray_view({**st, "running": False}, "live")
    assert CONFIG_ERROR_NOTE not in stopped.headline


def test_problem_str_is_path_colon_message():
    assert str(Problem("a.b", "bad")) == "a.b: bad"
