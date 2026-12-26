"""IPCam to Webcam: any camera (USB webcam, or Wi-Fi / IP camera over RTSP) as a
zoomable, low-delay webcam on Windows.

The picture goes into the Windows 11 camera "IPCam Webcam" (seen by every app like a
USB webcam) and into "OBS Virtual Camera" (older DirectShow-only device). OBS itself
does not need to run or be installed.

    IPCamWebcam.exe              open the window
    IPCamWebcam.exe --autostart  start minimized and connect (used by "Start with Windows")
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import platform
import shutil
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.parse
import winreg
from ctypes import wintypes
from tkinter import ttk

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from bridge import Bridge, clamp_centre, fit, mode_label, reason_of, view_rect  # noqa: E402
from switcher import decide, other_should_run, steady  # noqa: E402
from discover import find_camera  # noqa: E402
import camera_list  # noqa: E402
import win11cam  # noqa: E402

APP = "IPCam to Webcam"
VERSION = "0.3.0"
CAM_NAME = win11cam.NAME if win11cam.supported() else "OBS Virtual Camera"
RUN_NAME = "IPCamWebcam"
DATA = os.path.join(os.environ.get("APPDATA", HERE), "IPCamWebcam")
CFG = os.path.join(DATA, "config.json")
LOG = os.path.join(DATA, "log.txt")
OBS_CLSID = "{A3FCE0F5-3493-419F-958A-ABA1250EC20B}"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
BUNDLE = getattr(sys, "_MEIPASS", HERE)
SHOW_ALL = "--all-cameras" in sys.argv     # testing: also offer virtual cameras (never our own)

# RTSP paths per brand. Only TP-Link Tapo (C200) has been tested; the others
# follow the vendors' published URL formats.
PRESETS = [
    ("TP-Link Tapo - fast (sub stream)", "stream2"),
    ("TP-Link Tapo - HD (main stream)", "stream1"),
    ("Hikvision - sub stream", "Streaming/Channels/102"),
    ("Hikvision - main stream", "Streaming/Channels/101"),
    ("Dahua / Amcrest / Imou - sub stream", "cam/realmonitor?channel=1&subtype=1"),
    ("Dahua / Amcrest / Imou - main stream", "cam/realmonitor?channel=1&subtype=0"),
    ("Reolink - sub stream", "h264Preview_01_sub"),
    ("Reolink - main stream", "h264Preview_01_main"),
    ("Other (type the path)", ""),
]

ZOOM_STEPS = [1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 3.5, 4.0]
USB_OUT = ((640, 480), 30)     # what "IPCam Webcam" carries


def zoom_factor(label) -> float:
    """1.5, "1.5x" or the old "1x (no zoom)" labels; anything else is 1x."""
    try:
        z = float(str(label).split("x")[0])
    except ValueError:
        return 1.0
    return min(max(z, 1.0), ZOOM_STEPS[-1]) if math.isfinite(z) else 1.0


# What the virtual webcam offers for a Wi-Fi camera: (label, size or None = camera's own, fps)
OUTPUTS = [
    ("640x480 at 30 fps - most compatible", (640, 480), 30),
    ("1280x720 at 30 fps", (1280, 720), 30),
    ("Camera's own size at 60 fps - lowest delay", None, 60),
]

# warm palette
BG, PANEL, PANEL2, FG, MUTED, DARK = "#1c1712", "#2a221b", "#3a2f25", "#f3e9dc", "#b9a894", "#1c1712"
ACCENT, ACCENT2, OK, BAD = "#e8833a", "#f09a55", "#9bc46b", "#e0604a"
F_TITLE = ("Segoe UI", 18, "bold")
F_HEAD = ("Segoe UI", 13, "bold")
F_BTN = ("Segoe UI", 12, "bold")
F_BIG = ("Segoe UI", 22, "bold")
F_TEXT = ("Segoe UI", 12)
F_SMALL = ("Segoe UI", 10)
PREV_W, PREV_H = 480, 360


# ---------------------------------------------------------------- small helpers
def log(msg: str) -> None:
    os.makedirs(DATA, exist_ok=True)
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > 1_000_000:
            os.replace(LOG, LOG + ".old")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data: bytes, protect: bool) -> bytes:
    """Windows DPAPI: only this Windows user on this PC can read it back."""
    crypt = ctypes.windll.crypt32
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in, blob_out = _Blob(len(data), buf), _Blob()
    fn = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    if not fn(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise OSError("DPAPI failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


DEFAULTS = {"user": "", "password": "", "ip": "", "ip_manual": "", "path": "stream2", "autostart": False,
            "cx": 0.5, "cy": 0.5, "zoom_level": 1.0, "output": OUTPUTS[0][0], "chosen": None, "other": None}
TEXT_KEYS = ("user", "password", "ip", "ip_manual", "path", "output")
OLD_KEYS = ("source", "usb_name", "usb_path", "fallback", "zoom")


def _clean_spec(spec):
    """A remembered camera: {"source": "usb", "usb_name", "usb_path", "worked"} or
    {"source": "wifi", "worked"}; "worked" = it has shown a real picture before."""
    if not isinstance(spec, dict) or spec.get("source") not in ("usb", "wifi"):
        return None
    worked = spec.get("worked") is True
    if spec["source"] == "wifi":
        return {"source": "wifi", "worked": worked}
    name, path = spec.get("usb_name"), spec.get("usb_path", "")
    if not isinstance(name, str) or not isinstance(path, str) or not name:
        return None
    return {"source": "usb", "usb_name": name, "usb_path": path, "worked": worked}


def spec_key(spec) -> str:
    if not spec:
        return ""
    if spec["source"] == "wifi":
        return "wifi"
    return "usb:" + (spec.get("usb_path", "").lower() or "name:" + spec.get("usb_name", ""))


def clean_cfg(raw) -> dict:
    """Every setting with the right type; anything odd goes back to its default, so a
    damaged settings file can never stop the app from starting."""
    r = raw if isinstance(raw, dict) else {}
    cfg = dict(DEFAULTS)
    cfg.update(r)
    for k in TEXT_KEYS:
        if not isinstance(cfg.get(k), str):
            cfg[k] = DEFAULTS[k]
    cfg["autostart"] = cfg.get("autostart") is True
    for k in ("cx", "cy"):
        try:
            v = float(cfg[k])
            cfg[k] = min(max(v, 0.0), 1.0) if math.isfinite(v) else 0.5
        except (TypeError, ValueError):
            cfg[k] = 0.5
    cfg["zoom_level"] = zoom_factor(r["zoom_level"] if "zoom_level" in r else r.get("zoom", 1.0))
    if cfg.get("output") not in [o[0] for o in OUTPUTS]:
        cfg["output"] = OUTPUTS[0][0]
    if "chosen" not in r:    # older versions remembered one camera ("source"), maybe a "fallback"
        if r.get("source") == "usb" and isinstance(r.get("usb_name"), str) and r["usb_name"]:
            path = r.get("usb_path") if isinstance(r.get("usb_path"), str) else ""
            cfg["chosen"] = {"source": "usb", "usb_name": r["usb_name"], "usb_path": path, "worked": True}
        elif r.get("source") == "wifi" or (not r.get("source") and isinstance(r.get("user"), str) and r["user"]):
            cfg["chosen"] = {"source": "wifi", "worked": True}
        if isinstance(r.get("fallback"), dict):
            cfg["other"] = dict(r["fallback"], worked=True)
    cfg["chosen"] = _clean_spec(cfg.get("chosen"))
    cfg["other"] = _clean_spec(cfg.get("other"))
    if cfg["other"] and spec_key(cfg["other"]) == spec_key(cfg["chosen"]):
        cfg["other"] = None
    for k in OLD_KEYS:
        cfg.pop(k, None)
    if not isinstance(cfg.get("password_dpapi", ""), str):
        cfg.pop("password_dpapi", None)
    return cfg


def _read_json(path: str):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("not a settings object")
    return data


def load_cfg() -> dict:
    fresh = not os.path.exists(CFG)
    raw = {}
    if not fresh:
        try:
            raw = _read_json(CFG)
        except (OSError, ValueError) as e:
            keep = CFG + time.strftime(".broken-%Y%m%d-%H%M%S")
            try:
                shutil.copy2(CFG, keep)
            except OSError:
                pass
            log(f"settings file unreadable ({e}); kept a copy, using the backup")
            try:
                raw = _read_json(CFG + ".bak")
            except (OSError, ValueError):
                raw = {}
    cfg = clean_cfg(raw)
    cfg["_fresh"] = fresh
    blob = cfg.pop("password_dpapi", "")
    if blob:
        try:
            cfg["password"] = _dpapi(bytes.fromhex(blob), False).decode()
        except (OSError, ValueError, UnicodeDecodeError):
            cfg["_password_blob"] = blob     # unreadable here: keep it exactly as it was
    return cfg


def save_cfg(cfg: dict) -> None:
    """Written in one step (temp file, then rename), after keeping the last good file."""
    try:
        os.makedirs(DATA, exist_ok=True)
        out = {k: v for k, v in cfg.items() if k != "password" and not k.startswith("_")}
        if cfg.get("password") or not cfg.get("_password_blob"):
            out["password_dpapi"] = _dpapi(cfg.get("password", "").encode(), True).hex()
        else:
            out["password_dpapi"] = cfg["_password_blob"]
        tmp = CFG + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        try:
            _read_json(CFG)
            shutil.copy2(CFG, CFG + ".bak")
        except (OSError, ValueError):
            pass
        os.replace(tmp, CFG)
    except OSError as e:
        log(f"could not save the settings: {e}")


def vcam_installed() -> bool:
    """Registered (by OBS Studio or by us) and the driver file is really there."""
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf"CLSID\{OBS_CLSID}\InprocServer32") as k:
            path = os.path.expandvars(winreg.QueryValueEx(k, "")[0])
        return os.path.exists(path)
    except OSError:
        return False


def install_vcam_for_user() -> str:
    """Register the bundled OBS virtual-camera driver for this Windows user (no admin)."""
    dll = os.path.join(BUNDLE, "vcam", "obs-virtualcam-module64.dll")
    if not os.path.exists(dll):
        return "the driver file is missing from this app folder"
    advapi = ctypes.windll.advapi32
    advapi.RegOverridePredefKey.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    ctypes.windll.ole32.CoInitialize(None)
    key = winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, r"Software\Classes", 0, winreg.KEY_ALL_ACCESS)
    hkcr = wintypes.HANDLE(0xFFFFFFFF80000000)
    if advapi.RegOverridePredefKey(hkcr, wintypes.HANDLE(key.handle)):
        return "could not redirect the registry"
    try:
        hr = ctypes.WinDLL(dll).DllRegisterServer()
    finally:
        advapi.RegOverridePredefKey(hkcr, None)
    if hr < 0:
        return f"driver refused (0x{hr & 0xFFFFFFFF:08X})"
    # same entries for 32-bit programs, pointing at the 32-bit driver
    dll32 = os.path.join(BUNDLE, "vcam", "obs-virtualcam-module32.dll")
    if os.path.exists(dll32):
        try:
            cat = r"Software\Classes\CLSID\{860BB310-5D01-11d0-BD3B-00A0C911CE86}\Instance" + "\\" + OBS_CLSID
            w64, w32 = winreg.KEY_READ | winreg.KEY_WOW64_64KEY, winreg.KEY_ALL_ACCESS | winreg.KEY_WOW64_32KEY
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, cat, 0, w64) as src, \
                    winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, cat, 0, w32) as dst:
                for name in ("FriendlyName", "CLSID", "FilterData"):
                    val, typ = winreg.QueryValueEx(src, name)
                    winreg.SetValueEx(dst, name, 0, typ, val)
            srv = rf"Software\Classes\CLSID\{OBS_CLSID}"
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, srv, 0, w32) as k:
                winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "OBS Virtual Camera")
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, srv + r"\InprocServer32", 0, w32) as k:
                winreg.SetValueEx(k, "", 0, winreg.REG_SZ, dll32)
                winreg.SetValueEx(k, "ThreadingModel", 0, winreg.REG_SZ, "Both")
        except OSError as e:
            log(f"32-bit registration skipped: {e}")
    return "ok"


CATEGORY = "{860BB310-5D01-11d0-BD3B-00A0C911CE86}"   # DirectShow video input devices
MACHINE_VCAM = os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "IPCamWebcam", "vcam")


def vcam_machine_wide() -> bool:
    """Registered for the whole PC (64- and 32-bit) with the driver file present.
    A per-user registration is not enough for programs that run as administrator:
    Windows never loads per-user COM classes into elevated processes."""
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Classes\CLSID\{OBS_CLSID}\InprocServer32",
                                0, winreg.KEY_READ | view) as k:
                if not os.path.exists(os.path.expandvars(winreg.QueryValueEx(k, "")[0])):
                    return False
        except OSError:
            return False
    return True


def _delete_tree(root, sub: str, view: int) -> None:
    try:
        with winreg.OpenKey(root, sub, 0, winreg.KEY_ALL_ACCESS | view) as k:
            while True:
                try:
                    child = winreg.EnumKey(k, 0)
                except OSError:
                    break
                _delete_tree(root, sub + "\\" + child, view)
        winreg.DeleteKeyEx(root, sub, view, 0)
    except FileNotFoundError:
        pass


def _delete_if_empty(root, sub: str, view: int) -> None:
    try:
        with winreg.OpenKey(root, sub, 0, winreg.KEY_READ | view) as k:
            n_keys, n_vals, _ = winreg.QueryInfoKey(k)
        if n_keys == 0 and n_vals == 0:
            winreg.DeleteKeyEx(root, sub, view, 0)
    except OSError:
        pass


def remove_user_vcam() -> None:
    """Drop the per-user registration. Must happen BEFORE the machine-wide one:
    while these per-user keys exist, Windows writes regsvr32's registration into
    them instead of into HKLM, and programs running as admin still cannot load it."""
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        _delete_tree(winreg.HKEY_CURRENT_USER, rf"Software\Classes\CLSID\{OBS_CLSID}", view)
        _delete_tree(winreg.HKEY_CURRENT_USER, rf"Software\Classes\CLSID\{CATEGORY}\Instance\{OBS_CLSID}", view)
        _delete_if_empty(winreg.HKEY_CURRENT_USER, rf"Software\Classes\CLSID\{CATEGORY}\Instance", view)
        _delete_if_empty(winreg.HKEY_CURRENT_USER, rf"Software\Classes\CLSID\{CATEGORY}", view)


class _ShellExecInfo(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND),
                ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                ("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]


def install_vcam_machine_wide() -> str:
    """Copy the driver to ProgramData and register it for the whole PC, the same way
    OBS Studio's installer does (regsvr32, 64- and 32-bit). One Windows admin prompt."""
    src = os.path.join(BUNDLE, "vcam")
    if not os.path.exists(os.path.join(src, "obs-virtualcam-module64.dll")):
        return "the driver files are missing from this app folder"
    os.makedirs(DATA, exist_ok=True)
    script = os.path.join(DATA, "install_driver.cmd")
    dst, sysroot = MACHINE_VCAM, os.environ.get("SystemRoot", r"C:\Windows")
    lines = ["@echo off", f'mkdir "{dst}" 2>nul']
    for f in ("obs-virtualcam-module64.dll", "obs-virtualcam-module32.dll", "placeholder.png"):
        lines.append(f'if not exist "{dst}\\{f}" copy /y "{src}\\{f}" "{dst}\\" >nul || exit /b 2')
    lines += [f'"{sysroot}\\System32\\regsvr32.exe" /s "{dst}\\obs-virtualcam-module64.dll" || exit /b 3',
              f'"{sysroot}\\SysWOW64\\regsvr32.exe" /s "{dst}\\obs-virtualcam-module32.dll" || exit /b 4']
    if win11cam.supported() and os.path.exists(os.path.join(src, "ipcam_vcam.dll")):
        lines += win11cam.install_lines(src, dst, sysroot)
    lines.append("exit /b 0")
    with open(script, "w", encoding="ascii", errors="replace") as fh:
        fh.write("\r\n".join(lines) + "\r\n")
    had_user_copy = vcam_installed() and not vcam_machine_wide()
    remove_user_vcam()

    def restore(msg: str) -> str:
        if had_user_copy and not vcam_installed():
            install_vcam_for_user()
        return msg

    sei = _ShellExecInfo()
    sei.cbSize, sei.fMask, sei.nShow = ctypes.sizeof(sei), 0x40, 0   # NOCLOSEPROCESS, hidden
    sei.lpVerb, sei.lpFile, sei.lpParameters = "runas", "cmd.exe", f'/c "{script}"'
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)):
        return restore("the Windows admin prompt was cancelled")
    k32 = ctypes.windll.kernel32
    k32.WaitForSingleObject(sei.hProcess, 120_000)
    code = wintypes.DWORD()
    k32.GetExitCodeProcess(sei.hProcess, ctypes.byref(code))
    k32.CloseHandle(sei.hProcess)
    if code.value != 0:
        return restore(f"install step {code.value} failed")
    if not vcam_machine_wide():
        return restore("Windows did not keep the registration")
    remove_user_vcam()   # in case anything was written per-user anyway
    if win11cam.supported() and not win11cam.installed():
        return "the Windows 11 camera could not be created"
    return "ok"


def drivers_ok() -> bool:
    """Everything a webcam app may need is installed for the whole PC."""
    return vcam_machine_wide() and (not win11cam.supported() or win11cam.installed())


def set_autostart(on: bool) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            if getattr(sys, "frozen", False):
                cmd = f'"{sys.executable}" --autostart'
            else:
                pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
                cmd = f'"{pyw}" "{os.path.abspath(__file__)}" --autostart'
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, cmd)
        else:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except OSError:
                pass


def autostart_cmd() -> str:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            return winreg.QueryValueEx(k, RUN_NAME)[0]
    except OSError:
        return ""


def desktop_dir() -> str:
    buf = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf) == 0 and os.path.isdir(buf.value):
        return buf.value          # CSIDL_DESKTOPDIRECTORY (follows OneDrive moves)
    return os.path.join(os.path.expanduser("~"), "Desktop")


def windows_version() -> str:
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as k:
            get = lambda n: str(winreg.QueryValueEx(k, n)[0]) if n else ""  # noqa: E731
            name = get("ProductName")
            try:
                disp = get("DisplayVersion")
            except OSError:
                disp = ""
            build = sys.getwindowsversion().build
            if build >= 22000:
                name = name.replace("Windows 10", "Windows 11")
            return f"{name} {disp} (build {build}.{get('UBR')}), {platform.machine()}"
    except OSError:
        return platform.platform()


def big_button(parent, text, command, primary=False, font=F_BTN, **kw):
    return tk.Button(parent, text=text, command=command, font=font, relief="flat", bd=0, cursor="hand2",
                     bg=ACCENT if primary else PANEL2, fg=DARK if primary else FG,
                     activebackground=ACCENT2 if primary else PANEL, activeforeground=DARK if primary else FG,
                     disabledforeground="#6e6052", padx=12, pady=9, **kw)


# ---------------------------------------------------------------- Wi-Fi settings window
class WifiDialog:
    def __init__(self, app: "App"):
        self.app = app
        cfg = app.cfg
        top = self.top = tk.Toplevel(app.root)
        top.title("Wi-Fi / network camera")
        top.configure(bg=BG)
        top.resizable(False, False)
        top.transient(app.root)
        self.v_user = tk.StringVar(value=cfg["user"])
        self.v_pw = tk.StringVar(value=cfg["password"])
        self.v_ip = tk.StringVar(value=cfg.get("ip_manual") or "auto")
        self.v_path = tk.StringVar(value=cfg.get("path") or "stream2")
        self.v_preset = tk.StringVar(value=next((n for n, p in PRESETS if p == self.v_path.get()), PRESETS[-1][0]))
        self.v_out = tk.StringVar(value=cfg.get("output") if cfg.get("output") in [o[0] for o in OUTPUTS]
                                  else OUTPUTS[0][0])
        pad = dict(padx=14, pady=5)
        lab = dict(bg=BG, fg=FG, font=F_TEXT)
        ent = dict(bg=PANEL, fg=FG, insertbackground=FG, relief="flat", font=F_TEXT, width=26)
        tk.Label(top, text="Wi-Fi / network camera (RTSP)", bg=BG, fg=ACCENT, font=F_HEAD).grid(
            row=0, column=0, columnspan=3, sticky="w", padx=14, pady=(12, 2))
        tk.Label(top, text="On Tapo cameras: the Camera Account set in the Tapo app.", bg=BG, fg=MUTED,
                 font=F_SMALL).grid(row=1, column=0, columnspan=3, sticky="w", padx=14)
        tk.Label(top, text="User name", **lab).grid(row=2, column=0, sticky="w", **pad)
        tk.Entry(top, textvariable=self.v_user, **ent).grid(row=2, column=1, sticky="w", **pad)
        tk.Label(top, text="Password", **lab).grid(row=3, column=0, sticky="w", **pad)
        self.e_pw = tk.Entry(top, textvariable=self.v_pw, show="*", **ent)
        self.e_pw.grid(row=3, column=1, sticky="w", **pad)
        tk.Button(top, text="show", command=self.toggle_pw, bg=PANEL, fg=MUTED, relief="flat",
                  font=F_SMALL).grid(row=3, column=2, sticky="w", padx=(0, 14))
        tk.Label(top, text="Address", **lab).grid(row=4, column=0, sticky="w", **pad)
        tk.Entry(top, textvariable=self.v_ip, **ent).grid(row=4, column=1, sticky="w", **pad)
        tk.Label(top, text="auto = find it", bg=BG, fg=MUTED, font=F_SMALL).grid(row=4, column=2, sticky="w",
                                                                                 padx=(0, 14))
        tk.Label(top, text="Camera type", **lab).grid(row=5, column=0, sticky="w", **pad)
        cb = ttk.Combobox(top, textvariable=self.v_preset, values=[n for n, _ in PRESETS], state="readonly",
                          width=36, font=F_SMALL)
        cb.grid(row=5, column=1, columnspan=2, sticky="w", **pad)
        cb.bind("<<ComboboxSelected>>", self.on_preset)
        tk.Label(top, text="Stream path", **lab).grid(row=6, column=0, sticky="w", **pad)
        tk.Entry(top, textvariable=self.v_path, **ent).grid(row=6, column=1, sticky="w", **pad)
        tk.Label(top, text="Webcam picture", **lab).grid(row=7, column=0, sticky="w", **pad)
        ttk.Combobox(top, textvariable=self.v_out, values=[o[0] for o in OUTPUTS], state="readonly", width=36,
                     font=F_SMALL).grid(row=7, column=1, columnspan=2, sticky="w", **pad)
        row = tk.Frame(top, bg=BG)
        row.grid(row=8, column=0, columnspan=3, sticky="w", padx=14, pady=(10, 4))
        big_button(row, "Connect", self.connect, primary=True, width=12).pack(side="left")
        big_button(row, "Close", top.destroy, width=8).pack(side="left", padx=10)
        self.msg = tk.Label(top, text="", bg=BG, fg=BAD, font=F_SMALL, wraplength=440, justify="left")
        self.msg.grid(row=9, column=0, columnspan=3, sticky="w", padx=14, pady=(0, 12))

    def toggle_pw(self) -> None:
        self.e_pw.config(show="" if self.e_pw.cget("show") else "*")

    def on_preset(self, _event=None) -> None:
        path = dict(PRESETS)[self.v_preset.get()]
        if path:
            self.v_path.set(path)

    def connect(self) -> None:
        path = self.v_path.get().strip().lstrip("/")
        if not path:
            self.msg.config(text="Type the stream path (from the camera's manual), or pick a camera type.")
            return
        ip = self.v_ip.get().strip()
        cfg = self.app.cfg
        cfg.update(user=self.v_user.get().strip(), password=self.v_pw.get(), path=path, output=self.v_out.get(),
                   ip_manual="" if ip.lower() in ("", "auto") else ip)
        cfg.pop("stream", None)
        cfg.pop("_password_blob", None)
        save_cfg(cfg)
        self.top.destroy()
        self.app.wifi_changed()


# ---------------------------------------------------------------- the window
STEP_SECS = 0.2        # how often switcher.decide() is asked
NOTICE_SECS = 30       # how long a one-off message stays on screen


def spec_label(spec) -> str:
    if not spec:
        return "no camera"
    return "the Wi-Fi camera" if spec["source"] == "wifi" else f'"{spec["usb_name"]}"'


def preview_frame(cv2, f):
    """The preview shows exactly what "IPCam Webcam" carries: the same 4:3 crop."""
    return fit(cv2, f, (PREV_W, PREV_H))


def vidpid(path: str) -> str:
    p = path.lower()
    i = p.find("vid_")
    return p[i:i + 17].replace("&", " ") if i >= 0 else ""


def choose_roles(pressed: dict, chosen, other, shown):
    """New (chosen, other) after a camera button is pressed. The pressed camera becomes
    chosen. Other becomes the last camera that worked: the one shown now, else the old
    chosen, else the old other (never the pressed one). A camera keeps its "worked" mark."""
    k = spec_key(pressed)
    known = next((s for s in (chosen, other) if s and spec_key(s) == k), None)
    new_chosen = dict(known) if known else dict(pressed, worked=bool(pressed.get("worked")))
    new_other = next((dict(s) for s in (shown, chosen, other) if s and spec_key(s) != k and s.get("worked")), None)
    return new_chosen, new_other


class App:
    def __init__(self, root: tk.Tk, autostart: bool):
        self.root = root
        self.cfg = load_cfg()
        self.chosen = self.cfg.get("chosen")   # the camera of the last button pressed
        self.other = self.cfg.get("other")     # the last other camera that worked
        self.pool: dict[str, Bridge] = {}      # one worker per camera, by spec_key
        self.shown_key = ""                    # the camera that feeds the webcams
        self.shown_since = 0.0
        self.why = ""
        self.notice = ("", MUTED, 0.0)
        self.wifi_msg = ""
        self.photo = None
        self.cams: list[dict] = []
        self.cam_key = None
        self.first_list = True
        self.closing = False
        self.last_step = 0.0
        self.tick_id = None
        self.report_busy = False
        self.zoom = zoom_factor(self.cfg.get("zoom_level", 1.0))
        self.cx, self.cy = self.cfg["cx"], self.cfg["cy"]

        global PREV_W, PREV_H
        if root.winfo_screenheight() < 800:          # small screens (1366x768 ...)
            PREV_W, PREV_H = 400, 300
        root.title(f"{APP} {VERSION}")
        root.configure(bg=BG)
        root.resizable(False, False)
        root.protocol("WM_DELETE_WINDOW", root.iconify)   # X = minimize; Quit stops it

        head = tk.Frame(root, bg=BG)
        head.grid(row=0, column=0, columnspan=2, sticky="we", padx=16, pady=(10, 2))
        tk.Label(head, text=APP, bg=BG, fg=ACCENT, font=F_TITLE).pack(side="left")
        big_button(head, "Quit", self.quit, width=7).pack(side="right")
        big_button(head, "Save report", self.save_report, width=11).pack(side="right", padx=6)
        self.b_auto = big_button(head, "", self.toggle_autostart, width=21)
        self.b_auto.pack(side="right")

        # ---- left: what apps get, and what is going on
        left = tk.Frame(root, bg=BG)
        left.grid(row=1, column=0, sticky="n", padx=(16, 10), pady=(4, 12))
        tk.Label(left, text=f'What your webcam apps see when they pick "{CAM_NAME}":', bg=BG, fg=MUTED,
                 font=F_SMALL).pack(anchor="w")
        box = tk.Frame(left, bg=PANEL, width=PREV_W, height=PREV_H)
        box.pack(anchor="w")
        box.pack_propagate(False)
        self.preview = tk.Label(box, bg=PANEL, fg=MUTED, font=F_TEXT, text="No picture yet")
        self.preview.pack(fill="both", expand=True)
        self.status = tk.Label(left, text="", bg=BG, fg=MUTED, font=F_TEXT, justify="left",
                               wraplength=PREV_W, anchor="nw", height=4)
        self.status.pack(anchor="w", fill="x", pady=(8, 4))
        self.fix = tk.Frame(left, bg=BG)
        self.fix.pack(anchor="w", fill="x")
        self.b_privacy = big_button(self.fix, "Open Windows camera settings", self.open_privacy, primary=True)
        self.b_drv = big_button(self.fix, "Install the camera driver for all apps (needs admin)",
                                self.install_machine_wide, primary=True)

        # ---- right: three steps
        right = tk.Frame(root, bg=BG)
        right.grid(row=1, column=1, sticky="n", padx=(10, 16), pady=(4, 12))
        self.heading(right, "1   Camera")
        self.cam_frame = tk.Frame(right, bg=BG)
        self.cam_frame.pack(fill="x")
        self.b_wifi_set = big_button(right, "Wi-Fi camera settings", self.open_wifi)

        self.heading(right, "2   Zoom")
        zr = tk.Frame(right, bg=BG)
        zr.pack(anchor="w")
        self.b_zout = big_button(zr, "\u2212", lambda: self.zoom_step(-1), font=F_BIG, width=3)
        self.b_zout.pack(side="left")
        self.l_zoom = tk.Label(zr, text="", bg=BG, fg=FG, font=F_BIG, width=5)
        self.l_zoom.pack(side="left", padx=6)
        self.b_zin = big_button(zr, "+", lambda: self.zoom_step(1), font=F_BIG, width=3)
        self.b_zin.pack(side="left")

        self.heading(right, "3   Move the picture")
        mv = tk.Frame(right, bg=BG)
        mv.pack(anchor="w")
        for text, r, c, d in (("Up", 0, 1, (0, -1)), ("Left", 1, 0, (-1, 0)), ("Right", 1, 2, (1, 0)),
                              ("Down", 2, 1, (0, 1))):
            big_button(mv, text, lambda d=d: self.move(*d), width=7).grid(row=r, column=c, padx=3, pady=3)
        big_button(mv, "Centre", self.centre, width=7).grid(row=1, column=1, padx=3, pady=3)

        self.show_view()
        self.show_autostart()
        self.set_status("Looking for cameras ...", ACCENT)
        if self.cfg.get("autostart"):
            set_autostart(True)      # keep "Start with Windows" pointing at this copy of the app
        if not vcam_installed():
            # first run on this PC: install like OBS's installer would (one admin prompt);
            # if that is refused, fall back to this Windows user only
            root.after(600, lambda: self.install_machine_wide(first_time=True))
        elif not drivers_ok():
            self.b_drv.pack(anchor="w", pady=4)
        if autostart:
            root.iconify()
        self.cam_box = {"cams": None, "stop": threading.Event()}
        threading.Thread(target=App.watch_cameras, args=(self.cam_box,), daemon=True).start()
        root.after(300, self.tick)

    def heading(self, parent, text: str) -> None:
        tk.Label(parent, text=text, bg=BG, fg=ACCENT, font=F_HEAD).pack(anchor="w", pady=(10, 4))

    def set_status(self, text: str, color: str = MUTED) -> None:
        if self.status.cget("text") != text or self.status.cget("fg") != color:
            self.status.config(text=text, fg=color)

    # -------------------------------------------------------------- workers
    @property
    def bridge(self) -> Bridge | None:
        """The worker whose picture the webcams carry now."""
        return self.pool.get(self.shown_key)

    def worker(self, spec) -> Bridge | None:
        return self.pool.get(spec_key(spec)) if spec else None

    def wifi_ready(self) -> bool:
        return bool(self.cfg.get("user") or self.cfg.get("ip_manual"))

    def resolve_wifi(self):
        """Runs in the Wi-Fi worker before every (re)connect: find the camera, build the URL."""
        cfg = dict(self.cfg)
        hint = cfg.get("ip_manual") or cfg.get("ip", "")
        ip, msg = find_camera(cfg["user"], cfg["password"], hint, path=cfg["path"], log=lambda m: None)
        if not ip:
            self.wifi_msg = msg
            return None, msg
        self.wifi_msg = ""
        if not cfg.get("ip_manual"):
            self.cfg["ip"] = ip
        cred = ""
        if cfg["user"]:
            cred = urllib.parse.quote(cfg["user"], safe="") + \
                (":" + urllib.parse.quote(cfg["password"], safe="") if cfg["password"] else "") + "@"
        host = ip if ":" in ip else f"{ip}:554"
        return f"rtsp://{cred}{host}/{cfg['path']}", ""

    def make_worker(self, spec) -> Bridge | None:
        if spec["source"] == "usb":
            size, fps = USB_OUT
            b = Bridge(spec, vcam_fps=fps, out_size=size, log=log, output=False, worked=spec.get("worked", False))
        else:
            if not self.wifi_ready():
                return None
            _, size, fps = next((o for o in OUTPUTS if o[0] == self.cfg.get("output")), OUTPUTS[0])
            b = Bridge({"source": "wifi"}, fflags="nobuffer", vcam_fps=fps, out_size=size, log=log, output=False,
                       worked=spec.get("worked", False), resolve=self.resolve_wifi)
        b.zoom, b.cx, b.cy = self.zoom, self.cx, self.cy
        b.start()
        log(f"worker started: {spec['source']}")
        return b

    def drop_worker(self, key: str) -> None:
        b = self.pool.pop(key, None)
        if b is not None:
            b.set_output(False)
            threading.Thread(target=b.stop, daemon=True).start()
            log(f"worker stopped: {key.split(':')[0]}")
        if key == self.shown_key:
            self.shown_key, self.shown_since = "", 0.0

    def show(self, key: str, now: float) -> None:
        old, new = self.pool.get(self.shown_key), self.pool.get(key)
        if old is not None and old is not new:
            old.set_output(False)       # first let go (the OBS camera takes one writer)
        if new is not None:
            new.set_output(True)
        self.shown_key, self.shown_since = key, now
        log(f"showing: {key.split(':')[0] if key else 'nothing'}")
        self.cam_key = None             # repaint the buttons

    def step(self) -> None:
        """Every STEP_SECS: start the chosen worker, ask switcher.decide() who is shown,
        start or stop the other worker, and remember which cameras have worked."""
        now = time.perf_counter()
        ck, ok = spec_key(self.chosen), spec_key(self.other)
        if ck and ck not in self.pool:
            b = self.make_worker(self.chosen)
            if b is not None:
                self.pool[ck] = b
        c, o = self.pool.get(ck), self.pool.get(ok)
        role = "chosen" if self.shown_key and self.shown_key == ck else \
            "other" if self.shown_key and self.shown_key == ok else None
        who, self.why = decide(now, c.seen() if c else None, o.seen() if o else None, role)
        key = ck if who == "chosen" else ok if who == "other" else (self.shown_key if role else "")
        if key != self.shown_key:
            self.show(key, now)
            role = who
        if ok:
            run = other_should_run(now, c.seen() if c else None, role, self.shown_since, o is not None)
            if run and o is None:
                b = self.make_worker(self.other)
                if b is not None:
                    self.pool[ok] = b
            elif not run and o is not None and self.shown_key != ok:
                self.drop_worker(ok)
        for k in [k for k in self.pool if k not in (ck, ok)]:
            self.drop_worker(k)
        changed = False
        for spec in (self.chosen, self.other):
            b = self.worker(spec)
            if spec and b is not None and b.worked and not spec.get("worked"):
                spec["worked"] = changed = True
        if changed:
            self.save_roles()

    def save_roles(self) -> None:
        self.cfg["chosen"] = dict(self.chosen) if self.chosen else None
        self.cfg["other"] = dict(self.other) if self.other else None
        if self.cfg.get("_fresh") and self.chosen and self.chosen.get("worked") and not self.cfg.get("autostart"):
            self.cfg["autostart"] = True          # first working camera on a new PC: start with Windows too
            set_autostart(True)
            self.show_autostart()
        if self.chosen and self.chosen.get("worked"):
            self.cfg["_fresh"] = False
        save_cfg(self.cfg)

    def choose(self, spec: dict) -> None:
        """A camera button was pressed: that camera becomes chosen (pressing the one that
        is shown makes it chosen, which ends any automatic return). Nothing is stopped
        here; decide() switches the picture once the chosen camera is steady."""
        if self.chosen and spec_key(spec) == spec_key(self.chosen):
            return
        shown = next((s for s in (self.chosen, self.other) if s and spec_key(s) == self.shown_key), None)
        self.chosen, self.other = choose_roles(spec, self.chosen, self.other, shown)
        log(f"chosen: {self.chosen['source']}, other: {self.other['source'] if self.other else '-'}")
        self.notice = ("", MUTED, 0.0)
        self.save_roles()
        self.cam_key = None
        self.step()
        self.show_cameras(self.cams)

    def pick_wifi(self) -> None:
        if not self.wifi_ready():
            self.open_wifi()
            return
        self.choose({"source": "wifi"})

    def open_wifi(self) -> None:
        WifiDialog(self)

    def wifi_changed(self) -> None:
        """New Wi-Fi settings: restart the Wi-Fi worker with them, and choose that camera."""
        if "wifi" in self.pool:
            self.drop_worker("wifi")
        self.wifi_msg = ""
        if not self.chosen or self.chosen["source"] != "wifi":
            self.choose({"source": "wifi"})
        else:
            self.step()

    # -------------------------------------------------------------- camera list
    @staticmethod
    def watch_cameras(box: dict) -> None:
        """Lists the cameras every 3 s. Holds no window objects: Tk objects must only
        ever be touched (and freed) by the window's own thread."""
        while not box["stop"].is_set():
            try:
                box["cams"] = camera_list.list_cameras()
            except Exception as e:      # never let the list thread die
                log(f"camera list failed: {reason_of(e)}")
            box["stop"].wait(3)

    def offered(self, cams: list[dict]) -> list[dict]:
        if SHOW_ALL:
            return [c for c in cams if not c["name"].lower().startswith(win11cam.NAME.lower())]
        return [c for c in cams if not c["virtual"]]

    def show_cameras(self, cams: list[dict]) -> None:
        if self.closing:
            return
        self.cams = cams
        real = self.offered(cams)
        ck = spec_key(self.chosen)
        c = self.pool.get(ck)
        chosen_note = ""
        if self.chosen and ck != self.shown_key:
            chosen_note = "   (no picture yet)" if c is None or c.state != "live" else "   (starting ...)"
        key = (tuple((x["name"], x["path"]) for x in real), self.shown_key, ck, spec_key(self.other), chosen_note)
        if key == self.cam_key:
            return
        self.cam_key = key
        for w in self.cam_frame.winfo_children():
            w.destroy()
        if not real:
            tk.Label(self.cam_frame, text="No USB camera found yet.\nPlug it in: it shows up here by itself.",
                     bg=BG, fg=ACCENT, font=F_TEXT, justify="left").pack(anchor="w", pady=(0, 4))
        names = [x["name"] for x in real]
        for x in real:
            spec = {"source": "usb", "usb_name": x["name"], "usb_path": x["path"]}
            label = x["name"]
            if names.count(label) > 1:          # two cameras of one model
                label += f"  ({[y['index'] for y in real if y['name'] == x['name']].index(x['index']) + 1})"
            if spec_key(spec) == ck:
                label += chosen_note
            big_button(self.cam_frame, label, lambda s=spec: self.choose(s),
                       primary=spec_key(spec) == self.shown_key, width=30, anchor="w", wraplength=330,
                       justify="left").pack(fill="x", pady=3)
        for spec in (self.chosen, self.other):      # remembered but not plugged in right now
            if spec and spec["source"] == "usb" and \
                    camera_list.find(real, spec.get("usb_path", ""), spec["usb_name"]) is None:
                big_button(self.cam_frame, f'{spec["usb_name"]}  (not plugged in)', lambda: None,
                           primary=spec_key(spec) == self.shown_key, width=30, anchor="w",
                           state="disabled").pack(fill="x", pady=3)
        label = "Wi-Fi / network camera" + (chosen_note if ck == "wifi" else "")
        big_button(self.cam_frame, label, self.pick_wifi, primary=self.shown_key == "wifi", width=30,
                   anchor="w").pack(fill="x", pady=3)
        if "wifi" in (ck, spec_key(self.other)):
            self.b_wifi_set.pack(anchor="w", pady=(2, 0), after=self.cam_frame)
        else:
            self.b_wifi_set.pack_forget()
        if self.first_list:
            self.first_list = False
            if not self.chosen and len(real) == 1 and not self.wifi_ready():
                x = real[0]
                self.choose({"source": "usb", "usb_name": x["name"], "usb_path": x["path"]})

    # -------------------------------------------------------------- zoom and position
    def aspect(self) -> float:
        b = self.bridge or self.worker(self.chosen)
        if b and b.out_size:
            return b.out_size[0] / b.out_size[1]
        if b and b.src_size[1]:
            return b.src_size[0] / b.src_size[1]
        return 4 / 3

    def set_view(self, zoom=None, cx=None, cy=None) -> None:
        self.zoom = self.zoom if zoom is None else zoom
        cx = self.cx if cx is None else cx
        cy = self.cy if cy is None else cy
        b = self.bridge or self.worker(self.chosen)
        w, h = b.src_size if b else (0, 0)
        self.cx, self.cy = clamp_centre(w, h, self.aspect(), self.zoom, cx, cy)
        for x in self.pool.values():
            x.zoom, x.cx, x.cy = self.zoom, self.cx, self.cy
        self.cfg.update(zoom_level=self.zoom, cx=round(self.cx, 4), cy=round(self.cy, 4))
        save_cfg(self.cfg)
        self.show_view()

    def zoom_step(self, d: int) -> None:
        i = min(range(len(ZOOM_STEPS)), key=lambda k: abs(ZOOM_STEPS[k] - self.zoom))
        self.set_view(zoom=ZOOM_STEPS[min(max(i + d, 0), len(ZOOM_STEPS) - 1)])

    def move(self, dx: int, dy: int) -> None:
        b = self.bridge or self.worker(self.chosen)
        w, h = b.src_size if b else (0, 0)
        if w and h:
            _, _, cw, ch = view_rect(w, h, self.aspect(), self.zoom, self.cx, self.cy)
            sx, sy = 0.2 * cw / w, 0.2 * ch / h        # a fifth of what is on screen
        else:
            sx = sy = 0.05
        self.set_view(cx=self.cx + dx * sx, cy=self.cy + dy * sy)

    def centre(self) -> None:
        self.set_view(cx=0.5, cy=0.5)

    def show_view(self) -> None:
        self.l_zoom.config(text=f"{self.zoom:g}x")
        self.b_zout.config(state="normal" if self.zoom > ZOOM_STEPS[0] else "disabled")
        self.b_zin.config(state="normal" if self.zoom < ZOOM_STEPS[-1] else "disabled")

    # -------------------------------------------------------------- other buttons
    def show_autostart(self) -> None:
        on = bool(self.cfg.get("autostart"))
        self.b_auto.config(text="Start with Windows:  ON" if on else "Start with Windows:  OFF",
                           bg=ACCENT if on else PANEL2, fg=DARK if on else FG,
                           activebackground=ACCENT2 if on else PANEL)

    def toggle_autostart(self) -> None:
        on = not self.cfg.get("autostart")
        set_autostart(on)
        self.cfg["autostart"] = on
        save_cfg(self.cfg)
        self.show_autostart()

    def open_privacy(self) -> None:
        os.startfile("ms-settings:privacy-webcam")

    def offer_vcam_install(self) -> None:
        r = install_vcam_for_user()
        log(f"vcam install for user: {r}")
        if r == "ok" and vcam_installed():
            self.notice = ('Installed "OBS Virtual Camera" for this Windows user only. Press the driver '
                           "button below so every app can use the webcam.", OK, time.perf_counter() + NOTICE_SECS)
        else:
            self.notice = (f"Could not install the virtual camera ({r}). Install OBS Studio once, "
                           "then open this app again.", BAD, time.perf_counter() + NOTICE_SECS)

    def restart_workers(self) -> None:
        for k in list(self.pool):
            self.drop_worker(k)

    def install_machine_wide(self, first_time: bool = False) -> None:
        self.notice = ("Installing the webcam driver for all apps. Answer Yes in the Windows prompt "
                       "(it may need a normal mouse).", ACCENT, time.perf_counter() + 120)
        self.b_drv.config(state="disabled")

        def work():
            r = install_vcam_machine_wide()
            log(f"vcam install machine-wide: {r}")
            self.root.after(0, done, r)

        def done(r):
            self.b_drv.config(state="normal")
            if r == "ok":
                self.b_drv.pack_forget()
                self.notice = (f'Webcam driver installed for all apps. Restart your webcam app and pick '
                               f'"{CAM_NAME}".', OK, time.perf_counter() + NOTICE_SECS)
                self.restart_workers()        # attach the new camera
            elif first_time:
                self.notice = ("", MUTED, 0.0)
                self.offer_vcam_install()
                self.b_drv.pack(anchor="w", pady=4)
            else:
                self.notice = (f"The driver install did not finish: {r}.", BAD, time.perf_counter() + NOTICE_SECS)
                self.b_drv.pack(anchor="w", pady=4)
        threading.Thread(target=work, daemon=True).start()

    def save_report(self) -> None:
        if self.report_busy:       # one report at a time, even if the camera driver hangs
            return
        self.report_busy = True
        self.notice = ("Writing the report ...", ACCENT, time.perf_counter() + 10)
        threading.Thread(target=self._write_report, args=(self.report_text(),), daemon=True).start()

    def _write_report(self, text: str) -> None:
        try:
            more = self.camera_lines()          # slow part (loads the camera driver), off the window thread
            text = text.replace("@@CAMERAS@@", "\n".join(more))
            path = os.path.join(desktop_dir(), "IPCamWebcam-report.txt")
            with open(path, "w", encoding="utf-8") as f:
                f.write(scrub(text, self.cfg))
            log("report saved")
            self.notice = ("Report saved on the Desktop: IPCamWebcam-report.txt\n"
                           "Send that file to whoever helps you with the camera.", OK,
                           time.perf_counter() + NOTICE_SECS)
            subprocess.Popen(["explorer", "/select,", path])
        except Exception as e:
            log(f"report failed: {reason_of(e)}")
            self.notice = (f"Could not save the report ({reason_of(e)}).", BAD, time.perf_counter() + NOTICE_SECS)
        finally:
            self.report_busy = False

    @staticmethod
    def engine_lines(title: str, b) -> list[str]:
        if b is None:
            return [f"{title}: not running"]
        kind = "usb" if b.usb else "wifi"
        now = time.perf_counter()
        last = f"{now - b.last_good:.1f} s ago" if b.last_good else "never"
        got = f"{b.got[0]}x{b.got[1]} {b.got[2]}" if b.usb and b.got else "-"
        L = [f"{title}: {kind}  state={b.state}  problem={b.problem or '-'}  worked={b.worked}  black={b.black}  "
             f"output={b.output}  last good frame {last}  steady {steady(b.seen(), now):.1f} s",
             f"  asked {mode_label(b.mode) if b.usb else '-'}, camera gives {got}; frames {b.src_size[0]}x{b.src_size[1]} "
             f"measured {b.fps:.1f} fps (at start {b.probe_fps:.1f}); webcam gets {b.size[0]}x{b.size[1]}; "
             f"frames={b.frames}; zoom/resize/send {b.proc_ms:.1f} ms",
             f"  OBS camera={'on' if b.cam is not None else 'off'} {b.obs_error}  "
             f"IPCam Webcam opened by an app={bool(b.w11 and b.w11.attached)}"]
        L += ["  " + h for h in b.history]       # fixed texts and reason codes only
        return L

    def camera_lines(self) -> list[str]:
        want = None
        if self.chosen and self.chosen["source"] == "usb":
            want = self.chosen.get("usb_path") or self.chosen["usb_name"]
        L = []
        for x in camera_list.list_cameras(modes_for=want):
            L.append(f"  {x['index']}: {x['name']}  " +
                     ("(virtual)" if x["virtual"] else "(" + (vidpid(x["path"]) or "no USB id") + ")"))
            if x["modes"]:
                L.append("     modes: " + ", ".join(f"{w}x{h}@{f:g} {k}" for w, h, f, k in x["modes"]))
                L.append(f"     best at 30 fps: {mode_label(camera_list.best_mode(x['modes']))}")
        return L or ["  (none)"]

    def report_text(self) -> str:
        """A fixed list of fields only: no camera address, stream path, login, raw error
        text or log. @@CAMERAS@@ is filled in by the report thread."""
        cfg = self.cfg

        def spec_line(spec) -> str:
            if not spec:
                return "none"
            w = "worked before" if spec.get("worked") else "has not worked yet"
            if spec["source"] == "wifi":
                return f"Wi-Fi camera ({w})"
            return f"USB camera {spec['usb_name']} ({vidpid(spec.get('usb_path', '')) or 'no USB id'}, {w})"
        auto = autostart_cmd()
        L = [f"{APP} {VERSION} - report written {time.strftime('%Y-%m-%d %H:%M:%S')}", "",
             f"Windows: {windows_version()}",
             f'Windows 11 camera "{win11cam.NAME}": supported={win11cam.supported()} installed={win11cam.installed()}',
             f"OBS Virtual Camera driver: whole PC={vcam_machine_wide()} any={vcam_installed()}",
             f"Camera privacy: {camera_list.privacy_block() or 'desktop apps may use cameras'}",
             f"Start with Windows: setting={cfg.get('autostart')} registered={bool(auto)} "
             f"same copy={bool(auto) and (sys.executable.lower() in auto.lower())}", "",
             f"Chosen camera (last button): {spec_line(self.chosen)}",
             f"Other camera (last that worked): {spec_line(self.other)}",
             "Shown now: " + ("chosen" if self.shown_key and self.shown_key == spec_key(self.chosen) else
                              "other" if self.shown_key and self.shown_key == spec_key(self.other) else "nothing")
             + f"  (rule says: {self.why or '-'})",
             f"Zoom {self.zoom:g}x, centre x={self.cx:.3f} y={self.cy:.3f}", "",
             "Cameras on this PC (DirectShow order):", "@@CAMERAS@@", ""]
        L += self.engine_lines("Chosen camera worker", self.worker(self.chosen))
        L += self.engine_lines("Other camera worker", self.worker(self.other))
        return "\n".join(L) + "\n"

    def quit(self) -> None:
        """Closes at once; cameras are let go in the background (never a frozen window)."""
        if self.closing:
            return
        self.closing = True
        self.cam_box["stop"].set()
        try:
            self.root.withdraw()
        except tk.TclError:
            pass
        engines = list(self.pool.values())
        self.pool = {}
        stopper = threading.Thread(target=lambda: [x.stop() for x in engines], daemon=True)
        stopper.start()
        deadline = time.perf_counter() + 4

        def wait():
            if stopper.is_alive() and time.perf_counter() < deadline:
                self.root.after(100, wait)
            else:
                if self.tick_id:
                    self.root.after_cancel(self.tick_id)
                self.root.destroy()
        wait()

    # -------------------------------------------------------------- what the status line says
    def why_text(self, spec, b) -> str:
        """Plain words for why a camera gives no usable picture."""
        if spec is None:
            return ""
        if spec["source"] == "wifi" and not self.wifi_ready():
            return "is not set up (press Wi-Fi camera settings)"
        if b is None:
            return "is not running"
        p = b.problem
        if b.state == "live" and b.black:
            return "shows only black: something may cover the lens, or another program holds the camera"
        if b.state == "live":
            return "is starting"
        if p == "unplugged":
            if camera_list.same_name_elsewhere(self.cams, spec.get("usb_path", ""), spec.get("usb_name", "")):
                return "is not plugged in where it was (if you moved it to another USB port, press its button once)"
            return "is not plugged in (it connects by itself when it is)"
        if p == "busy":
            return (f'gives no picture: another program may be using it. In that program pick "{CAM_NAME}" '
                    "instead, or close it")
        if p == "blocked":
            return "is blocked by Windows' camera privacy settings (press the button below)"
        if p == "nopicture":
            return "stopped sending pictures (if it stays like this, unplug it and plug it back in)"
        if p in ("notfound", "noanswer"):
            return f"gives no picture: {b.error}"
        return "is starting"

    def status_text(self) -> tuple[str, str, bool]:
        """(text, colour, show the privacy button)"""
        now = time.perf_counter()
        c, o, shown = self.worker(self.chosen), self.worker(self.other), self.bridge
        blocked = any(x is not None and x.problem == "blocked" for x in (c, o))
        if self.notice[0] and now < self.notice[2]:
            return self.notice[0], self.notice[1], blocked
        if not self.chosen:
            return ("Looking for cameras ..." if self.first_list else "Pick your camera on the right.",
                    ACCENT, blocked)
        def live(b) -> bool:
            return b is not None and b.state == "live" and now - b.last_frame_t < 2
        dark = ("Dark picture: the camera sends an (almost) black picture. Something may cover the lens, or "
                "another program holds the camera. If the room is dark, turn on a light.")
        if shown is not None and shown is c and live(c):
            if c.black:
                return dark, ACCENT, blocked
            where = f"from {self.cfg.get('ip')}" if not c.usb else f"camera {c.src_size[0]}x{c.src_size[1]}"
            text = f"LIVE   {c.fps:4.1f} fps   {where}\nIn your webcam app, pick the camera \"{CAM_NAME}\"."
            if c.fps and c.fps < 24 and c.frames > 60:
                text += f"\nThe camera sends only {c.fps:.0f} pictures a second. More light usually helps."
            return text, OK, blocked
        if shown is not None and shown is o and live(o):
            if o.black:
                return dark + f"\n({spec_label(self.other)} is shown; {spec_label(self.chosen)} " \
                    f"{self.why_text(self.chosen, c)}.)", ACCENT, blocked
            head = f"Showing {spec_label(self.other)} for now ({o.fps:.0f} fps): "
            if c is not None and c.state == "live" and not c.black:
                return head + f"{spec_label(self.chosen)} is starting and takes over once its picture is steady.", \
                    ACCENT, blocked
            return head + f"{spec_label(self.chosen)} {self.why_text(self.chosen, c)}.", ACCENT, blocked
        text = f"No picture: {spec_label(self.chosen)} {self.why_text(self.chosen, c)}."
        if self.other:
            text += f"\n{spec_label(self.other)} {self.why_text(self.other, o)}."
        if shown is not None:
            text += "\nThe last picture is kept for now. This app keeps trying by itself."
        return text, BAD, blocked

    def tick(self) -> None:
        if self.closing:
            return
        cams, self.cam_box["cams"] = self.cam_box["cams"], None
        if cams is not None:
            self.show_cameras(cams)
        now = time.perf_counter()
        if now - self.last_step >= STEP_SECS:
            self.last_step = now
            self.step()
            self.show_cameras(self.cams)
        text, color, show_privacy = self.status_text()
        self.set_status(text, color)
        b = self.bridge
        if b is not None and b._last is not None and b.state == "live" and self.root.state() != "iconic":
            import cv2
            ok, ppm = cv2.imencode(".ppm", preview_frame(cv2, b._last))
            if ok:
                self.photo = tk.PhotoImage(data=ppm.tobytes(), format="PPM")
                self.preview.config(image=self.photo, text="")
        elif (b is None or b.state != "live") and self.photo is not None:
            self.photo = None
            self.preview.config(image="", text="No picture right now")
        if show_privacy and not self.b_privacy.winfo_ismapped():
            self.b_privacy.pack(anchor="w", pady=4)
        elif not show_privacy and self.b_privacy.winfo_ismapped():
            self.b_privacy.pack_forget()
        self.tick_id = self.root.after(66, self.tick)


def scrub(text: str, cfg: dict) -> str:
    """No names in a report: the Windows user, the camera login."""
    for secret in {os.environ.get("USERNAME", ""), cfg.get("user", ""), cfg.get("password", ""),
                   os.path.expanduser("~")}:
        if secret and len(secret) >= 2:
            text = text.replace(secret, "<hidden>")
    return text


def other_copies() -> list[int]:
    """Process ids of other running copies of this program (an older version, say)."""
    if not getattr(sys, "frozen", False):
        return []
    try:
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH", "/FI",
                              f"IMAGENAME eq {os.path.basename(sys.executable)}"],
                             capture_output=True, text=True, creationflags=0x08000000, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    pids = []
    for line in out.splitlines():
        parts = [x.strip('"') for x in line.split('","')]
        if len(parts) > 1 and parts[1].isdigit() and int(parts[1]) != os.getpid():
            pids.append(int(parts[1]))
    return pids


def take_lock(autostart: bool):
    """One copy only. If another copy (often an older version) is running, offer to
    close it, so an update is one double-click."""
    for attempt in range(2):
        lock = socket.socket()
        try:
            lock.bind(("127.0.0.1", 47331))
            return lock
        except OSError:
            lock.close()
        if autostart or attempt:
            break
        pids = other_copies()
        if not pids:
            break
        if ctypes.windll.user32.MessageBoxW(None, f"{APP} is already running (maybe an older version).\n\n"
                                            "Close it and start this one?", APP, 0x24) != 6:   # Yes
            return None
        for pid in pids:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, creationflags=0x08000000)
        log(f"closed the other copy: {pids}")
        time.sleep(1.5)
    if not autostart:
        ctypes.windll.user32.MessageBoxW(None, f"{APP} is already running (check the taskbar).", APP, 0x40)
    return None


def main() -> None:
    autostart = "--autostart" in sys.argv
    lock = take_lock(autostart)
    if lock is None:
        return
    try:
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x8000)
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    log(f"start {VERSION}" + (" (autostart)" if autostart else ""))
    root = tk.Tk()
    app = App(root, autostart)  # noqa: F841  (kept alive until the end)
    root.mainloop()
    lock.close()
    os._exit(0)     # cameras are already let go; never wait for a stuck camera thread


if __name__ == "__main__":
    main()
