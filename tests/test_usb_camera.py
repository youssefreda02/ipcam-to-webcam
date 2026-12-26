"""The window and the camera worker, with fake cameras (no camera is opened).

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.environ.get("IPCAM_APP_DIR") or os.path.join(HERE, "..", "app"))
TMP = tempfile.mkdtemp(prefix="ipcam-test-")
os.environ["APPDATA"] = TMP          # the app's settings and log go here, never to the real ones

import cv2  # noqa: E402
import numpy as np  # noqa: E402
import tkinter as tk  # noqa: E402

import app as A  # noqa: E402
import bridge  # noqa: E402
import camera_list  # noqa: E402
import switcher  # noqa: E402

PATH_A = r"\\?\usb#vid_1111&pid_0001&mi_00#6&aaaa&0&0001#{65e8773d}\global"
PATH_B = r"\\?\usb#vid_1111&pid_0001&mi_00#6&bbbb&0&0002#{65e8773d}\global"
CAM_A = {"index": 0, "name": "Cam A", "path": PATH_A, "virtual": False, "modes": []}
SPEC_A = {"source": "usb", "usb_name": "Cam A", "usb_path": PATH_A}
REAL_VIDEOCAPTURE = cv2.VideoCapture
REAL_LIST = camera_list.list_cameras
REAL_PRIVACY = camera_list.privacy_block
FAST = dict(GAP=0.3, STEADY=0.6, RECENT=0.6, OTHER_STOP=2.0, OTHER_RESTART=1.0)
KEEP: list = []


# ---------------------------------------------------------------- fake worker (for the window tests)
class FakeBridge:
    """Follows the worker's contract: good frames (real ones, or dark ones once it has
    worked) update last_good / good_since; it never gives up."""
    behaviour: dict = {}       # "Cam A" / "wifi" -> good / black / busy / unplugged / notfound
    made: list = []
    stop_delay = 0.0

    def __init__(self, source, output=False, out_size=None, worked=False, resolve=None, **kw):
        self.usb = {"name": source.get("usb_name", source.get("name")), "path": source.get("usb_path", "")} \
            if isinstance(source, dict) and source.get("source") != "wifi" else None
        self.key = self.usb["name"] if self.usb else "wifi"
        self.output, self.out_size, self.worked = output, out_size, worked
        self.state, self.problem, self.error = "connecting", "", ""
        self.black = False
        self.fps = self.probe_fps = self.proc_ms = 0.0
        self.frames, self.size, self.src_size, self.mode, self.got = 0, (0, 0), (0, 0), None, None
        self.history, self._last, self.last_frame_t = [], None, 0.0
        self.last_good = self.good_since = self._real_since = self._real_last = self.last_bright = 0.0
        self.obs_error, self.cam, self.w11 = "", None, None
        self.zoom, self.cx, self.cy = 1.0, 0.5, 0.5
        self.started = self.stopped = False
        FakeBridge.made.append(self)

    def seen(self):
        return switcher.Seen(self.last_good, self.good_since, self.last_bright)

    def start(self):
        self.started = True
        threading.Thread(target=self._go, daemon=True).start()

    def _go(self):
        time.sleep(0.05)
        while not self.stopped:
            kind = FakeBridge.behaviour.get(self.key, "good")
            now = time.perf_counter()
            if kind in ("good", "black"):
                self.state, self.problem = "live", ""
                self.last_frame_t, self.frames = now, self.frames + 1
                self.fps = getattr(self, "fixed_fps", 30.0)
                self.src_size, self.size = (1280, 720), self.out_size or (1280, 720)
                self._last = np.full((480, 640, 3), 120, np.uint8)
                self.black = kind == "black"
                if kind == "good":
                    self.last_bright = now
                    if not self._real_since or now - self._real_last > switcher.GAP:
                        self._real_since = now
                    self._real_last = now
                    if now - self._real_since >= switcher.STEADY:
                        self.worked = True
                if kind == "good" or self.worked:
                    if not self.good_since or now - self.last_good > switcher.GAP:
                        self.good_since = now
                    self.last_good = now
            else:
                self.state, self.problem, self.error = "error", kind, kind
            time.sleep(0.03)

    def stop(self):
        time.sleep(FakeBridge.stop_delay)
        self.stopped, self.state = True, "stopped"

    def set_output(self, on):
        self.output = on


def write_cfg(cfg: dict) -> None:
    os.makedirs(A.DATA, exist_ok=True)
    with open(A.CFG, "w", encoding="utf-8") as f:
        json.dump(cfg, f)


def clear_data() -> None:
    if os.path.isdir(A.DATA):
        for f in os.listdir(A.DATA):
            os.remove(os.path.join(A.DATA, f))


def disk_cfg() -> dict:
    with open(A.CFG, encoding="utf-8") as f:
        return json.load(f)


WIFI_CFG = {"user": "u", "path": "stream2"}
CHOSEN_WIFI = dict(WIFI_CFG, chosen={"source": "wifi", "worked": True})
USB_THEN_WIFI = dict(WIFI_CFG, chosen=dict(SPEC_A, worked=True), other={"source": "wifi", "worked": True})


class WindowTest(unittest.TestCase):
    cams = [CAM_A]

    def setUp(self):
        clear_data()
        FakeBridge.behaviour, FakeBridge.made, FakeBridge.stop_delay = {}, [], 0.0
        self.saved = {k: getattr(A, k) for k in ("Bridge", "vcam_installed", "drivers_ok", "set_autostart",
                                                  "find_camera")}
        self.saved_sw = {k: getattr(switcher, k) for k in FAST}
        A.Bridge = FakeBridge
        A.vcam_installed = A.drivers_ok = lambda: True
        A.set_autostart = lambda on: None
        A.find_camera = lambda user, pw, hint, path, log: ("10.0.0.5", "ok")
        for k, v in FAST.items():
            setattr(switcher, k, v)
        camera_list.list_cameras = lambda modes_for=None: [dict(c) for c in self.cams]
        self.root = None

    def tearDown(self):
        if self.root is not None:
            try:
                self.app.quit()
                self.pump(5, lambda: not self.alive())
            except tk.TclError:
                pass
        for k, v in self.saved.items():
            setattr(A, k, v)
        for k, v in self.saved_sw.items():
            setattr(switcher, k, v)
        camera_list.list_cameras = REAL_LIST

    def alive(self) -> bool:
        try:
            self.root.winfo_exists()
            return True
        except tk.TclError:
            return False

    def start(self):
        self.root = tk.Tk()
        self.app = A.App(self.root, False)
        KEEP.append((self.root, self.app))   # freed at exit by the main thread, never by a worker thread
        return self.app

    def pump(self, secs, until=None):
        t_end = time.time() + secs
        while time.time() < t_end:
            try:
                self.root.update()
            except tk.TclError:
                break
            if until and until():
                return True
            time.sleep(0.02)
        return bool(until and until())

    def shown(self):
        b = self.app.bridge
        return b.key if b is not None else None


class TestSwitching(WindowTest):
    """One rule decides; nothing is given up for good."""

    def wifi_shown(self):
        write_cfg(CHOSEN_WIFI)
        a = self.start()
        self.assertTrue(self.pump(5, lambda: self.shown() == "wifi"))
        return a, a.bridge

    def test_busy_usb_camera_never_takes_the_working_wifi_picture(self):
        FakeBridge.behaviour = {"wifi": "good", "Cam A": "busy"}
        a, wifi = self.wifi_shown()
        a.choose(SPEC_A)
        self.pump(2.5)
        self.assertIs(a.bridge, wifi)
        self.assertTrue(wifi.output and not wifi.stopped)
        saved = disk_cfg()
        self.assertEqual(saved["chosen"]["usb_path"], PATH_A, "his last button is saved")
        self.assertEqual(saved["other"]["source"], "wifi", "the working camera is saved as other")
        self.assertIn("Showing the Wi-Fi camera for now", a.status.cget("text"))
        self.assertIn("another program may be using it", a.status.cget("text"))

    def test_working_usb_camera_takes_over_once_steady_and_wifi_rests_later(self):
        FakeBridge.behaviour = {"wifi": "good", "Cam A": "good"}
        a, wifi = self.wifi_shown()
        a.choose(SPEC_A)
        self.assertTrue(self.pump(3, lambda: self.shown() == "Cam A"))
        self.assertFalse(wifi.output)
        self.assertFalse(wifi.stopped, "other keeps running until chosen has been steady for OTHER_STOP")
        self.assertTrue(self.pump(5, lambda: wifi.stopped), "then the other worker may rest")
        self.assertTrue(disk_cfg()["chosen"]["worked"])

    def test_new_camera_works_briefly_then_dies(self):
        FakeBridge.behaviour = {"wifi": "good", "Cam A": "good"}
        a, wifi = self.wifi_shown()
        a.choose(SPEC_A)
        self.assertTrue(self.pump(3, lambda: self.shown() == "Cam A"))
        FakeBridge.behaviour["Cam A"] = "busy"
        self.assertTrue(self.pump(3, lambda: self.shown() == "wifi"), "back to the camera that works")
        FakeBridge.behaviour["Cam A"] = "good"
        self.assertTrue(self.pump(3, lambda: self.shown() == "Cam A"), "and the chosen one returns by itself")

    def test_wifi_stall_while_new_camera_is_tried_keeps_the_wifi_picture(self):
        FakeBridge.behaviour = {"wifi": "good", "Cam A": "busy"}
        a, wifi = self.wifi_shown()
        a.choose(SPEC_A)
        FakeBridge.behaviour["wifi"] = "notfound"
        self.pump(3)
        self.assertIs(a.bridge, wifi, "a stalled picture is kept; an unproven camera is never shown")
        self.assertFalse(wifi.stopped)
        FakeBridge.behaviour["wifi"] = "good"
        self.pump(1)
        self.assertIs(a.bridge, wifi)

    def test_pc_restart_with_chosen_missing_shows_other_then_chosen(self):
        write_cfg(USB_THEN_WIFI)
        FakeBridge.behaviour = {"wifi": "good", "Cam A": "unplugged"}
        a = self.start()
        self.assertTrue(self.pump(4, lambda: self.shown() == "wifi"))
        self.assertIn("is not plugged in", a.status.cget("text"))
        FakeBridge.behaviour["Cam A"] = "good"
        self.assertTrue(self.pump(4, lambda: self.shown() == "Cam A"))

    def test_chosen_dies_after_a_long_time_other_starts_again(self):
        write_cfg(USB_THEN_WIFI)
        FakeBridge.behaviour = {"wifi": "good", "Cam A": "good"}
        a = self.start()
        self.assertTrue(self.pump(3, lambda: self.shown() == "Cam A"))
        self.assertTrue(self.pump(6, lambda: "wifi" not in a.pool), "other rests while chosen is steady")
        FakeBridge.behaviour["Cam A"] = "busy"
        self.assertTrue(self.pump(5, lambda: self.shown() == "wifi"), "other starts again and is shown")

    def test_both_dead_then_either_comes_back(self):
        write_cfg(USB_THEN_WIFI)
        FakeBridge.behaviour = {"wifi": "notfound", "Cam A": "busy"}
        a = self.start()
        self.pump(2)
        self.assertIsNone(self.shown())
        self.assertIn("No picture", a.status.cget("text"))
        FakeBridge.behaviour["wifi"] = "good"
        self.assertTrue(self.pump(3, lambda: self.shown() == "wifi"))
        FakeBridge.behaviour["Cam A"] = "good"
        self.assertTrue(self.pump(3, lambda: self.shown() == "Cam A"))

    def test_a_shown_camera_that_stops_is_never_called_live(self):
        write_cfg({"chosen": dict(SPEC_A, worked=True)})
        FakeBridge.behaviour = {"Cam A": "good"}
        a = self.start()
        self.assertTrue(self.pump(3, lambda: self.shown() == "Cam A"))
        self.assertTrue(a.status.cget("text").startswith("LIVE"))
        FakeBridge.behaviour["Cam A"] = "unplugged"
        self.assertTrue(self.pump(3, lambda: "No picture" in a.status.cget("text")))
        self.assertIn("The last picture is kept", a.status.cget("text"))
        self.assertIn("is not plugged in", a.status.cget("text"))

    def test_clicking_the_shown_camera_makes_it_chosen(self):
        write_cfg(USB_THEN_WIFI)
        FakeBridge.behaviour = {"wifi": "good", "Cam A": "busy"}
        a = self.start()
        self.assertTrue(self.pump(4, lambda: self.shown() == "wifi"))
        wifi = a.bridge
        a.pick_wifi()                                   # the camera that is shown
        self.assertEqual(a.chosen["source"], "wifi")
        self.assertEqual(disk_cfg()["chosen"]["source"], "wifi")
        FakeBridge.behaviour["Cam A"] = "good"          # the old one comes back
        self.pump(2.5)
        self.assertIs(a.bridge, wifi, "no automatic return after the shown camera was pressed")
        self.assertFalse(wifi.stopped, "pressing never restarts a running camera")

    def test_dark_room_with_one_camera_keeps_it_and_says_dark_picture(self):
        write_cfg({"chosen": dict(SPEC_A, worked=True)})
        FakeBridge.behaviour = {"Cam A": "black"}
        a = self.start()
        self.assertTrue(self.pump(3, lambda: self.shown() == "Cam A"))
        self.pump(1.5)
        self.assertEqual(self.shown(), "Cam A")
        self.assertTrue(a.status.cget("text").startswith("Dark picture"), a.status.cget("text"))
        self.assertNotIn("LIVE", a.status.cget("text"))

    def test_camera_that_worked_but_now_sends_black_never_beats_bright_wifi(self):
        write_cfg(USB_THEN_WIFI)                        # e.g. replugged, or after a PC restart
        FakeBridge.behaviour = {"wifi": "good", "Cam A": "black"}
        a = self.start()
        self.assertTrue(self.pump(3, lambda: self.shown() == "wifi"))
        self.pump(2)
        self.assertEqual(self.shown(), "wifi")
        self.assertIn("shows only black", a.status.cget("text"))
        FakeBridge.behaviour["Cam A"] = "good"          # the light goes on / the cover comes off
        self.assertTrue(self.pump(3, lambda: self.shown() == "Cam A"))

    def test_black_new_camera_is_never_shown(self):
        FakeBridge.behaviour = {"wifi": "good", "Cam A": "black"}
        a, wifi = self.wifi_shown()
        a.choose(SPEC_A)
        self.pump(2)
        self.assertIs(a.bridge, wifi)
        self.assertIn("shows only black", a.status.cget("text"))


class TestReport(WindowTest):
    """The report holds a fixed list of fields: no address, stream path, login, raw error or log."""

    def test_report_has_no_address_path_login_raw_error_or_log(self):
        write_cfg({"user": "camuser", "ip": "192.168.77.21", "ip_manual": "192.168.77.21:8554",
                   "path": "live/ch00_1?user=admin&pwd=hunter2", "chosen": dict(SPEC_A, worked=True),
                   "other": {"source": "wifi", "worked": True}})
        with open(A.LOG, "a", encoding="utf-8") as f:
            f.write("2026-12-26 10:00:00 connecting to 192.168.77.21 /live/ch00_1?user=admin&pwd=hunter2\n")
        a = self.start()
        self.pump(1)
        b = a.worker(a.chosen)
        b.history.append("12:00:00 " + bridge.reason_of(OSError(5, r"Access denied C:\Users\someone\secret")))
        text = a.report_text().replace("@@CAMERAS@@", "\n".join(a.camera_lines()))
        for bad in ("192.168.77", "ch00_1", "hunter2", "camuser", "connecting to", "8554", "secret", "someone"):
            self.assertNotIn(bad, text)
        self.assertIn("system (code 5)", text)
        self.assertIn("Cameras on this PC", text)
        self.assertIn("vid_1111 pid_0001", text)


class TestStatusQuitSettings(WindowTest):
    def test_measured_rate_is_shown_with_a_hint_when_low(self):
        write_cfg({"chosen": dict(SPEC_A, worked=True)})
        a = self.start()
        self.assertTrue(self.pump(3, lambda: self.shown() == "Cam A"))
        a.bridge.fixed_fps = 15.0
        self.pump(3, lambda: a.bridge.frames > 70)
        self.pump(0.3)
        text = a.status.cget("text")
        self.assertIn("15.0 fps", text)
        self.assertIn("only 15 pictures a second", text)

    def test_unplugged_twin_is_never_used_silently(self):
        twin = dict(CAM_A, path=PATH_B)
        self.assertIsNone(camera_list.find([twin], PATH_A, "Cam A"))
        self.assertTrue(camera_list.same_name_elsewhere([twin], PATH_A, "Cam A"))
        self.cams = [twin]
        FakeBridge.behaviour = {"Cam A": "unplugged"}
        write_cfg({"chosen": dict(SPEC_A, worked=True)})
        a = self.start()
        self.pump(1)
        self.assertIn("press its button once", a.status.cget("text"))

    def test_a_second_report_press_while_writing_does_nothing(self):
        write_cfg({"chosen": dict(SPEC_A, worked=True)})
        a = self.start()
        self.pump(0.5)
        calls, saved = [], (A.desktop_dir, A.subprocess)
        A.desktop_dir = lambda: TMP
        A.subprocess = type("S", (), {"Popen": staticmethod(lambda *x, **k: None)})
        a.camera_lines = lambda: (calls.append(1), time.sleep(1.0), ["  (slow driver)"])[2]
        try:
            a.save_report()
            a.save_report()
            a.save_report()
            self.pump(2, lambda: not a.report_busy)
            self.assertEqual(len(calls), 1)
            a.save_report()                             # after it finished, a new one is fine
            self.pump(2, lambda: not a.report_busy)
            self.assertEqual(len(calls), 2)
        finally:
            A.desktop_dir, A.subprocess = saved

    def test_quit_does_not_freeze(self):
        FakeBridge.stop_delay = 5.0
        write_cfg({"chosen": dict(SPEC_A, worked=True)})
        a = self.start()
        self.pump(3, lambda: self.shown() == "Cam A")
        t = time.perf_counter()
        a.quit()
        self.assertLess(time.perf_counter() - t, 0.5)
        self.assertEqual(self.root.state(), "withdrawn")
        self.assertTrue(self.pump(6, lambda: not self.alive()))
        self.root = None

    def test_unreadable_settings_file_is_kept_and_app_starts(self):
        os.makedirs(A.DATA, exist_ok=True)
        with open(A.CFG, "w") as f:
            f.write("{not json")
        a = self.start()
        self.pump(0.3)
        self.assertEqual(a.zoom, 1.0)
        self.assertTrue(any(n.startswith("config.json.broken-") for n in os.listdir(A.DATA)))

    def test_wrong_types_fall_back_to_defaults(self):
        write_cfg({"cx": "abc", "cy": float("nan"), "zoom_level": "huge", "chosen": "x", "other": 5,
                   "autostart": "yes", "output": 7, "user": 3})
        a = self.start()
        self.pump(0.3)
        self.assertEqual((a.zoom, a.cx, a.cy), (1.0, 0.5, 0.5))
        self.assertIsNone(a.chosen)
        self.assertIsNone(a.other)
        self.assertIs(a.cfg["autostart"], False)

    def test_settings_from_older_versions_are_carried_over(self):
        self.assertEqual(A.clean_cfg({"user": "u", "zoom": "2x"})["chosen"], {"source": "wifi", "worked": True})
        self.assertEqual(A.clean_cfg({"user": "u", "zoom": "2x"})["zoom_level"], 2.0)
        old = A.clean_cfg({"source": "usb", "usb_name": "Cam A", "usb_path": PATH_A, "fallback": {"source": "wifi"}})
        self.assertEqual(old["chosen"], dict(SPEC_A, worked=True))
        self.assertEqual(old["other"], {"source": "wifi", "worked": True})
        self.assertNotIn("source", old)

    def test_unreadable_password_is_kept_and_saving_is_one_step(self):
        write_cfg({"chosen": {"source": "wifi", "worked": True}, "user": "u", "password_dpapi": "00ff00ff"})
        cfg = A.load_cfg()
        self.assertEqual(cfg["password"], "")
        A.save_cfg(cfg)
        A.save_cfg(cfg)
        self.assertEqual(disk_cfg()["password_dpapi"], "00ff00ff", "a password that cannot be read is kept")
        self.assertTrue(os.path.exists(A.CFG + ".bak"))
        self.assertFalse(os.path.exists(A.CFG + ".tmp"))


class TestRoles(unittest.TestCase):
    def test_choose_roles(self):
        usb = dict(SPEC_A, worked=True)
        wifi = {"source": "wifi", "worked": True}
        new = {"source": "usb", "usb_name": "Cam B", "usb_path": PATH_B}
        # a new camera while Wi-Fi is shown: Wi-Fi becomes other
        self.assertEqual(A.choose_roles(new, wifi, None, wifi), (dict(new, worked=False), wifi))
        # pressing the shown other: roles swap, both keep their "worked" mark
        self.assertEqual(A.choose_roles({"source": "wifi"}, usb, wifi, wifi), (wifi, usb))
        # a camera that never worked never becomes other
        self.assertEqual(A.choose_roles(new, dict(usb, worked=False), None, None), (dict(new, worked=False), None))


class TestPreview(unittest.TestCase):
    def test_wifi_preview_is_cropped_like_the_webcam(self):
        f = np.full((720, 1280, 3), 100, np.uint8)
        f[:, :100] = (0, 0, 255)                          # a red edge that the 4:3 crop cuts away
        p = A.preview_frame(cv2, f)
        self.assertEqual(p.shape[:2], (A.PREV_H, A.PREV_W))
        self.assertLess(int(p[..., 2].max()) - 100, 5, "the cut-away edge must not show in the preview")


# ---------------------------------------------------------------- fake camera (for the worker tests)
class FakeCapture:
    plan: dict = {}            # (w, h, fourcc) / "default" / "url" / "*" -> (kind, fps[, real size])
    opens: list = []
    calls: list = []
    raise_after = 0            # read() raises after this many frames (0 = never)
    made: list = []

    def __init__(self, index, api=None, params=None):
        self.p = {"w": 640, "h": 480, "fcc": "YUY2"}
        self.url = isinstance(index, str)
        self.custom = self.url
        self.my_calls, self.n = [], 0
        FakeCapture.calls.append(self.my_calls)
        if params and not self.url:
            d = dict(zip(params[::2], params[1::2]))
            self.p["w"] = d.get(cv2.CAP_PROP_FRAME_WIDTH, self.p["w"])
            self.p["h"] = d.get(cv2.CAP_PROP_FRAME_HEIGHT, self.p["h"])
            if cv2.CAP_PROP_FOURCC in d:
                self.p["fcc"] = bridge.fourcc_str(d[cv2.CAP_PROP_FOURCC])
            self.custom = True
        FakeCapture.opens.append(self.key())
        FakeCapture.made.append(self)

    def key(self):
        if self.url:
            return "url"
        return (self.p["w"], self.p["h"], self.p["fcc"]) if self.custom else "default"

    def isOpened(self):
        return True

    def set(self, prop, v):
        self.my_calls.append((prop, v))
        if prop == cv2.CAP_PROP_FRAME_WIDTH:
            self.p["w"], self.custom = int(v), True
        elif prop == cv2.CAP_PROP_FRAME_HEIGHT:
            self.p["h"], self.custom = int(v), True
        elif prop == cv2.CAP_PROP_FOURCC:
            self.p["fcc"], self.custom = bridge.fourcc_str(v), True
        return True

    def get(self, prop):
        if prop == cv2.CAP_PROP_FRAME_WIDTH:
            return self.p["w"]
        if prop == cv2.CAP_PROP_FRAME_HEIGHT:
            return self.p["h"]
        if prop == cv2.CAP_PROP_FOURCC:
            return bridge.fourcc_int(self.p["fcc"])
        return 0

    def read(self):
        plan = FakeCapture.plan.get(self.key(), FakeCapture.plan.get("*", ("dead", 30)))
        kind, fps = plan[0], plan[1]
        die_after = plan[3] if len(plan) > 3 else 0
        if kind == "dead" or (die_after and self.n >= die_after):
            time.sleep(0.05)
            return False, None
        if FakeCapture.raise_after and self.n >= FakeCapture.raise_after:
            raise cv2.error(r"camera exploded at C:\Users\someone\secret")
        time.sleep(1.0 / fps)
        self.n += 1
        w, h = plan[2] if len(plan) > 2 and plan[2] else (self.p["w"], self.p["h"])
        return True, np.full((h, w, 3), 0 if kind == "black" else 120, np.uint8)

    def release(self):
        pass


class WorkerTest(unittest.TestCase):
    modes = [(1920, 1080, 30.0, "MJPG"), (1280, 720, 30.0, "MJPG"), (640, 480, 30.0, "YUY2")]

    def setUp(self):
        FakeCapture.plan, FakeCapture.opens, FakeCapture.calls, FakeCapture.raise_after = {}, [], [], 0
        FakeCapture.made = []
        cv2.VideoCapture = FakeCapture
        cam = dict(CAM_A, modes=self.modes)
        camera_list.list_cameras = lambda modes_for=None: [dict(cam)]
        camera_list.privacy_block = lambda: ""
        self.saved = (bridge.FIRST_FRAME_SECS, bridge.PROBE_SECS, switcher.STEADY)
        bridge.FIRST_FRAME_SECS, bridge.PROBE_SECS, switcher.STEADY = 0.4, 0.3, 0.6
        self.b = None

    def tearDown(self):
        if self.b:
            self.b.stop()
        cv2.VideoCapture = REAL_VIDEOCAPTURE
        camera_list.list_cameras = REAL_LIST
        camera_list.privacy_block = REAL_PRIVACY
        bridge.FIRST_FRAME_SECS, bridge.PROBE_SECS, switcher.STEADY = self.saved

    def worker(self, **kw):
        self.b = bridge.Bridge(kw.pop("source", {"name": "Cam A", "path": PATH_A}), out_size=(640, 480), obs=False,
                               win11=False, output=kw.pop("output", False), log=lambda m: None, **kw)
        self.b.start()
        return self.b

    def wait(self, pred, secs):
        t_end = time.time() + secs
        while time.time() < t_end:
            if pred():
                return True
            time.sleep(0.05)
        return pred()


class TestModes(WorkerTest):
    def test_mode_that_opens_but_sends_nothing_is_left_for_a_lower_one(self):
        FakeCapture.plan = {(1920, 1080, "MJPG"): ("dead", 30), (1280, 720, "MJPG"): ("good", 30)}
        b = self.worker()
        self.assertTrue(self.wait(lambda: b.state == "live", 8), b.history)
        self.assertEqual(b.mode[:2], (1280, 720))
        time.sleep(1.0)
        self.assertLessEqual(FakeCapture.opens.count((1920, 1080, "MJPG")), 2, "a dead mode is not retried forever")

    def test_falls_back_to_vga_then_the_camera_default(self):
        FakeCapture.plan = {(640, 480, "YUY2"): ("good", 30)}
        b = self.worker()
        self.assertTrue(self.wait(lambda: b.state == "live", 10), b.history)
        self.assertEqual(b.mode, (640, 480, 30.0, "YUY2"))
        self.b.stop()
        FakeCapture.plan = {"default": ("good", 30)}
        b = self.worker()
        self.assertTrue(self.wait(lambda: b.state == "live", 12), b.history)
        self.assertIsNone(b.mode)

    def test_asks_for_30_fps_before_the_format_and_measures_the_rate(self):
        FakeCapture.plan = {(1920, 1080, "MJPG"): ("good", 15)}
        b = self.worker()
        self.assertTrue(self.wait(lambda: b.state == "live", 8), b.history)
        seq = [p for p, _ in FakeCapture.calls[0]]
        self.assertEqual(seq[0], cv2.CAP_PROP_FPS)
        self.assertEqual(dict(FakeCapture.calls[0])[cv2.CAP_PROP_FPS], 30)
        self.assertEqual(seq[-1], cv2.CAP_PROP_FOURCC)
        self.assertTrue(10 <= b.probe_fps <= 20, b.probe_fps)
        self.assertTrue(self.wait(lambda: 10 <= b.fps <= 20, 3), b.fps)

    def test_mode_that_dies_twice_soon_after_opening_is_set_aside(self):
        FakeCapture.plan = {(1920, 1080, "MJPG"): ("good", 30, None, 20), (1280, 720, "MJPG"): ("good", 30)}
        b = self.worker()
        self.assertTrue(self.wait(lambda: b.mode is not None and b.mode[:2] == (1280, 720) and b.state == "live", 15),
                        b.history)
        time.sleep(1.5)
        tries = sum(1 for c in FakeCapture.made if c.key() == (1920, 1080, "MJPG") and c.n > 0)
        self.assertEqual(tries, 2, "two tries, then set aside")
        self.assertIn((1920, 1080, 30.0, "MJPG"), b.set_aside)
        self.assertEqual(b.mode[:2], (1280, 720))

    def test_size_and_format_are_read_back_from_the_first_real_frame(self):
        FakeCapture.plan = {(1920, 1080, "MJPG"): ("good", 30, (1280, 720))}   # asked 1080p, delivers 720p
        b = self.worker()
        self.assertTrue(self.wait(lambda: b.state == "live", 8), b.history)
        self.assertEqual(b.got, (1280, 720, "MJPG"))
        self.assertEqual(b.src_size, (1280, 720))


class TestWorkerPicture(WorkerTest):
    def test_black_frames_are_no_good_frames_until_the_camera_has_worked(self):
        FakeCapture.plan = {"*": ("black", 30)}
        b = self.worker()
        self.assertTrue(self.wait(lambda: b.state == "live" and b.black, 12), b.history)
        self.assertEqual(b.last_good, 0.0)
        self.assertFalse(b.worked)
        FakeCapture.plan = {"*": ("good", 30)}
        self.assertTrue(self.wait(lambda: b.worked and switcher.steady(b.seen(), time.perf_counter()) > 0.5, 6))
        FakeCapture.plan = {"*": ("black", 30)}                  # now a dark room: still good frames
        time.sleep(1.0)
        self.assertLess(time.perf_counter() - b.last_good, 0.3)

    def test_a_worker_under_test_feeds_no_webcam_until_its_output_is_on(self):
        FakeCapture.plan = {"*": ("good", 30)}
        b = self.worker(output=False)
        self.assertTrue(self.wait(lambda: b.worked, 8))
        self.assertEqual(b._last_sent, 0.0)
        b.set_output(True)
        self.assertTrue(self.wait(lambda: b._last_sent > 0, 2))

    def test_raw_error_text_never_reaches_the_history(self):
        FakeCapture.plan = {"*": ("good", 30)}
        FakeCapture.raise_after = 20
        b = self.worker()
        self.assertTrue(self.wait(lambda: any("opencv (code" in h for h in b.history), 10), b.history)
        self.assertFalse(any("secret" in h or "someone" in h for h in b.history), b.history)

    def test_wifi_worker_keeps_looking_for_the_camera(self):
        calls = []

        def resolve():
            calls.append(1)
            return (None, "not found on 192.168.1.0/24") if len(calls) < 3 else ("rtsp://cam/stream2", "")
        FakeCapture.plan = {"url": ("good", 30)}
        b = self.worker(source={"source": "wifi"}, resolve=resolve)
        self.assertTrue(self.wait(lambda: b.state == "live", 10), b.history)
        self.assertGreaterEqual(len(calls), 3)
        self.assertFalse(any("192.168" in h for h in b.history), "addresses stay out of the history")


if __name__ == "__main__":
    unittest.main()
