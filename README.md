# IPCam to Webcam

Use a Wi-Fi / IP camera (RTSP) as a **low-delay webcam on Windows**, with about **0.2 s** of delay instead of the 1–2 s you get by routing it through OBS or VLC.

The picture goes into the **"OBS Virtual Camera"** device, so any app that can see that camera can use it: video calls, head-tracking mice, OBS, and so on. OBS itself does not need to run, or even be installed, because the app brings the OBS virtual-camera driver with it.

It was built to give a head-tracking mouse a wireless camera, where every 100 ms of lag is felt.

![Screen vs. camera, measured](docs/measurement.jpg)

*Left: what the screen showed at that moment. Right: the frame the app had received from the camera at the same moment. The screen read 14.0 and the camera frame 13.8, a 224 ms delay in this frame.*

## Measured delay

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

## Use it

1. Download the zip from [Releases](../../releases), unzip it anywhere, and run `IPCamWebcam.exe`.
2. Enter the camera's RTSP user name and password. On Tapo, that's the **Camera Account** under Advanced Settings in the Tapo app, not the cloud login.
3. Pick the **camera type**, or choose "Other" and type the stream path. Sub streams have the least delay.
4. Pick the **Webcam picture**:
   - **640x480 at 30 fps** is the default and the most compatible, since older webcam programs expect it. The centre of the camera picture is cropped to 4:3, which keeps faces large.
   - **Camera's own size at 60 fps** has the lowest delay (the 225 ms above), for apps that accept it.
5. Leave the address on **auto** and press **Connect**. The app scans the local network for the camera in about a second.
6. In your webcam app, choose **"OBS Virtual Camera"**.
7. Optionally, tick **Start with Windows**. The app then starts minimized, reconnects on its own, and searches again if the camera's address changes.

On the first run the app installs the camera driver for the whole PC, the same way OBS Studio's installer does. Windows asks once for admin approval. On a PC where a head mouse is the only input, someone may need to click **Yes** with a normal mouse, because the Windows admin prompt usually ignores clicks from other programs. If you say No, the driver is installed for your Windows user only. That's enough for normal programs, but **programs that run as administrator can list the camera without being able to open it** (they fail with "Unable to BindToObject"). The **Install the camera driver for all apps** button fixes that later. The driver files go to `%ProgramData%\IPCamWebcamcam`. If OBS Studio is installed, its own driver is used instead.

Closing the window only minimizes it. **Quit** stops it. Don't start OBS's own Virtual Camera while the app is running, because they share the same device. The password is stored encrypted for your Windows user (DPAPI) in `%APPDATA%\IPCamWebcam`.

## Limits

- **Windows only (64-bit).**
- **Tested camera:** only the TP-Link Tapo C200 (hardware 5, firmware 1.5.7). The Hikvision, Dahua/Amcrest/Imou and Reolink presets use the vendors' published RTSP paths but are untested.
- **The camera sets the floor.** The C200 is fixed at 15 fps, which ONVIF confirms and which can't be changed. A 30 fps USB webcam will still be quicker.
- **Media Foundation apps:** the OBS driver is a DirectShow camera, so apps that only use Media Foundation won't list it.

## Build from source

```bat
pip install -r requirements.txt pyinstaller
build.bat
```

`build.bat` runs `fetch_vcam.py` first, which pulls the three OBS virtual-camera files out of the official OBS Studio 33.0.3 release (about 1 MB, using HTTP range requests) and checks their SHA-256. The program is written to `dist\IPCamWebcam\`.

To run from source, use `python app\app.py`.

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
- **`live_view.py`** is a minimal low-delay viewer. **`vcam_register.py`** registers or unregisters a DirectShow camera DLL for the current user.

## License

GPL-2.0 (see [LICENSE](LICENSE)), because it uses pyvirtualcam and the OBS virtual-camera driver, which are both GPL. Third-party components and their sources are listed in [THIRD_PARTY.txt](THIRD_PARTY.txt).
