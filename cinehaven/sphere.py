"""360° video: recognise it and let the viewer look around inside it.

Handles both
  • stitched 360° videos (one wide "equirectangular" picture holding the whole sphere), and
  • raw 360° camera recordings, e.g. Insta360 .insv (two fisheye lenses; 5.7K clips keep each lens
    in its own file: VID_…_00_….insv + VID_…_10_….insv, which are joined live while playing).

The picture is turned into a normal camera view by a small shader on the graphics chip (the same
one Orbit 360 uses). libmpv's renderer can't change shader settings live, so every turn writes a
tiny new copy of the shader with the numbers filled in and swaps it in (well under a millisecond).
"""
import itertools
import json
import os
import re
import subprocess

from gi.repository import GLib

from . import DATA_DIR

SHADER_SRC = os.path.join(os.path.dirname(__file__), "shaders", "view360.glsl")
SHADER_DIR = os.path.join(DATA_DIR, "sphere")
_NAME = re.compile(r"(360\s*°|\b360(deg|vr)?\b|[ _\-(]360[ _\-)])", re.I)
_cache = {}

NORMAL, PLANET, PANORAMA = 0, 1, 2
DUAL_FISHEYE, EQUIRECT = 0, 1
DEFAULT_FOV = {NORMAL: 100.0, PLANET: 290.0, PANORAMA: 360.0}
FOV_RANGE = {NORMAL: (30.0, 150.0), PLANET: (120.0, 330.0), PANORAMA: (360.0, 360.0)}


def _probe_spherical(path):
    """True if the file carries Google spatial-media / sv3d 360° metadata."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                              "stream_side_data=side_data_type,projection", "-of", "json", path],
                             capture_output=True, text=True, timeout=4).stdout
        st = (json.loads(out).get("streams") or [{}])[0]
    except Exception:
        return False
    for sd in st.get("side_data_list") or []:
        if "spherical" in (sd.get("side_data_type") or "").lower() and \
                (sd.get("projection") or "equirectangular") == "equirectangular":
            return True
    return False


def is_camera_file(path):
    return bool(path) and path.lower().endswith(".insv")


def partner(path):
    """The front-lens file of a two-file (5.7K) Insta360 recording, or None."""
    if not is_camera_file(path) or "_00_" not in os.path.basename(path):
        return None
    p = os.path.join(os.path.dirname(path), os.path.basename(path).replace("_00_", "_10_", 1))
    return p if os.path.exists(p) else None


def is_360(path):
    """Is this local file a 360° video (stitched or straight from a 360° camera)?"""
    if not path or "://" in path:
        return False
    if is_camera_file(path):
        return True
    if path in _cache:
        return _cache[path]
    ok = bool(_NAME.search(os.path.basename(path))) or \
        bool(_NAME.search(os.path.basename(os.path.dirname(path)))) or _probe_spherical(path)
    _cache[path] = ok
    return ok


def prepare(m, path, default_hwdec):
    """Set up mpv *before* a file is loaded: join the two lens files of a 5.7K camera clip."""
    other = partner(path)
    try:
        if other:
            m["external-files"] = [other]
            m["lavfi-complex"] = "[vid1][vid2]hstack[vo]"
            # decode on the graphics chip and copy back for joining (tested: ~90% vs ~650% CPU)
            m.hwdec = "no" if default_hwdec == "no" else "vaapi-copy,auto-copy-safe"
            m["aid"] = "2"                          # sound from the front lens file
        else:
            if m["lavfi-complex"]:
                m["lavfi-complex"] = ""
            m["external-files"] = []
            m.hwdec = default_hwdec
            m["aid"] = "auto"
    except Exception:
        pass


class Sphere:
    """The look-around view for the video that is playing."""
    LENS_FOV = 194.0          # Insta360 ONE X2-class lenses; cleanest seam (tested on the user's clips)
    BLEND = 0.09

    def __init__(self, mpv):
        self.m = mpv
        self.active = False
        self.input = EQUIRECT
        self.output = NORMAL
        self.yaw = self.pitch = self.roll = 0.0
        self.fov = DEFAULT_FOV[NORMAL]
        with open(SHADER_SRC) as f:
            self._tpl = f.read()
        self._n = itertools.count()
        self._files = []
        self._pending = None
        os.makedirs(SHADER_DIR, exist_ok=True)
        for f in os.listdir(SHADER_DIR):
            try:
                os.remove(os.path.join(SHADER_DIR, f))
            except OSError:
                pass

    @property
    def flat(self):
        """True while showing the whole panorama instead of a camera view."""
        return self.output == PANORAMA

    # ── on / off ───────────────────────────────────────────────────────────
    def start(self, path=None):
        self.input = DUAL_FISHEYE if is_camera_file(path) else EQUIRECT
        self.output = NORMAL
        self.yaw = self.pitch = self.roll = 0.0
        self.fov = DEFAULT_FOV[NORMAL]
        self.active = True
        try:
            self.m["panscan"] = 1.0                   # fill the screen, no black bars
        except Exception:
            pass
        return self._apply()

    def stop(self):
        if not self.active:
            return
        self.active = False
        self._set_ours(None)
        try:
            self.m["panscan"] = 0.0
        except Exception:
            pass

    # ── looking around ─────────────────────────────────────────────────────
    def set_mode(self, output):
        if not self.active:
            return
        self.output = output
        self.fov = DEFAULT_FOV[output]
        self.pitch = -90.0 if output == PLANET else 0.0
        self.refresh()

    def toggle_flat(self):
        """Switch between the look-around view and the whole panorama."""
        self.set_mode(NORMAL if self.output == PANORAMA else PANORAMA)

    def toggle_planet(self):
        self.set_mode(NORMAL if self.output == PLANET else PLANET)

    def turn(self, dyaw=0.0, dpitch=0.0):
        if not self.active:
            return
        if self.output == PANORAMA:
            dpitch = 0.0
        self.yaw = (self.yaw + dyaw + 180.0) % 360.0 - 180.0
        self.pitch = max(-90.0, min(90.0, self.pitch + dpitch))
        self.refresh()

    def zoom(self, factor):
        if not self.active:
            return
        lo, hi = FOV_RANGE[self.output]
        self.fov = max(lo, min(hi, self.fov * factor))
        self.refresh()

    def reset(self):
        if not self.active:
            return
        self.output = NORMAL
        self.yaw = self.pitch = self.roll = 0.0
        self.fov = DEFAULT_FOV[NORMAL]
        self.refresh()

    def degrees_per_pixel(self, width_px):
        return min(self.fov, 180.0) / max(1, width_px)

    # ── drawing ────────────────────────────────────────────────────────────
    def refresh(self):
        if self.active and not self._pending:
            self._pending = GLib.timeout_add(16, self._flush)

    def _flush(self):
        self._pending = None
        self._apply()
        return False

    def _text(self):
        s = (f"#define INPUT {self.input}\n#define OUTPUT {self.output}\n"
             f"const float YAW = {self.yaw:.3f};\nconst float PITCH = {self.pitch:.3f};\n"
             f"const float ROLL = {self.roll:.3f};\nconst float HFOV = {self.fov:.3f};\n"
             f"const float ASPECT = 2.0;\nconst float LENS_FOV = {self.LENS_FOV:.2f};\n"
             f"const float BLEND = {self.BLEND:.3f};\n")
        return self._tpl.replace("/*SETTINGS*/", s, 1)

    def _set_ours(self, path):
        """Put our shader in mpv's list, keeping any others (e.g. Enhance's upscaler)."""
        try:
            others = [s for s in (self.m.glsl_shaders or []) if not s.startswith(SHADER_DIR)]
            self.m.glsl_shaders = others + ([path] if path else [])
            return True
        except Exception:
            return False

    def _apply(self):
        if not self.active:
            return False
        path = os.path.join(SHADER_DIR, f"v{next(self._n)}.glsl")
        with open(path, "w") as f:
            f.write(self._text())
        ok = self._set_ours(path)
        self._files.append(path)
        while len(self._files) > 4:
            try:
                os.remove(self._files.pop(0))
            except OSError:
                pass
        return ok
