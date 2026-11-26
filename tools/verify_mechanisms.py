"""Verify that every render filter runs on real era graphics mechanisms.

Run headless:  blender -b -P tools/verify_mechanisms.py
Exit-freeness: prints "[MECH] ALL PASS" or the list of failed mechanisms.

This is not a "does it look nice" test. It audits the mechanism chain:

  * native framebuffer resolution + hardware sample count + box filter
  * true fixed-point framebuffer depth per channel (RGB555 / RGB565 / CLUT)
  * ordered Bayer dithering really present (A/B against dither off)
  * scanline / aperture-grille structure for the CRT-era filters
  * texture sampler state (NEAREST vs trilinear)

Digital stages are measured with the analog video stage disabled, because a
real composite/VGA signal is continuous again after the DAC — measuring the
final analog frame would hide the framebuffer quantisation.
"""
import json
import os
import sys

import tempfile

import bpy

# Make the addon importable when this file is run from a checkout, e.g.:
#   blender -b -P tools/verify_mechanisms.py
# The package name is the checkout folder name (``late_90s_graphics_lab``).
import importlib

_ADAPTER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PKG = os.path.basename(_ADAPTER_DIR)
_PARENT = os.path.dirname(_ADAPTER_DIR)
if _PARENT not in sys.path:
    sys.path.insert(0, _PARENT)

addon = importlib.import_module(_PKG)
render_filters = importlib.import_module(_PKG + ".render_filters")
scene_composer = importlib.import_module(_PKG + ".scene_composer")  # noqa: E402

addon.register()

# Rendered frames are written outside the checkout; override with the
# SDS_MECHANISM_OUT environment variable.
OUT = os.environ.get("SDS_MECHANISM_OUT") or os.path.join(
    tempfile.gettempdir(), "sds_mechanism_blender_{}".format(bpy.app.version_string)
)
os.makedirs(OUT, exist_ok=True)

scene = bpy.context.scene
props = scene.sds_props
props.world_preset = "CLASSIC_BRYCE"
props.render_profile = "RES_640"
props.enable_retro_compositor = True
props.color_quantization_steps = 255
props.ps2_bloom_intensity = 0.0

scene.render.engine = "CYCLES"
scene.cycles.device = "CPU"
scene.render.image_settings.file_format = "PNG"
scene.render.image_settings.color_mode = "RGB"

scene_composer.compose_full_scene(bpy.context, props)

# A probe material so the sampler state is actually observable.
probe_img = bpy.data.images.new("SDS_Probe_Tex", 4, 4)
probe_mat = bpy.data.materials.new("SDS_Mat_Probe")
probe_mat.use_nodes = True
probe_node = probe_mat.node_tree.nodes.new("ShaderNodeTexImage")
probe_node.image = probe_img

results = {}
failures = []


def set_video(filter_id, mode):
    spec = render_filters.FILTER_PIPELINES.get(filter_id)
    if spec is not None:
        spec["video"] = mode


def set_dither(filter_id, mode):
    spec = render_filters.FILTER_PIPELINES.get(filter_id)
    if spec is not None:
        spec["dither"] = mode


def apply(filter_id):
    props.render_filter = filter_id
    props.render_filter_enabled = True
    scene_composer.apply_render_profile(bpy.context, props)


def render(name):
    path = os.path.join(OUT, name + ".png")
    scene.render.filepath = path
    bpy.ops.render.render(write_still=True)
    return path


def analyze(path):
    img = bpy.data.images.load(path, check_existing=False)
    w, h = img.size
    px = list(img.pixels)
    levels = [set(), set(), set()]
    rows = []
    for y in range(h):
        acc = 0.0
        for x in range(w):
            i = (y * w + x) * 4
            for c in range(3):
                levels[c].add(round(px[i + c], 4))
            acc += 0.2126 * px[i] + 0.7152 * px[i + 1] + 0.0722 * px[i + 2]
        rows.append(acc / w)
    bpy.data.images.remove(img)
    return {
        "size": [w, h],
        "levels": [len(s) for s in levels],
        "rows": rows,
    }


def flat_patch_colors(path):
    img = bpy.data.images.load(path, check_existing=False)
    w, h = img.size
    px = list(img.pixels)
    seen = set()
    x0, x1 = int(w * 0.30), int(w * 0.45)
    y0, y1 = int(h * 0.80), int(h * 0.92)
    for y in range(y0, y1):
        for x in range(x0, x1):
            i = (y * w + x) * 4
            seen.add((round(px[i], 4), round(px[i + 1], 4), round(px[i + 2], 4)))
    bpy.data.images.remove(img)
    return len(seen)


def sampler_modes():
    return sorted({n.interpolation for n in probe_mat.node_tree.nodes if n.type == "TEX_IMAGE"})


def row_alternation(rows):
    even = rows[0::2]
    odd = rows[1::2]
    if not even or not odd:
        return 0.0
    return abs(sum(even) / len(even) - sum(odd) / len(odd))


EXPECT = {
    # "sar" is the real pixel aspect ratio: 320x200 mode 13h and the PS2's
    # 512x448 field buffer were displayed as 4:3 with non-square pixels.
    "CRT_1997": {"levels": [256, 256, 256], "fb": (320, 200), "trace": 128, "pixel_filter": 0.01, "sar": 0.8331, "scanlines": True},
    "PS1_15BIT": {"levels": [32, 32, 32], "fb": (320, 240), "trace": 128, "pixel_filter": 0.01, "sar": 1.0, "sampler": "Closest", "dither": True},
    "N64_AA": {"levels": [32, 32, 32], "fb": (320, 240), "trace": 64, "pixel_filter": 1.0, "sar": 1.0, "dither": True},
    "DC_VGA": {"levels": [32, 64, 32], "fb": (640, 480), "trace": 128, "pixel_filter": 0.01, "sar": 1.0, "sampler": "Linear", "dither": True},
    "PS2_GS": {"levels": [32, 32, 32], "fb": (512, 448), "trace": 128, "pixel_filter": 0.01, "sar": 1.1667, "dither": True},
    "VHS_1999": {"levels": [256, 256, 256], "fb": (320, 240), "trace": 128, "pixel_filter": 0.01, "sar": 1.0, "scanlines": True},
    "BRYCE_FILM": {"levels": [256, 256, 256], "trace": 96, "pixel_filter": 1.5, "fb": (640, 480), "sar": 1.0},
    "LSD_ACID": {"levels": [16, 16, 16], "fb": (320, 240), "trace": 128, "pixel_filter": 0.01, "sar": 1.0, "dither": True},
    "POV_MONO": {"levels": [2, 2, 2], "fb": (640, 480), "trace": 64, "pixel_filter": 1.5, "sar": 1.0, "dither": True},
}

try:
    for filter_id, expect in EXPECT.items():
        info = {}
        orig_video = render_filters.FILTER_PIPELINES.get(filter_id, {}).get("video")
        orig_dither = render_filters.FILTER_PIPELINES.get(filter_id, {}).get("dither")

        # ---- digital stages only (framebuffer, before the analog DAC) ----
        set_video(filter_id, "NONE")
        apply(filter_id)
        info["resolution"] = [scene.render.resolution_x, scene.render.resolution_y]
        info["samples"] = int(getattr(scene.cycles, "samples", -1))
        info["pixel_filter"] = round(float(scene.render.filter_size), 3)
        info["sar"] = round(
            float(scene.render.pixel_aspect_x) / max(1e-6, float(scene.render.pixel_aspect_y)), 4
        )
        info["sampler"] = sampler_modes()
        digital_path = render("digital_" + filter_id)
        digital = analyze(digital_path)
        info["rendered_size"] = digital["size"]
        info["digital_levels"] = digital["levels"]
        info["dither_flat_colors"] = flat_patch_colors(digital_path)

        if expect.get("dither"):
            set_dither(filter_id, "NONE")
            apply(filter_id)
            no_dither_path = render("nodither_" + filter_id)
            no_dither = analyze(no_dither_path)
            info["nodither_levels"] = no_dither["levels"]
            info["nodither_flat_colors"] = flat_patch_colors(no_dither_path)
            set_dither(filter_id, orig_dither)

        # ---- full analog output ----
        set_video(filter_id, orig_video)
        apply(filter_id)
        full_path = render("full_" + filter_id)
        full = analyze(full_path)
        info["full_levels"] = full["levels"]
        info["row_alternation"] = round(row_alternation(full["rows"]), 4)

        results[filter_id] = info

        # ---- assertions ----
        if expect.get("fb") and info["resolution"] != list(expect["fb"]):
            failures.append(f"{filter_id}: framebuffer {info['resolution']} != {expect['fb']}")
        if "sar" in expect and abs(info["sar"] - expect["sar"]) > 0.002:
            failures.append(f"{filter_id}: pixel aspect {info['sar']} != {expect['sar']}")
        if "trace" in expect and info["samples"] != expect["trace"]:
            failures.append(f"{filter_id}: trace samples {info['samples']} != {expect['trace']}")
        if "pixel_filter" in expect and abs(info["pixel_filter"] - expect["pixel_filter"]) > 0.002:
            failures.append(
                f"{filter_id}: pixel filter {info['pixel_filter']} != {expect['pixel_filter']}"
            )
        if expect.get("sampler") and info["sampler"] != [expect["sampler"]]:
            failures.append(f"{filter_id}: sampler {info['sampler']} != {expect['sampler']}")
        for c, want in enumerate(expect["levels"]):
            got = digital["levels"][c]
            # The framebuffer grid is what matters: the frame must never show
            # more than ``want`` levels, and it must actually reach close to the
            # grid's full range (a landscape does not necessarily use every
            # code, e.g. the darkest/brightest steps).
            if got > want:
                failures.append(f"{filter_id}: channel {c} framebuffer levels {got} > {want}")
            elif got < want * 0.8:
                failures.append(f"{filter_id}: channel {c} framebuffer levels {got} << {want}")
        if expect.get("dither") and expect["levels"][0] > 2:
            if info["nodither_flat_colors"] < 1:
                failures.append(f"{filter_id}: empty patch")
            elif info["dither_flat_colors"] <= info["nodither_flat_colors"]:
                failures.append(
                    f"{filter_id}: dither did not add structure "
                    f"({info['dither_flat_colors']} vs {info['nodither_flat_colors']})"
                )
        if expect.get("scanlines") and info["row_alternation"] < 0.01:
            failures.append(f"{filter_id}: no scanline alternation ({info['row_alternation']})")
        print("[MECH]", filter_id, json.dumps(info, ensure_ascii=False))
finally:
    set_video("PS1_15BIT", "NTSC")
    bpy.ops.sds.clear_render_filter()

with open(os.path.join(OUT, "mechanisms.json"), "w", encoding="utf-8") as fh:
    json.dump({"results": results, "failures": failures}, fh, indent=2, ensure_ascii=False)

print("[MECH] FAILURES=", failures)
print("[MECH] ALL PASS" if not failures else "[MECH] FAILED")
