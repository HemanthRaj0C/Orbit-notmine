"""
orbit_platform/windows/audio.py
───────────────────────────────
Which processes are playing sound, from WASAPI audio sessions, with plain
ctypes COM calls (no pycaw / comtypes dependency).

For every active render endpoint:
  IMMDeviceEnumerator.EnumAudioEndpoints(eRender, DEVICE_STATE_ACTIVE)
  → IMMDevice.Activate(IAudioSessionManager2)
  → IAudioSessionManager2.GetSessionEnumerator()
  → each IAudioSessionControl: GetState() == AudioSessionStateActive
    (a stream is playing; paused/stopped sessions are "Inactive")
  → QueryInterface(IAudioSessionControl2).GetProcessId()

The system-sounds session (pid 0) is ignored. COM is initialised once per
calling thread (multithreaded apartment). The module imports on any OS; the
COM calls only run on Windows. Every interface is Released in a finally block.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import uuid
from ctypes import POINTER, byref, c_int, c_long, c_uint, c_ulong, c_void_p
from ctypes import wintypes

CLSCTX_ALL = 0x17
E_RENDER = 0
DEVICE_STATE_ACTIVE = 0x1
AUDIO_SESSION_STATE_ACTIVE = 1
RPC_E_CHANGED_MODE = -2147417850          # 0x80010106: COM already initialised as STA (still usable)


class GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_ushort), ("Data3", ctypes.c_ushort),
                ("Data4", ctypes.c_ubyte * 8)]


def _guid(text: str) -> GUID:
    return GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


CLSID_MMDeviceEnumerator = _guid("BCDE0395-E52F-467C-8E3D-C4579291692E")
IID_IMMDeviceEnumerator = _guid("A95664D2-9614-4F35-A746-DE8DB63617E6")
IID_IAudioSessionManager2 = _guid("77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F")
IID_IAudioSessionControl2 = _guid("BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D")

_tls = threading.local()


def _ole32():
    return ctypes.WinDLL("ole32", use_last_error=True)


def _co_init() -> None:
    if getattr(_tls, "com", False):
        return
    hr = _ole32().CoInitializeEx(None, 0)          # COINIT_MULTITHREADED
    if hr < 0 and hr != RPC_E_CHANGED_MODE:
        raise OSError(hr, f"CoInitializeEx failed (HRESULT {hr & 0xFFFFFFFF:#x})")
    _tls.com = True


def _method(ptr: c_void_p, index: int, *argtypes):
    """The index-th vtable entry of a COM interface pointer, as a callable(ptr, *args)."""
    vtbl = ctypes.cast(ptr, POINTER(POINTER(c_void_p)))[0]
    return ctypes.WINFUNCTYPE(c_long, c_void_p, *argtypes)(vtbl[index])


def _release(ptr: c_void_p) -> None:
    if ptr and ptr.value:
        vtbl = ctypes.cast(ptr, POINTER(POINTER(c_void_p)))[0]
        ctypes.WINFUNCTYPE(c_ulong, c_void_p)(vtbl[2])(ptr)


def _check(hr: int, what: str) -> None:
    if hr < 0:
        raise OSError(hr, f"{what} failed (HRESULT {hr & 0xFFFFFFFF:#x})")


def _session_pids(mgr: c_void_p, out: set[int]) -> None:
    senum = c_void_p()
    _check(_method(mgr, 5, POINTER(c_void_p))(mgr, byref(senum)), "GetSessionEnumerator")
    try:
        n = c_int(0)
        _check(_method(senum, 3, POINTER(c_int))(senum, byref(n)), "IAudioSessionEnumerator.GetCount")
        for j in range(n.value):
            ctl = c_void_p()
            if _method(senum, 4, c_int, POINTER(c_void_p))(senum, j, byref(ctl)) < 0:
                continue
            try:
                state = c_int(0)
                if _method(ctl, 3, POINTER(c_int))(ctl, byref(state)) < 0 \
                        or state.value != AUDIO_SESSION_STATE_ACTIVE:
                    continue
                ctl2 = c_void_p()
                if _method(ctl, 0, POINTER(GUID), POINTER(c_void_p))(
                        ctl, byref(IID_IAudioSessionControl2), byref(ctl2)) < 0:
                    continue
                try:
                    pid = wintypes.DWORD(0)
                    # AUDCLNT_S_NO_SINGLE_PROCESS is a success code: pid is still the creator.
                    if _method(ctl2, 14, POINTER(wintypes.DWORD))(ctl2, byref(pid)) >= 0 and pid.value:
                        out.add(int(pid.value))
                finally:
                    _release(ctl2)
            finally:
                _release(ctl)
    finally:
        _release(senum)


def active_session_pids() -> set[int]:
    """PIDs with an active WASAPI render session. Raises OSError if WASAPI can't be queried."""
    if sys.platform != "win32":
        raise OSError("WASAPI is only available on Windows")
    _co_init()
    pids: set[int] = set()
    enum = c_void_p()
    ole32 = _ole32()
    ole32.CoCreateInstance.argtypes = [POINTER(GUID), c_void_p, wintypes.DWORD, POINTER(GUID),
                                       POINTER(c_void_p)]
    ole32.CoCreateInstance.restype = c_long
    _check(ole32.CoCreateInstance(byref(CLSID_MMDeviceEnumerator), None, CLSCTX_ALL,
                                  byref(IID_IMMDeviceEnumerator), byref(enum)),
           "CoCreateInstance(MMDeviceEnumerator)")
    try:
        coll = c_void_p()
        _check(_method(enum, 3, c_int, wintypes.DWORD, POINTER(c_void_p))(
            enum, E_RENDER, DEVICE_STATE_ACTIVE, byref(coll)), "EnumAudioEndpoints")
        try:
            count = c_uint(0)
            _check(_method(coll, 3, POINTER(c_uint))(coll, byref(count)), "IMMDeviceCollection.GetCount")
            for i in range(count.value):
                dev = c_void_p()
                if _method(coll, 4, c_uint, POINTER(c_void_p))(coll, i, byref(dev)) < 0:
                    continue
                try:
                    mgr = c_void_p()
                    if _method(dev, 3, POINTER(GUID), wintypes.DWORD, c_void_p, POINTER(c_void_p))(
                            dev, byref(IID_IAudioSessionManager2), CLSCTX_ALL, None, byref(mgr)) < 0:
                        continue
                    try:
                        _session_pids(mgr, pids)
                    finally:
                        _release(mgr)
                finally:
                    _release(dev)
        finally:
            _release(coll)
    finally:
        _release(enum)
    return pids


def available() -> tuple[bool, str | None]:
    """(True, None) if WASAPI sessions can be listed here, else (False, reason)."""
    if sys.platform != "win32":
        return False, "WASAPI needs Windows"
    try:
        active_session_pids()
    except Exception as exc:
        return False, f"WASAPI session query failed: {exc}"
    return True, None
