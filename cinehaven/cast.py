"""Cast to a TV: Chromecast / Google TV, and DLNA / UPnP smart TVs (Samsung, LG, Sony, Philips…).

* Videos on this computer are offered to the TV by a small web server that only shares the one
  video being cast, under a random address, to devices on the home network.
* Chromecast uses pychromecast when it's installed. DLNA needs nothing extra: discovery (SSDP)
  and control (SOAP) are plain HTTP.
"""
import html
import http.client
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import DATA_DIR
from .health import log

SSDP = ("239.255.255.250", 1900)
RENDERER = "urn:schemas-upnp-org:device:MediaRenderer:1"
AVT = "urn:schemas-upnp-org:service:AVTransport:1"
RC = "urn:schemas-upnp-org:service:RenderingControl:1"
MIME = {".mkv": "video/x-matroska", ".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm",
        ".avi": "video/x-msvideo", ".mov": "video/quicktime", ".ts": "video/mp2t", ".mpg": "video/mpeg",
        ".mpeg": "video/mpeg", ".wmv": "video/x-ms-wmv", ".ogv": "video/ogg", ".flv": "video/x-flv",
        ".srt": "application/x-subrip", ".vtt": "text/vtt", ".m3u8": "application/vnd.apple.mpegurl"}


def lan_ip():
    """This computer's address on the home network (the one the default route uses)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.255.255", 1))     # no packet is sent; it just picks the LAN interface
        ip = s.getsockname()[0]
    except OSError:
        ip = "127.0.0.1"
    finally:
        s.close()
    if ip.startswith("127.") or ip.startswith("10.6."):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
        except OSError:
            pass
    return ip


SO_BINDTODEVICE = 25


def lan_iface_for(ip):
    """(interface, our address) on the same home network as `ip`, e.g. ("wlo1", "192.168.50.75").

    A VPN may claim the home network's addresses; traffic to the TV would then go through the VPN,
    the TV would not recognise this computer and answer 401. So we talk over the real interface."""
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=5).stdout
        target = ipaddress.ip_address(ip)
    except Exception:
        return None, None
    for line in out.splitlines():
        m = re.match(r"\d+:\s+(\S+)\s+inet\s+(\S+)", line)
        if not m or m.group(1) == "lo":
            continue
        net = ipaddress.ip_interface(m.group(2))
        if net.network.prefixlen < 32 and target in net.network:
            return m.group(1), str(net.ip)
    return None, None


def _bind_dev(sock, iface):
    if iface:
        try:
            sock.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, iface.encode() + b"\0")
        except OSError:
            pass


class _LanConn(http.client.HTTPConnection):
    def connect(self):
        try:
            iface = lan_iface_for(self.host)[0]
        except Exception:
            iface = None
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        _bind_dev(self.sock, iface)
        self.sock.settimeout(self.timeout)
        self.sock.connect((self.host, self.port))


class _LanHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_LanConn, req)


_opener = urllib.request.build_opener(_LanHandler)


def urlopen(req, timeout=8):
    """urllib's urlopen, but home-network addresses are reached over the home network interface."""
    return _opener.open(req, timeout=timeout)


def _home_iface():
    ip = lan_ip()
    return lan_iface_for(ip)[0] if not ip.startswith("127.") else None


def mime_for(path):
    ext = os.path.splitext(path)[1].lower()
    return MIME.get(ext) or mimetypes.guess_type(path)[0] or "video/mp4"


# ── file server ──────────────────────────────────────────────────────────
class _Files(BaseHTTPRequestHandler):
    server_version = "CineHaven"
    protocol_version = "HTTP/1.1"

    def log_message(self, *_a):
        pass

    def do_HEAD(self):
        self._serve(head=True)

    def do_GET(self):
        self._serve(head=False)

    def _serve(self, head):
        url_path = urllib.parse.unquote(urllib.parse.urlparse(self.path).path)
        path = self.server.shared.get(url_path)
        if isinstance(path, str) and path.startswith(("http://", "https://")):
            self.send_response(302)                 # the fixed TV link points at an online stream
            self.send_header("Location", path)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path is None:                          # a file inside a shared folder (HLS segments)
            for prefix, folder in self.server.folders.items():
                if url_path.startswith(prefix):
                    name = url_path[len(prefix):]
                    if name and "/" not in name and ".." not in name:
                        path = os.path.join(folder, name)
                    break
        if not path or not os.path.isfile(path):
            self.send_error(404)
            return
        grow = getattr(self.server, "growing", {}).get(path)
        if grow is not None and not grow():
            self._serve_growing(path, head)
            return
        size = os.path.getsize(path)
        start, end = 0, size - 1
        rng = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if rng and (rng.group(1) or rng.group(2)):
            if rng.group(1):
                start = int(rng.group(1))
                end = int(rng.group(2)) if rng.group(2) else size - 1
            else:
                start = max(0, size - int(rng.group(2)))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", mime_for(path))
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("transferMode.dlna.org", "Streaming")
        self.send_header("contentFeatures.dlna.org", "DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000")
        self.end_headers()
        if head:
            return
        prog = getattr(self.server, "progress", None)
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                at = start
                while left > 0:
                    chunk = f.read(min(256 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
                    at += len(chunk)
                    if prog is not None and at < size * 0.995:   # skip peeks at the file's end
                        prog[path] = (at, size, time.time())
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _serve_growing(self, path, head):
        """A copy that's still being made: send what exists, then keep sending as it grows."""
        grow = self.server.growing[path]
        self.send_response(200)
        self.send_header("Content-Type", mime_for(path))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if head:
            return
        try:
            with open(path, "rb") as f:
                idle = 0
                while True:
                    chunk = f.read(256 * 1024)
                    if chunk:
                        self.wfile.write(chunk)
                        idle = 0
                        continue
                    if grow():                       # finished: send the last bytes and end
                        rest = f.read()
                        if rest:
                            self.wfile.write(rest)
                        break
                    idle += 1
                    if idle > 600:                   # nothing new for 5 minutes – give up
                        break
                    time.sleep(0.5)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


class FileServer:
    """Shares chosen files on the LAN under unguessable addresses."""

    def __init__(self, port=0):
        self.httpd = None
        self.want_port = port

    def _start(self):
        if self.httpd:
            return
        iface = _home_iface()

        class S(ThreadingHTTPServer):
            def server_bind(self):
                _bind_dev(self.socket, iface)      # answer TVs over the home network, not a VPN
                super().server_bind()
        httpd = None
        for port in ([self.want_port + i for i in range(10)] if self.want_port else []):
            try:
                httpd = S(("0.0.0.0", port), _Files)
                break
            except OSError:
                continue
        if httpd is None:
            httpd = S(("0.0.0.0", 0), _Files)
        self.httpd = httpd
        self.httpd.growing = {}
        self.httpd.progress = {}
        self.httpd.daemon_threads = True
        self.httpd.shared = {}
        self.httpd.folders = {}
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def share(self, path):
        """-> URL a TV can fetch the file from."""
        self._start()
        self.httpd.shared.clear()                 # only the video being cast is shared
        self.httpd.folders.clear()
        name = urllib.parse.quote(os.path.basename(path))
        key = f"/{secrets.token_urlsafe(12)}/{name}"
        self.httpd.shared[key] = path
        return f"http://{lan_ip()}:{self.httpd.server_address[1]}{key}"

    def share_folder(self, folder, entry):
        """-> URL of `entry` inside `folder` (its neighbours are served too)."""
        self._start()
        self.httpd.shared.clear()
        self.httpd.folders.clear()
        prefix = f"/{secrets.token_urlsafe(12)}/"
        self.httpd.folders[prefix] = folder
        return f"http://{lan_ip()}:{self.httpd.server_address[1]}{prefix}{urllib.parse.quote(entry)}"

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None


files = FileServer()
tv_link = FileServer(port=8765)      # the one fixed address typed into a TV app (VLC) once
TV_LINK_PATH = "/tv"


def share_tv_link(source, growing=None):
    """Serve `source` (a file, or an online URL) at the fixed TV link -> that link.
    `growing`: callable -> True once a copy that's still being made is finished."""
    tv_link._start()
    tv_link.httpd.shared.clear()
    tv_link.httpd.folders.clear()
    tv_link.httpd.growing.clear()
    tv_link.httpd.progress.clear()
    tv_link.httpd.shared[TV_LINK_PATH] = source
    if growing is not None:
        tv_link.httpd.growing[source] = growing
    return f"http://{lan_ip()}:{tv_link.httpd.server_address[1]}{TV_LINK_PATH}"


def tv_link_position(duration):
    """Roughly where the TV is in the film (seconds), from how far it has read the file.
    The TV reads a little ahead, so this errs about a minute early. None if unknown."""
    if not tv_link.httpd or not duration:
        return None
    best = None
    for at, size, _t in tv_link.httpd.progress.values():
        if size and at < size * 0.995:               # ignore the peek at the file's end
            best = max(best or 0, at / size * duration)
    return None if best is None else max(0, best - 60)


# ── weak Wi-Fi: a smaller copy that keeps every audio and subtitle track ──
def wifi_quality():
    """-> dict(signal=dBm, rate=Mbit/s, iface=...) for the Wi-Fi in use, or None (wired/unknown)."""
    import subprocess
    iface = _lan_iface()
    if not iface:
        return None
    try:
        out = subprocess.run(["iw", "dev", iface, "link"], capture_output=True, text=True,
                             timeout=5).stdout
    except Exception:
        return None
    if "Connected" not in out:
        return None
    sig = re.search(r"signal:\s*(-?\d+)", out)
    rate = re.search(r"tx bitrate:\s*([\d.]+)", out) or re.search(r"rx bitrate:\s*([\d.]+)", out)
    return {"iface": iface, "signal": int(sig.group(1)) if sig else None,
            "rate": float(rate.group(1)) if rate else None}


def film_mbps(path, info=None):
    try:
        dur = float(((info or {}).get("format") or {}).get("duration") or 0)
        if not dur:
            from . import fixvideo
            dur = float(((fixvideo.probe(path) or {}).get("format") or {}).get("duration") or 0)
        return os.path.getsize(path) * 8 / dur / 1e6 if dur else None
    except Exception:
        return None


SMALL_MBPS = 2.8          # what the smaller copy needs (720p video + stereo sound)


def wifi_too_weak(path, info=None):
    """-> a short reason if this Wi-Fi probably can't keep up with the film, else None."""
    q = wifi_quality()
    if not q:
        return None
    need = film_mbps(path, info)
    if not need or need <= SMALL_MBPS * 1.2:
        return None                                   # already small – a copy wouldn't help
    sig, rate = q.get("signal"), q.get("rate")
    if (sig is not None and sig <= -78) or (rate and need > rate * 0.3):
        return (f"The Wi-Fi signal here is weak ({sig} dBm, {rate or '?'} Mbit/s) and this film needs "
                f"about {need:.0f} Mbit/s.")
    return None


def _other_drives():
    """Writable folders on other mounted drives (most free space first)."""
    import getpass
    import shutil
    user = getpass.getuser()
    roots = []
    for base in ("/mnt", "/media", f"/media/{user}", f"/run/media/{user}"):
        try:
            for n in os.listdir(base):
                d = os.path.join(base, n)
                if os.path.ismount(d) and os.access(d, os.W_OK):
                    roots.append(os.path.join(d, ".cinehaven-tv"))
        except OSError:
            continue

    def free(d):
        try:
            return shutil.disk_usage(os.path.dirname(d)).free
        except OSError:
            return 0
    return sorted(set(roots), key=free, reverse=True)


def _space_for(nbytes, near):
    import shutil
    for d in (os.path.dirname(near), TV_DIR, os.path.expanduser("~/Videos"), *_other_drives()):
        try:
            os.makedirs(d, exist_ok=True)
            if os.access(d, os.W_OK) and shutil.disk_usage(d).free > nbytes * 1.3 + 2e9:
                return d
        except OSError:
            continue
    return None


class SmallCopy:
    """A 720p copy of a film from `start` seconds on, made while the TV already plays it.
    Matroska keeps every audio track and subtitle, and VLC plays it as it grows."""

    def __init__(self, path, start=0):
        self.path, self.start = path, max(0, int(start or 0))
        self.out = None
        self.proc = None

    def done(self):
        return self.proc is not None and self.proc.poll() is not None

    def run(self):
        """Start making the copy -> its path (playable within seconds). Raises if impossible."""
        import subprocess
        from . import fixvideo
        tools, info = fixvideo.tools_for(self.path)
        dur = float(((info or {}).get("format") or {}).get("duration") or 0)
        need = (dur - self.start if dur else 3 * 3600) * SMALL_MBPS / 8 * 1e6
        where = _space_for(need, self.path)
        if not where:
            raise RuntimeError("there's no room on any drive for a smaller copy")
        stem = os.path.splitext(os.path.basename(self.path))[0]
        self.out = os.path.join(where, f".{stem} - smaller copy for TV.mkv")
        cmd = [tools[0], "-hide_banner", "-nostdin", "-y", "-loglevel", "error"]
        if self.start:
            cmd += ["-ss", str(self.start)]
        cmd += ["-i", self.path, "-map", "0:v:0", "-map", "0:a?", "-map", "0:s?",
                "-vf", "scale=w='min(1280,iw)':h=-2", "-c:v", "libx264", "-preset", "veryfast",
                "-b:v", "2500k", "-maxrate", "3500k", "-bufsize", "7000k", "-pix_fmt", "yuv420p",
                "-g", "96", "-c:a", "aac", "-b:a", "160k", "-ac", "2", "-c:s", "copy",
                "-f", "matroska", self.out]
        log.info("Cast: making a smaller copy of %s from %ss in %s", stem, self.start, where)
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        t0 = time.time()
        while time.time() - t0 < 60:                  # wait for the first few seconds of film
            if self.proc.poll() is not None and self.proc.returncode != 0:
                raise RuntimeError((self.proc.stderr.read() or b"").decode(errors="replace")[-300:])
            if os.path.exists(self.out) and os.path.getsize(self.out) > 3_000_000:
                return self.out
            time.sleep(0.5)
        raise RuntimeError("the smaller copy didn't start in time")

    def stop(self, delete=True):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(5)
        if delete and self.out:
            try:
                os.remove(self.out)
            except OSError:
                pass


def _lan_iface():
    ip = lan_ip()
    try:
        import subprocess
        out = subprocess.run(["ip", "-o", "-4", "addr", "show"], capture_output=True, text=True,
                             timeout=5).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) > 3 and parts[3].split("/")[0] == ip:
                return parts[1]
    except Exception:
        pass
    return None


def ensure_lan_route(host):
    """A VPN (WireGuard) can claim the home network's addresses, so the TV's replies vanish into
    the tunnel. Send traffic for this one TV over Wi-Fi/Ethernet instead. The route is temporary
    (NetworkManager drops it when the connection restarts) and changes nothing else."""
    import subprocess
    if not host or not re.match(r"^\d+\.\d+\.\d+\.\d+$", host):
        return False
    try:
        cur = subprocess.run(["ip", "route", "get", host], capture_output=True, text=True,
                             timeout=5).stdout
    except Exception:
        return False
    iface = _lan_iface()
    m = re.search(r"\bdev (\S+)", cur)
    if not iface or not m or m.group(1) == iface:
        return False
    try:
        r = subprocess.run(["nmcli", "device", "modify", iface, "+ipv4.routes", f"{host}/32"],
                           capture_output=True, text=True, timeout=15)
        log.info("Cast: routed %s over %s instead of %s (%s)", host, iface, m.group(1),
                 (r.stdout or r.stderr).strip())
        return r.returncode == 0
    except Exception as e:
        log.info("Cast: couldn't add a route for %s: %s", host, e)
        return False


class AppleTVApp:
    """An Apple TV that plays from CineHaven's fixed link in the free VLC app.
    tvOS won't let non-Apple senders start AirPlay video reliably, but VLC on the Apple TV
    streams from this computer perfectly – the user selects the link in VLC once."""
    kind = "VLC app"
    controls = False

    def __init__(self, name, host):
        self.name, self.host = name, host
        self.url = None

    def __repr__(self):
        return f"<AppleTVApp {self.name} {self.host}>"

    def play(self, url, title="Video", mime="video/mp4", start=0, subtitle=None):
        self.url = url

    def pause(self):
        pass

    def resume(self):
        pass

    def seek(self, secs):
        pass

    def volume(self, pct):
        pass

    def status(self):
        return {}

    def stop(self):
        if tv_link.httpd:
            tv_link.httpd.shared.clear()
            tv_link.httpd.growing.clear()


# ── devices ──────────────────────────────────────────────────────────────
class Device:
    kind = "?"

    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return f"<{self.kind} {self.name}>"


class DLNA(Device):
    kind = "DLNA"

    def __init__(self, name, avt_url, rc_url, model=""):
        super().__init__(name)
        self.avt_url, self.rc_url, self.model = avt_url, rc_url, model

    def _soap(self, url, service, action, args):
        body = "".join(f"<{k}>{html.escape(str(v))}</{k}>" for k, v in args)
        env = ('<?xml version="1.0" encoding="utf-8"?>'
               '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
               's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
               f'<u:{action} xmlns:u="{service}">{body}</u:{action}></s:Body></s:Envelope>')
        req = urllib.request.Request(url, env.encode(), {"Content-Type": 'text/xml; charset="utf-8"',
                                                         "SOAPAction": f'"{service}#{action}"'})
        with urlopen(req, timeout=8) as r:
            return r.read().decode("utf-8", "replace")

    def _avt(self, action, *args):
        return self._soap(self.avt_url, AVT, action, (("InstanceID", 0),) + args)

    def play(self, url, title="Video", mime="video/mp4", start=0, subtitle=None):
        meta = ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
                f'<item id="0" parentID="-1" restricted="1"><dc:title>{html.escape(title)}</dc:title>'
                '<upnp:class>object.item.videoItem.movie</upnp:class>'
                f'<res protocolInfo="http-get:*:{mime}:*">{html.escape(url)}</res></item></DIDL-Lite>')
        try:
            self._avt("Stop")
        except Exception:
            pass
        self._avt("SetAVTransportURI", ("CurrentURI", url), ("CurrentURIMetaData", meta))
        self._avt("Play", ("Speed", 1))
        if start and start > 5:
            for _ in range(10):                   # TVs only accept a seek once playback has begun
                time.sleep(1)
                try:
                    if self.status().get("state") == "PLAYING":
                        self.seek(start)
                        break
                except Exception:
                    continue

    def pause(self):
        self._avt("Pause")

    def resume(self):
        self._avt("Play", ("Speed", 1))

    def stop(self):
        self._avt("Stop")

    def seek(self, secs):
        s = int(max(0, secs))
        self._avt("Seek", ("Unit", "REL_TIME"), ("Target", f"{s // 3600:d}:{s // 60 % 60:02d}:{s % 60:02d}"))

    def volume(self, pct):
        if self.rc_url:
            self._soap(self.rc_url, RC, "SetVolume", (("InstanceID", 0), ("Channel", "Master"),
                                                      ("DesiredVolume", int(max(0, min(100, pct))))))

    def status(self):
        def hms(t):
            try:
                h, m, s = t.split(":")
                return int(h) * 3600 + int(m) * 60 + float(s)
            except Exception:
                return None
        st = self._avt("GetTransportInfo")
        pos = self._avt("GetPositionInfo")
        state = re.search(r"<CurrentTransportState>([^<]*)", st)
        rel = re.search(r"<RelTime>([^<]*)", pos)
        dur = re.search(r"<TrackDuration>([^<]*)", pos)
        return {"state": state.group(1) if state else "?",
                "pos": hms(rel.group(1)) if rel else None, "dur": hms(dur.group(1)) if dur else None}


class Chromecast(Device):
    kind = "Chromecast"

    def __init__(self, cc):
        super().__init__(cc.cast_info.friendly_name if hasattr(cc, "cast_info") else cc.name)
        self.cc = cc

    def _mc(self):
        self.cc.wait(timeout=10)
        return self.cc.media_controller

    def play(self, url, title="Video", mime="video/mp4", start=0, subtitle=None):
        mc = self._mc()
        live = "mpegurl" in mime.lower()
        kw = {"title": title, "current_time": None if live else (start or 0),
              "stream_type": "LIVE" if live else "BUFFERED"}
        if subtitle:
            kw.update(subtitles=subtitle, subtitles_lang="en-US", subtitles_mime="text/vtt")
        mc.play_media(url, mime, **kw)
        mc.block_until_active(timeout=15)

    def pause(self):
        self._mc().pause()

    def resume(self):
        self._mc().play()

    def stop(self):
        try:
            self._mc().stop()
        finally:
            self.cc.quit_app()

    def seek(self, secs):
        self._mc().seek(max(0, secs))

    def volume(self, pct):
        self.cc.wait(timeout=10)
        self.cc.socket_client.receiver_controller.set_volume(max(0.0, min(1.0, pct / 100)))

    def status(self):
        s = self._mc().status
        return {"state": s.player_state, "pos": s.adjusted_current_time, "dur": s.duration}


def chromecast_available():
    try:
        import pychromecast  # noqa: F401
        return True
    except Exception:
        return False


def _discover_dlna(timeout=4):
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\n"
           f"MX: 2\r\nST: {RENDERER}\r\n\r\n").encode()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    s.settimeout(0.5)
    locations = set()
    try:
        ip = lan_ip()
        if not ip.startswith("127."):
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
        s.sendto(msg, SSDP)
        end = time.time() + timeout
        resend = [time.time() + 1, time.time() + 2.5]   # TVs miss a single multicast now and then
        while time.time() < end:
            if resend and time.time() >= resend[0]:
                resend.pop(0)
                s.sendto(msg, SSDP)
            try:
                data, _addr = s.recvfrom(4096)
            except socket.timeout:
                continue
            m = re.search(rb"(?im)^location:\s*(\S+)", data)
            if m:
                locations.add(m.group(1).decode())
    except OSError as e:
        log.info("Cast: DLNA discovery failed: %s", e)
    finally:
        s.close()
    out, blocked = [], {}
    for loc in locations:
        try:
            out.append(_dlna_device(loc))
        except urllib.error.HTTPError as e:
            host = urllib.parse.urlparse(loc).hostname
            if e.code in (401, 403) and host and host not in blocked:
                blocked[host] = BlockedTV(_tv_name(host) or f"TV at {host}", host, loc)
            log.info("Cast: %s refused this computer (HTTP %s)", loc, e.code)
        except Exception as e:
            log.info("Cast: couldn't read %s: %s", loc, e)
    return [d for d in out if d] + list(blocked.values())


class BlockedTV(Device):
    """A TV that answered but refuses this computer until it is allowed on the TV itself."""
    kind = "DLNA"
    blocked = True

    def __init__(self, name, host, location):
        super().__init__(name)
        self.host, self.location = host, location


def _tv_name(host):
    """Samsung TVs tell their name on :8001 even while DLNA is locked."""
    try:
        with urlopen(f"http://{host}:8001/api/v2/", timeout=3) as r:
            d = json.loads(r.read().decode()).get("device", {})
        return d.get("name") or None
    except Exception:
        return None


def _dlna_device(location):
    with urlopen(location, timeout=5) as r:
        root = ET.fromstring(r.read())
    ns = {"d": "urn:schemas-upnp-org:device-1-0"}
    dev = root.find(".//d:device", ns)
    name = dev.findtext("d:friendlyName", "TV", ns)
    model = dev.findtext("d:modelName", "", ns)
    base = root.findtext("d:URLBase", "", ns) or location
    avt = rc = None
    for svc in root.iter("{urn:schemas-upnp-org:device-1-0}service"):
        st = svc.findtext("d:serviceType", "", ns)
        ctl = urllib.parse.urljoin(base, svc.findtext("d:controlURL", "", ns))
        if st.startswith("urn:schemas-upnp-org:service:AVTransport"):
            avt = ctl
        elif st.startswith("urn:schemas-upnp-org:service:RenderingControl"):
            rc = ctl
    return DLNA(name, avt, rc, model) if avt else None


# ── making a video playable on the TV ───────────────────────────────────
# what each kind of receiver plays straight from the file
DIRECT = {
    "AirPlay": ({"mov,mp4,m4a,3gp,3g2,mj2"}, {"h264", "hevc"}, {"aac", "ac3", "eac3", "alac", "mp3"}),
    "Chromecast": ({"mov,mp4,m4a,3gp,3g2,mj2", "matroska,webm"}, {"h264", "vp8", "vp9", "hevc", "av1"},
                   {"aac", "mp3", "opus", "vorbis", "flac", "ac3", "eac3"}),
}
TV_DIR = os.path.join(DATA_DIR, "tvcast")


def needs_conversion(info, kind):
    if kind not in DIRECT or not info:
        return False                           # DLNA TVs differ too much – let the TV try the file
    fmts, vcodecs, acodecs = DIRECT[kind]
    fmt = (info.get("format") or {}).get("format_name", "")
    v = [st.get("codec_name") for st in info.get("streams", []) if st.get("codec_type") == "video"
         and not (st.get("disposition") or {}).get("attached_pic")]
    a = [st.get("codec_name") for st in info.get("streams", []) if st.get("codec_type") == "audio"]
    return not (fmt in fmts and (not v or v[0] in vcodecs) and (not a or a[0] in acodecs))


class TVStream:
    """A growing HLS copy of a video, made for a TV, starting at `start` seconds."""

    def __init__(self, path, start=0):
        from . import fixvideo
        self.path, self.start = path, max(0, int(start or 0))
        self.tools, self.info = fixvideo.tools_for(path)
        self.dir = os.path.join(TV_DIR, secrets.token_hex(6))
        self.proc = None

    def run(self, ready, failed):
        """Start converting; ready(url) once the TV can begin playing."""
        import subprocess
        shutil = __import__("shutil")
        shutil.rmtree(TV_DIR, ignore_errors=True)          # one TV stream at a time
        os.makedirs(self.dir)
        streams = (self.info or {}).get("streams", [])
        v = next((st for st in streams if st.get("codec_type") == "video"
                  and not (st.get("disposition") or {}).get("attached_pic")), None)
        a = next((st for st in streams if st.get("codec_type") == "audio"), None)
        copy_v = v is not None and v.get("codec_name") == "h264" and (v.get("pix_fmt") or "yuv420p") == "yuv420p"
        cmd = [self.tools[0], "-hide_banner", "-nostdin", "-y"]
        if self.start:
            cmd += ["-ss", str(self.start)]
        cmd += ["-fflags", "+genpts", "-i", self.path, "-map", "0:v:0?", "-map", "0:a:0?"]
        cmd += (["-c:v", "copy"] if copy_v else
                ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
                 "-force_key_frames", "expr:gte(t,n_forced*4)"])
        cmd += (["-c:a", "copy"] if a is not None and a.get("codec_name") == "aac" else
                ["-c:a", "aac", "-b:a", "192k", "-ac", "2"])
        pl = os.path.join(self.dir, "index.m3u8")
        cmd += ["-f", "hls", "-hls_time", "6", "-hls_playlist_type", "event",
                "-hls_segment_filename", os.path.join(self.dir, "seg%05d.ts"), pl]
        log.info("Cast: preparing %s for the TV (%s video)", os.path.basename(self.path),
                 "copying" if copy_v else "converting")
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                     **({"creationflags": 0x08000000} if os.name == "nt" else {}))

        def watch():
            t0 = time.time()
            while self.proc.poll() is None and time.time() - t0 < 120:
                try:
                    if open(pl).read().count("#EXTINF") >= 2:
                        ready(files.share_folder(self.dir, "index.m3u8"))
                        return
                except OSError:
                    pass
                time.sleep(0.5)
            if os.path.exists(pl) and "#EXTINF" in open(pl).read():
                ready(files.share_folder(self.dir, "index.m3u8"))
            else:
                failed((self.proc.stderr.read() or b"").decode(errors="replace")[-300:])
        threading.Thread(target=watch, daemon=True).start()

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()


def discover(timeout=5):
    """All TVs and cast devices on the home network."""
    found = []
    threads = []

    def airplay_():
        try:
            from . import airplay
            aps = airplay.discover(timeout + 1)
            found.extend(aps)
            for a in aps:
                if (a.model or "").startswith("AppleTV"):
                    found.append(AppleTVApp(a.name, a.host))
        except Exception as e:
            log.info("Cast: AirPlay discovery failed: %s", e)

    def dlna():
        found.extend(_discover_dlna(timeout))

    def cc():
        if not chromecast_available():
            return
        try:
            import pychromecast
            casts, browser = pychromecast.get_chromecasts(timeout=timeout)
            browser.stop_discovery()
            found.extend(Chromecast(c) for c in casts)
        except Exception as e:
            log.info("Cast: Chromecast discovery failed: %s", e)
    for f in (dlna, cc, airplay_):
        t = threading.Thread(target=f, daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join(timeout + 5)
    seen, out = set(), []
    for d in found:
        key = (d.name, isinstance(d, AppleTVApp))   # an Apple TV is listed for AirPlay and for VLC
        if key not in seen:
            seen.add(key)
            out.append(d)
    return sorted(out, key=lambda d: d.name.lower())
