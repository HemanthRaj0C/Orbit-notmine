"""
G3 acceptance (independent tester): the moved Linux code is the old code, the
platform factories run once per daemon, and one gap the unit tests left open.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _git_show(spec: str) -> str | None:
    try:
        r = subprocess.run(["git", "show", spec], cwd=ROOT, capture_output=True, text=True,
                           timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def _find(tree: ast.AST, cls: str, fn: str | None) -> ast.AST:
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == cls:
            if fn is None:
                return node
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == fn:
                    return item
    raise LookupError(f"{cls}.{fn}")


def _norm(node: ast.AST) -> str:
    node.name = "X"                                         # type: ignore[attr-defined]
    for n in ast.walk(node):                                # drop docstrings / annotations
        if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.body and isinstance(
                n.body[0], ast.Expr) and isinstance(getattr(n.body[0], "value", None), ast.Constant):
            n.body = n.body[1:]
        if isinstance(n, ast.FunctionDef):
            n.returns = None
            n.args.defaults = []        # InstanceLock's DAEMON_PID default moved to the factory
            for a in n.args.args:
                a.annotation = None
        if isinstance(n, ast.AnnAssign):
            n.annotation = ast.Name("T")
    return ast.dump(node).replace(
        "Attribute(value=Name(id='appid', ctx=Load()), attr='read_cgroup', ctx=Load())",
        "Name(id='read_cgroup', ctx=Load())")


@pytest.mark.parametrize("old_cls,old_fn,new_file,new_cls,new_fn", [
    ("OrbitDaemon", "_snapshot", "orbit_platform/linux/processes.py", "LinuxProcessSource",
     "snapshot"),
    ("InstanceLock", None, "orbit_platform/linux/lock.py", "FlockInstanceLock", None),
])
def test_moved_code_is_identical_to_main(old_cls, old_fn, new_file, new_cls, new_fn):
    old_src = _git_show("main:core/daemon.py")
    if old_src is None or "class InstanceLock" not in old_src:
        pytest.skip("git/main (pre-G3) not available")
    old = _norm(_find(ast.parse(old_src), old_cls, old_fn))
    new = _norm(_find(ast.parse((ROOT / new_file).read_text(encoding="utf-8")), new_cls, new_fn))
    assert old == new


def test_python_cmdline_is_truncated_to_512_chars():
    from orbit_platform.linux.processes import LinuxProcessSource
    p = SimpleNamespace(info={"pid": 7, "ppid": 1, "name": "python3", "uids": None,
                              "cpu_percent": 0.0, "io_counters": None},
                        cmdline=lambda: ["python3", "x" * 2000])
    with patch("psutil.process_iter", return_value=iter([p])), \
            patch("collector.appid.read_cgroup", return_value=""):
        (info,) = LinuxProcessSource().snapshot()
    assert len(info.cmdline) == 512 and info.cmdline.startswith("python3 x")


def test_platform_factories_run_once_per_daemon_not_per_cycle(tmp_path, monkeypatch):
    from core.config import ConfigWatcher
    from core.daemon import OrbitDaemon
    from tests.test_platform import _fake_platform
    monkeypatch.setenv("ORBIT_RUNTIME_DIR", str(tmp_path))
    cfg = tmp_path / "config.yaml"
    cfg.write_text("notifications: false\n")
    log: list = []
    with patch("core.daemon.read_state", return_value={}):
        d = OrbitDaemon(tmp_path / "o.db", cli_shadow=True, model=MagicMock(),
                        config_watcher=ConfigWatcher(cfg, strict=True), platform=_fake_platform(log))
        try:
            d.setup()
            for _ in range(3):
                d.run_cycle()
        finally:
            d.teardown()
    assert log.count(("enforcer", "new")) == 1
    assert sum(1 for e in log if e[0] == "desktop") == 1
    assert log.count(("battery", "discover")) == 1
    assert log.count(("battery", "read")) == 3
    assert log.count(("procs", "snapshot")) == 1 + 3      # setup() primes cpu_percent, as on main


def test_unsupported_platform_fails_fast_without_creating_files(tmp_path):
    """Review: a platform without an implementation → clear message, exit 4, no log/lock/DB
    files. (G4 implemented Windows, so the unsupported platform is simulated: build() raises.)"""
    import os, subprocess, sys
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    env = dict(os.environ, ORBIT_PLATFORM="windows", ORBIT_RUNTIME_DIR=str(tmp_path))
    code = (f"import sys, runpy; sys.path.insert(0, {str(root)!r})\n"
            "import orbit_platform.windows as w\n"
            "def build():\n    raise NotImplementedError('Windows support: test')\n"
            "w.build = build\n"
            f"sys.argv = ['orbit_daemon.py', '--once', '--db', {str(tmp_path / 'x.db')!r}]\n"
            f"runpy.run_path({str(root / 'tools' / 'orbit_daemon.py')!r}, run_name='__main__')\n")
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 4, r.stderr
    assert "not supported yet" in r.stderr and "Traceback" not in r.stderr
    assert not (tmp_path / "x.db").exists()
