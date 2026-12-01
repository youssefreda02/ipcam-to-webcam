"""Live low-latency view of the Wi-Fi camera (for a quick face test).

    python live_view.py rtsp://user:pass@ip:554/stream2
Keys: 1 = stream1 (1080p), 2 = stream2 (720p), q / Esc = quit.
"""
import os, sys, threading, time

os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = (
    "rtsp_transport;tcp|fflags;nobuffer|flags;low_delay|max_delay;0"
    "|probesize;32768|analyzeduration;0")
import cv2

base = sys.argv[1].rsplit("/", 1)[0]
stream = sys.argv[1].rsplit("/", 1)[1] if len(sys.argv) > 1 else "stream2"


class Latest:
    """Reads the stream on its own thread and keeps only the newest frame."""

    def __init__(self, url):
        self.url, self.frame, self.n, self.stop = url, None, 0, False
        self.lock = threading.Lock()
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while not self.stop:
            cap = cv2.VideoCapture(self.url, cv2.CAP_FFMPEG, [cv2.CAP_PROP_N_THREADS, 1])
            while not self.stop and cap.isOpened():
                ok, f = cap.read()
                if not ok:
                    break
                with self.lock:
                    self.frame, self.n = f, self.n + 1
            cap.release()
            if not self.stop:
                time.sleep(0.5)

    def get(self):
        with self.lock:
            return self.frame, self.n


cam = Latest(f"{base}/{stream}")
win = "Camera - fast view (q to quit)"
cv2.namedWindow(win, cv2.WINDOW_NORMAL)
cv2.resizeWindow(win, 1152, 648)
cv2.moveWindow(win, 40, 40)
last_n, t0, n0, fps = -1, time.perf_counter(), 0, 0.0
while True:
    f, n = cam.get()
    if f is not None and n != last_n:
        last_n = n
        now = time.perf_counter()
        if now - t0 >= 1:
            fps, t0, n0 = (n - n0) / (now - t0), now, n
        show = cv2.resize(f, (1152, 648), interpolation=cv2.INTER_AREA)
        cv2.putText(show, f"{stream}  {fps:4.1f} fps", (16, 40), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 200, 255), 2)
        cv2.imshow(win, show)
    k = cv2.waitKey(1) & 0xFF
    if k in (ord("q"), 27) or cv2.getWindowProperty(win, cv2.WND_PROP_VISIBLE) < 1:
        break
    if k in (ord("1"), ord("2")) and f"stream{chr(k)}" != stream:
        cam.stop = True
        stream = f"stream{chr(k)}"
        cam = Latest(f"{base}/{stream}")
cam.stop = True
cv2.destroyAllWindows()
