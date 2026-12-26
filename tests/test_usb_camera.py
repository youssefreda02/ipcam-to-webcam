"""Tests for the USB-camera path. No camera is opened: fake cameras and fake engines.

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

PATH_A = r"\\?\usb#vid_1111&pid_0001&mi_00#6&aaaa&0&0001#{65e8773d}\global"
PATH_B = r"\\?\usb#vid_1111&pid_0001&mi_00#6&bbbb&0&0002#{65e8773d}\global"
CAM_A = {"index": 0, "name": "Cam A", "path": PATH_A, "virtual": False, "modes": []}
SPEC_A = {"source": "usb", "usb_name": "Cam A", "usb_path": PATH_A}
REAL_VIDEOCAPTURE = cv2.VideoCapture
REAL_LIST = camera_list.list_cameras
REAL_PRIVACY = camera_list.privacy_block
KEEP: list = []


# ---------------------------------------------------------------- fake engine (for the window tests)
class FakeBridge:
    behaviour: dict = {}       # "Cam A" / "wifi" -> good / busy / black / unplugged
    made: list = []
    stop_delay = 0.0

    def __init__(self, source, output=True, out_size=None, **kw):
        self.usb = source if isinstance(source, dict) else None
        self.url = None if self.usb else source
        self.key = self.usb["name"] if self.usb else "wifi"
        self.output, self.out_size = output, out_size
        self.state, self.problem, self.error = "connecting", "", ""
        self.black = self.confirmed = False
        self.fps = self.probe_fps = self.proc_ms = 0.0
        self.frames, self.size, self.src_size, self.mode = 0, (0, 0), (0, 0), None
        self.history, self._last, self.last_frame_t = [], None, 0.0
        self.obs_error, self.cam, self.w11 = "", None, None
        self.zoom, self.cx, self.cy = 1.0, 0.5, 0.5
        self.started = self.stopped = False
        FakeBridge.made.append(self)

    def start(self):
        self.started = True
        threading.Thread(target=self._go, daemon=True).start()

    def _go(self):
        time.sleep(0.05)
        while not self.stopped:
            kind = FakeBridge.behaviour.get(self.key, "good")
            if kind in ("good", "black"):
                self.state, self.problem = "live", ""
                self.last_frame_t = time.perf_counter()
                self.frames += 1
                self.src_size, self.size, self.fps = (1280, 720), self.out_size or (1280, 720), 30.0
                self.black = kind == "black"
                self.confirmed = self.confirmed or kind == "good"
                self._last = np.full((480, 640, 3), 120, np.uint8)
            else:
                self.state, self.problem, self.error = "error", kind, kind
            time.sleep(0.03)

    def stop(self):
        time.sleep(FakeBridge.stop_delay)
        self.stopped, self.state = True, "stopped"

    def set_output(self, on):
        self.output = on


def choose(a, spec: dict) -> None:
    """Pick a camera the way the window's buttons do (older versions had other names)."""
    if hasattr(a, "choose"):
        a.choose(spec)
    elif spec["source"] == "wifi":
        a.pick_wifi()
    else:
        a.pick_usb({"index": 0, "name": spec["usb_name"], "path": spec["usb_path"], "virtual": False, "modes": []})


def engine_kwargs(output: bool) -> dict:
    import inspect
    return {"output": output} if "output" in inspect.signature(bridge.Bridge).parameters else {}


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


class WindowTest(unittest.TestCase):
    cams = [CAM_A]

    def setUp(self):
        clear_data()
        FakeBridge.behaviour, FakeBridge.made, FakeBridge.stop_delay = {}, [], 0.0
        self.saved = {k: getattr(A, k, None) for k in ("Bridge", "vcam_installed", "drivers_ok", "set_autostart",
                                                        "find_camera", "TRIAL_SECS", "FALLBACK_AFTER",
                                                        "FALLBACK_RETRY")}
        A.Bridge = FakeBridge
        A.vcam_installed = A.drivers_ok = lambda: True
        A.set_autostart = lambda on: None
        A.find_camera = lambda user, pw, hint, path, log: ("10.0.0.5", "ok")
        A.TRIAL_SECS, A.FALLBACK_AFTER, A.FALLBACK_RETRY = 1.0, 1.0, 30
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
            if v is not None:
                setattr(A, k, v)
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


class TestKeepThePicture(WindowTest):
    """Point 1: a working picture is never given up for a camera that has not shown one."""

    def wifi_live(self):
        write_cfg({"source": "wifi", "user": "u", "path": "stream2"})
        a = self.start()
        self.assertTrue(self.pump(5, lambda: a.bridge is not None and a.bridge.state == "live"))
        return a, a.bridge

    def test_busy_usb_camera_keeps_wifi_feed_and_setting(self):
        FakeBridge.behaviour = {"wifi": "good", "Cam A": "busy"}
        a, wifi = self.wifi_live()
        choose(a, SPEC_A)
        self.pump(0.5)
        self.assertIs(a.bridge, wifi, "the working Wi-Fi feed must stay while the USB camera is tested")
        self.assertTrue(wifi.output and not wifi.stopped)
        self.assertEqual(disk_cfg().get("source"), "wifi")
        self.assertTrue(self.pump(4, lambda: a.trial is None and a.trial_spec is None))
        self.assertIs(a.bridge, wifi)
        self.assertFalse(wifi.stopped)
        self.assertEqual(disk_cfg().get("source"), "wifi", "a camera that never worked must not be saved")
        self.assertIn("Could not switch", a.status.cget("text"))
        self.assertIn("Still using", a.status.cget("text"))

    def test_after_failed_switch_a_restart_uses_the_working_camera(self):
        FakeBridge.behaviour = {"wifi": "good", "Cam A": "busy"}
        a, wifi = self.wifi_live()
        choose(a, SPEC_A)
        self.pump(4, lambda: getattr(a, "trial_spec", None) is None)
        a.quit()
        self.pump(5, lambda: not self.alive())
        a = self.start()
        self.assertTrue(self.pump(5, lambda: a.bridge is not None and a.bridge.state == "live"))
        self.assertEqual(getattr(a, "active_spec", None) or {"source": a.cfg.get("source")}, {"source": "wifi"})

    def test_working_usb_camera_takes_over_and_wifi_becomes_fallback(self):
        FakeBridge.behaviour = {"wifi": "good", "Cam A": "good"}
        a, wifi = self.wifi_live()
        choose(a, SPEC_A)
        self.assertTrue(self.pump(4, lambda: a.bridge is not wifi and a.bridge is not None))
        self.assertEqual(a.bridge.key, "Cam A")
        self.assertTrue(a.bridge.output)
        self.assertTrue(self.pump(2, lambda: wifi.stopped))
        saved = disk_cfg()
        self.assertEqual((saved["source"], saved["usb_path"]), ("usb", PATH_A))
        self.assertEqual(saved["fallback"], {"source": "wifi"})

    def test_after_restart_dead_saved_camera_falls_back_and_comes_back(self):
        write_cfg({"source": "usb", "usb_name": "Cam A", "usb_path": PATH_A, "user": "u",
                   "fallback": {"source": "wifi"}})
        FakeBridge.behaviour = {"wifi": "good", "Cam A": "busy"}
        a = self.start()
        self.assertTrue(self.pump(6, lambda: a.bridge is not None and a.bridge.key == "wifi" and a.bridge.output))
        self.assertTrue(getattr(a, "on_fallback", False))
        self.assertEqual(disk_cfg().get("source", "usb"), "usb", "the chosen camera stays the remembered one")
        FakeBridge.behaviour["Cam A"] = "good"           # the USB camera is free again
        self.assertTrue(self.pump(6, lambda: a.bridge.key == "Cam A" and a.bridge.output))
        self.assertFalse(a.on_fallback)


class TestBlackPicture(WindowTest):
    """Point 3: black is not a working picture, but a dark room is no reason to leave a camera."""

    def test_black_new_camera_is_not_taken(self):
        write_cfg({"source": "wifi", "user": "u", "path": "stream2"})
        FakeBridge.behaviour = {"wifi": "good", "Cam A": "black"}
        a = self.start()
        self.assertTrue(self.pump(5, lambda: a.bridge is not None and a.bridge.state == "live"))
        wifi = a.bridge
        choose(a, SPEC_A)
        self.pump(4, lambda: getattr(a, "trial_spec", None) is None)
        self.assertIs(a.bridge, wifi)
        self.assertIn("black", a.status.cget("text"))

    def test_dark_room_does_not_switch_away_from_a_camera_that_worked(self):
        write_cfg({"source": "usb", "usb_name": "Cam A", "usb_path": PATH_A, "user": "u",
                   "fallback": {"source": "wifi"}})
        FakeBridge.behaviour = {"wifi": "good", "Cam A": "black"}
        a = self.start()
        self.pump(3.5)                                    # longer than FALLBACK_AFTER
        self.assertEqual(a.bridge.key, "Cam A")
        self.assertFalse(any(b.key == "wifi" for b in FakeBridge.made), "no switch just because it is dark")
        self.assertIn("The picture is black", a.status.cget("text"))


class TestReport(WindowTest):
    """Point 4: the report holds a fixed list of fields: no address, stream path, login or raw log."""

    def test_report_has_no_address_path_login_or_log(self):
        write_cfg({"source": "usb", "usb_name": "Cam A", "usb_path": PATH_A, "user": "camuser",
                   "ip": "192.168.77.21", "ip_manual": "192.168.77.21:8554",
                   "path": "live/ch00_1?user=admin&pwd=hunter2", "fallback": {"source": "wifi"}})
        with open(A.LOG, "a", encoding="utf-8") as f:
            f.write("2026-12-26 10:00:00 connecting to 192.168.77.21 /live/ch00_1?user=admin&pwd=hunter2\n")
        a = self.start()
        self.pump(1)
        text = a.report_text()
        for bad in ("192.168.77", "ch00_1", "hunter2", "camuser", "connecting to", "8554"):
            self.assertNotIn(bad, text)
        self.assertIn("Cameras on this PC", text)
        self.assertIn("vid_1111 pid_0001", text)


class TestStatusAndQuit(WindowTest):
    def test_measured_rate_is_shown_with_a_hint_when_low(self):
        """Point 5 (part): the measured frame rate is shown, and a low one is explained."""
        a = self.start()
        self.pump(0.5)
        b = FakeBridge(dict(name="Cam A", path=PATH_A), out_size=(640, 480))
        b.state, b.fps, b.frames, b.src_size, b.last_frame_t = "live", 15.0, 200, (1920, 1080), time.perf_counter()
        a.bridge, a.active_spec, a.want_live, a.kind = b, SPEC_A, True, "usb"
        a.cfg.update(usb_name="Cam A", usb_path=PATH_A)
        self.pump(0.4)
        text = a.status.cget("text")
        self.assertIn("15.0 fps", text)
        self.assertIn("only 15 pictures a second", text)

    def test_unplugged_twin_is_never_used_silently(self):
        """Point 5 (twins): a camera of the same model elsewhere is not opened by itself."""
        twin = dict(CAM_A, path=PATH_B)
        self.assertIsNone(camera_list.find([twin], PATH_A, "Cam A"))
        self.assertTrue(camera_list.same_name_elsewhere([twin], PATH_A, "Cam A"))
        self.cams = [twin]
        a = self.start()
        self.pump(0.5)
        b = FakeBridge(dict(name="Cam A", path=PATH_A))
        b.state, b.problem = "error", "unplugged"
        a.bridge, a.active_spec, a.want_live, a.kind = b, SPEC_A, True, "usb"
        a.cfg.update(usb_name="Cam A", usb_path=PATH_A)
        self.pump(0.4)
        self.assertIn("press its button", a.status.cget("text"))

    def test_quit_does_not_freeze(self):
        """Point 5 (quit): the window closes at once even if a camera takes long to let go."""
        FakeBridge.stop_delay = 5.0
        write_cfg({"source": "usb", "usb_name": "Cam A", "usb_path": PATH_A})
        a = self.start()
        self.pump(3, lambda: a.bridge is not None and a.bridge.state == "live")
        t = time.perf_counter()
        a.quit()
        self.assertLess(time.perf_counter() - t, 0.5)
        self.assertEqual(self.root.state(), "withdrawn")
        self.assertTrue(self.pump(6, lambda: not self.alive()))
        self.root = None


class TestSettingsFile(WindowTest):
    """Point 5 (settings): a damaged file never stops the start; nothing is lost."""

    def test_unreadable_file_is_kept_and_app_starts(self):
        os.makedirs(A.DATA, exist_ok=True)
        with open(A.CFG, "w") as f:
            f.write("{not json")
        a = self.start()
        self.pump(0.3)
        self.assertEqual(a.zoom, 1.0)
        self.assertTrue(any(n.startswith("config.json.broken-") for n in os.listdir(A.DATA)))

    def test_wrong_types_fall_back_to_defaults(self):
        write_cfg({"cx": "abc", "cy": float("nan"), "zoom_level": "huge", "source": 5, "fallback": "x",
                   "usb_name": 3, "autostart": "yes", "output": 7})
        a = self.start()
        self.pump(0.3)
        self.assertEqual((a.zoom, a.cx, a.cy), (1.0, 0.5, 0.5))
        self.assertIsNone(a.cfg["fallback"])
        self.assertIs(a.cfg["autostart"], False)

    def test_unreadable_password_is_kept_and_saving_is_one_step(self):
        write_cfg({"source": "wifi", "user": "u", "password_dpapi": "00ff00ff"})
        cfg = A.load_cfg()
        self.assertEqual(cfg["password"], "")
        A.save_cfg(cfg)
        A.save_cfg(cfg)
        self.assertEqual(disk_cfg()["password_dpapi"], "00ff00ff", "a password that cannot be read is kept")
        self.assertTrue(os.path.exists(A.CFG + ".bak"))
        self.assertFalse(os.path.exists(A.CFG + ".tmp"))


class TestPreview(unittest.TestCase):
    def test_wifi_preview_is_cropped_like_the_webcam(self):
        """Point 5 (preview): a wide picture is cropped to 4:3, never squeezed."""
        f = np.full((720, 1280, 3), 100, np.uint8)
        f[:, :100] = (0, 0, 255)                          # a red edge that the 4:3 crop cuts away
        p = A.preview_frame(cv2, f)
        self.assertEqual(p.shape[:2], (A.PREV_H, A.PREV_W))
        self.assertLess(int(p[..., 2].max()) - 100, 5, "the cut-away edge must not show in the preview")


# ---------------------------------------------------------------- fake camera (for the engine tests)
class FakeCapture:
    plan: dict = {}            # (w, h, fourcc) or "default" -> (kind, fps); kind: good / dead / black
    opens: list = []
    calls: list = []

    def __init__(self, index, api=None, params=None):
        self.p = {"w": 640, "h": 480, "fcc": "YUY2"}
        self.custom = False
        self.my_calls = []
        FakeCapture.calls.append(self.my_calls)
        if params:
            d = dict(zip(params[::2], params[1::2]))
            self.p["w"] = d.get(cv2.CAP_PROP_FRAME_WIDTH, self.p["w"])
            self.p["h"] = d.get(cv2.CAP_PROP_FRAME_HEIGHT, self.p["h"])
            if cv2.CAP_PROP_FOURCC in d:
                c = d[cv2.CAP_PROP_FOURCC]
                self.p["fcc"] = bytes((c >> s) & 255 for s in (0, 8, 16, 24)).decode()
            self.custom = True
        FakeCapture.opens.append(self.key())

    def key(self):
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
            self.p["fcc"], self.custom = bytes((int(v) >> s) & 255 for s in (0, 8, 16, 24)).decode(), True
        if self.custom and FakeCapture.opens and FakeCapture.opens[-1] != self.key():
            FakeCapture.opens.append(self.key())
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
        kind, fps = FakeCapture.plan.get(self.key(), FakeCapture.plan.get("*", ("dead", 30)))
        if kind == "dead":
            time.sleep(0.05)
            return False, None
        time.sleep(1.0 / fps)
        value = 0 if kind == "black" else 120
        return True, np.full((self.p["h"], self.p["w"], 3), value, np.uint8)

    def release(self):
        pass


class EngineTest(unittest.TestCase):
    modes = [(1920, 1080, 30.0, "MJPG"), (1280, 720, 30.0, "MJPG"), (640, 480, 30.0, "YUY2")]

    def setUp(self):
        FakeCapture.plan, FakeCapture.opens, FakeCapture.calls = {}, [], []
        cv2.VideoCapture = FakeCapture
        cam = dict(CAM_A, modes=self.modes)
        camera_list.list_cameras = lambda modes_for=None: [dict(cam)]
        camera_list.privacy_block = lambda: ""
        self.saved = (getattr(bridge, "FIRST_FRAME_SECS", 4.0), getattr(bridge, "PROBE_SECS", 1.2))
        bridge.FIRST_FRAME_SECS, bridge.PROBE_SECS = 0.4, 0.3
        self.b = None

    def tearDown(self):
        if self.b:
            self.b.stop()
        cv2.VideoCapture = REAL_VIDEOCAPTURE
        camera_list.list_cameras = REAL_LIST
        camera_list.privacy_block = REAL_PRIVACY
        bridge.FIRST_FRAME_SECS, bridge.PROBE_SECS = self.saved

    def engine(self, output=False):
        self.b = bridge.Bridge({"name": "Cam A", "path": PATH_A}, out_size=(640, 480), obs=False, win11=False,
                               log=lambda m: None, **engine_kwargs(output))
        self.b.start()
        return self.b

    def wait(self, pred, secs):
        t_end = time.time() + secs
        while time.time() < t_end:
            if pred():
                return True
            time.sleep(0.05)
        return pred()


class TestModes(EngineTest):
    """Point 2: opening is not success; a mode counts only once real frames came."""

    def test_mode_that_opens_but_sends_nothing_is_left_for_a_lower_one(self):
        FakeCapture.plan = {(1920, 1080, "MJPG"): ("dead", 30), (1280, 720, "MJPG"): ("good", 30)}
        b = self.engine()
        self.assertTrue(self.wait(lambda: b.state == "live", 8), b.history)
        self.assertEqual(b.mode[:2], (1280, 720))
        time.sleep(1.0)
        self.assertLessEqual(FakeCapture.opens.count((1920, 1080, "MJPG")), 2, "a dead mode is not retried forever")

    def test_falls_back_to_vga_then_the_camera_default(self):
        FakeCapture.plan = {(640, 480, "YUY2"): ("good", 30)}
        b = self.engine()
        self.assertTrue(self.wait(lambda: b.state == "live", 10), b.history)
        self.assertEqual(b.mode, (640, 480, 30.0, "YUY2"))
        self.b.stop()
        FakeCapture.plan = {"default": ("good", 30)}
        b = self.engine()
        self.assertTrue(self.wait(lambda: b.state == "live", 12), b.history)
        self.assertIsNone(b.mode)

    def test_asks_for_30_fps_before_the_format_and_measures_the_rate(self):
        """Point 5 (fps): 30 fps is asked for (frame rate first, format last) and the real rate is measured."""
        FakeCapture.plan = {(1920, 1080, "MJPG"): ("good", 15)}
        b = self.engine()
        self.assertTrue(self.wait(lambda: b.state == "live", 8), b.history)
        seq = [p for p, _ in FakeCapture.calls[0]]
        self.assertTrue(seq and seq[0] == cv2.CAP_PROP_FPS, "30 fps must be asked for first")
        self.assertEqual(dict(FakeCapture.calls[0])[cv2.CAP_PROP_FPS], 30)
        self.assertEqual(seq[-1], cv2.CAP_PROP_FOURCC)
        self.assertTrue(10 <= getattr(b, "probe_fps", 0) <= 20, getattr(b, "probe_fps", None))
        self.assertTrue(self.wait(lambda: 10 <= b.fps <= 20, 3), b.fps)


class TestBlackEngine(EngineTest):
    """Point 3: black frames do not count as a working picture."""

    def test_black_frames_are_flagged_and_not_confirmed(self):
        FakeCapture.plan = {"*": ("black", 30)}
        b = self.engine()
        self.assertTrue(self.wait(lambda: b.state == "live" and getattr(b, "black", False), 12), b.history)
        self.assertFalse(b.confirmed)
        FakeCapture.plan = {"*": ("good", 30)}
        self.assertTrue(self.wait(lambda: b.confirmed and not b.black, 4))


class TestTrialEngine(EngineTest):
    def test_an_engine_under_test_feeds_no_webcam_until_it_takes_over(self):
        FakeCapture.plan = {"*": ("good", 30)}
        b = self.engine(output=False)
        self.assertTrue(self.wait(lambda: b.confirmed, 8))
        self.assertEqual(b._last_sent, 0.0)
        b.set_output(True)
        self.assertTrue(self.wait(lambda: b._last_sent > 0, 2))


if __name__ == "__main__":
    unittest.main()
