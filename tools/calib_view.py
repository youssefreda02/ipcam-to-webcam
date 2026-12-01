"""Show a grid of fixed ArUco codes on the screen the camera watches and report which
ones it sees (and where), to choose --layout for latency_test.py.

    python calib_view.py rtsp://user:pass@ip:554/stream1 [display_index]
Writes calib.jpg (the camera's view) in the current folder.
"""
import os, subprocess, sys, threading, time
import cv2, numpy as np
os.environ["SDL_VIDEO_MINIMIZE_ON_FOCUS_LOSS"] = "0"
import pygame
url, disp = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 1
D = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_1000)
pygame.init()
W, H = pygame.display.get_desktop_sizes()[disp]
scr = pygame.display.set_mode((W, H), pygame.FULLSCREEN | pygame.SCALED, display=disp, vsync=1)
import ctypes
_h = pygame.display.get_wm_info()["window"]
ctypes.windll.user32.SetWindowPos(_h, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
cols, rows, ms = 6, 4, 150
scr.fill((255, 255, 255))
cells = {}
for r in range(rows):
    for c in range(cols):
        i = 900 + r * cols + c
        x = int((c + 0.5) * W / cols - ms / 2); y = int((r + 0.5) * H / rows - ms / 2)
        m = cv2.aruco.generateImageMarker(D, i, ms)
        scr.blit(pygame.surfarray.make_surface(np.repeat(m[:, :, None], 3, 2).swapaxes(0, 1)), (x, y))
        cells[i] = (x + ms // 2, y + ms // 2)
pygame.display.flip()
OUT = os.path.abspath("calib.jpg")
res = {}
def grab():
    time.sleep(3)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-rtsp_transport", "tcp", "-i", url, "-frames:v", "1", "-update", "1", OUT], timeout=30)
    res["done"] = 1
th = threading.Thread(target=grab); th.start()
while "done" not in res:
    pygame.event.pump(); pygame.display.flip(); time.sleep(0.02)
time.sleep(1.5)
pygame.quit()
img = cv2.imread(OUT)
corners, ids, _ = cv2.aruco.ArucoDetector(D, cv2.aruco.DetectorParameters()).detectMarkers(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
ids = np.asarray(ids).ravel() if ids is not None else []
print("screen", W, H, "seen", len(ids), "of", len(cells))
for i, c in zip(ids, corners):
    c = np.asarray(c).reshape(-1, 2)
    print(int(i), "screen", cells.get(int(i)), "cam", c.mean(0).astype(int).tolist(), "size", int(np.linalg.norm(c[0] - c[1])))
