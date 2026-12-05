"""
tests/test_g0_acceptance.py
───────────────────────────
Independent acceptance / edge-case tests for Group 0 (test foundation).

* tray_view must reproduce the inline logic that `_update_menu` had before the
  extraction (the oracle below is a verbatim copy of main@eb1032e's code).
* bootstrap.sh: the ORBIT_OS_RELEASE override must not change the default path;
  odd os-release files (ID_LIKE only, quoted values, empty) are handled.
* benchmark._linreg_slope edge cases; policy/enforcer pins that the mutation
  run showed were unguarded.
"""

from __future__ import annotations

import itertools
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from cli.tray import (
    _ICON_ACTIVE, _ICON_IDLE, _ICON_SHADOW, _ICON_THROTTLE, tray_view,
)

ROOT = Path(__file__).resolve().parent.parent
BOOTSTRAP = ROOT / "scripts" / "bootstrap.sh"
BASH = shutil.which("bash")


# ── tray_view ≡ pre-extraction inline code ────────────────────────────────────

def _oracle_main(st: dict, mode: str):
    """Verbatim body of OrbitTrayApp._update_menu on main (eb1032e), labels captured."""
    thr = st.get("throttled_apps", []) if st["running"] else []

    if not st["running"]:
        icon, headline = _ICON_IDLE, "Orbit · Not running"
    elif mode == "paused":
        icon, headline = _ICON_IDLE, "Orbit · Paused"
    elif mode == "shadow":
        icon, headline = _ICON_SHADOW, "Orbit · Observing (shadow mode)"
    elif thr:
        icon, headline = _ICON_THROTTLE, "Orbit · Saving battery"
    else:
        icon, headline = _ICON_ACTIVE, "Orbit · Active"

    bat = st.get("battery_pct")
    if bat is None:
        bat_str = "No battery detected"
    else:
        bat_str = f"Battery {bat:.0f}%  ·  " + ("plugged in" if st.get("on_ac") else "discharging")

    if thr:
        more = f" +{len(thr) - 3}" if len(thr) > 3 else ""
        apps = f"Slowed: {', '.join(thr[:3])}{more}"
    else:
        n = st["active_procs"]
        apps = f"Monitoring {n} app{'s' if n != 1 else ''}  ·  none slowed"
    tooltip = f"{headline}\n{bat_str}"
    return icon, headline, bat_str, apps, tooltip


_MISSING = object()


def _state_grid():
    for running, mode, thr, bat, ac, procs in itertools.product(
        [True, False, 1, 0],
        ["live", "shadow", "paused", "unknown-mode", ""],
        [[], ["zen"], ["a", "b", "c"], list("abcdefg"), None, _MISSING],
        [None, 0, 0.4, 49.5, 100.0, _MISSING],
        [0, 1, None, _MISSING],
        [0, 1, 2, None, _MISSING],
    ):
        st = {"running": running, "throttled_apps": thr, "battery_pct": bat,
              "on_ac": ac, "active_procs": procs}
        yield {k: v for k, v in st.items() if v is not _MISSING}, mode


def test_tray_view_matches_pre_extraction_code_for_every_state():
    """tray_view == main's inline _update_menu logic (incl. exceptions) over a state grid"""
    checked = 0
    for st, mode in _state_grid():
        try:
            want = _oracle_main(dict(st), mode)
        except Exception as exc:          # same exception type must surface
            with pytest.raises(type(exc)):
                tray_view(dict(st), mode)
            continue
        v = tray_view(dict(st), mode)
        assert (v.icon, v.headline, v.battery_line, v.apps_line, v.tooltip) == want, (st, mode)
        checked += 1
    assert checked > 1000


def test_tray_view_unknown_mode_behaves_like_live():
    """an unrecognised mode string falls through to the live mapping (active / saving)"""
    st = {"running": True, "active_procs": 3, "throttled_apps": []}
    assert tray_view(st, "bogus").icon == _ICON_ACTIVE
    st["throttled_apps"] = ["x"]
    assert tray_view(st, "bogus").icon == _ICON_THROTTLE


def test_tray_view_none_throttled_list_and_none_counts_do_not_crash():
    """throttled_apps=None / on_ac=None / active_procs=None are tolerated"""
    v = tray_view({"running": True, "throttled_apps": None, "battery_pct": 10,
                   "on_ac": None, "active_procs": None}, "live")
    assert v.icon == _ICON_ACTIVE
    assert v.battery_line == "Battery 10%  ·  discharging"
    assert v.apps_line == "Monitoring None apps  ·  none slowed"


def test_tray_view_does_not_mutate_status():
    """tray_view is pure: the status dict is left untouched"""
    st = {"running": True, "throttled_apps": list("abcde"), "battery_pct": 5.0,
          "on_ac": 1, "active_procs": 9}
    snap = {k: (list(v) if isinstance(v, list) else v) for k, v in st.items()}
    tray_view(st, "live")
    assert st == snap


# ── bootstrap.sh ──────────────────────────────────────────────────────────────

needs_bash = pytest.mark.skipif(BASH is None, reason="bash not available")


def _detect(tmp_path: Path, env_extra: dict[str, str], path: str | None = None) -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path), **env_extra}
    script = f'source "{BOOTSTRAP}"\n'
    if path is not None:
        script += f'PATH="{path}"\n'
    script += ('bs_detect_distro\n'
               'printf "ID=%s\\nLIKE=%s\\nNAME=%s\\nFAMILY=%s\\n" '
               '"$BS_ID" "$BS_LIKE" "$BS_NAME" "$BS_FAMILY"\n')
    r = subprocess.run([BASH, "--noprofile", "--norc", "-c", script], env=env,
                       capture_output=True, text=True, timeout=20)
    assert r.returncode == 0, r.stderr
    return dict(line.partition("=")[::2] for line in r.stdout.splitlines())


def _osr(tmp_path: Path, text: str) -> dict[str, str]:
    f = tmp_path / "os-release"
    f.write_text(text)
    empty = tmp_path / "empty-bin"
    empty.mkdir(exist_ok=True)
    return _detect(tmp_path, {"ORBIT_OS_RELEASE": str(f)}, path=str(empty))


@needs_bash
def test_bootstrap_default_equals_explicit_etc_os_release(tmp_path):
    """no override, an empty override, and ORBIT_OS_RELEASE=/etc/os-release all agree"""
    if not Path("/etc/os-release").is_file():
        pytest.skip("no /etc/os-release")
    default = _detect(tmp_path, {})
    assert _detect(tmp_path, {"ORBIT_OS_RELEASE": "/etc/os-release"}) == default
    assert _detect(tmp_path, {"ORBIT_OS_RELEASE": ""}) == default


@needs_bash
def test_bootstrap_id_like_only(tmp_path):
    """ID_LIKE without ID → ID 'unknown', family from ID_LIKE"""
    out = _osr(tmp_path, 'ID_LIKE="rhel fedora"\nPRETTY_NAME="Some EL"\n')
    assert (out["ID"], out["FAMILY"], out["NAME"]) == ("unknown", "fedora", "Some EL")


@needs_bash
def test_bootstrap_single_quoted_values(tmp_path):
    """single-quoted values are unquoted like the shell does"""
    out = _osr(tmp_path, "ID='arch'\nPRETTY_NAME='Arch Linux'\n")
    assert (out["ID"], out["FAMILY"], out["NAME"]) == ("arch", "arch", "Arch Linux")


@needs_bash
def test_bootstrap_first_matching_like_wins(tmp_path):
    """an unknown ID with ID_LIKE 'ubuntu debian' maps to debian"""
    assert _osr(tmp_path, 'ID=pop\nID_LIKE="ubuntu debian"\n')["FAMILY"] == "debian"
    assert _osr(tmp_path, 'ID=mystery\nID_LIKE="suse opensuse"\n')["FAMILY"] == "suse"


@needs_bash
def test_bootstrap_empty_os_release_id_and_family(tmp_path):
    """an empty os-release → ID 'unknown', no family (no package manager on PATH)"""
    out = _osr(tmp_path, "")
    assert (out["ID"], out["FAMILY"]) == ("unknown", "")


@needs_bash
@pytest.mark.xfail(strict=True, reason="BUG (pre-existing, cosmetic): BS_NAME uses ${PRETTY_NAME:-$ID} with the "
                                       "raw ID, so an os-release without ID/PRETTY_NAME gives an empty name "
                                       "instead of the 'Linux' default (bootstrap.sh bs_detect_distro)")
def test_bootstrap_empty_os_release_keeps_linux_name(tmp_path):
    """an os-release without ID/PRETTY_NAME keeps the 'Linux' display name"""
    assert _osr(tmp_path, "")["NAME"] == "Linux"


# ── benchmark._linreg_slope ───────────────────────────────────────────────────

from evaluation.benchmark import _linreg_slope  # noqa: E402


def test_linreg_slope_order_independent():
    """OLS slope does not depend on sample order (unsorted xs)"""
    xs = [0.0, 10.0, 20.0, 30.0, 40.0]
    ys = [100.0, 98.0, 96.5, 94.0, 92.0]
    pairs = list(zip(xs, ys))
    shuffled = [pairs[i] for i in (3, 0, 4, 2, 1)]
    a = _linreg_slope(xs, ys)
    b = _linreg_slope([p[0] for p in shuffled], [p[1] for p in shuffled])
    assert a == pytest.approx(b)
    assert a == pytest.approx(-0.2)


def test_linreg_slope_identical_xs_is_zero_not_crash():
    """all xs equal (den == 0) → 0.0, no ZeroDivisionError"""
    assert _linreg_slope([5.0, 5.0, 5.0], [1.0, 2.0, 3.0]) == 0.0


def test_linreg_slope_empty_and_single():
    """fewer than two points → 0.0"""
    assert _linreg_slope([], []) == 0.0
    assert _linreg_slope([1.0], [2.0]) == 0.0


# ── Pins for gaps the G0 mutation run found ───────────────────────────────────

def test_policy_whitelist_glob_is_case_insensitive_for_mixed_case_app():
    """a mixed-case app name still matches a lower-case whitelist glob"""
    from policy.engine import PolicyEngine
    eng = PolicyEngine.__new__(PolicyEngine)
    eng.set_whitelist(["systemd*", "Pipewire"])
    assert eng.is_whitelisted("Systemd-Journald")
    assert eng.is_whitelisted("SYSTEMD-logind")
    assert eng.is_whitelisted("pipewire")
    assert not eng.is_whitelisted("dropbox")


def test_enforcer_facade_default_weights_are_20():
    """Enforcer without explicit weights throttles to CPUWeight=20 / IOWeight=20"""
    from enforcer import Enforcer
    enf = Enforcer({"enforcer": {"cgroup_root": "/nonexistent"}})
    assert (enf._cpu_weight, enf._io_weight) == (20, 20)
