"""360° video: recognise it and let the viewer look around inside it.

A 360° video is stored as one wide "equirectangular" picture (twice as wide as tall) that holds
the whole sphere. Played as is it looks like a stretched panorama, so while one plays we put
FFmpeg's v360 filter in mpv's filter chain to show a normal camera view, and turn that view
with runtime filter commands (no restart, no stutter) as the user drags or presses keys.
"""
import json
import math
import os
import re
import subprocess

LABEL = "sphere"
_NAME = re.compile(r"(360\s*°|\b360(deg|vr)?\b|[ _\-(]360[ _\-)])", re.I)
_cache = {}


def _probe_spherical(path):
    """True if the file carries Google spatial-media / sv3d 360° metadata."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                              "stream_side_data=side_data_type,projection:stream=width,height",
                              "-of", "json", path], capture_output=True, text=True, timeout=4).stdout
        st = (json.loads(out).get("streams") or [{}])[0]
    except Exception:
        return False
    for sd in st.get("side_data_list") or []:
        if "spherical" in (sd.get("side_data_type") or "").lower() and \
                (sd.get("projection") or "equirectangular") == "equirectangular":
            return True
    return False


def is_360(path):
    """Is this local file a 360° (equirectangular) video?"""
    if not path or "://" in path:
        return False
    if path in _cache:
        return _cache[path]
    name = os.path.basename(path)
    ok = bool(_NAME.search(name)) or bool(_NAME.search(os.path.basename(os.path.dirname(path)))) \
        or _probe_spherical(path)
    _cache[path] = ok
    return ok


class Sphere:
    """The look-around view for the video that is playing."""
    MIN_FOV, MAX_FOV = 40.0, 140.0

    def __init__(self, mpv):
        self.m = mpv
        self.active = False
        self.flat = False                 # user chose to see the whole panorama instead
        self.yaw = self.pitch = 0.0
        self.fov = 100.0
        self._saved_hwdec = None

    # ── filter chain ───────────────────────────────────────────────────────
    def _vfov(self):
        return math.degrees(2 * math.atan(math.tan(math.radians(self.fov) / 2) * 9 / 16))

    def _spec(self):
        return (f"@{LABEL}:lavfi=[v360=input=e:output=flat:yaw={self.yaw:.2f}:pitch={self.pitch:.2f}"
                f":h_fov={self.fov:.2f}:v_fov={self._vfov():.2f}:w=1920:h=1080:interp=linear]")

    def _present(self):
        try:
            return any((f or {}).get("label") == LABEL for f in (self.m.vf or []))
        except Exception:
            return False

    def _remove(self):
        if not self._present():
            return
        try:
            self.m.command("vf", "remove", f"@{LABEL}")
        except Exception:
            pass

    def start(self):
        """A 360° video just started: show a normal camera view looking straight ahead."""
        self.yaw = self.pitch = 0.0
        self.fov = 100.0
        self.flat = False
        if not self.active:
            try:          # filters need the picture in normal memory: decode on GPU, copy back
                hw = self.m.hwdec
                self._saved_hwdec = ",".join(hw) if isinstance(hw, (list, tuple)) else str(hw)
                if self._saved_hwdec not in ("no", "auto-copy-safe", "auto-copy"):
                    self.m.hwdec = "auto-copy-safe"
            except Exception:
                self._saved_hwdec = None
        self.active = True
        self._remove()
        try:
            self.m.command("vf", "add", self._spec())
        except Exception:
            self.active = False
            return False
        return True

    def stop(self):
        if not self.active:
            return
        self.active = False
        self._remove()
        if self._saved_hwdec:
            try:
                self.m.hwdec = self._saved_hwdec
            except Exception:
                pass
        self._saved_hwdec = None

    def toggle_flat(self):
        """Switch between the look-around view and the whole flat panorama."""
        if not self.active:
            return
        self.flat = not self.flat
        if self.flat:
            self._remove()
        else:
            self.m.command("vf", "add", self._spec())

    # ── looking around ─────────────────────────────────────────────────────
    def _send(self, *names):
        vals = {"yaw": self.yaw, "pitch": self.pitch, "h_fov": self.fov, "v_fov": self._vfov()}
        for n in names:
            try:
                self.m.command("vf-command", LABEL, n, f"{vals[n]:.2f}")
            except Exception:
                # older FFmpeg/mpv without runtime commands: rebuild the filter instead
                self._remove()
                self.m.command("vf", "add", self._spec())
                return

    def turn(self, dyaw=0.0, dpitch=0.0):
        if not self.active or self.flat:
            return
        self.yaw = (self.yaw + dyaw + 180) % 360 - 180
        self.pitch = max(-90.0, min(90.0, self.pitch + dpitch))
        self._send("yaw", "pitch")

    def zoom(self, factor):
        if not self.active or self.flat:
            return
        self.fov = max(self.MIN_FOV, min(self.MAX_FOV, self.fov * factor))
        self._send("h_fov", "v_fov")

    def reset(self):
        if not self.active:
            return
        self.yaw = self.pitch = 0.0
        self.fov = 100.0
        if self.flat:
            self.toggle_flat()
        else:
            self._send("yaw", "pitch", "h_fov", "v_fov")

    def degrees_per_pixel(self, width_px):
        return self.fov / max(1, width_px)
