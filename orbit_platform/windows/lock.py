"""
orbit_platform/windows/lock.py
──────────────────────────────
SingleInstance for Windows: a named mutex (CreateMutexW; ERROR_ALREADY_EXISTS
means another daemon holds it). Windows destroys the mutex when its last
handle closes, including when the daemon is killed, so a crash never leaves a
stale lock. Also writes the PID file tools read.

Graceful stop: a named event per runtime directory. The daemon waits on it
(`watch_stop`); `request_stop` (`tools/orbit_daemon.py --stop`, run_local.ps1
stop, the tray's restart) signals it. This works for a pythonw daemon without
a console, where Ctrl+C / Ctrl+Break can't be delivered.

Names are derived from the runtime directory, so two runtime dirs (tests, a
second checkout) never collide; "Local\\" keeps them per logon session.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from pathlib import Path
from orbit_platform.windows import win32

logger = logging.getLogger(__name__)


def _tag(path: Path) -> str:
    return hashlib.sha1(str(Path(path).resolve()).lower().encode("utf-8")).hexdigest()[:16]


def mutex_name(pid_path: Path) -> str:
    return f"Local\\Orbit-daemon-{_tag(Path(pid_path).parent)}"


def stop_event_name(pid_path: Path) -> str:
    return f"Local\\Orbit-stop-{_tag(Path(pid_path).parent)}"


class MutexInstanceLock:
    def __init__(self, pid_path: Path) -> None:
        self.pid_path = Path(pid_path)
        self.lock_path = self.pid_path.with_suffix(".lock")     # for messages only (no file)
        self.name = mutex_name(self.pid_path)
        self._handle: int | None = None

    def acquire(self) -> bool:
        self.pid_path.parent.mkdir(parents=True, exist_ok=True)
        handle, existed = win32.create_mutex(self.name)
        if existed:
            win32.close_handle(handle)
            return False
        self._handle = handle
        self.pid_path.write_text(f"{os.getpid()}\n")
        return True

    def release(self) -> None:
        if self._handle is not None:
            try:
                if self.pid_path.read_text().strip() == str(os.getpid()):
                    self.pid_path.unlink()
            except OSError:
                pass
            win32.close_handle(self._handle)
            self._handle = None


# ── Graceful stop ─────────────────────────────────────────────────────────────

def watch_stop(stop: threading.Event, pid_path: Path,
               done: threading.Event | None = None) -> threading.Thread | None:
    """
    Set `stop` when the named stop event is signalled, or on a console
    Ctrl+C / Ctrl+Break / close / logoff / shutdown event. `done` (optional) is
    set by the caller once its teardown finished: on close / logoff / shutdown
    Windows ends the process as soon as the handler returns, so the handler
    waits for it (at most 4.5 s; Windows allows 5). Returns the watcher thread
    (None if the event could not be created). Never raises.
    """
    try:
        def _console(ev: int) -> bool:
            logger.info("Console control event %d received — shutting down.", ev)
            stop.set()
            if ev >= win32.CTRL_CLOSE_EVENT and done is not None:
                done.wait(4.5)
            return True
        win32.set_console_ctrl_handler(_console)
    except Exception as exc:
        logger.debug("No console control handler: %s", exc)
    try:
        handle = win32.create_event(stop_event_name(pid_path))
        win32.reset_event(handle)          # a stale request must not stop this daemon
    except Exception as exc:
        logger.warning("Could not create the stop event: %s", exc)
        return None

    def _wait() -> None:
        try:
            while not stop.is_set():
                if win32.wait_for(handle, 500):
                    logger.info("Stop requested (named event) — shutting down.")
                    stop.set()
                    return
        except Exception as exc:
            logger.warning("Stop-event watcher failed: %s", exc)
        finally:
            win32.close_handle(handle)

    t = threading.Thread(target=_wait, name="orbit-stop-watch", daemon=True)
    t.start()
    return t


def request_stop(pid_path: Path) -> bool:
    """Signal the daemon of this runtime dir to stop. False if no daemon listens."""
    handle = win32.open_event(stop_event_name(pid_path))
    if handle is None:
        return False
    try:
        win32.set_event(handle)
        return True
    finally:
        win32.close_handle(handle)
