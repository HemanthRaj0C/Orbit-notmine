"""
Shared pytest fixtures for the Orbit test suite.

The project root is put on sys.path by `pythonpath = ["."]` in pyproject.toml,
and again here so `pytest tests/test_x.py` also works from other directories.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Never read or write the real runtime dir (an installed Orbit's state.json,
# pid files, logs: %LOCALAPPDATA%\Orbit on Windows, data/runtime on Linux).
# Tests that read the mode from state.json would otherwise follow the user's
# own `orbit mode` toggle. Set before any `core.paths` import; tests that need
# a specific dir still set/delete ORBIT_RUNTIME_DIR themselves.
os.environ["ORBIT_RUNTIME_DIR"] = tempfile.mkdtemp(prefix="orbit-test-runtime-")


IS_WINDOWS = sys.platform == "win32"


def pytest_collection_modifyitems(config, items):
    """`@pytest.mark.linux_only("why")`: skipped on Windows with that reason (runs everywhere else)."""
    if not IS_WINDOWS:
        return
    for item in items:
        m = item.get_closest_marker("linux_only")
        if m is not None:
            why = m.args[0] if m.args else m.kwargs.get("reason", "Linux-only")
            item.add_marker(pytest.mark.skip(reason=f"Linux only: {why}"))


@pytest.fixture(autouse=True)
def _linux_platform_on_windows(request, monkeypatch):
    """
    The pre-G4 suite tests the Linux platform's logic with its OS calls faked
    (systemctl, /sys trees, collectors). On Windows pin ORBIT_PLATFORM=linux so
    that logic is what runs there too; the Windows platform's own tests
    (tests/test_windows_*.py, or `@pytest.mark.native_platform`) are left alone.
    No effect on Linux.
    """
    if not IS_WINDOWS or request.node.get_closest_marker("native_platform") \
            or Path(str(request.node.fspath)).name.startswith("test_windows_"):
        yield
        return
    import orbit_platform
    from orbit_platform.linux import processes as linux_processes
    monkeypatch.setenv("ORBIT_PLATFORM", "linux")
    # psutil has no `uids` on Windows; the Linux process source then reports uid None.
    monkeypatch.setattr(linux_processes, "_PSUTIL_ATTRS",
                        [a for a in linux_processes._PSUTIL_ATTRS if a != "uids"])
    orbit_platform._reset_cache()
    yield
    orbit_platform._reset_cache()


@pytest.fixture
def db_path(tmp_path) -> Path:
    """Path of a not-yet-created SQLite DB inside the test's tmp dir."""
    return tmp_path / "orbit-test.db"


@pytest.fixture
def db_conn(db_path):
    """Connection to a fresh temp DB with the full Orbit schema applied."""
    from storage.db import get_connection

    conn = get_connection(db_path)
    yield conn
    conn.close()


class FakeSystemctl:
    """Records `systemctl --user` calls and keeps per-unit properties."""
    def __init__(self):
        self.props: dict[str, dict[str, str]] = {}
        self.calls: list[list[str]] = []
        self.fail_units: set[str] = set()     # set-property fails for these units
        self.on_set = None                    # callback(unit, assigns) before a set-property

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
            if self.on_set:
                self.on_set(unit, args[3:])
            if unit in self.fail_units:
                return MagicMock(returncode=1, stdout="", stderr="Failed to set unit properties")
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
            patch("subprocess.run", side_effect=fake), \
            patch("enforcer.os.geteuid", return_value=1000, create=True):   # create: Windows has none
        yield fake
