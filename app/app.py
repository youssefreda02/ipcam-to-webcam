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
import os
import platform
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
from bridge import Bridge, clamp_centre, view_rect  # noqa: E402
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
    """1.5, "1.5x" or the old "1x (no zoom)" labels."""
    try:
        return min(max(float(str(label).split("x")[0]), 1.0), ZOOM_STEPS[-1])
    except ValueError:
        return 1.0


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


def load_cfg() -> dict:
    cfg = {"user": "", "password": "", "ip": "", "ip_manual": "", "path": "stream2", "autostart": False,
           "source": "", "usb_name": "", "usb_path": "", "cx": 0.5, "cy": 0.5}
    cfg["_fresh"] = not os.path.exists(CFG)
    try:
        with open(CFG, encoding="utf-8") as f:
            cfg.update(json.load(f))
        if cfg.get("password_dpapi"):
            cfg["password"] = _dpapi(bytes.fromhex(cfg.pop("password_dpapi")), False).decode()
    except (OSError, ValueError):
        pass
    if "zoom_level" not in cfg:                       # settings from v0.2.x
        cfg["zoom_level"] = zoom_factor(cfg.get("zoom", 1.0))
    if not cfg.get("source") and cfg.get("user"):     # v0.2.x only had the Wi-Fi camera
        cfg["source"] = "wifi"
    return cfg


def save_cfg(cfg: dict) -> None:
    os.makedirs(DATA, exist_ok=True)
    out = {k: v for k, v in cfg.items() if k != "password" and not k.startswith("_")}
    out["password_dpapi"] = _dpapi(cfg.get("password", "").encode(), True).hex()
    with open(CFG, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)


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
                   ip_manual="" if ip.lower() in ("", "auto") else ip, source="wifi")
        cfg.pop("stream", None)
        save_cfg(cfg)
        self.top.destroy()
        self.app.show_cameras(self.app.cams)
        self.app.connect_wifi()


# ---------------------------------------------------------------- the window
class App:
    def __init__(self, root: tk.Tk, autostart: bool):
        self.root = root
        self.cfg = load_cfg()
        self.bridge: Bridge | None = None
        self.kind = ""             # what the bridge reads: "usb" / "wifi"
        self.busy = False
        self.want_live = False
        self.err_since = 0.0
        self.photo = None
        self.cams: list[dict] = []
        self.cam_key = None
        self.first_list = True
        self.closing = False
        self.bridge_lock = threading.Lock()
        self.zoom = zoom_factor(self.cfg.get("zoom_level", 1.0))
        self.cx, self.cy = float(self.cfg.get("cx", 0.5)), float(self.cfg.get("cy", 0.5))

        root.title(f"{APP} {VERSION}")
        root.configure(bg=BG)
        root.resizable(False, False)
        root.protocol("WM_DELETE_WINDOW", root.iconify)   # X = minimize; Quit stops it

        global PREV_W, PREV_H
        if root.winfo_screenheight() < 800:          # small screens (1366x768 ...)
            PREV_W, PREV_H = 400, 300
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
        threading.Thread(target=self.watch_cameras, daemon=True).start()
        root.after(300, self.tick)

    def heading(self, parent, text: str) -> None:
        tk.Label(parent, text=text, bg=BG, fg=ACCENT, font=F_HEAD).pack(anchor="w", pady=(10, 4))

    def set_status(self, text: str, color: str = MUTED) -> None:
        if self.status.cget("text") != text:
            self.status.config(text=text, fg=color)

    # -------------------------------------------------------------- camera list
    def watch_cameras(self) -> None:
        while not self.closing:
            try:
                cams = camera_list.list_cameras()
            except Exception as e:      # never let the list thread die
                log(f"camera list failed: {e}")
                cams = None
            if cams is not None and not self.closing:
                self.root.after(0, self.show_cameras, cams)
            time.sleep(3)

    def offered(self, cams: list[dict]) -> list[dict]:
        if SHOW_ALL:
            return [c for c in cams if not c["name"].lower().startswith(win11cam.NAME.lower())]
        return [c for c in cams if not c["virtual"]]

    def show_cameras(self, cams: list[dict]) -> None:
        self.cams = cams
        real = self.offered(cams)
        key = (tuple((c["name"], c["path"]) for c in real), self.cfg.get("source"), self.cfg.get("usb_path"),
               self.cfg.get("usb_name"))
        if key != self.cam_key:
            self.cam_key = key
            for w in self.cam_frame.winfo_children():
                w.destroy()
            if not real:
                tk.Label(self.cam_frame, text="No USB camera found yet.\nPlug it in: it shows up here by itself.",
                         bg=BG, fg=ACCENT, font=F_TEXT, justify="left").pack(anchor="w", pady=(0, 4))
            sel = camera_list.find(real, self.cfg.get("usb_path", ""), self.cfg.get("usb_name", "")) \
                if self.cfg.get("source") == "usb" else None
            names = [c["name"] for c in real]
            for c in real:
                label = c["name"]
                if names.count(label) > 1:          # two cameras of one model
                    label += f"  ({[x['index'] for x in real if x['name'] == c['name']].index(c['index']) + 1})"
                on = sel is not None and sel["index"] == c["index"]
                b = big_button(self.cam_frame, label, lambda c=c: self.pick_usb(c), primary=on, width=30,
                               anchor="w", wraplength=330, justify="left")
                b.pack(fill="x", pady=3)
            saved = self.cfg.get("source") == "usb" and self.cfg.get("usb_name") and sel is None
            if saved:   # remembered camera, unplugged right now
                big_button(self.cam_frame, f'{self.cfg["usb_name"]}  (not plugged in)', lambda: None,
                           primary=True, width=30, anchor="w", state="disabled").pack(fill="x", pady=3)
            big_button(self.cam_frame, "Wi-Fi / network camera", self.pick_wifi,
                       primary=self.cfg.get("source") == "wifi", width=30, anchor="w").pack(fill="x", pady=3)
            if self.cfg.get("source") == "wifi":
                self.b_wifi_set.pack(anchor="w", pady=(2, 0), after=self.cam_frame)
            else:
                self.b_wifi_set.pack_forget()
        if self.first_list:
            self.first_list = False
            self.start_saved(real)

    def start_saved(self, real: list[dict]) -> None:
        src = self.cfg.get("source")
        if src == "usb" and self.cfg.get("usb_name"):
            self.start_usb()
        elif src == "wifi" and self.cfg.get("user"):
            self.connect_wifi()
        elif len(real) == 1 and not self.cfg.get("user"):
            self.pick_usb(real[0])        # only one camera: nothing to choose
        else:
            self.set_status("Pick your camera on the right.", ACCENT)

    def pick_usb(self, cam: dict) -> None:
        same = self.cfg.get("source") == "usb" and self.cfg.get("usb_path") == cam["path"] and \
            self.cfg.get("usb_name") == cam["name"]
        if same and self.bridge and self.kind == "usb" and self.bridge.state == "live":
            return
        self.cfg.update(source="usb", usb_name=cam["name"], usb_path=cam["path"])
        if self.cfg.get("_fresh") and not self.cfg.get("autostart"):
            self.cfg["autostart"] = True          # first camera on a new PC: start with Windows too
            set_autostart(True)
            self.show_autostart()
        self.cfg["_fresh"] = False
        save_cfg(self.cfg)
        self.show_cameras(self.cams)
        self.start_usb()

    def pick_wifi(self) -> None:
        if not self.cfg.get("user") and not self.cfg.get("ip_manual"):
            self.open_wifi()
            return
        self.cfg["source"] = "wifi"
        save_cfg(self.cfg)
        self.show_cameras(self.cams)
        self.connect_wifi()

    def open_wifi(self) -> None:
        WifiDialog(self)

    # -------------------------------------------------------------- running a camera
    def _new_bridge(self, source, **kw) -> None:
        with self.bridge_lock:       # two quick clicks must never leave two engines running
            old, self.bridge = self.bridge, None
            if old:
                old.stop()
            if self.closing:
                return
            b = Bridge(source, log=log, **kw)
            b.zoom, b.cx, b.cy = self.zoom, self.cx, self.cy
            self.bridge = b
            b.start()

    def start_usb(self) -> None:
        name, path = self.cfg.get("usb_name", ""), self.cfg.get("usb_path", "")
        self.kind, self.want_live, self.err_since = "usb", True, 0.0
        self.set_status(f'Starting "{name}" ...', ACCENT)
        log(f"usb camera: {name}")
        (size, fps) = USB_OUT
        threading.Thread(target=self._new_bridge, args=({"name": name, "path": path},),
                         kwargs=dict(vcam_fps=fps, out_size=size), daemon=True).start()

    def connect_wifi(self) -> None:
        if self.busy:
            return
        self.kind, self.want_live, self.busy = "wifi", True, True
        hint = self.cfg.get("ip_manual") or self.cfg.get("ip", "")
        self.set_status("Looking for the Wi-Fi camera ...", ACCENT)
        threading.Thread(target=self._find_and_start, args=(self.cfg["user"], self.cfg["password"], hint),
                         daemon=True).start()

    def _find_and_start(self, user: str, pw: str, hint: str) -> None:
        try:
            if self.bridge and self.bridge.usb:      # switching from a USB camera: let it go now
                with self.bridge_lock:
                    old, self.bridge = self.bridge, None
                    if old:
                        old.stop()
            ip, msg = find_camera(user, pw, hint, path=self.cfg["path"],
                                  log=lambda m: self.root.after(0, self.set_status, m.capitalize(), ACCENT))
            if not self.want_live or self.kind != "wifi":
                return
            if not ip:
                log(f"find: {msg}")
                self.root.after(0, self.set_status, msg, BAD)
                self.err_since = time.time()
                return
            self.cfg["ip"] = ip
            save_cfg(self.cfg)
            cred = ""
            if user:
                cred = urllib.parse.quote(user, safe="") + (":" + urllib.parse.quote(pw, safe="") if pw else "") + "@"
            host = ip if ":" in ip else f"{ip}:554"
            url = f"rtsp://{cred}{host}/{self.cfg['path']}"
            _, size, fps = next((o for o in OUTPUTS if o[0] == self.cfg.get("output")), OUTPUTS[0])
            self._new_bridge(url, fflags="nobuffer", vcam_fps=fps, out_size=size)
            self.err_since = 0.0
            log(f"connecting to {ip} /{self.cfg['path']}")
        finally:
            self.busy = False

    # -------------------------------------------------------------- zoom and position
    def aspect(self) -> float:
        b = self.bridge
        if b and b.out_size:
            return b.out_size[0] / b.out_size[1]
        if b and b.src_size[1]:
            return b.src_size[0] / b.src_size[1]
        return 4 / 3

    def set_view(self, zoom=None, cx=None, cy=None) -> None:
        self.zoom = self.zoom if zoom is None else zoom
        cx = self.cx if cx is None else cx
        cy = self.cy if cy is None else cy
        w, h = self.bridge.src_size if self.bridge else (0, 0)
        self.cx, self.cy = clamp_centre(w, h, self.aspect(), self.zoom, cx, cy)
        if self.bridge:
            self.bridge.zoom, self.bridge.cx, self.bridge.cy = self.zoom, self.cx, self.cy
        self.cfg.update(zoom_level=self.zoom, cx=round(self.cx, 4), cy=round(self.cy, 4))
        save_cfg(self.cfg)
        self.show_view()

    def zoom_step(self, d: int) -> None:
        i = min(range(len(ZOOM_STEPS)), key=lambda k: abs(ZOOM_STEPS[k] - self.zoom))
        self.set_view(zoom=ZOOM_STEPS[min(max(i + d, 0), len(ZOOM_STEPS) - 1)])

    def move(self, dx: int, dy: int) -> None:
        w, h = self.bridge.src_size if self.bridge else (0, 0)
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
        self.set_status("OBS Virtual Camera is not installed on this PC. Installing it for this "
                        "Windows user ...", BAD)
        r = install_vcam_for_user()
        log(f"vcam install for user: {r}")
        if r == "ok" and vcam_installed():
            self.set_status('Installed "OBS Virtual Camera" for this Windows user only. Press the driver '
                            "button below so every app can use the webcam.", OK)
        else:
            self.set_status(f"Could not install the virtual camera ({r}). Install OBS Studio once, "
                            "then open this app again.", BAD)

    def install_machine_wide(self, first_time: bool = False) -> None:
        self.set_status("Installing the webcam driver for all apps. Answer Yes in the Windows prompt "
                        "(it may need a normal mouse).", ACCENT)
        self.b_drv.config(state="disabled")

        def work():
            r = install_vcam_machine_wide()
            log(f"vcam install machine-wide: {r}")
            self.root.after(0, done, r)

        def done(r):
            self.b_drv.config(state="normal")
            if r == "ok":
                self.b_drv.pack_forget()
                self.set_status(f'Webcam driver installed for all apps. Restart your webcam app and pick '
                                f'"{CAM_NAME}".', OK)
                if self.bridge:          # attach the new camera
                    self.cam_key = None
                    if self.kind == "usb":
                        self.start_usb()
                    elif self.kind == "wifi":
                        self.connect_wifi()
            elif first_time:
                self.offer_vcam_install()
                self.b_drv.pack(anchor="w", pady=4)
            else:
                self.set_status(f"The driver install did not finish: {r}.", BAD)
                self.b_drv.pack(anchor="w", pady=4)
        threading.Thread(target=work, daemon=True).start()

    def save_report(self) -> None:
        self.set_status("Writing the report ...", ACCENT)
        threading.Thread(target=self._write_report, daemon=True).start()

    def _write_report(self) -> None:
        try:
            text = self.report_text()
            path = os.path.join(desktop_dir(), "IPCamWebcam-report.txt")
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            log("report saved")
            self.root.after(0, self.set_status, "Report saved on the Desktop: IPCamWebcam-report.txt\n"
                                                "Send that file to whoever helps you with the camera.", OK)
            subprocess.Popen(["explorer", "/select,", path])
        except Exception as e:
            log(f"report failed: {e}")
            self.root.after(0, self.set_status, f"Could not save the report: {e}", BAD)

    def report_text(self) -> str:
        cfg, b = self.cfg, self.bridge
        L = [f"{APP} {VERSION} - report written {time.strftime('%Y-%m-%d %H:%M:%S')}", ""]
        L.append(f"Windows: {windows_version()}")
        L.append(f"App folder: {'installed copy' if getattr(sys, 'frozen', False) else 'source'}")
        L.append(f'Windows 11 camera "{win11cam.NAME}": supported={win11cam.supported()} '
                 f"installed={win11cam.installed()}")
        L.append(f"OBS Virtual Camera driver: whole PC={vcam_machine_wide()} any={vcam_installed()}")
        L.append(f"Camera privacy: {camera_list.privacy_block() or 'desktop apps may use cameras'}")
        auto = autostart_cmd()
        L.append(f"Start with Windows: setting={cfg.get('autostart')} registered={bool(auto)} "
                 f"same copy={bool(auto) and (sys.executable.lower() in auto.lower())}")
        L.append("")
        L.append(f"Source: {cfg.get('source') or 'none picked'}")
        if cfg.get("source") == "usb":
            L.append(f"USB camera: {cfg.get('usb_name')}  [{cfg.get('usb_path')}]")
        if cfg.get("source") == "wifi":
            L.append(f"Wi-Fi camera: address={cfg.get('ip_manual') or 'auto'} found={cfg.get('ip')} "
                     f"path={cfg.get('path')} picture={cfg.get('output')}")
        L.append(f"Zoom {self.zoom:g}x, centre x={self.cx:.3f} y={self.cy:.3f}")
        L.append("")
        L.append("Cameras on this PC (DirectShow order):")
        want = cfg.get("usb_path") or cfg.get("usb_name") if cfg.get("source") == "usb" else None
        cams = camera_list.list_cameras(modes_for=want)
        for c in cams:
            L.append(f"  {c['index']}: {c['name']}  {'(virtual)' if c['virtual'] else ''}  [{c['path']}]")
            if c["modes"]:
                L.append("     modes: " + ", ".join(f"{w}x{h}@{f:g} {k}" for w, h, f, k in c["modes"]))
                L.append(f"     best at 30 fps: {camera_list.best_mode(c['modes'])}")
        if not cams:
            L.append("  (none)")
        L.append("")
        if b:
            L.append(f"Engine: kind={self.kind} state={b.state} problem={b.problem or '-'} error={b.error or '-'}")
            L.append(f"  camera sends {b.src_size[0]}x{b.src_size[1]}, asked for {b.mode}, "
                     f"webcam gets {b.size[0]}x{b.size[1]} at {b.fps:.1f} fps, {b.frames} frames, "
                     f"zoom/resize/send {b.proc_ms:.1f} ms")
            L.append(f"  an app has opened {win11cam.NAME} since start={bool(b.w11 and b.w11.attached)} "
                     f"OBS camera={'on' if b.cam is not None else 'off'} {b.obs_error}")
            L += ["  " + h for h in b.history]
        else:
            L.append("Engine: not running")
        L.append("")
        L.append("Last lines of the log:")
        try:
            with open(LOG, encoding="utf-8", errors="replace") as f:
                L += ["  " + x.rstrip() for x in f.readlines()[-80:]]
        except OSError:
            L.append("  (no log)")
        text = "\n".join(L) + "\n"
        # no names: the Windows user, the camera login
        for secret in {os.environ.get("USERNAME", ""), cfg.get("user", ""), cfg.get("password", ""),
                       os.path.expanduser("~")}:
            if secret and len(secret) >= 2:
                text = text.replace(secret, "<hidden>")
        return text

    def quit(self) -> None:
        self.closing = True
        self.want_live = False
        with self.bridge_lock:
            if self.bridge:
                self.bridge.stop()
        self.root.destroy()

    # -------------------------------------------------------------- 4 to 15 times a second
    def problem_text(self, b: Bridge) -> tuple[str, str]:
        name = self.cfg.get("usb_name", "the camera")
        p = b.problem
        if p == "unplugged":
            return (f'"{name}" is not plugged in. Plug it in (or try another USB port). '
                    "It connects by itself.", BAD)
        if p == "blocked":
            return ("Windows is blocking the camera: " + b.error + ". Press the button below, turn on "
                    '"Camera access" and "Let desktop apps access your camera". It connects by itself.', BAD)
        if p == "busy":
            return (f'"{name}" could not be started. Usually another app is using it: in that app pick '
                    f'"{CAM_NAME}" instead of "{name}", or close that app. If nothing else uses it, unplug '
                    "it and plug it back in. This app keeps trying by itself.", BAD)
        if p == "nopicture":
            return f'"{name}" stopped sending pictures. Unplug it and plug it back in.', BAD
        return f"Problem: {b.error}  (trying again)", BAD

    def tick(self) -> None:
        b = self.bridge
        show_privacy = False
        if b and self.want_live:
            if b.state == "live":
                self.err_since = 0.0
                where = f"from {self.cfg.get('ip')}" if self.kind == "wifi" else \
                    f"camera {b.src_size[0]}x{b.src_size[1]}"
                self.set_status(f"LIVE   {b.fps:4.1f} fps   {where}\n"
                                f'In your webcam app, pick the camera "{CAM_NAME}".', OK)
            elif self.kind == "usb" and b.state == "error":
                text, color = self.problem_text(b)
                show_privacy = b.problem == "blocked"
                self.set_status(text, color)
            elif self.kind == "wifi" and b.state == "error":
                msg = b.error
                if "could not be started" in msg or "in use" in msg:
                    msg = "OBS's own Virtual Camera is running. Stop it in OBS (or close OBS)."
                self.set_status(f"Problem: {msg}  (trying again)", BAD)
                self.err_since = self.err_since or time.time()
            elif self.kind == "wifi":
                self.set_status(f"Connecting to {self.cfg.get('ip')} ... {b.error}", ACCENT)
                self.err_since = self.err_since or time.time()
            else:
                self.set_status(f'Starting "{self.cfg.get("usb_name")}" ...', ACCENT)
            if b._last is not None and b.state == "live" and self.root.state() != "iconic":
                import cv2
                small = cv2.resize(b._last, (PREV_W, PREV_H), interpolation=cv2.INTER_AREA)
                ok, ppm = cv2.imencode(".ppm", small)
                if ok:
                    self.photo = tk.PhotoImage(data=ppm.tobytes(), format="PPM")
                    self.preview.config(image=self.photo, text="")
            elif self.photo is not None:
                self.photo = None
                self.preview.config(image="", text="No picture right now")
        # Wi-Fi camera got a new address (router restarted)? search again after 15 s of trouble
        if self.kind == "wifi" and self.want_live and self.err_since and time.time() - self.err_since > 15 \
                and not self.busy and "OBS" not in self.status.cget("text"):
            log("no picture for 15 s, searching for the Wi-Fi camera again")
            self.err_since = 0.0
            self.connect_wifi()
        if show_privacy and not self.b_privacy.winfo_ismapped():
            self.b_privacy.pack(anchor="w", pady=4)
        elif not show_privacy and self.b_privacy.winfo_ismapped():
            self.b_privacy.pack_forget()
        self.root.after(66, self.tick)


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
    App(root, autostart)
    root.mainloop()
    lock.close()


if __name__ == "__main__":
    main()
