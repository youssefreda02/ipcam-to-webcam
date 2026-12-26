"""Feeds the Windows 11 virtual camera "IPCam Webcam" (vcam/ipcam_vcam.dll).

The camera's media source runs inside Windows' Frame Server service and creates
the shared memory below when an app opens the camera; this side attaches to it
and writes every frame as BGRA and NV12. Layout must match ipcam_vcam.cpp.
"""
from __future__ import annotations

import ctypes
import os
import sys
import time
import winreg
from ctypes import wintypes

MAP_NAME = "Global\\IPCamWebcam_Frames_v1"
W, H = 640, 480
RGB_BYTES, NV12_BYTES = W * H * 4, W * H * 3 // 2
SLOT_BYTES = ((RGB_BYTES + NV12_BYTES) + 4095) & ~4095
SLOTS, DATA_OFFSET = 3, 4096
MAP_BYTES = DATA_OFFSET + SLOTS * SLOT_BYTES
MAGIC = 0x57435049
CLSID = "{E57C0C87-DC92-4101-8E6E-080E7CC0E0E6}"
NAME = "IPCam Webcam"

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.OpenFileMappingW.restype = wintypes.HANDLE
_k32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
_k32.MapViewOfFile.restype = ctypes.c_void_p
_k32.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
_k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
_k32.GetTickCount64.restype = ctypes.c_ulonglong


class _Header(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("magic", ctypes.c_uint32), ("version", ctypes.c_uint32), ("width", ctypes.c_uint32),
                ("height", ctypes.c_uint32), ("seq", ctypes.c_uint32), ("slots", ctypes.c_uint32),
                ("slotBytes", ctypes.c_uint32), ("dataOffset", ctypes.c_uint32), ("writeTick", ctypes.c_uint64)]


def supported() -> bool:
    """The virtual camera API exists from Windows 11 (build 22000)."""
    return sys.getwindowsversion().build >= 22000


def installed() -> bool:
    """Source registered for the whole PC and the camera itself created."""
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Classes\CLSID\{CLSID}\InprocServer32",
                            0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            dll = winreg.QueryValueEx(k, "")[0]
        res = os.path.join(os.path.dirname(dll), "vcam_result.txt")
        if not os.path.exists(dll):
            return False
        with open(res, encoding="ascii", errors="ignore") as f:
            return f.read().startswith("install 0x00000000")
    except OSError:
        return False


def install_lines(src_dir: str, dst_dir: str, sysroot: str) -> list[str]:
    """cmd lines for the admin installer: copy, register the source, create the camera."""
    dll = os.path.join(dst_dir, "ipcam_vcam.dll")
    return [f'if not exist "{dll}" copy /y "{os.path.join(src_dir, "ipcam_vcam.dll")}" "{dst_dir}\\" >nul || exit /b 5',
            f'icacls "{dst_dir}" /grant *S-1-1-0:(OI)(CI)RX /T >nul',
            f'"{sysroot}\\System32\\regsvr32.exe" /s "{dll}" || exit /b 6',
            f'"{sysroot}\\System32\\rundll32.exe" "{dll}",Install {NAME}']


class FrameWriter:
    def __init__(self):
        self._h = None
        self._addr = None
        self._hdr = None
        self._buf = None
        self._next_try = 0.0

    def _open(self) -> bool:
        now = time.monotonic()
        if now < self._next_try:
            return False
        self._next_try = now + 0.1   # the camera's memory appears when an app opens it
        h = _k32.OpenFileMappingW(0x0002 | 0x0004, False, MAP_NAME)  # FILE_MAP_WRITE | FILE_MAP_READ
        if not h:
            return False
        addr = _k32.MapViewOfFile(h, 0x0002 | 0x0004, 0, 0, MAP_BYTES)
        if not addr:
            _k32.CloseHandle(h)
            return False
        hdr = _Header.from_address(addr)
        if hdr.magic != MAGIC or hdr.width != W or hdr.height != H or hdr.slotBytes != SLOT_BYTES:
            _k32.UnmapViewOfFile(addr)
            _k32.CloseHandle(h)
            return False
        import numpy as np
        self._h, self._addr, self._hdr = h, addr, hdr
        self._buf = np.ctypeslib.as_array((ctypes.c_uint8 * MAP_BYTES).from_address(addr))
        return True

    @property
    def attached(self) -> bool:
        return self._hdr is not None

    def write(self, frame_bgr) -> bool:
        """frame_bgr must be 640x480 BGR (uint8)."""
        if self._hdr is None and not self._open():
            return False
        import cv2
        import numpy as np
        hdr, buf = self._hdr, self._buf
        k = (hdr.seq + 1) % SLOTS
        base = DATA_OFFSET + k * SLOT_BYTES
        buf[base:base + RGB_BYTES] = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2BGRA).reshape(-1)
        yuv = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2YUV_I420).reshape(-1)
        nv = buf[base + RGB_BYTES:base + RGB_BYTES + NV12_BYTES]
        nv[:W * H] = yuv[:W * H]
        uv = nv[W * H:].reshape(H // 2, W)
        q = W * H // 4
        uv[:, 0::2] = yuv[W * H:W * H + q].reshape(H // 2, W // 2)
        uv[:, 1::2] = yuv[W * H + q:].reshape(H // 2, W // 2)
        hdr.writeTick = _k32.GetTickCount64()
        hdr.seq = hdr.seq + 1
        return True

    def close(self) -> None:
        if self._addr:
            self._buf = None
            self._hdr = None
            _k32.UnmapViewOfFile(self._addr)
            _k32.CloseHandle(self._h)
            self._addr = self._h = None
