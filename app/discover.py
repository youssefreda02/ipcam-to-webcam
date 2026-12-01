"""Find the camera on the local network and check its user / password."""
from __future__ import annotations

import base64
import concurrent.futures as cf
import hashlib
import ipaddress
import socket


def local_networks() -> list[ipaddress.IPv4Network]:
    nets = []
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        infos = []
    ips = {i[4][0] for i in infos}
    try:  # the address used for the default route, in case the above misses it
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 9))  # UDP connect sends nothing; it only picks the route
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    for ip in ips:
        a = ipaddress.ip_address(ip)
        if a.is_loopback or a.is_link_local:
            continue
        nets.append(ipaddress.ip_network(f"{ip}/24", strict=False))
    # the usual home ranges first
    return sorted(set(nets), key=lambda n: (not str(n).startswith("192.168."), str(n)))


def port_open(ip: str, port: int = 554, timeout: float = 0.5) -> bool:
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((ip, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def rtsp_login(ip: str, user: str, pw: str, path: str = "stream2", port: int = 554,
               timeout: float = 4.0) -> str:
    """'ok', 'bad-login', or a short error. Does an RTSP DESCRIBE with Digest/Basic auth."""
    url = f"rtsp://{ip}:{port}/{path}"
    try:
        s = socket.create_connection((ip, port), timeout)
    except OSError as e:
        return f"no answer ({e.__class__.__name__})"
    s.settimeout(timeout)

    def request(cseq: int, auth: str | None):
        lines = [f"DESCRIBE {url} RTSP/1.0", f"CSeq: {cseq}", "Accept: application/sdp",
                 "User-Agent: ipcam-to-webcam"]
        if auth:
            lines.append("Authorization: " + auth)
        s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        text = head.decode(errors="replace").split("\r\n")
        if not text or len(text[0].split()) < 2:
            return 0, {}
        code = int(text[0].split()[1])
        hdrs: dict[str, list[str]] = {}
        for line in text[1:]:
            k, _, v = line.partition(":")
            hdrs.setdefault(k.strip().lower(), []).append(v.strip())
        need = int(hdrs.get("content-length", ["0"])[0]) - len(rest)
        while need > 0:
            chunk = s.recv(min(need, 4096))
            if not chunk:
                break
            need -= len(chunk)
        return code, hdrs

    try:
        code, hdrs = request(1, None)
        if code == 200:
            return "ok"
        if code != 401:
            return f"camera said {code}"
        challenges = hdrs.get("www-authenticate", [])
        digest = next((c for c in challenges if c.lower().startswith("digest")), None)
        if digest:
            params = {}
            for part in digest[6:].split(","):
                k, _, v = part.strip().partition("=")
                params[k.lower()] = v.strip('"')
            realm, nonce = params.get("realm", ""), params.get("nonce", "")
            md5 = lambda x: hashlib.md5(x.encode()).hexdigest()
            resp = md5(f"{md5(f'{user}:{realm}:{pw}')}:{nonce}:{md5(f'DESCRIBE:{url}')}")
            auth = (f'Digest username="{user}", realm="{realm}", nonce="{nonce}", '
                    f'uri="{url}", response="{resp}"')
        else:
            auth = "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()
        code, _ = request(2, auth)
        return "ok" if code == 200 else ("bad-login" if code == 401 else f"camera said {code}")
    except OSError as e:
        return f"no answer ({e.__class__.__name__})"
    finally:
        s.close()


def find_camera(user: str, pw: str, hint: str = "", path: str = "stream2",
                log=print) -> tuple[str | None, str]:
    """Returns (address, message). Tries the remembered or typed address first
    ("host" or "host:port"), then scans the local /24 networks on port 554."""
    bad_login = False
    if hint:
        host, _, port = hint.partition(":")
        port = int(port) if port.isdigit() else 554
        if port_open(host, port):
            r = rtsp_login(host, user, pw, path=path, port=port)
            if r == "ok":
                return hint, "ok"
            bad_login = r == "bad-login"
    for net in local_networks():
        log(f"searching {net} ...")
        hosts = [str(h) for h in net.hosts() if str(h) != hint.partition(":")[0]]
        with cf.ThreadPoolExecutor(128) as ex:
            found = [h for h, ok in zip(hosts, ex.map(port_open, hosts)) if ok]
        for ip in found:
            r = rtsp_login(ip, user, pw, path=path)
            if r == "ok":
                return ip, "ok"
            bad_login = bad_login or r == "bad-login"
    if bad_login:
        return None, ("Found a camera, but the user name or password is wrong "
                      "(on Tapo: use the Camera Account from the Tapo app, not the cloud login).")
    return None, ("No camera answered with that stream path on this network. Is it on the same "
                  "network as this PC, with RTSP turned on? You can also type its address.")
