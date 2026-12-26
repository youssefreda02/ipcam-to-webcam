"""One camera worker: a USB webcam or a Wi-Fi/RTSP camera -> the virtual webcams,
with zoom and position, and as little delay as possible.

A worker opens its camera, tries its modes and retries for ever with a pause. It
reports only how its picture is doing (switcher.Seen: the time of its last good
frame, and since when good frames have come without a gap). It feeds the webcams
only while its output is on; the window turns the output on for the one camera
that switcher.decide() picks.

Frames go to "IPCam Webcam" (Windows 11 virtual camera, seen by every app like a
USB webcam) and to "OBS Virtual Camera" (older DirectShow-only camera).

What keeps it fast (each one measured with tools/latency_test.py):
  * RTSP: one decoder thread (OpenCV's default holds ~1 frame per thread), fflags
    nobuffer, tcp, tiny probe: nothing queued before the decoder
  * USB: DirectShow hands over each frame the moment the camera delivers it
  * every frame is pushed the moment it arrives; both virtual cameras always serve
    the newest frame, so nothing piles up anywhere
  * if the camera stalls, the last frame is re-sent so the OBS driver never falls
    back to its logo (it does after 10 identical reads)
"""
from __future__ import annotations

import os
import threading
import time

import switcher as sw

FFMPEG_OPTS = ("rtsp_transport;tcp|fflags;{fflags}|max_delay;0|reorder_queue_size;0"
               "|probesize;32768|analyzeduration;0")

ZOOM_MAX = 4.0
BLACK_SECS = 1.0         # black for this long = "the picture is black"
FIRST_FRAME_SECS = 4.0   # how long a newly opened mode may take for its first frame
PROBE_SECS = 1.2         # then how long its frame rate is measured
RETRY_SECS = 2.0         # pause before trying the camera again
EARLY_SECS = 60.0        # a mode that dies twice this soon after opening is set aside for this run
PROBLEMS = {"unplugged": "camera not connected", "busy": "no picture in any mode (in use by another app?)",
            "blocked": "blocked by Windows camera privacy settings", "nopicture": "camera stopped sending pictures",
            "notfound": "Wi-Fi camera not found", "noanswer": "Wi-Fi camera did not answer"}


def fit(cv2, f, size):
    """Centre-crop to the target shape (keeps the face large), then resize."""
    tw, th = size
    h, w = f.shape[:2]
    if w * th > h * tw:
        nw = h * tw // th
        x = (w - nw) // 2
        f = f[:, x:x + nw]
    elif w * th < h * tw:
        nh = w * th // tw
        y = (h - nh) // 2
        f = f[y:y + nh]
    return cv2.resize(f, (tw, th), interpolation=cv2.INTER_AREA)


def is_black(f) -> bool:
    """Almost no light and no detail: a covered lens, or a camera held by another app
    that sends empty frames. A dark room still has noise and some detail."""
    s = f[::8, ::8]
    return float(s.mean()) < 12.0 and float(s.std()) < 6.0


def view_rect(w: int, h: int, aspect: float, zoom: float, cx: float, cy: float):
    """The part of a w x h camera picture that is shown: the largest box of the
    output's shape, made 1/zoom as big, centred on (cx, cy) (0..1, 0.5 = middle)
    and pushed back inside the picture. Returns x, y, width, height."""
    if w > h * aspect:
        bw, bh = h * aspect, float(h)
    else:
        bw, bh = float(w), w / aspect
    z = min(max(zoom, 1.0), ZOOM_MAX)
    cw = min(max(int(bw / z) & ~1, 16), w & ~1)
    ch = min(max(int(bh / z) & ~1, 16), h & ~1)
    x = min(max(int(round(cx * w - cw / 2)), 0), w - cw)
    y = min(max(int(round(cy * h - ch / 2)), 0), h - ch)
    return x, y, cw, ch


def clamp_centre(w: int, h: int, aspect: float, zoom: float, cx: float, cy: float):
    """(cx, cy) moved to where view_rect really puts the box, so moving it past an
    edge does not 'stick' there."""
    if not w or not h:
        return min(max(cx, 0.0), 1.0), min(max(cy, 0.0), 1.0)
    x, y, cw, ch = view_rect(w, h, aspect, zoom, cx, cy)
    return (x + cw / 2) / w, (y + ch / 2) / h


def fourcc_int(s: str) -> int:
    return sum(ord(c) << (8 * i) for i, c in enumerate(s[:4].ljust(4)))


def fourcc_str(v) -> str:
    try:
        v = int(v) & 0xFFFFFFFF
    except (TypeError, ValueError):
        return "?"
    s = bytes((v >> k) & 0xFF for k in (0, 8, 16, 24)).decode("ascii", "replace")
    return s if v and s.isprintable() and s.strip() else "RGB"


def mode_label(m) -> str:
    return "camera default" if m is None else f"{m[0]}x{m[1]} {m[3]}"


def reason_of(e: BaseException) -> str:
    """A short fixed reason plus the numeric code, never the raw error text (it can
    hold paths or addresses)."""
    code = getattr(e, "winerror", None) or getattr(e, "errno", None) or getattr(e, "code", None) or 0
    if not isinstance(code, int):
        code = 0
    name = type(e).__name__
    if name == "error":                        # cv2.error
        kind = "opencv"
    elif isinstance(e, MemoryError):
        kind = "out-of-memory"
    elif isinstance(e, OSError):
        kind = "system"
    elif "virtual" in str(e).lower() or isinstance(e, RuntimeError):
        kind = "virtual-camera"
    else:
        kind = "other"
    return f"{kind} (code {code})"


class Bridge:
    """source: an rtsp:// URL (str), a USB camera {"source": "usb", "usb_name", "usb_path"}
    (or {"name", "path"}), or {"source": "wifi"} with resolve() -> (url or None, message)."""

    def __init__(self, source, fflags: str = "nobuffer", vcam_fps: int = 30,
                 out_size: tuple[int, int] | None = None, log=print, obs: bool = True, win11: bool = True,
                 output: bool = True, worked: bool = False, resolve=None):
        if isinstance(source, dict) and source.get("source") != "wifi":
            self.usb = {"name": source.get("usb_name", source.get("name", "")),
                        "path": source.get("usb_path", source.get("path", ""))}
        else:
            self.usb = None
        self.url = source if isinstance(source, str) else None
        self.resolve = resolve
        self.fflags = fflags
        self.vcam_fps = vcam_fps
        self.out_size = out_size
        self.log = log
        self.stop_evt = threading.Event()
        self.thread: threading.Thread | None = None
        self.cam = None              # pyvirtualcam.Camera
        self.state = "stopped"       # stopped / connecting / live / error
        self.error = ""              # short fixed text for the window
        self.problem = ""            # unplugged / busy / blocked / nopicture / notfound / noanswer
        self.fps = 0.0
        self.probe_fps = 0.0         # frame rate measured when the mode was accepted
        self.frames = 0
        self.size = (0, 0)           # what the webcams get
        self.src_size = (0, 0)       # what the camera sends (from real frames)
        self.mode = None             # USB: (w, h, fps, fourcc) asked for
        self.got = None              # USB: (w, h, fourcc) read back from the first real frame
        self.dead: set = set()       # USB modes that opened but gave no picture
        self.set_aside: set = set()  # USB modes that died twice soon after opening: not used again this run
        self._early: dict = {}       # mode -> how often it died within EARLY_SECS of opening
        self.history: list[str] = [] # attempts and problems, fixed texts only (for the report)
        self.output = output         # feed the webcams? (only the camera that is shown)
        self.worked = worked         # has shown a real picture for STEADY seconds (now or before)
        self.last_good = 0.0         # perf_counter time of the last good frame
        self.good_since = 0.0        # start of the current run of good frames (no gap over GAP)
        self.last_bright = 0.0       # perf_counter time of the last frame that was not black
        self._real_since = self._real_last = 0.0
        self.black = False           # the picture has been black for BLACK_SECS
        self._black_since = 0.0
        self.last_frame_t = 0.0
        self._last = None
        self._last_sent = 0.0
        self._lock = threading.Lock()
        self.use_obs = obs
        self.obs_error = ""
        self.zoom = 1.0              # these three can be changed while running
        self.cx = 0.5
        self.cy = 0.5
        self.proc_ms = 0.0           # time spent on zoom/resize/sending per frame
        self.w11 = None
        if win11:
            import win11cam
            if win11cam.supported() and win11cam.installed():
                self.w11 = win11cam.FrameWriter()

    def note(self, msg: str) -> None:
        self.history.append(time.strftime("%H:%M:%S ") + msg)
        del self.history[:-60]
        self.log(msg)

    def seen(self) -> Seen:
        return sw.Seen(self.last_good, self.good_since, self.last_bright)

    # ------------------------------------------------------------------
    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop_evt.clear()
        self.thread = threading.Thread(target=self._run, name="bridge", daemon=True)
        self.thread.start()
        threading.Thread(target=self._keepalive, name="keepalive", daemon=True).start()

    def stop(self) -> None:
        self.stop_evt.set()
        if self.thread:
            self.thread.join(timeout=6)
        with self._lock:
            if self.cam is not None:
                self.cam.close()
                self.cam = None
            if self.w11 is not None:
                self.w11.close()
        self.state = "stopped"

    def set_output(self, on: bool) -> None:
        """Start (or stop) feeding the webcams."""
        if on == self.output:
            return
        self.output = on
        if on:
            self.obs_error = ""    # try the OBS camera again
        else:
            with self._lock:
                if self.cam is not None:
                    self.cam.close()
                    self.cam = None

    # ------------------------------------------------------------------
    def _open_vcam(self, w: int, h: int) -> None:
        if not self.use_obs:
            return
        try:
            self._open_obs(w, h)
            self.obs_error = ""
        except Exception as e:
            self.obs_error = reason_of(e)
            if self.w11 is None:
                raise  # no camera at all to feed

    def _open_obs(self, w: int, h: int) -> None:
        import pyvirtualcam
        with self._lock:
            if self.cam is not None and (self.cam.width, self.cam.height) == (w, h):
                return
            if self.cam is not None:
                self.cam.close()
            self.cam = pyvirtualcam.Camera(w, h, self.vcam_fps, fmt=pyvirtualcam.PixelFormat.BGR,
                                           backend="obs")
        self.log(f"virtual camera '{self.cam.device}' {w}x{h}")

    def _send(self, frame) -> None:
        if not self.output:
            return
        with self._lock:
            if self.cam is not None:
                self.cam.send(frame)
            if self.w11 is not None:
                import cv2
                self.w11.write(frame if frame.shape[:2] == (480, 640) else fit(cv2, frame, (640, 480)))
            self._last_sent = time.perf_counter()

    def _keepalive(self) -> None:
        # The OBS driver shows its logo after 10 reads of the same frame
        # (330 ms at 30 fps). Re-send the last frame during short stalls.
        gap = 2.5 / self.vcam_fps
        while not self.stop_evt.is_set():
            time.sleep(gap / 2)
            last = self._last
            if self.output and last is not None and time.perf_counter() - self._last_sent > gap:
                try:
                    self._send(last)
                except Exception:
                    pass

    # ------------------------------------------------------------------
    def view(self, cv2, f):
        """Zoom and position, then the webcam size."""
        h, w = f.shape[:2]
        out = self.out_size or (w, h)
        x, y, cw, ch = view_rect(w, h, out[0] / out[1], self.zoom, self.cx, self.cy)
        if (x, y, cw, ch) != (0, 0, w, h):
            f = f[y:y + ch, x:x + cw]
        if (cw, ch) != tuple(out):
            f = cv2.resize(f, tuple(out), interpolation=cv2.INTER_AREA if cw > out[0] else cv2.INTER_LINEAR)
        return f

    def _judge(self, f) -> None:
        """A good frame is a real (not black) one, or any frame from a camera that has
        worked before (a dark room at night). A camera has worked once its real frames
        have come without a gap over GAP for STEADY seconds."""
        now = time.perf_counter()
        self.last_frame_t = now
        blk = is_black(f)
        if blk:
            self._black_since = self._black_since or now
            self.black = now - self._black_since >= BLACK_SECS
            self._real_since = 0.0
        else:
            self._black_since, self.black = 0.0, False
            self.last_bright = now
            if not self._real_since or now - self._real_last > sw.GAP:
                self._real_since = now
            self._real_last = now
            if not self.worked and now - self._real_since >= sw.STEADY:
                self.worked = True
                self.note("picture confirmed")
        if not blk or self.worked:
            if not self.good_since or now - self.last_good > sw.GAP:
                self.good_since = now
            self.last_good = now
        else:
            self.good_since = 0.0

    def _pump(self, cv2, cap, max_fails: int) -> str:
        """Read frames until stopped or the camera stops sending; returns why it ended."""
        t0, n0, fails = time.perf_counter(), self.frames, 0
        while not self.stop_evt.is_set():
            ok, f = cap.read()
            if not ok or f is None:
                fails += 1
                if fails >= max_fails:
                    return "no picture"
                continue
            fails = 0
            t1 = time.perf_counter()
            self.src_size = (f.shape[1], f.shape[0])
            self._judge(f)
            f = self.view(cv2, f)
            h, w = f.shape[:2]
            if self.output and (self.size != (w, h) or (self.use_obs and self.cam is None and not self.obs_error)):
                self._open_vcam(w, h)
            self.size = (w, h)
            self._send(f)
            self._last = f
            self.proc_ms = self.proc_ms * 0.9 + (time.perf_counter() - t1) * 100
            self.frames += 1
            if self.state != "live":
                self.state, self.problem, self.error = "live", "", ""
            now = time.perf_counter()
            if now - t0 >= 1.0:
                self.fps, t0, n0 = (self.frames - n0) / (now - t0), now, self.frames
        return "stopped"

    def _run(self) -> None:
        if self.usb:
            self._run_usb()
        else:
            self._run_rtsp()

    def _fail(self, problem: str, msg: str, detail: str = "") -> None:
        """msg is for the window; the report history gets only a fixed text per
        problem (and a fixed reason code), never addresses or raw error text."""
        if self.problem != problem or self.state != "error":
            self.note(f"{problem}: {PROBLEMS.get(problem, problem)}" + (f" [{detail}]" if detail else ""))
        self.state, self.problem, self.error = "error", problem, msg

    # ------------------------------------------------------------------ Wi-Fi / RTSP
    def _run_rtsp(self) -> None:
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = FFMPEG_OPTS.format(fflags=self.fflags)
        import cv2
        backoff = 0.5
        while not self.stop_evt.is_set():
            if self.state != "error":
                self.state = "connecting"
            url = self.url
            if self.resolve is not None:            # find the camera on the network (again)
                try:
                    url, msg = self.resolve()
                except Exception as e:
                    url, msg = None, reason_of(e)
                if not url:
                    self._fail("notfound", msg or "camera not found")
                    self.stop_evt.wait(min(backoff, 5))
                    backoff = min(backoff * 2, 5)
                    continue
            cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG,
                                   [cv2.CAP_PROP_N_THREADS, 1,
                                    cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 6000,
                                    cv2.CAP_PROP_READ_TIMEOUT_MSEC, 4000])
            if not cap.isOpened():
                cap.release()
                self._fail("noanswer", "camera did not answer (address, user or password?)")
                self.stop_evt.wait(min(backoff, 5))
                backoff = min(backoff * 2, 5)
                continue
            backoff = 0.5
            try:
                why = self._pump(cv2, cap, 1)
            except Exception as e:  # virtual camera missing etc.
                why = reason_of(e)
            finally:
                cap.release()
            if not self.stop_evt.is_set():
                self._fail("nopicture", "stream stopped, reconnecting", why)
                self.stop_evt.wait(0.5)

    # ------------------------------------------------------------------ USB
    @staticmethod
    def mode_list(modes) -> list:
        """Modes to try, best first: the sharpest at 30 fps, the same size in another
        format, smaller sizes at 30 fps, then 640x480 YUY2 (every webcam has it), then
        whatever the camera does by default (None)."""
        import camera_list
        tries = []
        best = camera_list.best_mode(modes)
        if best:
            tries.append(best)
            tries += [m for m in modes if m[:2] == best[:2] and m[3] != best[3] and m[2] >= 29][:1]
            smaller = [m for m in modes if m[0] * m[1] < best[0] * best[1] and m[2] >= 29]
            for m in sorted(smaller, key=lambda m: (-m[0] * m[1], camera_list.PREFERRED.get(m[3], 3))):
                if all(t[:2] != m[:2] for t in tries):
                    tries.append(m)
                if len(tries) >= 4:
                    break
            vga = [m for m in modes if m[:2] == (640, 480) and m[3] == "YUY2"]
            if vga and vga[0] not in tries:
                tries.append(vga[0])
        else:
            tries = [(1280, 720, 30.0, "MJPG"), (640, 480, 30.0, "YUY2")]
        return tries + [None]

    def _open_mode(self, cv2, index: int, m):
        """Open in mode m (None = camera default). First the way that also asks for
        30 fps: OpenCV's DirectShow backend keeps the frame rate and size only when the
        frame rate is set first and the format last. If the camera ends up in another
        mode, open again with size and format given at open time. Either way the real
        size and format are read back from the first real frame (see _probe)."""
        if m is None:
            cap = cv2.VideoCapture(index, cv2.CAP_DSHOW)
            if cap.isOpened():
                return cap, "default"
            cap.release()
            return None, ""
        fcc = fourcc_int(m[3]) if m[3] not in ("RGB", "?") else 0
        cap = cv2.VideoCapture(index, cv2.CAP_DSHOW)
        if cap.isOpened():
            cap.set(cv2.CAP_PROP_FPS, 30)
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, m[0])
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, m[1])
            if fcc:
                cap.set(cv2.CAP_PROP_FOURCC, fcc)
            got = (int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)),
                   int(cap.get(cv2.CAP_PROP_FOURCC)) & 0xFFFFFFFF)
            if got[:2] == tuple(m[:2]) and (not fcc or got[2] == fcc):
                return cap, "30 fps asked"
        cap.release()
        params = [cv2.CAP_PROP_FRAME_WIDTH, m[0], cv2.CAP_PROP_FRAME_HEIGHT, m[1]]
        if fcc:
            params += [cv2.CAP_PROP_FOURCC, fcc]
        cap = cv2.VideoCapture(index, cv2.CAP_DSHOW, params)
        if cap.isOpened():
            return cap, "size and format"
        cap.release()
        return None, ""

    def _probe(self, cv2, cap):
        """Opening is not success: read real frames. Returns (frames, fps, all black,
        (width, height, format)) with size and format read back from the real frames."""
        t_end = time.perf_counter() + FIRST_FRAME_SECS
        n, black, first, got = 0, 0, 0.0, None
        while not self.stop_evt.is_set():
            now = time.perf_counter()
            if (n == 0 and now > t_end) or (n and (now - first > PROBE_SECS or n >= 40)):
                break
            ok, f = cap.read()
            if not ok or f is None:
                continue
            if n == 0:
                first = time.perf_counter()
                got = (f.shape[1], f.shape[0], fourcc_str(cap.get(cv2.CAP_PROP_FOURCC)))
            n += 1
            black += is_black(f)
        fps = (n - 1) / (time.perf_counter() - first) if n > 2 and first else 0.0
        return n, fps, n > 0 and black == n, got

    def _open_usb(self, cv2, index: int, modes):
        tries = self.mode_list(modes)
        usable = [m for m in tries if m not in self.set_aside] or tries
        fresh = [m for m in usable if m not in self.dead]
        if not fresh:              # every mode failed once: the camera may have been busy, start over
            self.dead.clear()
            fresh = usable
        dark, have_dark = None, False
        for m in fresh:
            if self.stop_evt.is_set():
                return None, None, None
            cap, how = self._open_mode(cv2, index, m)
            if cap is None:
                self.note(f"could not open {mode_label(m)}")
                self.dead.add(m)
                continue
            n, fps, black, got = self._probe(cv2, cap)
            if n < 3:
                cap.release()
                self.note(f"{mode_label(m)} opened ({how}) but sent {n} frames: next mode")
                self.dead.add(m)
                continue
            self.note(f"asked {mode_label(m)} ({how}); camera gives {got[0]}x{got[1]} {got[2]} at {fps:.0f} fps"
                      + (", black picture" if black else ""))
            if black and not self.worked:   # maybe only this mode; look for one with a real picture
                cap.release()
                if not have_dark:
                    dark, have_dark = m, True
                continue
            self.probe_fps = fps
            return cap, m, got
        if have_dark:              # every mode is black: a covered lens or a dark room; use the best
            cap, how = self._open_mode(cv2, index, dark)
            if cap is not None:
                n, fps, black, got = self._probe(cv2, cap)
                if n >= 3:
                    self.note(f"every mode is black; using {mode_label(dark)} (lens covered, or a dark room?)")
                    self.probe_fps = fps
                    return cap, dark, got
                cap.release()
        return None, None, None

    def _run_usb(self) -> None:
        import cv2
        import camera_list
        name, path = self.usb.get("name", ""), self.usb.get("path", "")
        while not self.stop_evt.is_set():
            if self.state != "error":
                self.state = "connecting"
            cams = camera_list.list_cameras(modes_for=path or name)
            cam = camera_list.find(cams, path, name)
            if cam is None:
                self._fail("unplugged", f'"{name}" is not connected')
                self.stop_evt.wait(RETRY_SECS)
                continue
            if cam["modes"] and cam["modes"] != getattr(self, "_logged_modes", None):
                self._logged_modes = cam["modes"]
                self.note("modes: " + ", ".join(f"{w}x{h}@{f:g} {c}" for w, h, f, c in cam["modes"][:24]))
            try:
                cap, m, got = self._open_usb(cv2, cam["index"], cam["modes"])
            except Exception as e:
                cap, m, got = None, None, None
                self.note(f"opening failed: {reason_of(e)}")
            if cap is None:
                if self.stop_evt.is_set():
                    break
                blocked = camera_list.privacy_block()
                if blocked:
                    self._fail("blocked", blocked)
                else:
                    self._fail("busy", f'"{name}" gave no picture in any mode (in use by another app?)')
                self.stop_evt.wait(RETRY_SECS)
                continue
            self.mode, self.got = m, got
            opened = time.perf_counter()
            try:
                why = self._pump(cv2, cap, 3)     # 3 failed reads (DirectShow waits ~1 s each)
            except Exception as e:
                why = reason_of(e)
            finally:
                cap.release()
            if self.stop_evt.is_set():
                break
            if camera_list.find(camera_list.list_cameras(), path, name) is None:
                self._fail("unplugged", f'"{name}" was unplugged')
            elif camera_list.privacy_block():
                self._fail("blocked", camera_list.privacy_block())
            else:
                self._fail("nopicture", f'"{name}" stopped sending pictures', why)
                if time.perf_counter() - opened < EARLY_SECS:     # the mode itself may be the trouble
                    self._early[m] = self._early.get(m, 0) + 1
                    if self._early[m] >= 2 and m not in self.set_aside:
                        self.set_aside.add(m)
                        self.note(f"{mode_label(m)} died twice soon after opening: set aside, next mode down")
            self.stop_evt.wait(1)


if __name__ == "__main__":
    import argparse
    import sys
    ap = argparse.ArgumentParser(description="camera -> virtual webcams (headless test)")
    ap.add_argument("source", help="rtsp://... URL, or the name of a USB camera")
    ap.add_argument("--fflags", default="nobuffer")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--zoom", type=float, default=1.0)
    ap.add_argument("--no-obs", action="store_true", help="do not feed OBS Virtual Camera")
    ap.add_argument("--secs", type=float, default=0, help="stop after N seconds (0 = forever)")
    a = ap.parse_args()
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    if a.source.startswith("rtsp://"):
        b = Bridge(a.source, fflags=a.fflags, vcam_fps=a.fps, obs=not a.no_obs)
    else:
        import camera_list
        c = next((c for c in camera_list.list_cameras() if c["name"] == a.source), None)
        if c is None:
            sys.exit(f"no camera named {a.source!r}")
        b = Bridge({"name": c["name"], "path": c["path"]}, vcam_fps=a.fps, out_size=(640, 480),
                   obs=not a.no_obs)
    b.zoom = a.zoom
    b.start()
    t_end = time.time() + a.secs if a.secs else None
    try:
        while t_end is None or time.time() < t_end:
            time.sleep(2)
            print(f"{b.state} {b.problem} {b.fps:4.1f} fps src {b.src_size} out {b.size} "
                  f"proc {b.proc_ms:.1f} ms {'BLACK ' if b.black else ''}{b.error}", flush=True)
    finally:
        b.stop()
