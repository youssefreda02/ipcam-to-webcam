"""Cameras plugged into this PC (DirectShow), and the picture modes each one offers.

The order is the same one OpenCV's DirectShow backend uses, so `index` can be passed
to cv2.VideoCapture(index, cv2.CAP_DSHOW). Virtual cameras (our own "IPCam Webcam",
OBS Virtual Camera, Windows phone cameras ...) are marked `virtual` so they are never
offered as a source: reading our own output back would loop.
"""
from __future__ import annotations

import ctypes
import re
import uuid
from ctypes import POINTER, byref, c_int, c_long, c_ubyte, c_ulong, c_ushort, c_void_p, c_wchar_p

_ole32 = ctypes.OleDLL("ole32")
_oleaut = ctypes.WinDLL("oleaut32")
_ole32.CoTaskMemFree.restype = None
_ole32.CoTaskMemFree.argtypes = [c_void_p]


class GUID(ctypes.Structure):
    _fields_ = [("Data1", c_ulong), ("Data2", c_ushort), ("Data3", c_ushort), ("Data4", c_ubyte * 8)]

    def __eq__(self, other):
        return bytes(self) == bytes(other)


def _guid(s: str) -> GUID:
    return GUID.from_buffer_copy(uuid.UUID(s).bytes_le)


CLSID_SystemDeviceEnum = _guid("62BE5D10-60EB-11d0-BD3B-00A0C911CE86")
IID_ICreateDevEnum = _guid("29840822-5B84-11D0-BD3B-00A0C911CE86")
CLSID_VideoInputDeviceCategory = _guid("860BB310-5D01-11d0-BD3B-00A0C911CE86")
IID_IPropertyBag = _guid("55272A00-42CB-11CE-8135-00AA004BB851")
IID_IBaseFilter = _guid("56a86895-0ad4-11ce-b03a-0020af0ba770")
IID_IAMStreamConfig = _guid("C6E13340-30AC-11d0-A18C-00A0C9118956")
IID_IKsPropertySet = _guid("31EFAC30-515C-11d0-A9AA-00AA0061BE93")
AMPROPSETID_Pin = _guid("9B00F101-1567-11d1-B3F1-00AA003761C5")
PIN_CATEGORY_CAPTURE = _guid("fb6c4281-0353-11d1-905f-0000c0cc16ba")
FORMAT_VideoInfo = _guid("05589f80-c356-11ce-bf01-00aa0055595a")
FORMAT_VideoInfo2 = _guid("F72A76A0-EB0A-11d0-ACE4-0000C0CC16BA")

# names of virtual cameras that have no tell-tale device path
VIRTUAL_NAMES = ("ipcam webcam", "obs virtual camera", "obs-camera", "vcamsample", "unity video capture",
                 "virtual cam", "virtual webcam", "windows virtual camera", "xsplit", "manycam", "snap camera")


class _Variant(ctypes.Structure):
    _fields_ = [("vt", c_ushort), ("r1", c_ushort), ("r2", c_ushort), ("r3", c_ushort),
                ("val", c_void_p), ("pad", c_void_p)]


class _MediaType(ctypes.Structure):   # AM_MEDIA_TYPE
    _fields_ = [("majortype", GUID), ("subtype", GUID), ("bFixedSizeSamples", c_long),
                ("bTemporalCompression", c_long), ("lSampleSize", c_ulong), ("formattype", GUID),
                ("pUnk", c_void_p), ("cbFormat", c_ulong), ("pbFormat", c_void_p)]


def _com(ptr, index: int, argtypes, *args) -> int:
    """Call method number `index` of a COM interface pointer; returns the HRESULT."""
    vtbl = ctypes.cast(c_void_p(ptr), POINTER(c_void_p))[0]
    fn = ctypes.cast(c_void_p(vtbl), POINTER(c_void_p))[index]
    return ctypes.WINFUNCTYPE(c_long, c_void_p, *argtypes)(fn)(ptr, *args)


def _release(ptr) -> None:
    if ptr:
        _com(ptr, 2, [])


def _qi(ptr, iid: GUID):
    out = c_void_p()
    hr = _com(ptr, 0, [POINTER(GUID), POINTER(c_void_p)], byref(iid), byref(out))
    return out.value if hr >= 0 else None


def _read_prop(bag, name: str) -> str:
    v = _Variant()
    hr = _com(bag, 3, [c_wchar_p, POINTER(_Variant), c_void_p], name, byref(v), None)
    if hr < 0:
        return ""
    try:
        return ctypes.wstring_at(v.val) if v.vt == 8 and v.val else ""   # VT_BSTR
    finally:
        _oleaut.VariantClear(byref(v))


def is_virtual(name: str, path: str) -> bool:
    n = name.lower()
    if not path:                              # software filter (OBS, Unity Capture ...)
        return True
    if "vcamdevapi" in path.lower():          # Windows 11 virtual cameras (ours, phone link ...)
        return True
    return any(v in n for v in VIRTUAL_NAMES)


def _pin_is_capture(pin) -> bool:
    ks = _qi(pin, IID_IKsPropertySet)
    if not ks:
        return False
    try:
        cat, got = GUID(), c_ulong()
        hr = _com(ks, 4, [POINTER(GUID), c_ulong, c_void_p, c_ulong, c_void_p, c_ulong, POINTER(c_ulong)],
                  byref(AMPROPSETID_Pin), 0, None, 0, byref(cat), ctypes.sizeof(cat), byref(got))
        return hr >= 0 and cat == PIN_CATEGORY_CAPTURE
    finally:
        _release(ks)


def _fourcc(code: int) -> str:
    if code in (0, 3):
        return "RGB"
    return bytes((code >> s) & 0xFF for s in (0, 8, 16, 24)).decode("ascii", "replace")


def _stream_modes(cfg) -> list[tuple[int, int, float, str]]:
    count, size = c_int(), c_int()
    if _com(cfg, 5, [POINTER(c_int), POINTER(c_int)], byref(count), byref(size)) < 0:
        return []
    caps = (c_ubyte * max(size.value, 128))()
    modes = []
    for i in range(count.value):
        pmt = POINTER(_MediaType)()
        if _com(cfg, 6, [c_int, POINTER(POINTER(_MediaType)), c_void_p], i, byref(pmt), caps) < 0 or not pmt:
            continue
        mt = pmt.contents
        try:
            if mt.pbFormat and mt.formattype in (FORMAT_VideoInfo, FORMAT_VideoInfo2):
                bmi = 48 if mt.formattype == FORMAT_VideoInfo else 72
                fmt = ctypes.string_at(mt.pbFormat, mt.cbFormat)
                avg = int.from_bytes(fmt[40:48], "little", signed=True)
                w = int.from_bytes(fmt[bmi + 4:bmi + 8], "little", signed=True)
                h = abs(int.from_bytes(fmt[bmi + 8:bmi + 12], "little", signed=True))
                comp = int.from_bytes(fmt[bmi + 16:bmi + 20], "little")
                min_iv = int.from_bytes(bytes(caps[104:112]), "little", signed=True)
                iv = min(x for x in (min_iv, avg, 10 ** 9) if x > 0)
                if w > 0 and h > 0:
                    modes.append((w, h, round(1e7 / iv, 2), _fourcc(comp)))
        finally:
            if mt.cbFormat and mt.pbFormat:
                _ole32.CoTaskMemFree(mt.pbFormat)
            _release(mt.pUnk)
            _ole32.CoTaskMemFree(pmt)
    return sorted(set(modes), key=lambda m: (-m[0] * m[1], -m[2]))


def _filter_modes(moniker) -> list[tuple[int, int, float, str]]:
    filt = c_void_p()
    if _com(moniker, 8, [c_void_p, c_void_p, POINTER(GUID), POINTER(c_void_p)],
            None, None, byref(IID_IBaseFilter), byref(filt)) < 0 or not filt.value:
        return []
    fallback, found = [], []
    try:
        pins = c_void_p()
        if _com(filt.value, 10, [POINTER(c_void_p)], byref(pins)) < 0:
            return []
        try:
            while True:
                pin, got = c_void_p(), c_ulong()
                if _com(pins.value, 3, [c_ulong, POINTER(c_void_p), POINTER(c_ulong)],
                        1, byref(pin), byref(got)) != 0 or not got.value:
                    break
                try:
                    d = c_int()
                    _com(pin.value, 9, [POINTER(c_int)], byref(d))
                    if d.value != 1:      # output pins only
                        continue
                    cfg = _qi(pin.value, IID_IAMStreamConfig)
                    if not cfg:
                        continue
                    try:
                        if _pin_is_capture(pin.value):
                            found = _stream_modes(cfg)
                            break
                        if not fallback:
                            fallback = _stream_modes(cfg)
                    finally:
                        _release(cfg)
                finally:
                    _release(pin.value)
        finally:
            _release(pins.value)
    finally:
        _release(filt.value)
    return found or fallback


def list_cameras(modes_for: str | None = None) -> list[dict]:
    """Every DirectShow video input, in OpenCV's order:
    {index, name, path, virtual, modes}. Modes are read only for the camera whose
    path (or name) equals `modes_for`, because that has to load the camera's driver."""
    try:
        hr = _ole32.CoInitializeEx(None, 0x2)   # apartment threaded; S_FALSE if already done
    except OSError:
        hr = -1                                 # thread already in another COM mode: fine
    out: list[dict] = []
    devenum = c_void_p()
    try:
        _ole32.CoCreateInstance(byref(CLSID_SystemDeviceEnum), None, 1, byref(IID_ICreateDevEnum),
                                byref(devenum))
        enum = c_void_p()
        r = _com(devenum.value, 3, [POINTER(GUID), POINTER(c_void_p), c_ulong],
                 byref(CLSID_VideoInputDeviceCategory), byref(enum), 0)
        if r != 0 or not enum.value:      # S_FALSE: no cameras at all
            return out
        try:
            while True:
                mon, got = c_void_p(), c_ulong()
                if _com(enum.value, 3, [c_ulong, POINTER(c_void_p), POINTER(c_ulong)],
                        1, byref(mon), byref(got)) != 0 or not got.value:
                    break
                try:
                    bag = c_void_p()
                    name = path = ""
                    if _com(mon.value, 9, [c_void_p, c_void_p, POINTER(GUID), POINTER(c_void_p)],
                            None, None, byref(IID_IPropertyBag), byref(bag)) >= 0 and bag.value:
                        try:
                            name = _read_prop(bag.value, "FriendlyName") or _read_prop(bag.value, "Description")
                            path = _read_prop(bag.value, "DevicePath")
                        finally:
                            _release(bag.value)
                    cam = {"index": len(out), "name": name or f"Camera {len(out) + 1}", "path": path,
                           "virtual": is_virtual(name, path), "modes": []}
                    if modes_for and modes_for in (path, name):
                        try:
                            cam["modes"] = _filter_modes(mon.value)
                        except OSError:
                            pass
                    out.append(cam)
                finally:
                    _release(mon.value)
        finally:
            _release(enum.value)
    except OSError:
        pass
    finally:
        _release(devenum.value)
        if hr in (0, 1):
            _ole32.CoUninitialize()
    return out


PREFERRED = {"NV12": 0, "YUY2": 1, "MJPG": 2}


def best_mode(modes, max_w: int = 1920, max_h: int = 1080, min_fps: float = 29.0):
    """Largest picture (up to 1080p) that still runs at 30 fps; uncompressed wins a tie
    (no decoding = less delay). Falls back to the fastest mode if none reaches 30 fps."""
    ok = [m for m in modes if m[0] <= max_w and m[1] <= max_h]
    if not ok:
        ok = list(modes)
    if not ok:
        return None
    fast = [m for m in ok if m[2] >= min_fps]
    if fast:
        return min(fast, key=lambda m: (-m[0] * m[1], PREFERRED.get(m[3], 3), -m[2]))
    return min(ok, key=lambda m: (-m[2], -m[0] * m[1], PREFERRED.get(m[3], 3)))


def _vidpid(path: str) -> str:
    m = re.search(r"vid_[0-9a-f]{4}&pid_[0-9a-f]{4}", path.lower())
    return m.group(0) if m else ""


def find(cams: list[dict], path: str, name: str) -> dict | None:
    """The saved camera in a fresh list: by device path first; if that changed (another
    USB port), by name, but only when that is not ambiguous (two cameras of one model)."""
    for c in cams:
        if path and c["path"].lower() == path.lower():
            return c
    named = [c for c in cams if name and c["name"] == name]
    real = [c for c in named if not c["virtual"]]
    vp = _vidpid(path)
    if len(real) == 1:     # same name; refuse a different model that shares a generic name
        return real[0] if not (vp and _vidpid(real[0]["path"]) and _vidpid(real[0]["path"]) != vp) else None
    if len(real) > 1:
        same = [c for c in real if vp and _vidpid(c["path"]) == vp]
        return same[0] if len(same) == 1 else None
    return named[0] if len(named) == 1 else None     # a virtual camera picked on purpose (tests)


CONSENT = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\webcam"


def _consent(root, sub: str) -> str:
    import winreg
    try:
        with winreg.OpenKey(root, sub) as k:
            return str(winreg.QueryValueEx(k, "Value")[0])
    except OSError:
        return ""


def privacy_block() -> str:
    """Which Windows privacy switch blocks cameras for desktop programs, or ""."""
    import winreg
    if _consent(winreg.HKEY_LOCAL_MACHINE, CONSENT) == "Deny":
        return "camera access is turned off for this whole PC (Settings > Privacy & security > Camera)"
    if _consent(winreg.HKEY_CURRENT_USER, CONSENT) == "Deny":
        return "Camera access is turned off (Settings > Privacy & security > Camera)"
    if _consent(winreg.HKEY_CURRENT_USER, CONSENT + r"\NonPackaged") == "Deny":
        return '"Let desktop apps access your camera" is turned off (Settings > Privacy & security > Camera)'
    return ""


if __name__ == "__main__":
    for c in list_cameras():
        print(c["index"], repr(c["name"]), "virtual" if c["virtual"] else "REAL", c["path"])
        if not c["virtual"] or c["name"].lower().startswith("obs"):
            ms = list_cameras(modes_for=c["path"] or c["name"])[c["index"]]["modes"]
            print("    best:", best_mode(ms), " modes:", ms[:12])
