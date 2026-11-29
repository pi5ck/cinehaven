"""AirPlay 2 "play queue" – how Apple TVs on tvOS 18+ (26, 27…) take a video address.

Newer Apple TVs accept the old POST /play but then never fetch the video (/playback-info answers
500). They want what an iPhone does instead, over the same encrypted connection:

  1. RTSP SETUP (session)      -> the receiver tells us its event port; we connect to it
  2. POST /feedback, RECORD
  3. RTSP SETUP (stream type 130, "remote control")  -> a stream ID
  4. POST /command  insertPlayQueueItem {Content-Location: url}, setProperty, setRate 1
  5. POST /feedback every 2 s; the receiver reports its state (loading/playing/paused/stopped)
     on the event channel, which we answer with "200 OK".
"""
import plistlib
import secrets
import struct
import socket
import threading
import time
import uuid

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from .health import log

REMOTE_CONTROL = 130
CLIENT_TYPE = "A6B27562-B43A-4F2D-B75F-82391E250194"
BPLIST = "application/x-apple-binary-plist"


def _bp(d):
    return plistlib.dumps(d, fmt=plistlib.FMT_BINARY)


class EventChannel(threading.Thread):
    """The receiver connects nothing – we connect to its event port and it sends us requests."""

    def __init__(self, host, port, shared, on_event):
        super().__init__(daemon=True)
        from .airplay import _hkdf
        from .cast import lan_iface_for, _bind_dev
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        _bind_dev(self.sock, lan_iface_for(host)[0])
        self.sock.settimeout(10)
        self.sock.connect((host, port))
        self.sock.settimeout(None)
        # on this channel the receiver is the one asking, so its "write" key is what we read with
        self.keys = [(_hkdf(shared, "Events-Salt", "Events-Read-Encryption-Key"),
                      _hkdf(shared, "Events-Salt", "Events-Write-Encryption-Key")),
                     (_hkdf(shared, "Events-Salt", "Events-Write-Encryption-Key"),
                      _hkdf(shared, "Events-Salt", "Events-Read-Encryption-Key"))]
        self.out = self.inp = None
        self.out_n = self.in_n = 0
        self.raw = self.plain = b""
        self.on_event = on_event
        self.closed = False

    def _decrypt(self, aad, body):
        nonce = b"\0\0\0\0" + self.in_n.to_bytes(8, "little")
        if self.inp is None:                      # work out which way round the keys go
            for out_k, in_k in self.keys:
                try:
                    pt = ChaCha20Poly1305(in_k).decrypt(nonce, body, aad)
                    self.out, self.inp = ChaCha20Poly1305(out_k), ChaCha20Poly1305(in_k)
                    break
                except Exception:
                    continue
            else:
                raise ConnectionError("can't read the Apple TV's event channel")
        else:
            pt = self.inp.decrypt(nonce, body, aad)
        self.in_n += 1
        return pt

    def _send(self, data):
        out = bytearray()
        for i in range(0, len(data), 1024):
            block = data[i:i + 1024]
            aad = len(block).to_bytes(2, "little")
            nonce = b"\0\0\0\0" + self.out_n.to_bytes(8, "little")
            self.out_n += 1
            out += aad + self.out.encrypt(nonce, block, aad)
        self.sock.sendall(bytes(out))

    def run(self):
        try:
            while not self.closed:
                chunk = self.sock.recv(65536)
                if not chunk:
                    break
                self.raw += chunk
                while len(self.raw) >= 2:
                    n = int.from_bytes(self.raw[:2], "little")
                    if len(self.raw) < 2 + n + 16:
                        break
                    aad, body = self.raw[:2], self.raw[2:2 + n + 16]
                    self.raw = self.raw[2 + n + 16:]
                    self.plain += self._decrypt(aad, body)
                self._handle()
        except Exception as e:
            if not self.closed:
                log.info("AirPlay events: %s", e)

    def _handle(self):
        while b"\r\n\r\n" in self.plain:
            head, rest = self.plain.split(b"\r\n\r\n", 1)
            lines = head.decode("latin-1").split("\r\n")
            hdrs = {k.strip().lower(): v.strip() for k, v in (ln.split(":", 1) for ln in lines[1:] if ":" in ln)}
            n = int(hdrs.get("content-length", 0))
            if len(rest) < n:
                return
            body, self.plain = rest[:n], rest[n:]
            proto = lines[0].split()[-1] if lines[0].split() else "RTSP/1.0"
            reply = f"{proto} 200 OK\r\nContent-Length: 0\r\nAudio-Latency: 0\r\n"
            if "cseq" in hdrs:
                reply += f"CSeq: {hdrs['cseq']}\r\n"
            reply += "Server: AirTunes/366.0\r\n\r\n"
            self._send(reply.encode())
            try:
                outer = plistlib.loads(body) if body else {}
                data = (outer.get("params") or {}).get("data")
                if isinstance(data, bytes):
                    self.on_event(plistlib.loads(data))
            except Exception:
                pass

    def close(self):
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass


class QueueSession:
    """One video playing on the receiver through the play queue."""

    def __init__(self, conn):
        self.conn = conn
        self.session_id = str(uuid.uuid4()).upper()
        self.uri = f"rtsp://{conn.local_ip}/{secrets.randbelow(2**31)}"
        dacp = secrets.token_hex(8).upper()
        self.rtsp_headers = {"DACP-ID": dacp, "Active-Remote": str(secrets.randbelow(2**31)),
                             "Client-Instance": dacp}
        self.state = {"state": "loading"}
        self.waiters = {}
        self.msg_id = 0
        self.events = None
        self.stream_id = None
        self._stop = threading.Event()
        from .cast import lan_iface_for, _bind_dev
        self.timing = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        _bind_dev(self.timing, lan_iface_for(conn.host)[0])     # reply over the home Wi-Fi, not a VPN
        self.timing.bind(("0.0.0.0", 0))
        threading.Thread(target=self._ntp, daemon=True).start()

    def _rtsp(self, method, path, body=b"", ctype=BPLIST):
        st, h, data = self.conn.request(method, path, body, ctype if body else None, self.rtsp_headers,
                                        proto="RTSP/1.0")
        if st not in (200, 204):
            raise RuntimeError(f"Apple TV answered {method} {path} with {st}")
        return h, data

    def _event(self, ev):
        if ev.get("kind") == "response" and isinstance(ev.get("messageID"), int):
            w = self.waiters.pop(ev["messageID"], None)
            if w:
                w[1].update(ev.get("info") or ev)
                w[0].set()
        elif ev.get("type") == "playbackState" and isinstance(ev.get("name"), str):
            self.state = {"state": ev["name"], "reason": ev.get("reason")}
            log.info("AirPlay: Apple TV is %s", ev["name"])

    def command(self, data):
        body = _bp({"params": {"data": _bp(data)}})
        st, _h, _d = self.conn.request("POST", "/command", body, BPLIST,
                                       {"X-Apple-ProtocolVersion": "1", "X-Apple-Session-ID": self.session_id,
                                        "X-Apple-StreamID": str(self.stream_id)})
        if st not in (200, 204):
            raise RuntimeError(f"Apple TV refused {data.get('type')} (HTTP {st})")

    def start(self, url, position=0):
        h, data = self._rtsp("SETUP", self.uri, _bp({
            "sessionUUID": str(uuid.uuid4()).upper(), "timingProtocol": "NTP",
            "timingPort": self.timing.getsockname()[1], "isMultiSelectAirPlay": True,
            "groupContainsGroupLeader": False, "senderSupportsRelay": False,
            "statsCollectionEnabled": False, "name": "CineHaven", "deviceID": self._device_id(),
            "macAddress": self._device_id(), "sourceVersion": "550.10", "model": "CineHaven",
            "osName": "Linux", "osVersion": "1.0", "osBuildVersion": "1"}))
        resp = plistlib.loads(data) if data else {}
        port = resp.get("eventPort")
        if not port:
            raise RuntimeError("Apple TV gave no event port")
        self.events = EventChannel(self.conn.host, port, self.conn.shared, self._event)
        self.events.start()
        self._rtsp("POST", "/feedback")
        self._rtsp("RECORD", self.uri)
        h, data = self._rtsp("SETUP", self.uri, _bp({"streams": [{
            "type": REMOTE_CONTROL, "controlType": 1, "channelID": str(uuid.uuid4()).upper(),
            "clientUUID": str(uuid.uuid4()).upper(), "clientTypeUUID": CLIENT_TYPE}]}))
        streams = (plistlib.loads(data) if data else {}).get("streams") or [{}]
        self.stream_id = streams[0].get("streamID")
        if self.stream_id is None:
            raise RuntimeError("Apple TV gave no remote-control stream")
        item = {"uuid": str(uuid.uuid4()).upper(), "mediaType": "file", "Content-Location": url}
        if position:
            item["Start-Position"] = {"value": int(round(position * 1000)), "timescale": 1000, "flags": 1,
                                      "epoch": 0}
        self.command({"type": "insertPlayQueueItem", "item": item})
        self.command({"type": "setProperty", "property": "actionAtItemEnd", "value": 1})
        self.command({"type": "setRate", "rate": 1.0})
        threading.Thread(target=self._feedback, daemon=True).start()

    def _ntp(self):
        """Answer the receiver's clock questions (AirPlay's NTP-style timing packets)."""
        while not self._stop.is_set():
            try:
                data, addr = self.timing.recvfrom(128)
            except OSError:
                return
            if len(data) < 32:
                continue
            f = struct.unpack(">BBHIIIIIII", data[:32])
            t = time.time() + 2208988800
            sec, frac = int(t), int((t % 1) * 2**32)
            try:
                self.timing.sendto(struct.pack(">BBHIIIIIII", f[0], 0xD3, 7, 0, f[8], f[9], sec, frac, sec, frac),
                                   addr)
            except OSError:
                pass

    def _device_id(self):
        n = uuid.getnode()
        return ":".join(f"{(n >> s) & 0xff:02X}" for s in range(40, -1, -8))

    def _feedback(self):
        while not self._stop.wait(2):
            try:
                self._rtsp("POST", "/feedback")
            except Exception as e:
                log.info("AirPlay feedback: %s", e)
                break

    def info(self, timeout=5):
        """-> the receiver's playbackInfo (position, duration, rate…) or {}."""
        self.msg_id += 1
        ev, out = threading.Event(), {}
        self.waiters[self.msg_id] = (ev, out)
        try:
            self.command({"type": "playbackInfo", "kind": "request", "messageID": self.msg_id})
        except Exception:
            return {}
        ev.wait(timeout)
        return out

    def rate(self, r):
        self.command({"type": "setRate", "rate": float(r)})

    def stop(self):
        self._stop.set()
        try:
            self.rate(0)
        except Exception:
            pass
        try:
            self._rtsp("TEARDOWN", self.uri)
        except Exception:
            pass
        if self.events:
            self.events.close()
        self.timing.close()
