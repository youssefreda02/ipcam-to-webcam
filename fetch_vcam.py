"""Fetch OBS Studio's virtual-camera driver (3 files, ~1 MB) into app/vcam/.

Reads only the needed parts of the official OBS release zip with HTTP range
requests (no 235 MB download), then checks each file against a pinned SHA-256.
The driver is GPL-2.0; its source is the OBS Studio repository at the same tag.
"""
import hashlib
import io
import os
import sys
import urllib.request
import zipfile

OBS_TAG = "33.0.3"
URL = f"https://github.com/obsproject/obs-studio/releases/download/{OBS_TAG}/OBS-Studio-{OBS_TAG}-Windows-x64.zip"
FILES = {
    "core/win-dshow/data/obs-virtualcam-module64.dll":
        "cd6585bc6baf4189ca77d8e57e8b18482f31fccef1cf7722159cd179dfca9311",
    "core/win-dshow/data/obs-virtualcam-module32.dll":
        "ad9bc0ff695723c28a8dc3ce9d30236a7f0cde4f71f5d79bb3863aaac99bbf28",
    "core/win-dshow/data/placeholder.png":
        "1e61418a7f2a8326ab9e67b6d8445caf85532a2e4bf40a79e7f11913afadde79",
}
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app", "vcam")


class HttpRangeFile(io.RawIOBase):
    """Just enough of a seekable file for zipfile, backed by HTTP Range requests."""

    def __init__(self, url):
        req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=30) as r:
            self.url, self.size = r.geturl(), int(r.headers["Content-Length"])
        self.pos = 0

    def seekable(self):
        return True

    def readable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, off, whence=0):
        self.pos = {0: off, 1: self.pos + off, 2: self.size + off}[whence]
        return self.pos

    def read(self, n=-1):
        if n is None or n < 0:
            n = self.size - self.pos
        n = min(n, self.size - self.pos)
        if n <= 0:
            return b""
        req = urllib.request.Request(self.url, headers={"Range": f"bytes={self.pos}-{self.pos + n - 1}"})
        with urllib.request.urlopen(req, timeout=60) as r:
            if r.status != 206:
                raise OSError("server ignored the Range request")
            data = r.read()
        self.pos += len(data)
        return data

    def readinto(self, b):
        data = self.read(len(b))
        b[:len(data)] = data
        return len(data)


def main():
    os.makedirs(OUT, exist_ok=True)
    print(f"reading OBS Studio {OBS_TAG} release zip (only the virtual-camera files) ...")
    with zipfile.ZipFile(io.BufferedReader(HttpRangeFile(URL), buffer_size=1 << 20)) as z:
        for name, sha in FILES.items():
            data = z.read(name)
            got = hashlib.sha256(data).hexdigest()
            if got != sha:
                sys.exit(f"checksum mismatch for {name}: {got}")
            with open(os.path.join(OUT, os.path.basename(name)), "wb") as f:
                f.write(data)
            print(f"  ok  {os.path.basename(name)}  {len(data):,} bytes")


if __name__ == "__main__":
    main()
