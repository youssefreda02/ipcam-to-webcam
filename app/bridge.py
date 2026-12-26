"""A camera (USB webcam or Wi-Fi/RTSP camera) -> the virtual webcams, with zoom and
position, and as little delay as possible.

Every frame goes to "IPCam Webcam" (Windows 11 virtual camera, seen by every app
like a USB webcam) and to "OBS Virtual Camera" (older DirectShow-only camera).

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

FFMPEG_OPTS = ("rtsp_transport;tcp|fflags;{fflags}|max_delay;0|reorder_queue_size;0"
               "|probesize;32768|analyzeduration;0")

ZOOM_MAX = 4.0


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


class Bridge:
    """source: an rtsp:// URL (str) or a USB camera {"name": ..., "path": ...}."""

    def __init__(self, source, fflags: str = "nobuffer", vcam_fps: int = 30,
                 out_size: tuple[int, int] | None = None, log=print, obs: bool = True, win11: bool = True):
        self.usb = source if isinstance(source, dict) else None
        self.url = None if self.usb else source
        self.fflags = fflags
        self.vcam_fps = vcam_fps
        self.out_size = out_size
        self.log = log
        self.stop_evt = threading.Event()
        self.thread: threading.Thread | None = None
        self.cam = None              # pyvirtualcam.Camera
        self.state = "stopped"       # stopped / connecting / live / error
        self.error = ""
        self.problem = ""            # USB: unplugged / busy / blocked / nopicture
        self.fps = 0.0
        self.frames = 0
        self.size = (0, 0)           # what the webcams get
        self.src_size = (0, 0)       # what the camera sends
        self.mode = None             # USB: (w, h, fps, fourcc) asked for
        self.history: list[str] = [] # attempts and errors, for the report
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

    # ------------------------------------------------------------------
    def _open_vcam(self, w: int, h: int) -> None:
        if not self.use_obs:
            return
        try:
            self._open_obs(w, h)
            self.obs_error = ""
        except Exception as e:
            self.obs_error = str(e)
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
            if last is not None and time.perf_counter() - self._last_sent > gap:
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
            f = self.view(cv2, f)
            h, w = f.shape[:2]
            if self.size != (w, h) or (self.use_obs and self.cam is None and not self.obs_error):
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

    def _run_rtsp(self) -> None:
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = FFMPEG_OPTS.format(fflags=self.fflags)
        import cv2
        backoff = 0.5
        while not self.stop_evt.is_set():
            self.state, self.error = "connecting", ""
            cap = cv2.VideoCapture(self.url, cv2.CAP_FFMPEG,
                                   [cv2.CAP_PROP_N_THREADS, 1,
                                    cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 6000,
                                    cv2.CAP_PROP_READ_TIMEOUT_MSEC, 4000])
            if not cap.isOpened():
                self.state, self.error = "error", "camera did not answer (address, user or password?)"
                cap.release()
                self.stop_evt.wait(backoff)
                backoff = min(backoff * 2, 5)
                continue
            backoff = 0.5
            try:
                if self._pump(cv2, cap, 1) != "stopped":
                    self.error = "stream stopped, reconnecting"
            except Exception as e:  # virtual camera missing etc.
                self.state, self.error = "error", str(e)
                self.log(f"error: {e}")
                self.stop_evt.wait(2)
            finally:
                cap.release()
            if not self.stop_evt.is_set() and self.state != "error":
                self.state = "connecting"

    # ------------------------------------------------------------------ USB
    def _fail(self, problem: str, msg: str) -> None:
        if self.problem != problem or self.state != "error":
            self.note(f"{problem}: {msg}")
        self.state, self.problem, self.error = "error", problem, msg

    def _open_usb(self, cv2, index: int, modes):
        """Open at the sharpest mode that runs at 30 fps. Width, height and format
        must be given when opening: OpenCV's DirectShow backend forgets the format
        when they are set one by one afterwards."""
        import camera_list
        tries = []
        best = camera_list.best_mode(modes)
        if best:
            tries.append(best)
            # same size in another format, then the next sizes down
            tries += [m for m in modes if m[:2] == best[:2] and m[3] != best[3] and m[2] >= 29][:1]
            smaller = [m for m in modes if m[0] * m[1] < best[0] * best[1] and m[2] >= 29]
            for m in sorted(smaller, key=lambda m: -m[0] * m[1]):
                if all(t[:2] != m[:2] for t in tries):
                    tries.append(m)
                if len(tries) >= 4:
                    break
        else:
            tries = [(1280, 720, 30.0, "MJPG"), None]
        for m in tries + ([None] if None not in tries else []):
            if self.stop_evt.is_set():
                return None, None
            if m is None:
                cap = cv2.VideoCapture(index, cv2.CAP_DSHOW)
            else:
                params = [cv2.CAP_PROP_FRAME_WIDTH, m[0], cv2.CAP_PROP_FRAME_HEIGHT, m[1]]
                if m[3] not in ("RGB", "?"):
                    params += [cv2.CAP_PROP_FOURCC, fourcc_int(m[3])]
                cap = cv2.VideoCapture(index, cv2.CAP_DSHOW, params)
            if cap.isOpened():
                w, h = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
                self.note(f"opened {'default mode' if m is None else '%dx%d %s' % (m[0], m[1], m[3])}"
                          f" -> camera gives {w}x{h}")
                return cap, m
            cap.release()
            self.note(f"could not open {'default mode' if m is None else '%dx%d %s' % (m[0], m[1], m[3])}")
        return None, None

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
                self.stop_evt.wait(2)
                continue
            if cam["modes"] and cam["modes"] != getattr(self, "_logged_modes", None):
                self._logged_modes = cam["modes"]
                self.note("modes: " + ", ".join(f"{w}x{h}@{f:g} {c}" for w, h, f, c in cam["modes"][:24]))
            cap, self.mode = self._open_usb(cv2, cam["index"], cam["modes"])
            if cap is None:
                if self.stop_evt.is_set():
                    break
                blocked = camera_list.privacy_block()
                if blocked:
                    self._fail("blocked", blocked)
                else:
                    self._fail("busy", f'"{name}" could not be started (in use by another app?)')
                self.stop_evt.wait(2)
                continue
            try:
                why = self._pump(cv2, cap, 3)   # each failed read waits up to 1 s
            except Exception as e:
                why = f"error: {e}"
                self.log(why)
            finally:
                cap.release()
            if self.stop_evt.is_set():
                break
            if why != "stopped":
                if camera_list.find(camera_list.list_cameras(), path, name) is None:
                    self._fail("unplugged", f'"{name}" was unplugged')
                elif camera_list.privacy_block():
                    self._fail("blocked", camera_list.privacy_block())
                elif self.frames == 0 or self.state != "live":
                    self._fail("busy" if why == "no picture" else "nopicture",
                               f'"{name}" opened but sent no picture ({why})')
                else:
                    self._fail("nopicture", f'"{name}" stopped sending pictures ({why})')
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
                  f"proc {b.proc_ms:.1f} ms {b.error}", flush=True)
    finally:
        b.stop()
