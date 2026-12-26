# IPCam to Webcam

Use a **USB webcam** or a **Wi-Fi / IP camera (RTSP)** as a **zoomable, low-delay webcam on Windows**.

- **USB webcam:** pick it from a list, zoom in up to 4x and move the zoomed area left, right, up and down. Every app then gets the zoomed picture from "IPCam Webcam". The camera is opened at its sharpest mode that still runs at 30 fps, so the zoom stays sharp. The app adds about 20–45 ms.
- **Wi-Fi / IP camera:** about **0.2 s** of delay, instead of the 1–2 s you get by routing it through OBS or VLC.

On Windows 11 the picture goes into **"IPCam Webcam"**, a virtual camera of the kind Windows itself creates for phones used as webcams. Every app sees it like a USB webcam, whether it uses Media Foundation or DirectShow, as a 32-bit or a 64-bit program. The picture also goes into **"OBS Virtual Camera"**, the older DirectShow-only kind, which is the one available on Windows 10. OBS itself does not need to run, or even be installed: the app brings both drivers with it.

Why both: some programs list cameras through DirectShow but open them through Media Foundation, which cannot see the OBS camera. In that case, picking "OBS Virtual Camera" opens another device instead and shows a black picture. "IPCam Webcam" shows up in both lists, so the trap goes away.

![Screen vs. camera, measured](docs/measurement.jpg)

*Left: what the screen showed at that moment. Right: the frame the app had received from the camera at the same moment. The screen read 14.0 and the camera frame 13.8, a 224 ms delay in this frame.*

## Measured delay

### USB webcam

Measured with `tools/usb_latency_test.py`, without a real camera: a test picture carrying a time code goes into "OBS Virtual Camera", the app reads that as its USB camera, and a reader decodes the time code from "IPCam Webcam". Medians of about 300 frames per run, on a laptop that was busy with other work:

| Step | Median |
|---|---|
| Zoom, resize and hand-over to both virtual cameras | 3–4 ms |
| From the app receiving a frame to an app reading it from "IPCam Webcam" | 18–44 ms |

Most of the second number is the virtual camera picking up frames on its own 30 fps clock, so it varies from run to run between about half a frame and one frame.

### Wi-Fi / IP camera

Measured with `tools/latency_test.py` on a TP-Link Tapo C200 over Wi-Fi. The delay runs from the screen changing to the frame being ready in the app, as the median of 150–230 frames per run:

| Path | Median | Best |
|---|---|---|
| OpenCV defaults (one decoder thread per CPU core) | 945 ms | 902 ms |
| OpenCV with 1 decoder thread, no input buffering | 212 ms | 154 ms |
| **This app, read back through the OBS Virtual Camera** | **225 ms** | **174 ms** |

These numbers include the monitor's own lag and up to 50 ms of measurement resolution. For comparison, an OBS forum user measured [1140 ms with OBS's built-in media source](https://obsproject.com/forum/threads/rtsp-stream-from-ip-camera-delay-in-input-in-preview.112518/post-551987). VLC adds 1000 ms of network caching by default.

What made the difference:

- **One decoder thread.** OpenCV's FFmpeg backend starts one decode thread per CPU core, and FFmpeg's frame threading holds back one frame per thread. At 15 fps that alone cost about 700 ms.
- **No input buffering.** The stream is opened with `fflags=nobuffer`, a tiny probe and TCP.
- **Frames pushed straight through.** Each frame goes to the virtual camera the moment it is decoded, with no pacing. The OBS driver always serves the newest frame, so nothing piles up.
- **Virtual camera at 60 fps.** The driver picks frames up at that rate, which saves about 15 ms against 30 fps.
- **Keepalive on stalls.** If the stream stalls briefly, the last frame is re-sent. Otherwise the driver falls back to the OBS logo after 10 identical reads.

What didn't help: UDP instead of TCP, disabling FFmpeg's H.264 parser, and the camera's 1080p stream instead of its 720p one.

The virtual camera itself adds very little. These are medians from writing numbered frames into it at 15 fps and reading them back like a webcam app:

| Virtual camera, read through | Added delay |
|---|---|
| IPCam Webcam, DirectShow | 4 ms |
| IPCam Webcam, Media Foundation (OpenCV) | 29 ms |
| OBS Virtual Camera, DirectShow | 16 ms |

## Use it

1. Download the zip from [Releases](../../releases), unzip it anywhere, and run `IPCamWebcam.exe`. Windows may say "Windows protected your PC" because the program isn't signed: press **More info**, then **Run anyway**.
2. **Camera:** press the button with your camera's name. Only real cameras are listed, never virtual ones. If there is just one camera, it is picked for you. For a Wi-Fi / IP camera, press **Wi-Fi / network camera** instead (see below). The camera you used before keeps feeding the webcams until the new one's picture has been steady for 2 seconds; if the new one gives no picture, the app says why and stays on the old one.
3. **Zoom:** press **+** and **−** (1x to 4x). The preview on the left shows exactly what apps get.
4. **Move the picture:** **Up**, **Down**, **Left** and **Right** move the zoomed area by a fifth of the picture; **Centre** goes back to the middle.
5. In your webcam app, choose **"IPCam Webcam"**, not the camera itself: a USB camera can usually be opened by only one program at a time, and this app needs it. On Windows 10, choose **"OBS Virtual Camera"**.

All buttons are large and every choice is remembered (camera, zoom, position). The app remembers two cameras: your last choice, and the last other camera that worked. One rule decides which one feeds the webcams, checked five times a second: your choice once its picture has been steady for 2 seconds, otherwise the other one if it gave a picture in the last 2 seconds, otherwise the last picture stays. So when your choice stops (unplugged, or held by another program after a restart), the other camera takes over, and your choice comes back by itself as soon as it works again. Both cameras keep being retried, also after a restart of the PC. Pressing the button of the camera that is shown makes it your choice. A dark picture from a camera that has worked before is no reason to switch in a dark room, but a black picture never beats a bright one from the other camera; a black picture that is shown is called "Dark picture", with a hint (lens cover, or another program holds the camera). **Start with Windows** is switched on with the first camera on a new PC; the app then starts minimized and connects by itself. The window is built to work with few, large clicks.

**When something is wrong** the app says so in plain words and keeps trying by itself: camera unplugged, camera busy in another program, camera blocked in Windows' privacy settings (with a button that opens them), a black picture, a low frame rate, or no camera found. A camera mode only counts once real frames arrive; otherwise the app tries the next one down (smaller sizes, then 640x480, then the camera's own default). **Save report** writes `IPCamWebcam-report.txt` to the Desktop with a fixed list of fields: Windows version, drivers, cameras and their modes, the modes tried, errors and frame rates. It has no pictures, no camera address or stream path, no login and no log.

**Wi-Fi / IP camera:** press **Wi-Fi / network camera** and fill in:
- the camera's RTSP user name and password (on Tapo, the **Camera Account** under Advanced Settings in the Tapo app, not the cloud login);
- the **camera type**, or "Other" and the stream path (sub streams have the least delay);
- the **Webcam picture**: **640x480 at 30 fps** is the default and the most compatible, and **Camera's own size at 60 fps** has the lowest delay (the 225 ms above), for apps that accept it.

Leave the address on **auto** and press **Connect**: the app scans the local network for the camera in about a second, and searches again if its address changes. Zoom and move work the same way; use the HD (main) stream for 2x and above so the zoomed picture stays sharp.

On the first run the app installs both camera drivers for the whole PC, the same way OBS Studio's installer does, and creates "IPCam Webcam". Windows asks once for admin approval; if "IPCam Webcam" is already there from version 0.2, it doesn't ask. When the app isn't sending, "IPCam Webcam" shows a dark grey picture with a moving light band. If the PC has no normal mouse, someone may need to click **Yes** with one, because the Windows admin prompt usually ignores clicks from other programs. If you say No, the driver is installed for your Windows user only. That's enough for normal programs, but **programs that run as administrator can list the camera without being able to open it** (they fail with "Unable to BindToObject"). The **Install the camera driver for all apps** button fixes that later. The driver files go to `%ProgramData%\IPCamWebcam\vcam`. If OBS Studio is installed, its own driver is used instead.

Closing the window only minimizes it. **Quit** stops it. Don't start OBS's own Virtual Camera while the app is running, because they share the same device. The password is stored encrypted for your Windows user (DPAPI) in `%APPDATA%\IPCamWebcam`.

## Limits

- **Windows only (64-bit).**
- **Tested Wi-Fi camera:** only the TP-Link Tapo C200 (hardware 5, firmware 1.5.7). The Hikvision, Dahua/Amcrest/Imou and Reolink presets use the vendors' published RTSP paths but are untested.
- **USB cameras** are read through DirectShow. The USB path was tested with virtual test cameras, including unplugging, a busy camera and blocked privacy settings (simulated), and by the tests in `tests/` (`python -m unittest discover -s tests`): the switching rule (`app/switcher.py`) as a table of cases on a simulated clock, and the window and camera worker with fake cameras. Not yet tested with a real external USB webcam.
- **The camera sets the floor.** The C200 is fixed at 15 fps, which ONVIF confirms and which can't be changed. A 30 fps USB webcam is quicker.
- **Windows 10:** "IPCam Webcam" needs Windows 11, because the virtual camera API arrived in build 22000. On Windows 10 only "OBS Virtual Camera" is available, and apps that only use Media Foundation won't list it.
- **IPCam Webcam size:** fixed at 640x480 at 30 fps for now. The zoom is cut from the camera's full picture first, so up to about 2x on a 1080p camera loses no detail.

## Build from source

```bat
pip install -r requirements.txt pyinstaller
build.bat
```

`build.bat` runs `fetch_vcam.py` first, which pulls the three OBS virtual-camera files out of the official OBS Studio 33.0.3 release (about 1 MB, using HTTP range requests) and checks their SHA-256. It then builds the Windows 11 camera, `vcam\ipcam_vcam.cpp`, with [llvm-mingw](https://github.com/mstorsjo/llvm-mingw): unzip it and set `LLVM_MINGW` to its folder first. The program is written to `dist\IPCamWebcam\`.

The Windows 11 camera is a Media Foundation media source. Windows' Frame Server service loads it for the camera that `MFCreateVirtualCamera` creates, and it reads frames from shared memory that the app writes (`app\win11cam.py`). Its structure follows [smourier/VCamSample](https://github.com/smourier/VCamSample) (MIT), rewritten in plain COM so that it builds with llvm-mingw.

To run from source, use `python app\app.py`. `python app\camera_list.py` prints every camera with its modes; `python app\app.py --all-cameras` also offers virtual cameras as a source, for testing.

## Measure your own camera

Point the camera at a second screen, then:

```bat
set CAM_URL=rtsp://USER:PASS@CAMERA_IP:554/stream2
python tools\calib_view.py %CAM_URL% 1
python tools\latency_test.py --backend opencv1t --period 0.05 --layout 450,384,330
```

- **`calib_view.py`** shows a grid of codes on display 1 and prints which ones the camera can see. Use it to place the test code with `--layout x,y,size`.
- **`latency_test.py`** flips an ArUco code every 50 ms on that screen, reads it back from the camera, and writes `runs\<label>\summary.json` plus a side-by-side video. Both times come from the same PC clock, so no sync is needed.
- **Backends:** `opencv` (default threads), `opencv1t` (1 thread), and `dshow --dev N`, which reads a webcam device such as the virtual camera while the app runs.
- **`usb_latency_test.py`** measures the USB path without a camera (see above).
- **`live_view.py`** is a minimal low-delay viewer. **`vcam_register.py`** registers or unregisters a DirectShow camera DLL for the current user.

## License

GPL-2.0 (see [LICENSE](LICENSE)), because it uses pyvirtualcam and the OBS virtual-camera driver, which are both GPL. Third-party components and their sources are listed in [THIRD_PARTY.txt](THIRD_PARTY.txt).
