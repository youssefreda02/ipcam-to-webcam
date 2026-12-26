"""Delay added by the app on the USB-camera path, without a real camera.

    writer : draws a time code (16 black/white stripes = the clock in ms) into
             "OBS Virtual Camera", which stands in for a USB camera
    reader : reads any camera by name and prints how old each time code is

    engine : runs the app's engine on that camera and notes how old each time code
             is when the engine receives it

Each virtual camera samples on its own 30 fps clock, so a single reading depends on
the phase; what the app adds is "reader on IPCam Webcam" minus "engine received".
Uses QueryPerformanceCounter, which is the same clock in every process.

    python tools/usb_latency_test.py writer --secs 60
    python tools/usb_latency_test.py engine "OBS Virtual Camera" --secs 25
    python tools/usb_latency_test.py reader "IPCam Webcam" --api msmf --secs 15
"""
from __future__ import annotations

import argparse
import ctypes
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

_qpc_f = ctypes.c_longlong()
ctypes.windll.kernel32.QueryPerformanceFrequency(ctypes.byref(_qpc_f))
BITS = 16


def now_ms() -> float:
    c = ctypes.c_longlong()
    ctypes.windll.kernel32.QueryPerformanceCounter(ctypes.byref(c))
    return c.value * 1000.0 / _qpc_f.value


def draw(frame, code: int) -> None:
    h = frame.shape[0]
    for i in range(BITS):
        frame[i * h // BITS:(i + 1) * h // BITS] = 255 if code >> (BITS - 1 - i) & 1 else 0


def decode(frame) -> int:
    h, w = frame.shape[:2]
    g = frame[:, w // 2 - 4:w // 2 + 4]          # a thin column is enough and costs ~nothing
    g = g if g.ndim == 2 else g[..., 1]
    code = 0
    for i in range(BITS):
        y0, y1 = int((i + 0.3) * h / BITS), int((i + 0.7) * h / BITS)
        v = g[y0:y1].mean()
        code = code << 1 | (1 if v > 128 else 0)
    return code


def writer(a) -> None:
    import pyvirtualcam
    frame = np.zeros((a.height, a.width, 3), np.uint8)
    with pyvirtualcam.Camera(a.width, a.height, a.fps, fmt=pyvirtualcam.PixelFormat.BGR, backend="obs") as cam:
        print(f"writing time codes into {cam.device} {a.width}x{a.height}@{a.fps}", flush=True)
        t_end = time.time() + a.secs
        while time.time() < t_end:
            draw(frame, int(now_ms()) & 0xFFFF)
            cam.send(frame)
            cam.sleep_until_next_frame()


def reader(a) -> None:
    import cv2
    import camera_list
    if a.api == "dshow":
        cams = camera_list.list_cameras()
        c = next((c for c in cams if c["name"].startswith(a.name)), None)
        if c is None:
            sys.exit(f"no camera {a.name!r}: {[c['name'] for c in cams]}")
        cap = cv2.VideoCapture(c["index"], cv2.CAP_DSHOW)
    else:
        cap = cv2.VideoCapture(a.index, cv2.CAP_MSMF)
    if not cap.isOpened():
        sys.exit("could not open")
    delays, last, t_end, bad = [], None, time.time() + a.secs, 0
    while time.time() < t_end:
        ok, f = cap.read()
        t = now_ms()
        if not ok:
            continue
        code = decode(f)
        if code == last:
            continue
        last = code
        d = (int(t) - code) & 0xFFFF
        if d > 3000:
            bad += 1
            continue
        delays.append(d)
    cap.release()
    if not delays:
        sys.exit(f"no time codes read ({bad} unreadable)")
    d = np.array(delays[10:] or delays)
    print(f"{a.name} [{a.api}] frames {len(d)}  median {np.median(d):.1f} ms  p10 {np.percentile(d, 10):.1f}"
          f"  p90 {np.percentile(d, 90):.1f}  min {d.min():.0f}  max {d.max():.0f}  unreadable {bad}", flush=True)


def engine(a) -> None:
    import camera_list
    from bridge import Bridge
    got = []

    class Timed(Bridge):
        def view(self, cv2, f):
            got.append((int(now_ms()) - decode(f)) & 0xFFFF)
            return super().view(cv2, f)

    c = next((c for c in camera_list.list_cameras() if c["name"].startswith(a.name)), None)
    if c is None:
        sys.exit(f"no camera {a.name!r}")
    b = Timed({"name": c["name"], "path": c["path"]}, out_size=(640, 480), obs=False, log=lambda m: None)
    b.zoom = a.zoom
    b.start()
    time.sleep(a.secs)
    b.stop()
    d = np.array([x for x in got[30:] if x < 3000])
    print(f"engine received [{a.name}] frames {len(d)}  median {np.median(d):.1f} ms  p10 {np.percentile(d, 10):.1f}"
          f"  p90 {np.percentile(d, 90):.1f}   zoom/resize/send {b.proc_ms:.1f} ms  fps {b.fps:.1f}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("writer")
    w.add_argument("--width", type=int, default=1280)
    w.add_argument("--height", type=int, default=720)
    w.add_argument("--fps", type=int, default=30)
    w.add_argument("--secs", type=float, default=60)
    r = sub.add_parser("reader")
    r.add_argument("name")
    r.add_argument("--api", choices=["dshow", "msmf"], default="dshow")
    r.add_argument("--index", type=int, default=0, help="MSMF camera number")
    r.add_argument("--secs", type=float, default=15)
    e = sub.add_parser("engine")
    e.add_argument("name")
    e.add_argument("--zoom", type=float, default=1.0)
    e.add_argument("--secs", type=float, default=25)
    a = ap.parse_args()
    {"writer": writer, "reader": reader, "engine": engine}[a.cmd](a)


if __name__ == "__main__":
    main()
