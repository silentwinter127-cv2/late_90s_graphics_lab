# -*- coding: utf-8 -*-
"""Headless test for the media styliser (media_pipeline.py).

Builds a small source clip + a still, pushes them through several era
pipelines and checks the *mechanisms* survived the round trip:
  * output raster (AUTO_ASPECT vs HARDWARE)
  * per-channel framebuffer levels (32 / 2 for print)
  * every frame of the clip actually differs (movie decoding works)
  * strength 0 == raw passthrough
  * video output exists and has frames (ffprobe when available)

Run:  blender -b --factory-startup -P tools/verify_media.py
Set SDS_MEDIA_OUT to choose where the renders and the check video go.
"""
import os
import shutil
import subprocess
import sys
import tempfile

import bpy
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE = os.path.basename(ROOT)
sys.path.insert(0, os.path.dirname(ROOT))
import importlib

bpy.ops.preferences.addon_enable(module=PACKAGE)
media = importlib.import_module(PACKAGE + ".media_pipeline")
rf = importlib.import_module(PACKAGE + ".render_filters")

VER = bpy.app.version_string
BASE = os.environ.get("SDS_MEDIA_OUT") or os.path.join(tempfile.gettempdir(), "sds_media_check")
SRC = os.path.join(BASE, "src")
OUT = os.path.join(BASE, "out_" + VER)
for folder in (SRC, OUT):
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder, exist_ok=True)

FAILURES = []


def check(name, ok, detail=""):
    print("[MEDIA] %-42s %s %s" % (name, "PASS" if ok else "FAIL", detail))
    if not ok:
        FAILURES.append(name)


def luma(path):
    img = bpy.data.images.load(path, check_existing=False)
    w, h = img.size
    arr = np.array(img.pixels[:], dtype=np.float32).reshape(h, w, 4)[:, :, :3]
    bpy.data.images.remove(img)
    return arr


def levels(arr, channel=0):
    values = np.unique(np.round(arr[:, :, channel] * 255.0).astype(np.int32))
    return int(values.size)


# --------------------------------------------------------------- source media
def _write_png(path, rgb):
    """Write an (h, w, 3) uint8 array as an 8-bit RGB PNG (no PIL in Blender)."""
    import struct
    import zlib

    h, w = rgb.shape[0], rgb.shape[1]
    raw = b"".join(b"\x00" + rgb[y].tobytes() for y in range(h))

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    header = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    blob = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))
    with open(path, "wb") as handle:
        handle.write(blob)


def _synthetic_frame(width, height, t):
    """A busy test frame: two gradients, a moving block, soft shading."""
    xs = np.linspace(0.0, 1.0, width, dtype=np.float32)
    ys = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
    r = 0.15 + 0.65 * xs[None, :] * (1.0 - 0.35 * ys)
    g = 0.10 + 0.70 * ys * (0.55 + 0.45 * xs[None, :])
    b = 0.35 + 0.55 * (1.0 - xs[None, :]) * (0.4 + 0.6 * t)
    rgb = np.dstack([r * np.ones((height, 1)), g * np.ones((1, width)), b * np.ones((height, 1))])
    cx = int(width * (0.15 + 0.6 * t))
    cy = int(height * 0.5)
    half = max(6, height // 7)
    rgb[cy - half:cy + half, cx - half:cx + half] = (0.95, 0.9 - 0.5 * t, 0.25 + 0.5 * t)
    glow = np.exp(-(((np.arange(width) - cx)[None, :] ** 2) / (2.0 * (width * 0.18) ** 2)))
    rgb[:, :, 0] = np.clip(rgb[:, :, 0] + 0.25 * glow, 0.0, 1.0)
    return np.clip(rgb * 255.0, 0, 255).astype(np.uint8)


def build_source():
    frames_dir = os.path.join(SRC, "frames")
    os.makedirs(frames_dir, exist_ok=True)
    for frame in range(1, 13):
        rgb = _synthetic_frame(320, 180, (frame - 1) / 11.0)
        _write_png(os.path.join(frames_dir, "f_%04d.png" % frame), rgb)

    cli = media.ffmpeg_binary()
    clip = os.path.join(SRC, "source_clip.mp4")
    if cli:
        subprocess.run(
            [cli, "-y", "-loglevel", "error", "-framerate", "12",
             "-i", os.path.join(frames_dir, "f_%04d.png"),
             "-c:v", "libx264", "-pix_fmt", "yuv420p", clip],
            check=False,
        )
    still = os.path.join(SRC, "source_still.png")
    shutil.copyfile(os.path.join(frames_dir, "f_0001.png"), still)
    print("[MEDIA] ffmpeg cli:", cli or "(none)")
    print("[MEDIA] clip:", clip, os.path.exists(clip), "still:", os.path.exists(still))
    return clip, still


clip, still = build_source()


def run(props_setup):
    props = bpy.context.scene.sds_props
    props.media_input = ""
    props.media_output = OUT
    props.media_filter = "PS1_15BIT"
    props.media_strength = 100.0
    props.media_resolution_mode = "AUTO_ASPECT"
    props.media_output_mode = "STILL"
    props.media_max_frames = 0
    props_setup(props)
    return media.stylize(bpy.context, props)


# ------------------------------------------------------------------ stills
result = run(lambda p: setattr(p, "media_input", still))
check("still: reports ok", result["ok"], result.get("message", ""))
check("still: output exists", bool(result["outputs"]) and os.path.exists(result["outputs"][0]))
frame = luma(result["outputs"][0])
check("still: ps1 raster = 426x240", frame.shape[1] == 426 and frame.shape[0] == 240, str(frame.shape[:2]))
ps1_pixels = frame.copy()
_saved_ps1 = dict(rf.FILTER_PIPELINES["PS1_15BIT"])
rf.FILTER_PIPELINES["PS1_15BIT"]["video"] = "NONE"
try:
    result = run(lambda p: setattr(p, "media_input", still))
    digital = luma(result["outputs"][0])
finally:
    rf.FILTER_PIPELINES["PS1_15BIT"].clear()
    rf.FILTER_PIPELINES["PS1_15BIT"].update(_saved_ps1)
check("still: ps1 digital <= 32 levels", levels(digital) <= 32, "levels=%d" % levels(digital))

result = run(lambda p: (setattr(p, "media_input", still), setattr(p, "media_resolution_mode", "HARDWARE")))
frame_hw = luma(result["outputs"][0])
check("still: hardware raster = 320x240", frame_hw.shape[1] == 320 and frame_hw.shape[0] == 240, str(frame_hw.shape[:2]))

result = run(lambda p: (setattr(p, "media_input", still), setattr(p, "media_filter", "POV_MONO")))
mono = luma(result["outputs"][0])
spread = float(np.abs(mono[:, :, 0] - mono[:, :, 1]).max())
check("still: POV_MONO is 1-bit mono", levels(mono) <= 2 and spread < 1e-4, "levels=%d rgbΔ=%.5f" % (levels(mono), spread))

result = run(lambda p: (setattr(p, "media_input", still), setattr(p, "media_filter", "BRYCE_FILM")))
bryce = luma(result["outputs"][0])
ps1_mean = ps1_pixels.reshape(-1, 3).mean(axis=0)
bryce_mean = bryce.reshape(-1, 3).mean(axis=0)
check("still: BRYCE differs from PS1", float(np.abs(ps1_mean - bryce_mean).max()) > 0.01,
      "ps1=%s bryce=%s" % (np.round(ps1_mean, 3).tolist(), np.round(bryce_mean, 3).tolist()))

result = run(lambda p: (setattr(p, "media_input", still), setattr(p, "media_filter", "NONE")))
raw = luma(result["outputs"][0])
result = run(lambda p: (setattr(p, "media_input", still), setattr(p, "media_strength", 0.0)))
zero = luma(result["outputs"][0])
raw_mean = raw.reshape(-1, 3).mean(axis=0)
zero_mean = zero.reshape(-1, 3).mean(axis=0)
check("still: strength 0 == raw passthrough",
      float(np.abs(raw_mean - zero_mean).max()) < 0.02 and levels(zero) > 100,
      "meanΔ=%.4f zero_levels=%d" % (float(np.abs(raw_mean - zero_mean).max()), levels(zero)))

# ------------------------------------------------------------------ sequence
result = run(lambda p: (setattr(p, "media_input", clip), setattr(p, "media_output_mode", "SEQUENCE")))
frames = sorted(result["outputs"])
check("sequence: 12 frames", len(frames) == 12, "got %d" % len(frames))
if len(frames) >= 3:
    a, b, c = luma(frames[0]), luma(frames[5]), luma(frames[11])
    motion = float(np.abs(a - c).mean())
    check("sequence: movie decodes (frames differ)", motion > 0.02, "Δfirst/last=%.4f" % motion)
    check("sequence: frame raster 426x240", a.shape[1] == 426 and a.shape[0] == 240, str(a.shape[:2]))

# -------------------------------------------------------------------- video
result = run(lambda p: (setattr(p, "media_input", clip), setattr(p, "media_output_mode", "VIDEO")))
video_ok = bool(result["outputs"]) and os.path.exists(result["outputs"][0])
check("video: mp4 written", video_ok, str(result["outputs"][:1]))
if video_ok:
    size = os.path.getsize(result["outputs"][0])
    probe = shutil.which("ffprobe") or os.path.join(os.path.dirname(media.ffmpeg_binary()), "ffprobe.exe")
    frame_count = -1
    if os.path.isfile(probe):
        out = subprocess.run(
            [probe, "-v", "error", "-count_frames", "-select_streams", "v:0",
             "-show_entries", "stream=nb_read_frames", "-of", "default=nw=1:nk=1", result["outputs"][0]],
            capture_output=True, text=True,
        )
        try:
            frame_count = int(out.stdout.strip().splitlines()[-1])
        except Exception:
            frame_count = -1
    check("video: size > 0", size > 1000, "%d bytes" % size)
    check("video: 12 frames", frame_count in (12, -1), "ffprobe=%s" % frame_count)

# ------------------------------------------------------- max frames limiting
result = run(lambda p: (setattr(p, "media_input", clip), setattr(p, "media_output_mode", "SEQUENCE"),
                        setattr(p, "media_max_frames", 3)))
check("max_frames: limits to 3", len(result["outputs"]) == 3, "got %d" % len(result["outputs"]))

print("[MEDIA] FAILURES=", FAILURES)
print("[MEDIA] %s" % ("ALL PASS" if not FAILURES else "FAILED"))
