"""Register (or unregister) a DirectShow virtual-camera DLL for the CURRENT USER only.

No admin needed: HKEY_CLASSES_ROOT is redirected to HKCU\\Software\\Classes in this
process before the DLL's own DllRegisterServer runs, so every key it writes lands
in the user's hive. Run with a Python of the same bitness as the DLL.

    python vcam_register.py app\\vcam\\obs-virtualcam-module64.dll [--unregister]
"""
import ctypes, sys, winreg
from ctypes import wintypes

dll_path = sys.argv[1]
unreg = "--unregister" in sys.argv

advapi = ctypes.WinDLL("advapi32")
advapi.RegOverridePredefKey.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
ole = ctypes.WinDLL("ole32")
ole.CoInitialize(None)

hkcu_classes = winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, r"Software\Classes", 0, winreg.KEY_ALL_ACCESS)
HKCR = wintypes.HANDLE(0xFFFFFFFF80000000 if ctypes.sizeof(ctypes.c_void_p) == 8 else 0x80000000)  # sign-extended HKEY_CLASSES_ROOT
rc = advapi.RegOverridePredefKey(HKCR, wintypes.HANDLE(hkcu_classes.handle))
if rc:
    sys.exit(f"RegOverridePredefKey failed: {rc}")

dll = ctypes.WinDLL(dll_path)
fn = dll.DllUnregisterServer if unreg else dll.DllRegisterServer
fn.restype = ctypes.c_long
hr = fn()
advapi.RegOverridePredefKey(HKCR, None)
print(("unregister" if unreg else "register"), "hr=0x%08X" % (hr & 0xFFFFFFFF))
sys.exit(0 if hr >= 0 else 1)
