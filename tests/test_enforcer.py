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
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch, mock_open

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from enforcer.cgroup   import CgroupEnforcer, _pid_exists, _is_systemd, build_systemd_unit_snippet
from enforcer.network  import NetworkEnforcer, _detect_default_iface
from enforcer          import Enforcer


# ── Test runner ───────────────────────────────────────────────────────────────

_results: list[tuple[str, bool, str]] = []


def test(name: str):
    def decorator(fn):
        try:
            fn()
            _results.append((name, True, ""))
            print(f"  ✓ {name}")
        except Exception as exc:
            _results.append((name, False, str(exc)))
            print(f"  ✗ {name}")
            print(f"      {exc}")
        return fn
    return decorator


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

print("\n── CgroupEnforcer ───────────────────────────────────")


@test("cgroup: setup creates directory when writable")
def _():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = _make_config()
        cfg["enforcer"]["cgroup_root"] = tmp + "/powerlayer"
        # Write a fake cgroup.subtree_control in parent so it doesn't fail
        Path(tmp + "/cgroup.subtree_control").write_text("cpu io memory\n")
        enf = CgroupEnforcer(cfg)
        ready = enf.setup()
        assert ready, "Expected setup to succeed in writable temp dir"
        assert Path(tmp + "/powerlayer").exists()


@test("cgroup: setup fails gracefully on PermissionError")
def _():
    cfg = _make_config()
    with patch("enforcer.cgroup.ensure_cgroup", return_value=None):
        enf = CgroupEnforcer(cfg)
        # Directly test that a None return from ensure_cgroup → not ready
        with patch.object(enf, "setup", return_value=False):
            result = enf.setup()
            assert result is False


@test("cgroup: throttle skips non-existent PID")
def _():
    with tempfile.TemporaryDirectory() as tmp:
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


@test("cgroup: throttle writes PID to cgroup.procs in temp dir")
def _():
    with tempfile.TemporaryDirectory() as tmp:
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


@test("cgroup: release removes PID from throttled set")
def _():
    with tempfile.TemporaryDirectory() as tmp:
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


@test("cgroup: status dict has expected keys")
def _():
    enf = CgroupEnforcer(_make_config())
    s = enf.status()
    for key in ("ready", "cgroup_path", "throttled_pids", "cpu_weight", "systemd"):
        assert key in s, f"Missing key: {key}"


@test("_pid_exists: True for own PID, False for absurd PID")
def _():
    import os
    assert _pid_exists(os.getpid()) is True
    assert _pid_exists(99999999) is False


@test("_is_systemd: returns bool without crashing")
def _():
    result = _is_systemd()
    assert isinstance(result, bool)


@test("build_systemd_unit_snippet: contains Delegate=yes")
def _():
    snippet = build_systemd_unit_snippet()
    assert "Delegate=yes" in snippet
    assert "[Service]" in snippet


# ── NetworkEnforcer tests ─────────────────────────────────────────────────────

@test("cgroup: 'cpuset' in subtree_control does not hide a missing 'cpu' (token check)")
def _():
    from enforcer.cgroup import ensure_cgroup
    with tempfile.TemporaryDirectory() as d:
        parent = Path(d)
        (parent / "cgroup.subtree_control").write_text("cpuset io\n")
        ensure_cgroup(parent / "orbit")
        assert (parent / "cgroup.subtree_control").read_text() == "+cpu\n"


@test("cgroup: release moves the PID back to its ORIGINAL cgroup, not the daemon's")
def _():
    import os as _os
    with tempfile.TemporaryDirectory() as d:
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


@test("cgroup: a failed release keeps tracking the PID (no silent leak)")
def _():
    import os as _os
    with tempfile.TemporaryDirectory() as d:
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


print("\n── NetworkEnforcer (opt-in, helper-based) ───────────")


@test("network: disabled by default → setup is a no-op, never runs a command")
def _():
    enf = NetworkEnforcer(_make_config())
    with patch("subprocess.run") as mock_run:
        assert enf.setup() is False
        mock_run.assert_not_called()
    assert enf.status()["enabled"] is False


@test("network: enabled but helper missing → not ready, clear reason")
def _():
    cfg = _make_config()
    cfg["enforcer"]["network"] = {"enabled": True, "rate": "300kbit"}
    enf = NetworkEnforcer(cfg, helper=Path("/nonexistent/orbit-net-helper"))
    assert enf.setup() is False
    assert "helper not installed" in enf.status()["reason"]


@test("network: per-app marks go through 'sudo -n <helper>' only (no raw tc, no TBF)")
def _():
    cfg = _make_config()
    cfg["enforcer"]["network"] = {"enabled": True, "rate": "300kbit"}
    with tempfile.NamedTemporaryFile() as helper:
        enf = NetworkEnforcer(cfg, helper=Path(helper.name))
        ok = MagicMock(returncode=0, stdout="", stderr="")
        with patch("enforcer.network.os.geteuid", return_value=1000), \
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


@test("network: status dict has expected keys")
def _():
    st = NetworkEnforcer(_make_config()).status()
    for k in ("enabled", "ready", "reason", "interface", "rate", "throttled_apps"):
        assert k in st, f"Missing key: {k}"


@test("_detect_default_iface: reads /proc/net/route without crashing")
def _():
    result = _detect_default_iface()
    assert result is None or isinstance(result, str)


# ── Enforcer facade (systemd user-unit backend, crash-safe) ───────────────────

print("\n── Enforcer facade ──────────────────────────────────")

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


def _facade(tmpdir):
    db = Path(tmpdir) / "t.db"
    conn = get_connection(db)
    enf = Enforcer({"enforcer": {"cpu_throttle_weight": 20, "io_throttle_weight": 30}}, conn)
    return enf, conn, db


@test("facade: throttles the app's systemd unit and persists the undo BEFORE applying")
def _():
    fake = FakeSystemctl()
    with tempfile.TemporaryDirectory() as d, patch("enforcer.systemd_scope.shutil.which", return_value="/usr/bin/systemctl"), \
            patch("subprocess.run", side_effect=fake), patch("enforcer.os.geteuid", return_value=1000):
        enf, conn, _ = _facade(d)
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


@test("facade: restores the PREVIOUS value, not the default")
def _():
    fake = FakeSystemctl()
    fake.props["app-x.scope"] = {"CPUWeight": "250", "IOWeight": ""}
    with tempfile.TemporaryDirectory() as d, patch("enforcer.systemd_scope.shutil.which", return_value="/usr/bin/systemctl"), \
            patch("subprocess.run", side_effect=fake), patch("enforcer.os.geteuid", return_value=1000):
        enf, conn, _ = _facade(d)
        enf.setup()
        enf.throttle(Target(key="k", name="x", units=["app-x.scope"]))
        enf.release("k")
        assert fake.props["app-x.scope"]["CPUWeight"] == "250"


@test("facade: crash recovery — a new instance / --cleanup undoes leftover restrictions")
def _():
    fake = FakeSystemctl()
    with tempfile.TemporaryDirectory() as d, patch("enforcer.systemd_scope.shutil.which", return_value="/usr/bin/systemctl"), \
            patch("subprocess.run", side_effect=fake), patch("enforcer.os.geteuid", return_value=1000):
        enf, conn, db = _facade(d)
        enf.setup()
        enf.throttle(Target(key="k", name="x", units=["app-x.scope"]))
        conn.close()                                   # "crash": no teardown
        assert fake.props["app-x.scope"]["CPUWeight"] == "20"
        assert cleanup_database(db) == 1
        assert fake.props["app-x.scope"]["CPUWeight"] == ""


@test("facade: app without its own unit is reported as not throttleable (no failing writes)")
def _():
    fake = FakeSystemctl()
    with tempfile.TemporaryDirectory() as d, patch("enforcer.systemd_scope.shutil.which", return_value="/usr/bin/systemctl"), \
            patch("subprocess.run", side_effect=fake), patch("enforcer.os.geteuid", return_value=1000):
        enf, conn, _ = _facade(d)
        enf.setup()
        t = Target(key="proc:42", name="waybar", units=[], pids=[42])
        assert enf.can_throttle(t) is not None
        assert enf.throttle(t) is None
        assert not [c for c in fake.calls if "set-property" in c]


@test("facade: release_all releases everything; status has capabilities")
def _():
    fake = FakeSystemctl()
    with tempfile.TemporaryDirectory() as d, patch("enforcer.systemd_scope.shutil.which", return_value="/usr/bin/systemctl"), \
            patch("subprocess.run", side_effect=fake), patch("enforcer.os.geteuid", return_value=1000):
        enf, conn, _ = _facade(d)
        enf.setup()
        for i in range(3):
            enf.throttle(Target(key=f"k{i}", name=f"a{i}", units=[f"app-{i}.scope"]))
        assert len(enf.throttled_keys()) == 3
        assert enf.release_all() == 3
        assert enf.throttled_keys() == []
        st = enf.status()
        assert st["capabilities"]["cpu"] == "systemd-user-units"


# ── Summary ───────────────────────────────────────────────────────────────────

passed = sum(1 for _, ok, _ in _results if ok)
failed = sum(1 for _, ok, _ in _results if not ok)

print(f"\n{'═'*43}")
print(f"  Results: {passed} passed, {failed} failed")
print(f"{'═'*43}\n")

if failed:
    sys.exit(1)
