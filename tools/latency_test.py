"""Glass-to-glass latency test for the Wi-Fi camera.

Shows a changing ArUco code + ms clock full screen on the screen the camera
looks at, pulls the camera stream, reads the code in every received frame and
computes  delay = time frame arrived (decoded, ready for an app)
                  - time that code first appeared on the screen.
Both times come from this PC's perf_counter, so no clock sync is needed.

Writes to <out>/<label>/: shown.csv, recv.csv, summary.json, side_by_side.mp4
"""
import argparse, csv, json, os, queue, statistics, subprocess, sys, threading, time

import cv2
import numpy as np

ap = argparse.ArgumentParser()
ap.add_argument("--url", default=os.environ.get("CAM_URL", ""))
ap.add_argument("--transport", default="tcp", choices=["tcp", "udp"])
ap.add_argument("--backend", default="opencv",
                choices=["opencv", "opencv1t", "pyav", "ffpipe", "dshow"])
ap.add_argument("--fflags", default="nobuffer", help="ffmpeg format flags for the opencv backends")
ap.add_argument("--dev", type=int, default=2, help="DirectShow device index for --backend dshow")
ap.add_argument("--dev-size", default="1280x720")
ap.add_argument("--secs", type=float, default=20)
ap.add_argument("--label", default=None)
ap.add_argument("--out", default="runs")
ap.add_argument("--display", type=int, default=1, help="pygame display index the camera sees")
ap.add_argument("--period", type=float, default=1 / 30, help="seconds per code")
ap.add_argument("--no-video", action="store_true")
ap.add_argument("--layout", default="450,384,330", help="marker centre x,y and size in screen px (from calib_view.py)")
args = ap.parse_args()
if not args.url and args.backend != "dshow":
    sys.exit("give --url rtsp://user:pass@ip:554/stream1 or set CAM_URL")

label = args.label or f"{args.backend}_{args.transport}_{(args.url or 'dshow').rsplit('/', 1)[-1]}"
outdir = os.path.join(args.out, label)
os.makedirs(outdir, exist_ok=True)

ARUCO = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_1000)
NIDS = 1000
stop = threading.Event()
started = threading.Event()
frames_q = queue.Queue()
recv_err = []


# ---------------------------------------------------------------- receivers
def recv_opencv(threads):
    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = (
        f"rtsp_transport;{args.transport}|fflags;{args.fflags}|flags;low_delay"
        "|max_delay;0|reorder_queue_size;0|probesize;32768|analyzeduration;0")
    params = [cv2.CAP_PROP_N_THREADS, threads] if threads else []
    cap = cv2.VideoCapture(args.url, cv2.CAP_FFMPEG, params)
    if not cap.isOpened():
        recv_err.append("opencv could not open stream"); stop.set(); return
    while not stop.is_set():
        ok, f = cap.read()
        t = time.perf_counter()
        if not ok:
            recv_err.append("read failed"); break
        started.set()
        frames_q.put((t, f))
    cap.release()


def recv_pyav():
    import av
    c = av.open(args.url, timeout=5, options={
        "rtsp_transport": args.transport, "fflags": "nobuffer", "flags": "low_delay",
        "max_delay": "0", "reorder_queue_size": "0", "probesize": "32768",
        "analyzeduration": "0"})
    s = c.streams.video[0]
    s.thread_type = "SLICE"
    s.codec_context.flags |= av.codec.context.Flags.low_delay
    for pkt in c.demux(s):
        if stop.is_set():
            break
        for fr in pkt.decode():
            img = fr.to_ndarray(format="bgr24")
            t = time.perf_counter()
            started.set()
            frames_q.put((t, img))
    c.close()


def recv_ffpipe():
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-rtsp_transport", args.transport, "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0", args.url],
        capture_output=True, text=True, timeout=20).stdout.strip().split(",")
    w, h = int(probe[0]), int(probe[1])
    cmd = ["ffmpeg", "-v", "error", "-rtsp_transport", args.transport, "-fflags", "nobuffer",
           "-flags", "low_delay", "-probesize", "32768", "-analyzeduration", "0",
           "-threads", "1", "-i", args.url, "-an", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=0)
    n = w * h * 3
    while not stop.is_set():
        buf = bytearray(n)
        view, got = memoryview(buf), 0
        while got < n:
            k = p.stdout.readinto(view[got:])
            if not k:
                break
            got += k
        if got < n:
            recv_err.append("ffmpeg ended"); break
        t = time.perf_counter()
        started.set()
        frames_q.put((t, np.frombuffer(buf, np.uint8).reshape(h, w, 3)))
    p.kill()


def recv_dshow():
    cap = cv2.VideoCapture(args.dev, cv2.CAP_DSHOW)
    w, h = (int(v) for v in args.dev_size.split("x"))
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, w); cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)
    if not cap.isOpened():
        recv_err.append("dshow device did not open"); stop.set(); return
    prev = None
    while not stop.is_set():
        ok, f = cap.read()
        t = time.perf_counter()
        if not ok:
            recv_err.append("dshow read failed"); break
        # a virtual camera repeats frames at its own rate: keep only new pictures
        sig = f[::40, ::40].tobytes()
        if sig == prev:
            continue
        prev = sig
        started.set()
        frames_q.put((t, f))
    cap.release()


RECV = {"dshow": recv_dshow, "opencv": lambda: recv_opencv(0), "opencv1t": lambda: recv_opencv(1),
        "pyav": recv_pyav, "ffpipe": recv_ffpipe}

# ---------------------------------------------------------------- reader (code detection)
recs = []  # (t_arrival, marker_id or -1, jpg bytes)


def worker():
    det = cv2.aruco.ArucoDetector(ARUCO, cv2.aruco.DetectorParameters())
    while True:
        item = frames_q.get()
        if item is None:
            break
        t, f = item
        h, w = f.shape[:2]
        small = cv2.resize(f, (960, int(960 * h / w)), interpolation=cv2.INTER_AREA)
        g = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        corners, ids, _ = det.detectMarkers(g)
        ids = np.asarray(ids).ravel() if ids is not None else np.empty(0)
        mid = int(ids[0]) if len(ids) == 1 else -1
        jpg = None if args.no_video else cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 75])[1].tobytes()
        recs.append((t, mid, jpg))


# ---------------------------------------------------------------- screen pattern
def render_cv(seq, W, H):
    """Same picture the screen shows, drawn with OpenCV (for the side-by-side video)."""
    img = np.full((H, W, 3), 255, np.uint8)
    mx, my, ms, tx = layout(W, H)
    m = cv2.aruco.generateImageMarker(ARUCO, seq % NIDS, ms)
    img[my:my + ms, mx:mx + ms] = m[:, :, None]
    cv2.putText(img, f"{seq * args.period:6.1f}", (tx, my + ms // 2 + 30),
                cv2.FONT_HERSHEY_SIMPLEX, 3.2, (0, 0, 0), 8, cv2.LINE_AA)
    return img


def layout(W, H):
    cx, cy, ms = (int(v) for v in args.layout.split(","))
    return cx - ms // 2, cy - ms // 2, ms, cx + ms // 2 + 60  # marker x, y, size, text x


def force_on_top(pygame):
    """Windows won't raise a background program's window while someone is using
    the PC; pin the test pattern above everything instead."""
    import ctypes
    hwnd = pygame.display.get_wm_info()["window"]
    u = ctypes.windll.user32
    u.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)  # TOPMOST, NOSIZE|NOMOVE|SHOWWINDOW
    u.ShowWindow(hwnd, 5)


def run_display():
    os.environ["SDL_VIDEO_MINIMIZE_ON_FOCUS_LOSS"] = "0"
    import pygame
    pygame.init()
    sizes = pygame.display.get_desktop_sizes()
    W, H = sizes[args.display]
    vsync = True
    try:
        screen = pygame.display.set_mode((W, H), pygame.FULLSCREEN | pygame.SCALED,
                                         display=args.display, vsync=1)
    except pygame.error:
        vsync = False
        screen = pygame.display.set_mode((W, H), pygame.FULLSCREEN, display=args.display)
    pygame.mouse.set_visible(False)
    force_on_top(pygame)
    font = pygame.font.SysFont("consolas", int(H * 0.16), bold=True)
    mx, my, ms, tx = layout(W, H)
    cache = {}

    def marker(i):
        s = cache.get(i)
        if s is None:
            m = cv2.aruco.generateImageMarker(ARUCO, i, ms)
            s = pygame.surfarray.make_surface(np.repeat(m[:, :, None], 3, 2).swapaxes(0, 1))
            cache[i] = s
        return s

    shown = []  # (seq, t_first_flip)
    t0 = time.perf_counter()
    last = -1
    deadline = None
    while True:
        for e in pygame.event.get():
            if e.type == pygame.QUIT or (e.type == pygame.KEYDOWN and e.key == pygame.K_ESCAPE):
                stop.set()
        if stop.is_set():
            break
        now = time.perf_counter()
        if deadline is None and started.is_set():
            deadline = now + args.secs
        if deadline is not None and now > deadline:
            break
        seq = int((now - t0) / args.period)
        if seq != last:
            screen.fill((255, 255, 255))
            screen.blit(marker(seq % NIDS), (mx, my))
            txt = font.render(f"{seq * args.period:6.1f}", True, (0, 0, 0))
            screen.blit(txt, (tx, my + ms // 2 - txt.get_height() // 2))
        pygame.display.flip()
        tf = time.perf_counter()
        if seq != last:
            shown.append((seq, tf))
            last = seq
        if not vsync:
            time.sleep(0.001)
    pygame.quit()
    return shown, (W, H), vsync


# ---------------------------------------------------------------- main
wk = threading.Thread(target=worker, daemon=True); wk.start()
rx = threading.Thread(target=RECV[args.backend], daemon=True); rx.start()
shown, (W, H), vsync = run_display()
stop.set()
rx.join(timeout=5)
frames_q.put(None)
wk.join()

if recv_err and not recs:
    sys.exit("receiver failed: " + "; ".join(recv_err))

# match every received code to the moment it first appeared on screen
first_t = {s: t for s, t in shown}
by_id = {}
for s, t in shown:
    by_id.setdefault(s % NIDS, []).append((s, t))
rows = []
for t, mid, _ in recs:
    seq = None
    if mid >= 0:
        cands = [(s, ts) for s, ts in by_id.get(mid, []) if ts <= t]
        if cands:
            seq, ts = cands[-1]
    rows.append((t, mid, seq, (t - first_t[seq]) * 1000 if seq is not None else None))

t_first_frame = recs[0][0] if recs else 0
with open(os.path.join(outdir, "shown.csv"), "w", newline="") as f:
    w = csv.writer(f); w.writerow(["seq", "marker_id", "t_shown"])
    for s, t in shown:
        w.writerow([s, s % NIDS, f"{t:.6f}"])
with open(os.path.join(outdir, "recv.csv"), "w", newline="") as f:
    w = csv.writer(f); w.writerow(["t_arrival", "marker_id", "seq", "delay_ms"])
    for t, mid, seq, d in rows:
        w.writerow([f"{t:.6f}", mid, seq if seq is not None else "", f"{d:.1f}" if d is not None else ""])

# steady state: skip the first 3 s after the first frame
steady = [d for t, mid, seq, d in rows if d is not None and d < 3000 and t - t_first_frame > 3]  # >3 s = a misread code
alld = [d for *_, d in rows if d is not None]
ts = [r[0] for r in recs]
fps = (len(ts) - 1) / (ts[-1] - ts[0]) if len(ts) > 1 else 0
summary = {
    "label": label, "backend": args.backend, "transport": args.transport, "url_stream": (args.url or "dshow").rsplit("/", 1)[-1], "fflags": args.fflags,
    "frames": len(recs), "frames_with_code": len(alld), "fps": round(fps, 2),
    "vsync": vsync, "screen": [W, H], "period_ms": round(args.period * 1000, 1),
    "delay_ms": None if not steady else {
        "min": round(min(steady)), "median": round(statistics.median(steady)),
        "mean": round(statistics.mean(steady)), "p90": round(sorted(steady)[int(len(steady) * 0.9)]),
        "max": round(max(steady)), "n": len(steady)},
    "first_3s_median_ms": round(statistics.median([d for t, m, s, d in rows if d is not None and t - t_first_frame <= 3])) if any(d is not None and t - t_first_frame <= 3 for t, m, s, d in rows) else None,
    "errors": recv_err,
}
with open(os.path.join(outdir, "summary.json"), "w") as f:
    json.dump(summary, f, indent=1)
print(json.dumps(summary))

# side-by-side real-time video: left = what the screen showed at that instant,
# right = what the camera had delivered by that instant
if not args.no_video and recs and shown:
    shown_t = [t for _, t in shown]
    import bisect
    H2 = 540
    W2 = int(W * H2 / H)
    rh, rw = cv2.imdecode(np.frombuffer(recs[0][2], np.uint8), cv2.IMREAD_COLOR).shape[:2]
    OW, OH = W2 + rw, max(H2, rh) + 60
    OW += OW % 2; OH += OH % 2
    ff = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24",
                           "-s", f"{OW}x{OH}", "-r", "30", "-i", "-", "-c:v", "libx264",
                           "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
                           os.path.join(outdir, "side_by_side.mp4")], stdin=subprocess.PIPE)
    T = recs[0][0]
    ri = 0
    left_cache = {}
    while T <= recs[-1][0]:
        while ri + 1 < len(recs) and recs[ri + 1][0] <= T:
            ri += 1
        k = bisect.bisect_right(shown_t, T) - 1
        seq_now = shown[max(k, 0)][0]
        if seq_now not in left_cache:
            left_cache.clear()
            left_cache[seq_now] = cv2.resize(render_cv(seq_now, W, H), (W2, H2), interpolation=cv2.INTER_AREA)
        canvas = np.zeros((OH, OW, 3), np.uint8)
        canvas[:H2, :W2] = left_cache[seq_now]
        canvas[:rh, W2:W2 + rw] = cv2.imdecode(np.frombuffer(recs[ri][2], np.uint8), cv2.IMREAD_COLOR)
        d = rows[ri][3]
        cv2.putText(canvas, "ON SCREEN NOW", (20, OH - 20), cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 200, 255), 2)
        cv2.putText(canvas, "RECEIVED FROM CAMERA", (W2 + 20, OH - 20), cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 200, 255), 2)
        cv2.putText(canvas, f"delay {d:.0f} ms" if d is not None and d < 3000 else "delay --",
                    (W2 + rw - 330, OH - 20), cv2.FONT_HERSHEY_SIMPLEX, 1.1, (80, 220, 255), 2)
        ff.stdin.write(canvas.tobytes())
        T += 1 / 30
    ff.stdin.close(); ff.wait()
    print("video:", os.path.join(outdir, "side_by_side.mp4"))
