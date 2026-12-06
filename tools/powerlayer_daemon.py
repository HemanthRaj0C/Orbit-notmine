# Deprecated name, kept for one release (old units / scripts still start it): runs tools/orbit_daemon.py.
import runpy, sys, pathlib  # noqa: E401
sys.exit(runpy.run_path(str(pathlib.Path(__file__).with_name("orbit_daemon.py")), run_name="orbit_shim")["main"]())
