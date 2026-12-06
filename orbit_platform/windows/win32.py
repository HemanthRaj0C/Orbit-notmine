"""
orbit_platform/windows/win32.py
───────────────────────────────
Every Win32 call Orbit makes, each behind one small function so tests can
replace it (`patch("orbit_platform.windows.win32.foreground_pid", ...)`).

The module imports on any OS: `ctypes.WinDLL` / `ctypes.windll` are only
touched inside the functions, when they are called. Pure helpers (tick
arithmetic, state decoding) are separate functions and are tested on Linux too.

Errors: functions raise OSError (with the Win32 error code) when a call fails;
callers decide what "unknown" means.
"""

from __future__ import annotations

import ctypes
import functools
import sys
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

# ── Constants ─────────────────────────────────────────────────────────────────

ERROR_ALREADY_EXISTS = 183
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_PARAMETER = 87
STILL_ACTIVE = 259
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 0x102
INFINITE = 0xFFFFFFFF

SYNCHRONIZE = 0x00100000
EVENT_MODIFY_STATE = 0x0002
PROCESS_SET_INFORMATION = 0x0200
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

# Priority classes (GetPriorityClass / SetPriorityClass)
IDLE_PRIORITY_CLASS = 0x40
BELOW_NORMAL_PRIORITY_CLASS = 0x4000
NORMAL_PRIORITY_CLASS = 0x20
ABOVE_NORMAL_PRIORITY_CLASS = 0x8000
HIGH_PRIORITY_CLASS = 0x80
REALTIME_PRIORITY_CLASS = 0x100
PRIORITY_NAMES = {
    IDLE_PRIORITY_CLASS: "idle", BELOW_NORMAL_PRIORITY_CLASS: "below_normal",
    NORMAL_PRIORITY_CLASS: "normal", ABOVE_NORMAL_PRIORITY_CLASS: "above_normal",
    HIGH_PRIORITY_CLASS: "high", REALTIME_PRIORITY_CLASS: "realtime",
}

# EcoQoS (Get/SetProcessInformation, ProcessPowerThrottling)
PROCESS_POWER_THROTTLING_CLASS = 4                 # PROCESS_INFORMATION_CLASS.ProcessPowerThrottling
PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1

# SHQueryUserNotificationState results
QUNS_NOT_PRESENT = 1
QUNS_BUSY = 2                      # a full-screen app is running (or presentation settings)
QUNS_RUNNING_D3D_FULL_SCREEN = 3   # a full-screen Direct3D app (exclusive mode)
QUNS_PRESENTATION_MODE = 4
QUNS_ACCEPTS_NOTIFICATIONS = 5
QUNS_QUIET_TIME = 6
QUNS_APP = 7                       # a Windows Store app is running
FULLSCREEN_STATES = frozenset({QUNS_BUSY, QUNS_RUNNING_D3D_FULL_SCREEN, QUNS_PRESENTATION_MODE})

# Console control events (SetConsoleCtrlHandler)
CTRL_C_EVENT, CTRL_BREAK_EVENT, CTRL_CLOSE_EVENT = 0, 1, 2
CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT = 5, 6


# ── Pure helpers (no Win32; tested everywhere) ────────────────────────────────

def idle_from_ticks(now_tick: int, last_input_tick: int) -> int:
    """
    Milliseconds since the last input from two 32-bit GetTickCount values.
    GetTickCount wraps every 49.7 days; unsigned modular subtraction gives the
    right answer across one wrap (a never-negative result, as Linux guarantees).
    """
    return (int(now_tick) - int(last_input_tick)) & 0xFFFFFFFF


def is_fullscreen_state(state: int | None) -> bool:
    return state in FULLSCREEN_STATES


@dataclass(frozen=True)
class PowerStatus:
    """SYSTEM_POWER_STATUS, decoded. None = unknown."""
    on_ac: bool | None
    percent: float | None
    charging: bool
    has_battery: bool | None
    saver_on: bool = False


def decode_power_status(ac_line: int, flag: int, percent: int, saver: int = 0) -> PowerStatus:
    """
    ACLineStatus 0/1/255, BatteryFlag (8 charging, 128 no system battery,
    255 unknown), BatteryLifePercent 0..100 or 255 (unknown).
    """
    on_ac = True if ac_line == 1 else False if ac_line == 0 else None
    if flag == 255:
        has_battery = None
    else:
        has_battery = not (flag & 128)
    pct = float(percent) if has_battery and 0 <= percent <= 100 else None
    return PowerStatus(on_ac=on_ac, percent=pct, charging=bool(has_battery and flag != 255 and flag & 8),
                       has_battery=has_battery, saver_on=bool(saver & 1))


# ── DLL access (lazy) ─────────────────────────────────────────────────────────

def _require_windows() -> None:
    if sys.platform != "win32":
        raise OSError("Win32 API is only available on Windows")


@functools.lru_cache(maxsize=None)
def _dll(name: str) -> Any:
    _require_windows()
    return ctypes.WinDLL(name, use_last_error=True)


def _err(what: str) -> OSError:
    code = ctypes.get_last_error() if sys.platform == "win32" else 0
    return OSError(code, f"{what} failed (Win32 error {code})")


# ── Structures ────────────────────────────────────────────────────────────────

class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


class SYSTEM_POWER_STATUS(ctypes.Structure):     # noqa: N801 (Win32 name)
    _fields_ = [("ACLineStatus", wintypes.BYTE), ("BatteryFlag", wintypes.BYTE),
                ("BatteryLifePercent", wintypes.BYTE), ("SystemStatusFlag", wintypes.BYTE),
                ("BatteryLifeTime", wintypes.DWORD), ("BatteryFullLifeTime", wintypes.DWORD)]


class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):   # noqa: N801
    _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG),
                ("StateMask", wintypes.ULONG)]


class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    def value(self) -> int:
        return (self.dwHighDateTime << 32) | self.dwLowDateTime


# ── Foreground / fullscreen / idle ────────────────────────────────────────────

def foreground_pid() -> int | None:
    """PID owning the foreground window; None when there is none (locked, UAC, …)."""
    user32 = _dll("user32")
    user32.GetForegroundWindow.restype = wintypes.HWND
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    if not user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
        return None
    return int(pid.value) or None


def notification_state() -> int:
    """SHQueryUserNotificationState (QUNS_*)."""
    shell32 = _dll("shell32")
    state = ctypes.c_int(0)
    hr = shell32.SHQueryUserNotificationState(ctypes.byref(state))
    if hr != 0:
        raise OSError(hr, f"SHQueryUserNotificationState failed (HRESULT {hr & 0xFFFFFFFF:#x})")
    return int(state.value)


def tick_count() -> int:
    k32 = _dll("kernel32")
    k32.GetTickCount.restype = wintypes.DWORD
    return int(k32.GetTickCount())


def last_input_tick() -> int:
    user32 = _dll("user32")
    info = LASTINPUTINFO(cbSize=ctypes.sizeof(LASTINPUTINFO), dwTime=0)
    if not user32.GetLastInputInfo(ctypes.byref(info)):
        raise _err("GetLastInputInfo")
    return int(info.dwTime)


def idle_ms() -> int:
    last = last_input_tick()
    return idle_from_ticks(tick_count(), last)


# ── Power ─────────────────────────────────────────────────────────────────────

def system_power_status() -> PowerStatus:
    k32 = _dll("kernel32")
    s = SYSTEM_POWER_STATUS()
    if not k32.GetSystemPowerStatus(ctypes.byref(s)):
        raise _err("GetSystemPowerStatus")
    # wintypes.BYTE is signed: mask back to 0..255
    return decode_power_status(s.ACLineStatus & 0xFF, s.BatteryFlag & 0xFF,
                               s.BatteryLifePercent & 0xFF, s.SystemStatusFlag & 0xFF)


# ── Handles, mutex, events ────────────────────────────────────────────────────

def close_handle(handle: int | None) -> None:
    if handle:
        k32 = _dll("kernel32")
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle(handle)


def create_mutex(name: str) -> tuple[int, bool]:
    """CreateMutexW(name) → (handle, already_existed)."""
    k32 = _dll("kernel32")
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE
    h = k32.CreateMutexW(None, False, name)
    err = ctypes.get_last_error()
    if not h:
        raise _err("CreateMutexW")
    return int(h), err == ERROR_ALREADY_EXISTS


def create_event(name: str) -> int:
    """A named manual-reset event (non-signalled); opening an existing one is fine."""
    k32 = _dll("kernel32")
    k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateEventW.restype = wintypes.HANDLE
    h = k32.CreateEventW(None, True, False, name)
    if not h:
        raise _err("CreateEventW")
    return int(h)


def open_event(name: str) -> int | None:
    """Open an existing named event for signalling; None if nobody created it."""
    k32 = _dll("kernel32")
    k32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k32.OpenEventW.restype = wintypes.HANDLE
    h = k32.OpenEventW(EVENT_MODIFY_STATE | SYNCHRONIZE, False, name)
    return int(h) if h else None


def set_event(handle: int) -> None:
    k32 = _dll("kernel32")
    k32.SetEvent.argtypes = [wintypes.HANDLE]
    if not k32.SetEvent(handle):
        raise _err("SetEvent")


def reset_event(handle: int) -> None:
    k32 = _dll("kernel32")
    k32.ResetEvent.argtypes = [wintypes.HANDLE]
    if not k32.ResetEvent(handle):
        raise _err("ResetEvent")


def wait_for(handle: int, timeout_ms: int) -> bool:
    """True if the object was signalled within timeout_ms."""
    k32 = _dll("kernel32")
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    return k32.WaitForSingleObject(handle, int(timeout_ms)) == WAIT_OBJECT_0


# ── Processes: priority class + EcoQoS ────────────────────────────────────────

def open_process(pid: int, access: int) -> int:
    k32 = _dll("kernel32")
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(access, False, int(pid))
    if not h:
        raise _err(f"OpenProcess({pid})")
    return int(h)


def process_alive(handle: int) -> bool:
    k32 = _dll("kernel32")
    code = wintypes.DWORD(0)
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
        raise _err("GetExitCodeProcess")
    return code.value == STILL_ACTIVE


def process_times(handle: int) -> tuple[int, int]:
    """(creation time, kernel+user CPU time), both in 100 ns units."""
    k32 = _dll("kernel32")
    c, e, k, u = FILETIME(), FILETIME(), FILETIME(), FILETIME()
    if not k32.GetProcessTimes(handle, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k),
                               ctypes.byref(u)):
        raise _err("GetProcessTimes")
    return c.value(), k.value() + u.value()


def get_priority_class(handle: int) -> int:
    k32 = _dll("kernel32")
    k32.GetPriorityClass.argtypes = [wintypes.HANDLE]
    k32.GetPriorityClass.restype = wintypes.DWORD
    v = k32.GetPriorityClass(handle)
    if not v:
        raise _err("GetPriorityClass")
    return int(v)


def set_priority_class(handle: int, value: int) -> None:
    k32 = _dll("kernel32")
    k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    if not k32.SetPriorityClass(handle, int(value)):
        raise _err("SetPriorityClass")


def get_power_throttling(handle: int) -> tuple[int, int] | None:
    """(ControlMask, StateMask) of the process, or None if Windows can't tell."""
    k32 = _dll("kernel32")
    st = PROCESS_POWER_THROTTLING_STATE(Version=PROCESS_POWER_THROTTLING_CURRENT_VERSION)
    try:
        fn = k32.GetProcessInformation
    except AttributeError:
        return None
    fn.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    if not fn(handle, PROCESS_POWER_THROTTLING_CLASS, ctypes.byref(st), ctypes.sizeof(st)):
        return None
    return int(st.ControlMask), int(st.StateMask)


def set_power_throttling(handle: int, control_mask: int, state_mask: int) -> None:
    """SetProcessInformation(ProcessPowerThrottling, {1, control_mask, state_mask})."""
    k32 = _dll("kernel32")
    st = PROCESS_POWER_THROTTLING_STATE(Version=PROCESS_POWER_THROTTLING_CURRENT_VERSION,
                                        ControlMask=int(control_mask), StateMask=int(state_mask))
    k32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                          wintypes.DWORD]
    if not k32.SetProcessInformation(handle, PROCESS_POWER_THROTTLING_CLASS, ctypes.byref(st),
                                     ctypes.sizeof(st)):
        raise _err("SetProcessInformation(ProcessPowerThrottling)")


# ── Console control (Ctrl+C / Ctrl+Break / close / logoff / shutdown) ─────────

_HANDLER_ROUTINE = None      # keep the ctypes callback alive


def set_console_ctrl_handler(callback) -> bool:
    """
    Register callback(event) → bool for console events. Returns False when
    there is no console or the call failed (pythonw, services): the named stop
    event covers those.
    """
    global _HANDLER_ROUTINE
    k32 = _dll("kernel32")
    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
    routine = proto(lambda ev: bool(callback(int(ev))))
    k32.SetConsoleCtrlHandler.argtypes = [proto, wintypes.BOOL]
    if not k32.SetConsoleCtrlHandler(routine, True):
        return False
    _HANDLER_ROUTINE = routine
    return True
