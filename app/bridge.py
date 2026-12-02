"""Wi-Fi camera (RTSP) -> webcams, with as little delay as possible.

Every frame goes to "IPCam Webcam" (Windows 11 virtual camera, seen by every app
like a USB webcam) and to "OBS Virtual Camera" (older DirectShow-only camera).

What keeps it fast (each one measured with camera/latency_test.py):
  * one decoder thread: OpenCV's default (one per CPU) holds ~1 frame per thread
  * fflags nobuffer, tcp, tiny probe: nothing queued before the decoder
  * every frame is pushed the moment it is decoded; the OBS driver always
    serves the newest frame, so nothing piles up anywhere
  * if the camera stalls, the last frame is re-sent so the OBS driver never
    falls back to its logo (it does after 10 identical reads)
"""
from __future__ import annotations

import os
import threading
import time

FFMPEG_OPTS = ("rtsp_transport;tcp|fflags;{fflags}|max_delay;0|reorder_queue_size;0"
               "|probesize;32768|analyzeduration;0")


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


def zoom_crop(f, z: float):
    """Digital zoom: the middle 1/z of the picture."""
    h, w = f.shape[:2]
    nw, nh = int(w / z) & ~1, int(h / z) & ~1
    x, y = (w - nw) // 2, (h - nh) // 2
    return f[y:y + nh, x:x + nw]


class Bridge:
    def __init__(self, url: str, fflags: str = "nobuffer", vcam_fps: int = 30,
                 out_size: tuple[int, int] | None = None, log=print, obs: bool = True, win11: bool = True):
        self.url = url
        self.fflags = fflags
        self.vcam_fps = vcam_fps
        self.out_size = out_size
        self.log = log
        self.stop_evt = threading.Event()
        self.thread: threading.Thread | None = None
        self.cam = None              # pyvirtualcam.Camera
        self.state = "stopped"       # stopped / connecting / live / error
        self.error = ""
        self.fps = 0.0
        self.frames = 0
        self.size = (0, 0)
        self._last = None
        self._last_sent = 0.0
        self._lock = threading.Lock()
        self.use_obs = obs
        self.obs_error = ""
        self.zoom = 1.0              # can be changed while running
        self.w11 = None
        if win11:
            import win11cam
            if win11cam.supported() and win11cam.installed():
                self.w11 = win11cam.FrameWriter()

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

    def _run(self) -> None:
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
            t0, n0 = time.perf_counter(), self.frames
            try:
                while not self.stop_evt.is_set():
                    ok, f = cap.read()
                    if not ok:
                        self.error = "stream stopped, reconnecting"
                        break
                    z = self.zoom
                    if z > 1.01:
                        h0, w0 = f.shape[:2]
                        f = zoom_crop(f, z)
                        if not self.out_size:  # keep the webcam size steady
                            f = cv2.resize(f, (w0, h0), interpolation=cv2.INTER_LINEAR)
                    if self.out_size and (f.shape[1], f.shape[0]) != self.out_size:
                        f = fit(cv2, f, self.out_size)
                    h, w = f.shape[:2]
                    if self.size != (w, h) or (self.use_obs and self.cam is None and not self.obs_error):
                        self._open_vcam(w, h)
                        self.size = (w, h)
                    self._send(f)
                    self._last = f
                    self.frames += 1
                    self.state = "live"
                    now = time.perf_counter()
                    if now - t0 >= 1.0:
                        self.fps, t0, n0 = (self.frames - n0) / (now - t0), now, self.frames
            except Exception as e:  # virtual camera missing etc.
                self.state, self.error = "error", str(e)
                self.log(f"error: {e}")
                self.stop_evt.wait(2)
            finally:
                cap.release()
            if not self.stop_evt.is_set() and self.state != "error":
                self.state = "connecting"


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="RTSP -> OBS Virtual Camera (headless)")
    ap.add_argument("url")
    ap.add_argument("--fflags", default="nobuffer")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--secs", type=float, default=0, help="stop after N seconds (0 = forever)")
    a = ap.parse_args()
    b = Bridge(a.url, fflags=a.fflags, vcam_fps=a.fps)
    b.start()
    t_end = time.time() + a.secs if a.secs else None
    try:
        while t_end is None or time.time() < t_end:
            time.sleep(2)
            print(f"{b.state} {b.fps:4.1f} fps {b.size} {b.error}", flush=True)
    finally:
        b.stop()
