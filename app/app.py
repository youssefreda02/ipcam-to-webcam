"""IPCam to Webcam: a Wi-Fi / IP camera (RTSP) as a low-delay webcam on Windows.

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
import socket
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
from bridge import Bridge  # noqa: E402
from discover import find_camera  # noqa: E402
import win11cam  # noqa: E402

APP = "IPCam to Webcam"
CAM_NAME = win11cam.NAME if win11cam.supported() else "OBS Virtual Camera"
RUN_NAME = "IPCamWebcam"
DATA = os.path.join(os.environ.get("APPDATA", HERE), "IPCamWebcam")
CFG = os.path.join(DATA, "config.json")
LOG = os.path.join(DATA, "log.txt")
OBS_CLSID = "{A3FCE0F5-3493-419F-958A-ABA1250EC20B}"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
BUNDLE = getattr(sys, "_MEIPASS", HERE)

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

ZOOMS = ["1x (no zoom)", "1.25x", "1.5x", "1.75x", "2x", "2.5x", "3x"]


def zoom_factor(label: str) -> float:
    try:
        return float(label.split("x")[0])
    except ValueError:
        return 1.0


# What the virtual webcam offers to other apps: (label, size or None = camera's own, fps)
OUTPUTS = [
    ("640x480 at 30 fps - most compatible", (640, 480), 30),
    ("1280x720 at 30 fps", (1280, 720), 30),
    ("Camera's own size at 60 fps - lowest delay", None, 60),
]

# warm palette
BG, PANEL, FG, MUTED = "#1c1712", "#2a221b", "#f3e9dc", "#b9a894"
ACCENT, OK, BAD = "#e8833a", "#9bc46b", "#e0604a"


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
    cfg = {"user": "", "password": "", "ip": "", "ip_manual": "", "path": "stream2", "autostart": False}
    try:
        with open(CFG, encoding="utf-8") as f:
            cfg.update(json.load(f))
        if cfg.get("password_dpapi"):
            cfg["password"] = _dpapi(bytes.fromhex(cfg.pop("password_dpapi")), False).decode()
    except (OSError, ValueError):
        pass
    return cfg


def save_cfg(cfg: dict) -> None:
    os.makedirs(DATA, exist_ok=True)
    out = {k: v for k, v in cfg.items() if k != "password"}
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


# ---------------------------------------------------------------- the window
class App:
    def __init__(self, root: tk.Tk, autostart: bool):
        self.root = root
        self.cfg = load_cfg()
        self.bridge: Bridge | None = None
        self.busy = False
        self.want_live = False
        self.err_since = 0.0
        self.preview_on = False
        self.photo = None

        root.title(APP)
        root.configure(bg=BG)
        root.resizable(False, False)
        root.protocol("WM_DELETE_WINDOW", root.iconify)   # X = minimize; Quit stops it

        pad = dict(padx=14, pady=4)
        tk.Label(root, text=APP, bg=BG, fg=ACCENT, font=("Segoe UI", 18, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w", padx=14, pady=(12, 0))
        tk.Label(root, text="Wi-Fi / IP camera as a fast webcam", bg=BG, fg=MUTED,
                 font=("Segoe UI", 10)).grid(row=1, column=0, columnspan=3, sticky="w", padx=14)

        self.v_user = tk.StringVar(value=self.cfg["user"])
        self.v_pw = tk.StringVar(value=self.cfg["password"])
        self.v_ip = tk.StringVar(value=self.cfg.get("ip_manual") or "auto")
        self.v_path = tk.StringVar(value=self.cfg.get("path") or self.cfg.get("stream") or "stream2")
        self.v_preset = tk.StringVar(value=next((n for n, p in PRESETS if p == self.v_path.get()),
                                                PRESETS[-1][0]))
        self.v_auto = tk.BooleanVar(value=bool(self.cfg.get("autostart")))
        self.v_zoom = tk.StringVar(value=self.cfg.get("zoom") if self.cfg.get("zoom") in ZOOMS else ZOOMS[0])
        self.v_out = tk.StringVar(value=self.cfg.get("output") if self.cfg.get("output") in
                                  [o[0] for o in OUTPUTS] else OUTPUTS[0][0])

        lab = dict(bg=BG, fg=FG, font=("Segoe UI", 11))
        ent = dict(bg=PANEL, fg=FG, insertbackground=FG, relief="flat", font=("Segoe UI", 11), width=24)
        tk.Label(root, text="Camera user name", **lab).grid(row=2, column=0, sticky="w", **pad)
        tk.Entry(root, textvariable=self.v_user, **ent).grid(row=2, column=1, sticky="w", **pad)
        tk.Label(root, text="Camera password", **lab).grid(row=3, column=0, sticky="w", **pad)
        self.e_pw = tk.Entry(root, textvariable=self.v_pw, show="*", **ent)
        self.e_pw.grid(row=3, column=1, sticky="w", **pad)
        tk.Button(root, text="show", command=self.toggle_pw, bg=PANEL, fg=MUTED, relief="flat",
                  font=("Segoe UI", 9)).grid(row=3, column=2, sticky="w")
        tk.Label(root, text="Camera address", **lab).grid(row=4, column=0, sticky="w", **pad)
        tk.Entry(root, textvariable=self.v_ip, **ent).grid(row=4, column=1, sticky="w", **pad)
        tk.Label(root, text="auto = find it", bg=BG, fg=MUTED, font=("Segoe UI", 9)).grid(row=4, column=2, sticky="w")

        tk.Label(root, text="Camera type", **lab).grid(row=5, column=0, sticky="w", **pad)
        cb = ttk.Combobox(root, textvariable=self.v_preset, values=[n for n, _ in PRESETS],
                          state="readonly", width=34, font=("Segoe UI", 10))
        cb.grid(row=5, column=1, columnspan=2, sticky="w", **pad)
        cb.bind("<<ComboboxSelected>>", self.on_preset)
        tk.Label(root, text="Stream path", **lab).grid(row=6, column=0, sticky="w", **pad)
        tk.Entry(root, textvariable=self.v_path, **ent).grid(row=6, column=1, sticky="w", **pad)
        tk.Label(root, text="sub stream = fastest", bg=BG, fg=MUTED, font=("Segoe UI", 9)).grid(
            row=6, column=2, sticky="w")
        tk.Label(root, text="Webcam picture", **lab).grid(row=7, column=0, sticky="w", **pad)
        cbo = ttk.Combobox(root, textvariable=self.v_out, values=[o[0] for o in OUTPUTS],
                           state="readonly", width=34, font=("Segoe UI", 10))
        cbo.grid(row=7, column=1, columnspan=2, sticky="w", **pad)
        cbo.bind("<<ComboboxSelected>>", self.on_output)
        tk.Label(root, text="Zoom", **lab).grid(row=8, column=0, sticky="w", **pad)
        cbz = ttk.Combobox(root, textvariable=self.v_zoom, values=ZOOMS, state="readonly", width=12,
                           font=("Segoe UI", 10))
        cbz.grid(row=8, column=1, sticky="w", **pad)
        cbz.bind("<<ComboboxSelected>>", self.on_zoom)
        tk.Label(root, text="sharper with HD stream", bg=BG, fg=MUTED, font=("Segoe UI", 9)).grid(
            row=8, column=2, sticky="w")

        btns = tk.Frame(root, bg=BG)
        btns.grid(row=9, column=0, columnspan=3, sticky="w", padx=14, pady=(10, 4))
        self.b_conn = tk.Button(btns, text="Connect", command=self.toggle_connect, bg=ACCENT, fg="#1c1712",
                                activebackground="#f09a55", relief="flat", font=("Segoe UI", 12, "bold"),
                                width=12)
        self.b_conn.pack(side="left")
        self.b_prev = tk.Button(btns, text="Show preview", command=self.toggle_preview, bg=PANEL, fg=FG,
                                relief="flat", font=("Segoe UI", 10), width=13)
        self.b_prev.pack(side="left", padx=10)
        tk.Button(btns, text="Quit", command=self.quit, bg=PANEL, fg=MUTED, relief="flat",
                  font=("Segoe UI", 10), width=7).pack(side="left")
        self.b_drv = tk.Button(root, text="Install the camera driver for all apps (admin)",
                               command=self.install_machine_wide, bg=PANEL, fg=ACCENT, relief="flat",
                               font=("Segoe UI", 10, "bold"))

        self.status = tk.Label(root, text="", bg=BG, fg=MUTED, font=("Segoe UI", 10), justify="left",
                               wraplength=460, anchor="w")
        self.status.grid(row=10, column=0, columnspan=3, sticky="w", padx=14, pady=(6, 2))
        tk.Checkbutton(root, text="Start with Windows and connect by itself", variable=self.v_auto,
                       command=self.on_autostart, bg=BG, fg=FG, selectcolor=PANEL, activebackground=BG,
                       activeforeground=FG, font=("Segoe UI", 10)).grid(
            row=11, column=0, columnspan=3, sticky="w", padx=10)
        tk.Label(root, text=f'In your webcam app, pick the camera "{CAM_NAME}".', bg=BG, fg=MUTED,
                 font=("Segoe UI", 9)).grid(row=12, column=0, columnspan=3, sticky="w", padx=14, pady=(0, 4))
        self.preview = tk.Label(root, bg=BG)
        self.preview.grid(row=13, column=0, columnspan=3, padx=14, pady=(0, 12))

        self.set_status("Enter the camera's RTSP user name and password (on Tapo: the Camera "
                        "Account in the Tapo app), then Connect.", MUTED)
        if not vcam_installed():
            # first run on this PC: install like OBS's installer would (one admin prompt);
            # if that is refused, fall back to this Windows user only
            root.after(600, lambda: self.install_machine_wide(first_time=True))
        elif not drivers_ok():
            self.b_drv.grid(row=14, column=0, columnspan=3, sticky="w", padx=14, pady=(0, 12))
        if autostart:
            root.iconify()
        if (autostart or self.cfg.get("autostart") or "--connect" in sys.argv) and self.cfg["user"]:
            root.after(300, self.connect)
        if "--preview" in sys.argv:
            root.after(400, self.toggle_preview)
        root.after(300, self.tick)

    # -------------------------------------------------------------- actions
    def set_status(self, text: str, color: str = MUTED) -> None:
        self.status.config(text=text, fg=color)

    def on_preset(self, _event=None) -> None:
        path = dict(PRESETS)[self.v_preset.get()]
        if path:
            self.v_path.set(path)

    def on_zoom(self, _event=None) -> None:
        self.cfg["zoom"] = self.v_zoom.get()
        save_cfg(self.cfg)
        if self.bridge:
            self.bridge.zoom = zoom_factor(self.v_zoom.get())   # applies to the next frame

    def on_output(self, _event=None) -> None:
        self.cfg["output"] = self.v_out.get()
        save_cfg(self.cfg)
        if self.want_live and not self.busy:   # apply now: reconnect with the new picture
            self.disconnect()
            self.root.after(800, self.connect)

    def toggle_pw(self) -> None:
        self.e_pw.config(show="" if self.e_pw.cget("show") else "*")

    def offer_vcam_install(self) -> None:
        self.set_status("OBS Virtual Camera is not installed on this PC. Installing it for this "
                        "Windows user ...", BAD)
        r = install_vcam_for_user()
        log(f"vcam install for user: {r}")
        if r == "ok" and vcam_installed():
            self.set_status('Installed "OBS Virtual Camera" for this Windows user. If your webcam app '
                            "lists it but can't open it (apps that run as administrator), press the "
                            "driver button below. Then Connect.", OK)
        else:
            self.set_status(f"Could not install the virtual camera ({r}). Install OBS Studio once, "
                            "then open this app again.", BAD)

    def install_machine_wide(self, first_time: bool = False) -> None:
        self.set_status("Installing the camera driver for all apps. Answer Yes in the Windows prompt.", ACCENT)
        self.b_drv.config(state="disabled")

        def work():
            r = install_vcam_machine_wide()
            log(f"vcam install machine-wide: {r}")
            self.root.after(0, done, r)

        def done(r):
            self.b_drv.config(state="normal")
            if r == "ok":
                self.b_drv.grid_remove()
                self.set_status(f'Camera driver installed for all apps. Restart your webcam app and pick '
                                f'"{CAM_NAME}".', OK)
            elif first_time:
                self.offer_vcam_install()
                self.b_drv.grid(row=14, column=0, columnspan=3, sticky="w", padx=14, pady=(0, 12))
            else:
                self.set_status(f"Driver install did not finish: {r}.", BAD)
        threading.Thread(target=work, daemon=True).start()

    def on_autostart(self) -> None:
        set_autostart(self.v_auto.get())
        self.cfg["autostart"] = self.v_auto.get()
        save_cfg(self.cfg)

    def toggle_connect(self) -> None:
        if self.want_live:
            self.disconnect()
        else:
            self.connect()

    def connect(self) -> None:
        if self.busy:
            return
        user, pw = self.v_user.get().strip(), self.v_pw.get()
        path = self.v_path.get().strip().lstrip("/")
        if not path:
            self.set_status("Type the stream path (from the camera's manual), or pick a camera type.", BAD)
            return
        self.cfg.update(user=user, password=pw, path=path, output=self.v_out.get())
        self.cfg.pop("stream", None)
        ip = self.v_ip.get().strip()
        self.cfg["ip_manual"] = "" if ip.lower() in ("", "auto") else ip
        hint = self.cfg["ip_manual"] or self.cfg.get("ip", "")
        self.want_live = True
        self.busy = True
        self.b_conn.config(text="Disconnect")
        self.set_status("Looking for the camera ...", ACCENT)
        threading.Thread(target=self._find_and_start, args=(user, pw, hint), daemon=True).start()

    def _find_and_start(self, user: str, pw: str, hint: str) -> None:
        try:
            ip, msg = find_camera(user, pw, hint, path=self.cfg["path"],
                                  log=lambda m: self.root.after(0, self.set_status, m.capitalize(), ACCENT))
            if not self.want_live:
                return
            if not ip:
                log(f"find: {msg}")
                self.root.after(0, self._failed, msg)
                return
            self.cfg["ip"] = ip
            save_cfg(self.cfg)
            cred = ""
            if user:
                cred = urllib.parse.quote(user, safe="") + (":" + urllib.parse.quote(pw, safe="") if pw else "") + "@"
            host = ip if ":" in ip else f"{ip}:554"
            url = f"rtsp://{cred}{host}/{self.cfg['path']}"
            if self.bridge:
                self.bridge.stop()
            _, size, fps = next((o for o in OUTPUTS if o[0] == self.cfg.get("output")), OUTPUTS[0])
            self.bridge = Bridge(url, fflags="nobuffer", vcam_fps=fps, out_size=size, log=log)
            self.bridge.zoom = zoom_factor(self.cfg.get("zoom", ZOOMS[0]))
            self.bridge.start()
            self.err_since = 0.0
            log(f"connecting to {ip} /{self.cfg['path']}")
        finally:
            self.busy = False

    def _failed(self, msg: str) -> None:
        self.want_live = False
        self.b_conn.config(text="Connect")
        self.set_status(msg, BAD)

    def disconnect(self) -> None:
        self.want_live = False
        self.b_conn.config(text="Connect")
        b, self.bridge = self.bridge, None
        if b:
            threading.Thread(target=b.stop, daemon=True).start()
        self.set_status("Disconnected. Webcam apps will show the OBS logo until you Connect again.", MUTED)

    def toggle_preview(self) -> None:
        self.preview_on = not self.preview_on
        self.b_prev.config(text="Hide preview" if self.preview_on else "Show preview")
        if not self.preview_on:
            self.preview.config(image="")
            self.photo = None

    def quit(self) -> None:
        self.want_live = False
        if self.bridge:
            self.bridge.stop()
        self.root.destroy()

    # -------------------------------------------------------------- 4x a second
    def tick(self) -> None:
        b = self.bridge
        if b and self.want_live:
            if b.state == "live":
                self.err_since = 0.0
                self.set_status(f"LIVE  {b.fps:4.1f} fps  {b.size[0]}x{b.size[1]}  from {self.cfg['ip']}\n"
                                f'Webcam name: "{CAM_NAME}".', OK)
            elif b.state == "error":
                msg = b.error
                if "could not be started" in msg or "in use" in msg:
                    msg = "OBS's own Virtual Camera is running. Stop it in OBS (or close OBS)."
                self.set_status(f"Problem: {msg}  (retrying)", BAD)
                self.err_since = self.err_since or time.time()
            else:
                self.set_status(f"Connecting to {self.cfg['ip']} ... {b.error}", ACCENT)
                self.err_since = self.err_since or time.time()
            # camera got a new address (router restarted)? search again after 15 s of trouble
            if self.err_since and time.time() - self.err_since > 15 and not self.busy \
                    and "OBS" not in self.status.cget("text"):
                log("no picture for 15 s, searching for the camera again")
                self.err_since = 0.0
                self.busy = True
                threading.Thread(target=self._find_and_start,
                                 args=(self.cfg["user"], self.cfg["password"], ""), daemon=True).start()
            if self.preview_on and b._last is not None:
                import cv2
                f = b._last
                small = cv2.resize(f, (448, int(448 * f.shape[0] / f.shape[1])), interpolation=cv2.INTER_AREA)
                ok, ppm = cv2.imencode(".ppm", small)
                if ok:
                    self.photo = tk.PhotoImage(data=ppm.tobytes(), format="PPM")
                    self.preview.config(image=self.photo)
        self.root.after(250 if not self.preview_on else 66, self.tick)


def main() -> None:
    autostart = "--autostart" in sys.argv
    try:  # one copy only
        lock = socket.socket()
        lock.bind(("127.0.0.1", 47331))
    except OSError:
        if not autostart:
            ctypes.windll.user32.MessageBoxW(None, f"{APP} is already running (check the taskbar).",
                                             APP, 0x40)
        return
    try:
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x8000)
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    log("start" + (" (autostart)" if autostart else ""))
    root = tk.Tk()
    App(root, autostart)
    root.mainloop()
    lock.close()


if __name__ == "__main__":
    main()
