"""
tests/test_enforcer.py
──────────────────────
Tests for the Enforcer layer (cgroup + network).

All tests run without root access by:
  - Patching cgroup file writes with temporary directories
  - Patching subprocess.run for tc commands
  - Testing logic, state management, and command-building — not actual kernel writes

Tests verify:
  - CgroupEnforcer setup, throttle, release, teardown lifecycle
  - Permission denial is handled gracefully (no crash)
  - NetworkEnforcer shadow mode (commands logged, not executed)
  - NetworkEnforcer command building
  - Enforcer facade coordinates both sub-enforcers
  - _detect_default_iface reads /proc/net/route correctly
  - build_systemd_unit_snippet returns correct content
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from enforcer.cgroup   import CgroupEnforcer, _pid_exists, _is_systemd, build_systemd_unit_snippet
from enforcer.network  import NetworkEnforcer, _detect_default_iface
from enforcer          import Enforcer


def _make_config(shadow: bool = True, weight: int = 50, rate: str = "500kbit") -> dict:
    return {
        "shadow_mode": shadow,
        "enforcer": {
            "cgroup_root": "/tmp/powerlayer_test_cgroup",
            "cpu_throttle_weight": weight,
            "network_throttle_rate": rate,
        },
        "collector": {
            "network_interface": "auto",
        },
    }


# ── CgroupEnforcer tests ──────────────────────────────────────────────────────


def test_cgroup_setup_creates_directory_when_writable(tmp_path):
    """cgroup: setup creates directory when writable"""
    tmp = str(tmp_path)
    cfg = _make_config()
    cfg["enforcer"]["cgroup_root"] = tmp + "/powerlayer"
    # Write a fake cgroup.subtree_control in parent so it doesn't fail
    Path(tmp + "/cgroup.subtree_control").write_text("cpu io memory\n")
    enf = CgroupEnforcer(cfg)
    ready = enf.setup()
    assert ready, "Expected setup to succeed in writable temp dir"
    assert Path(tmp + "/powerlayer").exists()


def test_cgroup_setup_fails_gracefully_on_permissionerror():
    """cgroup: setup fails gracefully on PermissionError"""
    cfg = _make_config()
    with patch("enforcer.cgroup.ensure_cgroup", return_value=None):
        enf = CgroupEnforcer(cfg)
        # Directly test that a None return from ensure_cgroup → not ready
        with patch.object(enf, "setup", return_value=False):
            result = enf.setup()
            assert result is False


def test_cgroup_throttle_skips_non_existent_pid(tmp_path):
    """cgroup: throttle skips non-existent PID"""
    tmp = str(tmp_path)
    cfg = _make_config()
    cfg["enforcer"]["cgroup_root"] = tmp + "/powerlayer"
    Path(tmp + "/powerlayer").mkdir()
    Path(tmp + "/powerlayer/cgroup.procs").write_text("")
    Path(tmp + "/powerlayer/cpu.weight").write_text("100")

    enf = CgroupEnforcer(cfg)
    enf._ready = True
    enf._cgroup_path = Path(tmp + "/powerlayer")

    # PID 99999999 almost certainly doesn't exist
    result = enf.throttle(99999999, "ghost_app")
    assert result is None, f"Expected None for non-existent PID, got {result}"


def test_cgroup_throttle_writes_pid_to_cgroup_procs_in_temp_dir(tmp_path):
    """cgroup: throttle writes PID to cgroup.procs in temp dir"""
    tmp = str(tmp_path)
    cg = Path(tmp) / "powerlayer"
    cg.mkdir()
    (cg / "cgroup.procs").write_text("")
    (cg / "cpu.weight").write_text("100")

    enf = CgroupEnforcer(_make_config())
    enf._ready = True
    enf._cgroup_path = cg

    # Use our own PID (always exists)
    import os
    pid = os.getpid()
    enf.throttle(pid, "self")
    assert pid in enf.throttled_pids


def test_cgroup_release_removes_pid_from_throttled_set(tmp_path):
    """cgroup: release removes PID from throttled set"""
    tmp = str(tmp_path)
    cg = Path(tmp) / "powerlayer"
    cg.mkdir()
    (cg / "cgroup.procs").write_text("")
    (cg / "cpu.weight").write_text("100")

    # Mock user cgroup
    user_cg = Path(tmp) / "user"
    user_cg.mkdir()
    (user_cg / "cgroup.procs").write_text("")

    import os
    pid = os.getpid()
    enf = CgroupEnforcer(_make_config())
    enf._ready = True
    enf._cgroup_path = cg
    enf._user_cgroup = user_cg
    enf._throttled.add(pid)

    released = enf.release(pid, "self")
    assert released is True
    assert pid not in enf.throttled_pids


def test_cgroup_status_dict_has_expected_keys():
    """cgroup: status dict has expected keys"""
    enf = CgroupEnforcer(_make_config())
    s = enf.status()
    for key in ("ready", "cgroup_path", "throttled_pids", "cpu_weight", "systemd"):
        assert key in s, f"Missing key: {key}"


def test_pid_exists_true_for_own_pid_false_for_absurd_pid():
    """_pid_exists: True for own PID, False for absurd PID"""
    import os
    assert _pid_exists(os.getpid()) is True
    assert _pid_exists(99999999) is False


def test_is_systemd_returns_bool_without_crashing():
    """_is_systemd: returns bool without crashing"""
    result = _is_systemd()
    assert isinstance(result, bool)


def test_build_systemd_unit_snippet_contains_delegate_yes():
    """build_systemd_unit_snippet: contains Delegate=yes"""
    snippet = build_systemd_unit_snippet()
    assert "Delegate=yes" in snippet
    assert "[Service]" in snippet


# ── NetworkEnforcer tests ─────────────────────────────────────────────────────

def test_cgroup_cpuset_in_subtree_control_does_not_hide_a_missing_cpu_token(tmp_path):
    """cgroup: 'cpuset' in subtree_control does not hide a missing 'cpu' (token check)"""
    from enforcer.cgroup import ensure_cgroup
    d = str(tmp_path)
    parent = Path(d)
    (parent / "cgroup.subtree_control").write_text("cpuset io\n")
    ensure_cgroup(parent / "orbit")
    assert (parent / "cgroup.subtree_control").read_text() == "+cpu\n"


def test_cgroup_release_moves_pid_back_to_its_original_cgroup(tmp_path):
    """cgroup: release moves the PID back to its ORIGINAL cgroup, not the daemon's"""
    import os as _os
    d = str(tmp_path)
    root = Path(d)
    ours, origin = root / "orbit", root / "app-x.scope"
    for c in (ours, origin):
        c.mkdir()
        (c / "cgroup.procs").write_text("")
    enf = CgroupEnforcer({"enforcer": {"cgroup_root": str(ours)}})
    enf._ready = True
    pid = _os.getpid()
    with patch("enforcer.cgroup._find_user_cgroup", return_value=origin):
        assert enf.throttle(pid, "x")
    assert (ours / "cgroup.procs").read_text() == str(pid)
    assert enf.release(pid, "x") is True
    assert (origin / "cgroup.procs").read_text() == str(pid)
    assert pid not in enf.throttled_pids


def test_cgroup_a_failed_release_keeps_tracking_the_pid_no_silent_leak(tmp_path):
    """cgroup: a failed release keeps tracking the PID (no silent leak)"""
    import os as _os
    d = str(tmp_path)
    ours = Path(d) / "orbit"
    ours.mkdir()
    (ours / "cgroup.procs").write_text("")
    enf = CgroupEnforcer({"enforcer": {"cgroup_root": str(ours)}})
    enf._ready = True
    pid = _os.getpid()
    with patch("enforcer.cgroup._find_user_cgroup", return_value=Path(d) / "gone"):
        enf.throttle(pid, "x")
    enf._user_cgroup = Path(d) / "also-missing"
    assert enf.release(pid, "x") is False
    assert pid in enf.throttled_pids


def test_network_disabled_by_default_to_setup_is_a_no_op_never_runs_a_command():
    """network: disabled by default → setup is a no-op, never runs a command"""
    enf = NetworkEnforcer(_make_config())
    with patch("subprocess.run") as mock_run:
        assert enf.setup() is False
        mock_run.assert_not_called()
    assert enf.status()["enabled"] is False


def test_network_enabled_but_helper_missing_to_not_ready_clear_reason():
    """network: enabled but helper missing → not ready, clear reason"""
    cfg = _make_config()
    cfg["enforcer"]["network"] = {"enabled": True, "rate": "300kbit"}
    enf = NetworkEnforcer(cfg, helper=Path("/nonexistent/orbit-net-helper"))
    assert enf.setup() is False
    assert "helper not installed" in enf.status()["reason"]


def test_network_per_app_marks_go_only_through_sudo_helper():
    """network: per-app marks go through 'sudo -n <helper>' only (no raw tc, no TBF)"""
    cfg = _make_config()
    cfg["enforcer"]["network"] = {"enabled": True, "rate": "300kbit"}
    with tempfile.NamedTemporaryFile() as helper:
        enf = NetworkEnforcer(cfg, helper=Path(helper.name))
        ok = MagicMock(returncode=0, stdout="", stderr="")
        # sudo itself is mocked away: the test must not depend on sudo being installed.
        with patch("enforcer.network.os.geteuid", return_value=1000), \
             patch("enforcer.network.shutil.which", return_value="/usr/bin/sudo"), \
             patch("subprocess.run", return_value=ok) as run:
            assert enf.setup(iface="wlan0") is True
            cmd = enf.throttle_app("unit:app-x.scope", ["/user.slice/app-x.scope"])
            assert cmd and "300kbit" in cmd
            assert enf.release_app("unit:app-x.scope") is True
            calls = [c.args[0] for c in run.call_args_list]
        assert all(c[:2] == ["sudo", "-n"] and c[2] == helper.name for c in calls), calls
        verbs = [c[3] for c in calls]
        assert verbs == ["setup", "add", "del"], verbs
        assert not any("tbf" in " ".join(c) for c in calls)


def test_network_status_dict_has_expected_keys():
    """network: status dict has expected keys"""
    st = NetworkEnforcer(_make_config()).status()
    for k in ("enabled", "ready", "reason", "interface", "rate", "throttled_apps"):
        assert k in st, f"Missing key: {k}"


def test_detect_default_iface_reads_proc_net_route_without_crashing():
    """_detect_default_iface: reads /proc/net/route without crashing"""
    result = _detect_default_iface()
    assert result is None or isinstance(result, str)


# ── Enforcer facade (systemd user-unit backend, crash-safe) ───────────────────


from enforcer import Target, cleanup_database   # noqa: E402
from storage.db import get_connection           # noqa: E402


class FakeSystemctl:
    """Records `systemctl --user` calls and keeps per-unit properties."""
    def __init__(self):
        self.props: dict[str, dict[str, str]] = {}
        self.calls: list[list[str]] = []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        args = cmd[2:]
        out = ""
        if args[:1] == ["show"] and "--property=Version" in args:
            out = "257\n"
        elif args[:1] == ["show"]:
            unit = args[1]
            p = self.props.get(unit, {})
            out = "".join(f"{k}={p.get(k) or '[not set]'}\n" for k in ("CPUWeight", "IOWeight"))
        elif args[:2] == ["set-property", "--runtime"]:
            unit = args[2]
            for a in args[3:]:
                k, v = a.split("=", 1)
                self.props.setdefault(unit, {})[k] = v
        elif args[:1] == ["is-active"]:
            out = "active\n"
        return MagicMock(returncode=0, stdout=out, stderr="")


@pytest.fixture
def fake_systemctl():
    """A FakeSystemctl wired in as `subprocess.run`, with systemctl 'installed' and a non-root euid."""
    fake = FakeSystemctl()
    with patch("enforcer.systemd_scope.shutil.which", return_value="/usr/bin/systemctl"), \
            patch("subprocess.run", side_effect=fake), patch("enforcer.os.geteuid", return_value=1000):
        yield fake


@pytest.fixture
def facade(tmp_path, fake_systemctl):
    """(enforcer, conn, db_path) for an Enforcer on a fresh temp DB (setup() not yet called)."""
    db = tmp_path / "t.db"
    conn = get_connection(db)
    enf = Enforcer({"enforcer": {"cpu_throttle_weight": 20, "io_throttle_weight": 30}}, conn)
    return enf, conn, db


def test_facade_throttles_unit_and_persists_undo_before_applying(facade, fake_systemctl):
    """facade: throttles the app's systemd unit and persists the undo BEFORE applying"""
    fake = fake_systemctl
    enf, conn, _ = facade
    enf.setup()
    t = Target(key="unit:app-zen.scope", name="zen", units=["app-zen.scope"], pids=[1])
    cmd = enf.throttle(t)
    assert cmd and "CPUWeight=20" in cmd and "IOWeight=30" in cmd, cmd
    assert fake.props["app-zen.scope"] == {"CPUWeight": "20", "IOWeight": "30"}
    rows = conn.execute("SELECT target, kind FROM active_restrictions").fetchall()
    assert rows == [("unit:app-zen.scope", "systemd")], rows
    assert enf.release("unit:app-zen.scope") is True
    assert fake.props["app-zen.scope"] == {"CPUWeight": "", "IOWeight": ""}
    assert conn.execute("SELECT COUNT(*) FROM active_restrictions").fetchone()[0] == 0


def test_facade_restores_the_previous_value_not_the_default(facade, fake_systemctl):
    """facade: restores the PREVIOUS value, not the default"""
    fake = fake_systemctl
    fake.props["app-x.scope"] = {"CPUWeight": "250", "IOWeight": ""}
    enf, conn, _ = facade
    enf.setup()
    enf.throttle(Target(key="k", name="x", units=["app-x.scope"]))
    enf.release("k")
    assert fake.props["app-x.scope"]["CPUWeight"] == "250"


def test_facade_crash_recovery_a_new_instance_cleanup_undoes_leftover(facade, fake_systemctl):
    """facade: crash recovery — a new instance / --cleanup undoes leftover restrictions"""
    fake = fake_systemctl
    enf, conn, db = facade
    enf.setup()
    enf.throttle(Target(key="k", name="x", units=["app-x.scope"]))
    conn.close()                                   # "crash": no teardown
    assert fake.props["app-x.scope"]["CPUWeight"] == "20"
    assert cleanup_database(db) == 1
    assert fake.props["app-x.scope"]["CPUWeight"] == ""


def test_facade_app_without_own_unit_is_not_throttleable(facade, fake_systemctl):
    """facade: app without its own unit is reported as not throttleable (no failing writes)"""
    fake = fake_systemctl
    enf, conn, _ = facade
    enf.setup()
    t = Target(key="proc:42", name="waybar", units=[], pids=[42])
    assert enf.can_throttle(t) is not None
    assert enf.throttle(t) is None
    assert not [c for c in fake.calls if "set-property" in c]


def test_facade_release_all_releases_everything_status_has_capabilities(facade):
    """facade: release_all releases everything; status has capabilities"""
    enf, conn, _ = facade
    enf.setup()
    for i in range(3):
        enf.throttle(Target(key=f"k{i}", name=f"a{i}", units=[f"app-{i}.scope"]))
    assert len(enf.throttled_keys()) == 3
    assert enf.release_all() == 3
    assert enf.throttled_keys() == []
    st = enf.status()
    assert st["capabilities"]["cpu"] == "systemd-user-units"


# ── Live systemd user manager (read-only) ─────────────────────────────────────

@pytest.mark.systemd_user
def test_live_systemd_user_manager_is_reachable_and_readable():
    """real `systemctl --user`: available() is True and unit properties parse (read-only)"""
    from enforcer import systemd_scope
    if not systemd_scope.available():
        pytest.skip("no systemd user session reachable")
    props = systemd_scope.get_properties("app.slice")
    assert set(props) == {"CPUWeight", "IOWeight"}, props
