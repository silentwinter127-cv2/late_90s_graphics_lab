# SPDX-License-Identifier: GPL-3.0-or-later
"""
06 — ERA RENDER PIPELINE · 一键年代渲染滤镜 (v4.2)

Every filter here reproduces the *graphics mechanism* of its era, not a
painterly "look". A filter is assembled from the same four stages the real
hardware had, and each stage is driven by recorded specifications:

  1. RENDERER STATE  (``apply_render_state``)
     - native framebuffer resolution (320x240 PS1, 320x240 N64, 640x480
       PowerVR2, 512x448 GS, 320x200 VGA, ...)
     - sample count: the 5th/6th generation consoles had **no** antialiasing
       (1 sample per pixel, no reconstruction filter) except the N64, whose
       "AA mode" supersamples and whose VI chip then runs a deflicker filter
     - pixel filter width 1.0 (box reconstruction, i.e. no reconstruction)
     - texture sampler state: nearest / bilinear / trilinear, applied to the
       addon's own ``SDS_Mat_*`` image textures

  2. FRAMEBUFFER STAGE  (``_framebuffer_stage``)
     - true fixed-point colour: RGB555 (PS1, N64 RGBA5551, GS 16-bit output),
       RGB565 (PowerVR2), 4-bit CLUT palettes (PS1 4bpp textures)
     - **ordered dithering** with the 4x4 Bayer/magic-square matrix those
       chips used when rounding to the smaller framebuffer — the dither is
       real spatial noise, not a blur or a colour grade
     - 1-bit ordered halftone for 1997 mono print output

  3. VIDEO STAGE  (``_video_stage``)
     - NTSC composite: chroma bandwidth limited to ~1.3 MHz vs 4.2 MHz luma
       (real Y/C separation loss), 525-line scanlines
     - VGA / RGB: no chroma loss, shadow-mask CRT triad + scanlines
     - VHS: 0.4 MHz chroma, 3 MHz luma, head-switching noise band, tracking
       jitter
     - 35 mm film: grain, halation, gate weave

  4. All of it is stock compositor nodes, so the mechanism is visible live in
     the Rendered viewport and survives F12 / animation renders.

Blender's compositor API differs a lot between 3.6 / 4.x / 5.x (node names,
socket vs. property parameters, menu sockets using display names, and the 5.x
rewrite that removed ``CompositorNodeTexture``/``CompositorNodeMixRGB``), so
every helper below degrades gracefully: a missing node or socket silently
skips that one effect instead of breaking the pipeline.
"""

import random
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import bpy
except ImportError:
    bpy = None


# ===========================================================================
# 1. FILTER CATALOG — enum items shared by the property, the operators and UI
# ===========================================================================
FILTER_ITEMS = (
    ("NONE", "无滤镜 (Clean)", "保持当前渲染结果，不注入任何年代管线"),
    (
        "AUTO_ERA",
        "跟随年代自动选择 (Auto Era)",
        "按场景年代管线装配该硬件的完整渲染机制（推荐一键使用）",
    ),
    (
        "CRT_1997",
        "1997 VGA + 荫罩 CRT",
        "320x200 VGA 帧缓冲 → 荫罩显像管：扫描线、RGB 荧光点阵、球面畸变、荧光余晖",
    ),
    (
        "PS1_15BIT",
        "PS1 15-bit 帧缓冲",
        "320x240 硬件帧缓冲、RGB555、4x4 Bayer 有序抖动、最近邻纹理、单采样无 AA、NTSC 复合视频色度损失",
    ),
    (
        "N64_AA",
        "N64 VI 抗锯齿",
        "320x240 + 2x 覆盖采样抗锯齿、RGBA5551、VI 垂直去闪烁滤波、三线性过滤、NTSC 输出",
    ),
    (
        "DC_VGA",
        "Dreamcast PowerVR2 VGA",
        "640x480 RGB565 帧缓冲、三线性 mip 过滤、VGA 直出（无色度损失、无扫描线）",
    ),
    (
        "PS2_GS",
        "PS2 GS 帧缓冲",
        "512x448 隔行帧缓冲、GS 16-bit 输出抖动、无硬件 AA、eDRAM 帧缓冲反馈辉光、NTSC 输出",
    ),
    (
        "VHS_1999",
        "1999 VHS 录像带",
        "0.4MHz 色度 / 3MHz 亮度带宽、4:1:1 色度抽样、磁头切换噪声带、时基抖动",
    ),
    (
        "BRYCE_FILM",
        "1997 Bryce 35mm 胶片",
        "640x480 离线渲染 → 胶片：银盐颗粒、高光晕染(halation)、片门抖动、胶片暗角",
    ),
    (
        "LSD_ACID",
        "PS1 4-bit CLUT 迷幻",
        "PS1 4bpp CLUT 调色板：4-bit 索引色量化 + Bayer 抖动 + 调色板循环（VRAM 色带）",
    ),
    (
        "POV_MONO",
        "1997 单色网点输出",
        "1-bit 有序网点半调（印刷/黑白打印输出机制），不是简单去色",
    ),
)

FILTER_LABELS: Dict[str, str] = {item[0]: item[1] for item in FILTER_ITEMS}
FILTER_ITEMS_ONLY = tuple(item[0] for item in FILTER_ITEMS)

#: 年代管线 -> 推荐滤镜 (``AUTO_ERA`` 使用)
ERA_DEFAULT_FILTER: Dict[str, str] = {
    "BRYCE_1997": "BRYCE_FILM",
    "PC_1997_REALTIME": "CRT_1997",
    "PS1_1998_LSD": "PS1_15BIT",
    "DC_1999_POWERVR2": "DC_VGA",
    "PS2_2000_EE": "PS2_GS",
}

#: 面板上展示的每个滤镜的机制说明（中文），用于 UI 提示
FILTER_DESCRIPTIONS: Dict[str, str] = {item[0]: item[2] for item in FILTER_ITEMS}


# ===========================================================================
# 2. HARDWARE SPECIFICATIONS — the numbers the pipeline is driven by
# ===========================================================================
#: Per-era machine specification. ``fb`` is the real framebuffer resolution,
#: ``bits`` the colour depth written to that framebuffer, ``dither`` the
#: ordered-dither matrix the chip applied when reducing to it, ``sampler`` the
#: texture filter mode, ``samples`` the hardware sample count per pixel and
#: ``pixel_filter`` the reconstruction filter width (1.0 = box / none).
ERA_PIPELINES: Dict[str, Dict[str, Any]] = {
    "BRYCE_1997": {
        "label": "Bryce 1997 · 640×480 离线渲染 → 35mm 胶片",
        "fb": (640, 480),
        "bits": 8,
        "dither": "NONE",
        "sampler": "TRILINEAR",
        "samples": 48,
        "trace_samples": 96,
        "pixel_filter": 1.5,
        "video": "FILM",
        "sar": 1.0,
        "i18n": "640×480 · 8-bit RGB · 胶片颗粒/光晕 · 96 采样/像素 · 35mm 胶片",
    },
    "PC_1997_REALTIME": {
        "label": "1997 PC · 320×200 VGA → 荫罩 CRT",
        "fb": (320, 200),
        "bits": 8,
        "dither": "NONE",
        "sampler": "BILINEAR",
        "samples": 1,
        "trace_samples": 128,
        "pixel_filter": 0.01,
        "video": "CRT_VGA",
        # Mode 13h pixels were 0.8331 wide: 320x200 is a 4:3 picture.
        "sar": 0.8331,
        "i18n": "320×200 · 8-bit VGA · 双线性 · 1 采样/像素(无 AA) · 阴影罩 CRT",
    },
    "PS1_1998_LSD": {
        "label": "PS1 1998 · 320×240 15-bit 帧缓冲 → NTSC 复合视频",
        "fb": (320, 240),
        "bits": 5,
        "dither": "BAYER4",
        "sampler": "NEAREST",
        "samples": 1,
        "trace_samples": 128,
        "pixel_filter": 0.01,
        "video": "NTSC",
        "sar": 1.0,
        "i18n": "320×240 · RGB555 · Bayer4 抖动 · 最近邻 · 1 采样/像素(无 AA) · NTSC 复合",
    },
    "DC_1999_POWERVR2": {
        "label": "Dreamcast 1999 · 640×480 RGB565 PowerVR2 → VGA",
        "fb": (640, 480),
        # True RGB565: 5 red, 6 green, 5 blue.
        "bits": (5, 6, 5),
        "dither": "BAYER4",
        "sampler": "TRILINEAR",
        "samples": 1,
        "trace_samples": 128,
        "pixel_filter": 0.01,
        "video": "VGA",
        "sar": 1.0,
        "i18n": "640×480 · RGB565 · Bayer4 抖动 · 三线性 mip · 1 采样/像素(无 AA) · VGA 直出",
    },
    "PS2_2000_EE": {
        "label": "PS2 2000 · 512×448 GS 16-bit 输出 → NTSC 复合视频",
        "fb": (512, 448),
        "bits": 5,
        "dither": "BAYER4",
        "sampler": "BILINEAR",
        "samples": 1,
        "trace_samples": 128,
        "pixel_filter": 0.01,
        "video": "NTSC",
        # 512x448 field buffer is displayed at 4:3: non-square (wide) pixels.
        "sar": 1.1667,
        "i18n": "512×448 场缓冲 · GS 16-bit 抖动 · 双线性 · 1 采样/像素(无 AA) · NTSC 复合",
    },
}

#: Filter -> mechanism description + optional overrides of the era spec.
FILTER_PIPELINES: Dict[str, Dict[str, Any]] = {
    "CRT_1997": {
        "era": "PC_1997_REALTIME",
        "video": "CRT_VGA",
        "scanlines": 0.26,
        "aperture": 0.30,
    },
    "PS1_15BIT": {"era": "PS1_1998_LSD", "video": "NTSC", "scanlines": 0.12},
    "N64_AA": {
        "era": "PS1_1998_LSD",
        "fb": (320, 240),
        "bits": 5,
        "dither": "BAYER4",
        "sampler": "BILINEAR",
        # N64 "AA mode" = 2x2 coverage supersampling (4 subpixel samples),
        # then the VI chip's 3-tap vertical deflicker runs on the output.
        "samples": 4,
        "trace_samples": 64,
        "pixel_filter": 1.0,
        "sar": 1.0,
        "video": "NTSC_VI",
        "scanlines": 0.10,
        "i18n": "320×240 · RGBA5551 · Bayer4 抖动 · 双线性(3 点采样) · 4 采样/像素 (2×2) AA · VI 去闪烁 · NTSC",
    },
    "DC_VGA": {"era": "DC_1999_POWERVR2", "pre": "DC", "video": "VGA"},
    "PS2_GS": {"era": "PS2_2000_EE", "video": "NTSC", "bloom": 0.34, "scanlines": 0.10},
    "VHS_1999": {
        "era": "PS1_1998_LSD",
        "fb": (320, 240),
        "bits": 8,
        "dither": "NONE",
        "sampler": "BILINEAR",
        "samples": 1,
        "trace_samples": 128,
        "pixel_filter": 0.01,
        "sar": 1.0,
        "pre": "VHS",
        "video": "VHS",
        "i18n": "320×240 · 8-bit · 0.4MHz 色度 / 3MHz 亮度 · 4:1:1 · 磁头切换 · 时间抖动",
    },
    "BRYCE_FILM": {"era": "BRYCE_1997", "video": "FILM"},
    "LSD_ACID": {
        "era": "PS1_1998_LSD",
        "bits": 4,
        "dither": "BAYER4",
        "samples": 1,
        "trace_samples": 128,
        "video": "NTSC",
        "pixel_filter": 0.01,
        "clut_cycle": 0.035,
        "i18n": "320×240 · 4bpp CLUT 调色板 · Bayer4 抖动 · 调色板循环 · NTSC 复合",
    },
    "POV_MONO": {
        "era": "PC_1997_REALTIME",
        "fb": (640, 480),
        "bits": 1,
        "dither": "BAYER4",
        "sampler": "BILINEAR",
        "samples": 1,
        "trace_samples": 64,
        "pixel_filter": 1.5,
        "sar": 1.0,
        "pre": "PRINT",
        "video": "PRINT",
        "i18n": "640×480 · 1-bit 有序抖动半调 · 印刷网点",
    },
}


# ===========================================================================
# 3. NODE / SOCKET COMPATIBILITY HELPERS (Blender 3.6 -> 5.x)
# ===========================================================================
def new_node(nt: Any, *type_names: str) -> Any:
    """Create the first node type that this Blender version supports."""
    for type_name in type_names:
        try:
            return nt.nodes.new(type_name)
        except Exception:
            continue
    return None


def find_input(node: Any, names: Sequence[str], socket_type: Optional[str] = None) -> Any:
    """Return the first input socket whose name matches ``names``."""
    for name in names:
        try:
            sock = node.inputs.get(name)
        except Exception:
            sock = None
        if sock is not None and (socket_type is None or getattr(sock, "type", None) == socket_type):
            return sock
    return None


def set_input(
    node: Any,
    names: Sequence[str],
    value: Any,
    socket_type: Optional[str] = None,
) -> bool:
    """Set ``node``'s first matching input socket, tolerating API differences."""
    sock = find_input(node, names, socket_type)
    if sock is None:
        return False
    try:
        sock.default_value = value
        return True
    except Exception:
        return False


def set_menu(node: Any, name: str, options: Sequence[str]) -> bool:
    """Set a 5.x "MENU" socket (they accept display names such as ``'Fog Glow'``)."""
    try:
        sock = node.inputs.get(name)
    except Exception:
        sock = None
    if sock is None or getattr(sock, "type", None) != "MENU":
        return False
    for option in options:
        try:
            sock.default_value = option
        except Exception:
            continue
        # MENU sockets never raise on some builds, so confirm the value stuck.
        if str(getattr(sock, "default_value", "")).strip().lower() == option.strip().lower():
            return True
    return False


def set_prop(node: Any, name: str, value: Any) -> bool:
    """Set an RNA property only when it exists (4.x / 3.6 parameter style)."""
    try:
        setattr(node, name, value)
        return True
    except Exception:
        return False


def _link(nt: Any, out_socket: Any, in_socket: Any) -> bool:
    try:
        nt.links.new(out_socket, in_socket)
        return True
    except Exception:
        return False


def _rgba_inputs(node: Any) -> List[Any]:
    return [sock for sock in node.inputs if getattr(sock, "type", None) == "RGBA"]


def _rgba_output(node: Any) -> Any:
    for sock in node.outputs:
        if getattr(sock, "type", None) == "RGBA":
            return sock
    return None


def _first_value_input(node: Any) -> Any:
    for sock in node.inputs:
        if getattr(sock, "type", None) == "VALUE":
            return sock
    return None


# ===========================================================================
# 4. MATH + SPATIAL PATTERN ENGINE
# ===========================================================================
def _mop(nt: Any, operation: str, a: Any = 0.0, b: Any = 0.0, c: Any = 0.0) -> Any:
    """Create a Math node (compositor 4.x or shader-style 5.x) and return its output."""
    node = new_node(nt, "CompositorNodeMath", "ShaderNodeMath")
    if node is None:
        return None
    try:
        node.operation = operation
    except Exception:
        return None
    for index, value in ((0, a), (1, b), (2, c)):
        try:
            sock = node.inputs[index]
        except Exception:
            continue
        if isinstance(value, (int, float)):
            try:
                sock.default_value = float(value)
            except Exception:
                pass
        elif value is not None:
            _link(nt, value, sock)
    try:
        return node.outputs[0]
    except Exception:
        return None


def _gray_rgba(nt: Any, value: Any) -> Any:
    """Pack a scalar socket into an RGBA grey so it can be mixed with images."""
    comb = new_node(nt, "CompositorNodeCombineColor", "CompositorNodeCombRGBA")
    if comb is None or value is None:
        return None
    legacy = getattr(comb, "bl_idname", "") == "CompositorNodeCombRGBA"
    channels = ("R", "G", "B") if legacy else ("Red", "Green", "Blue")
    for name in channels:
        try:
            _link(nt, value, comb.inputs[name])
        except Exception:
            return None
    return comb.outputs[0]


def _split_xyz(nt: Any, vector: Any) -> Tuple[Any, Any]:
    """Split a vector socket into its components (compositor Separate XYZ)."""
    node = new_node(nt, "CompositorNodeSeparateXYZ", "ShaderNodeSeparateXYZ")
    if node is None:
        return None, None
    if not _link(nt, vector, node.inputs[0]):
        return None, None
    try:
        return node.outputs[0], node.outputs[1]
    except Exception:
        return None, None


# --- pattern datablocks: exact-resolution mask images, sampled 1:1 ----------
# A compositor Image node maps its image onto the render 1:1 when the sizes
# match, which is how every pattern below gets pixel-exact alignment on all
# supported Blender versions (the legacy Texture node averages/hides the tiling
# and does not exist in 5.x, and Image Coordinates only exists in 5.x).
_PATTERN_CACHE: Dict[str, Any] = {}

_BAYER4 = (
    (0, 8, 2, 10),
    (12, 4, 14, 6),
    (3, 11, 1, 9),
    (15, 7, 13, 5),
)

_APERTURE_TRIAD = (
    (1.0, 0.68, 0.68),
    (0.68, 1.0, 0.68),
    (0.68, 0.68, 1.0),
)


def _pattern_rgba(kind: str, width: int, height: int) -> List[float]:
    """RGBA floats for one full-resolution pattern image."""
    pixels: List[float] = []
    if kind == "BAYER4":
        rows = [[_BAYER4[y % 4][x % 4] / 16.0 for x in range(width)] for y in range(height)]
        for y in range(height):
            for x in range(width):
                level = rows[y][x]
                pixels.extend((level, level, level, 1.0))
    elif kind == "SCANLINE2":
        for y in range(height):
            level = 1.0 if y % 2 == 0 else 0.45
            pixels.extend((level, level, level, 1.0) * width)
    elif kind == "APERTURE3":
        for _y in range(height):
            for x in range(width):
                red, green, blue = _APERTURE_TRIAD[x % 3]
                pixels.extend((red, green, blue, 1.0))
    else:  # NOISE
        rng = random.Random(1997)
        for _y in range(height):
            for _x in range(width):
                level = rng.random()
                pixels.extend((level, level, level, 1.0))
    return pixels


def _pattern_image(kind: str, width: int, height: int) -> Any:
    """Create (once) a pattern image whose texels line up with render pixels."""
    if bpy is None:
        return None
    name = "SDS_Pat_%s_%dx%d" % (kind, width, height)
    cached = _PATTERN_CACHE.get(name)
    if cached is not None and getattr(cached, "name", None) in bpy.data.images:
        return cached
    try:
        img = bpy.data.images.get(name)
        if img is None:
            img = bpy.data.images.new(name, width=width, height=height, alpha=True)
        # Keep the default sRGB space: the compositor then decodes the texel to
        # the value authored here. (Non-Color would feed the raw sRGB-encoded
        # byte instead, and re-assigning the space wipes a generated buffer.)
        try:
            img.colorspace_settings.name = "sRGB"
        except Exception:
            pass
        pixels = _pattern_rgba(kind, width, height)
        try:
            img.pixels.foreach_set(pixels)
            img.update()
        except Exception:
            img.pixels = pixels
        _PATTERN_CACHE[name] = img
        return img
    except Exception:
        return None


def pattern(nt: Any, img: Any, kind: str, w: int, h: int) -> Any:
    """Return a 0..1 (or RGB for ``APERTURE3``) spatial pattern socket."""
    width = max(1, int(w or 1))
    height = max(1, int(h or 1))
    image = _pattern_image(kind, width, height)
    if image is None:
        return None
    node = new_node(nt, "CompositorNodeImage")
    if node is None:
        return None
    try:
        node.image = image
    except Exception:
        return None
    # Nearest-neighbour: the mask must never bleed between texels.
    set_menu(node, "Interpolation", ("Closest", "Nearest", "Bilinear"))
    set_prop(node, "interpolation", "Closest")
    try:
        return node.outputs["Image"]
    except Exception:
        return None


# ===========================================================================
# 5. INDIVIDUAL EFFECT NODES (each returns the new socket, or ``img`` on skip)
# ===========================================================================
def add_blur(nt: Any, img: Any, size_x: float, size_y: float) -> Any:
    """Gaussian blur; ``size`` is in pixels (5.x: vector socket, 4.x: props)."""
    node = new_node(nt, "CompositorNodeBlur")
    if node is None:
        return img
    sock = find_input(node, ("Size",))
    if sock is not None and getattr(sock, "type", None) == "VECTOR":
        try:
            sock.default_value = (float(size_x), float(size_y))
        except Exception:
            pass
        set_menu(node, "Type", ("Gaussian", "GAUSS"))
    else:
        # 4.2/3.6 store the kernel in integer RNA props that are *not* pixels:
        # a measured sweep (200 px wide target) showed radius_px ~= size**2
        # (size 2 -> 4 px, 4 -> 16 px, 13 -> 169 px capped by the frame).
        # sqrt() maps a pixel radius onto those units so 4.x and 5.x share one
        # number, and the props stay >= 1 so sub-pixel requests still blur.
        legacy_x = _legacy_blur_size(size_x)
        legacy_y = _legacy_blur_size(size_y)
        set_prop(node, "use_relative", False)
        set_prop(node, "size_x", legacy_x)
        set_prop(node, "size_y", legacy_y)
        if sock is not None:
            try:
                sock.default_value = float(max(legacy_x, legacy_y))
            except Exception:
                pass
        set_prop(node, "filter_type", "GAUSS")
    if not _link(nt, img, find_input(node, ("Image",)) or node.inputs[0]):
        return img
    return node.outputs[0]


def _legacy_blur_size(size: float) -> int:
    """Map a pixel radius onto the 4.x Blur kernel units (radius ~= units**2)."""
    value = int(round(max(0.0, float(size)) ** 0.5))
    if value < 1 and size >= 0.25:
        value = 1
    return value


def add_sharpen(nt: Any, img: Any, factor: float = 1.0) -> Any:
    """Unsharp mask built from blur + mix, identical on every Blender version.

    The dedicated ``CompositorNodeFilter`` is avoided on purpose: in 4.x its
    ``'SHARPEN'`` kernel adds a large amount of energy (a 0.35 factor lifted the
    test frame's luma from 0.39 to 0.50 and speckled the dither), while 5.x
    renamed the kernels to ``'Box Sharpen'`` / ``'Diamond Sharpen'``. Building
    ``img + (img - blur) * factor`` keeps both versions visually identical.
    """
    amount = max(0.0, float(factor))
    if amount <= 0.001:
        return img
    blurred = add_blur(nt, img, 1.0, 1.0)
    if blurred is img:
        return img
    high = add_mix(nt, img, blurred, 1.0, "SUBTRACT")
    if high is img:
        return img
    return add_mix(nt, img, high, min(1.0, amount), "ADD")


def add_glare(
    nt: Any,
    img: Any,
    strength: float,
    threshold: float = 0.8,
    size: float = 0.5,
    color_modulation: float = 0.15,
) -> Any:
    """Additive FOG_GLOW bloom halo.

    4.x keeps ``glare_type`` / ``mix`` / ``threshold`` as RNA properties, while
    5.x exposes them as sockets whose ``Type`` socket expects ``'Fog Glow'``.
    """
    node = new_node(nt, "CompositorNodeGlare")
    if node is None:
        return img
    is_new_api = set_menu(node, "Type", ("Fog Glow", "FOG_GLOW"))
    if is_new_api:
        set_menu(node, "Quality", ("High", "HIGH"))
        set_input(node, ("Strength",), max(0.0, float(strength)))
        set_input(node, ("Threshold",), float(threshold))
        set_input(node, ("Smoothness",), 0.15)
        set_input(node, ("Size",), float(size))
        set_input(node, ("Color Modulation",), float(color_modulation))
        set_input(node, ("Saturation",), 1.0)
    else:
        set_prop(node, "glare_type", "FOG_GLOW")
        set_prop(node, "mix", float(strength))
        set_prop(node, "threshold", float(threshold))
        set_prop(node, "size", 8)
        set_prop(node, "color_modulation", float(color_modulation))
        set_prop(node, "quality", "MEDIUM")
    if not _link(nt, img, find_input(node, ("Image",)) or node.inputs[0]):
        return img
    return node.outputs[0]


def add_lens_distortion(nt: Any, img: Any, distortion: float, dispersion: float) -> Any:
    """Barrel/pincushion distortion plus lateral chromatic dispersion."""
    node = new_node(nt, "CompositorNodeLensdist")
    if node is None:
        return img
    set_input(node, ("Distortion",), float(distortion))
    set_input(node, ("Dispersion",), float(dispersion))
    set_prop(node, "use_fit", True)
    if not _link(nt, img, find_input(node, ("Image",)) or node.inputs[0]):
        return img
    return node.outputs[0]


def add_pixelate(nt: Any, img: Any, pixel_size: float) -> Any:
    """Blocky pixelation (4.x: ``pixel_size`` prop, 5.x: ``Size`` int socket)."""
    node = new_node(nt, "CompositorNodePixelate")
    if node is None:
        return img
    amount = int(round(max(1.0, pixel_size)))
    sock = find_input(node, ("Size",), "INT")
    if sock is not None:
        try:
            sock.default_value = amount
        except Exception:
            set_prop(node, "pixel_size", amount)
    else:
        set_prop(node, "pixel_size", amount)
    if not _link(nt, img, find_input(node, ("Color", "Image")) or node.inputs[0]):
        return img
    return node.outputs[0]


def add_mix(nt: Any, img_a: Any, img_b: Any, factor: float, blend: str = "MIX") -> Any:
    """Blend two images with the classic Mix node, whatever it is called today."""
    node = new_node(nt, "CompositorNodeMixRGB", "ShaderNodeMixRGB", "ShaderNodeMix")
    if node is None:
        return img_a
    if getattr(node, "bl_idname", "") == "ShaderNodeMix":
        set_prop(node, "data_type", "RGBA")
    set_prop(node, "blend_type", blend)
    rgba_ins = _rgba_inputs(node)
    if len(rgba_ins) < 2:
        return img_a
    fac_sock = _first_value_input(node)
    if fac_sock is not None:
        try:
            fac_sock.default_value = float(factor)
        except Exception:
            pass
    if not _link(nt, img_a, rgba_ins[0]) or not _link(nt, img_b, rgba_ins[1]):
        return img_a
    out = _rgba_output(node)
    return out if out is not None else img_a


def add_color_gain(nt: Any, img: Any, rgb: Tuple[float, float, float], amount: float) -> Any:
    """Tint the frame by multiplying it with a solid colour (warm / cool stock)."""
    if amount <= 0.001:
        return img
    solid = new_node(nt, "CompositorNodeRGB")
    if solid is None:
        return img
    out = solid.outputs[0]
    try:
        out.default_value = (float(rgb[0]), float(rgb[1]), float(rgb[2]), 1.0)
    except Exception:
        return img
    return add_mix(nt, img, out, min(1.0, float(amount)), "MULTIPLY")


def add_hue_sat(
    nt: Any,
    img: Any,
    saturation: float = 1.0,
    value: float = 1.0,
    hue: float = 0.0,
) -> Any:
    """Hue/Saturation/Value grade (``hue`` is a shift around the 0.5 neutral)."""
    node = new_node(nt, "CompositorNodeHueSat")
    if node is None:
        return img
    set_input(node, ("Saturation",), float(saturation))
    set_input(node, ("Value",), float(value))
    set_input(node, ("Hue",), 0.5 + float(hue))
    set_input(node, ("Fac", "Factor"), 1.0)
    if not _link(nt, img, find_input(node, ("Image",)) or node.inputs[0]):
        return img
    return node.outputs[0]


def add_bright_contrast(nt: Any, img: Any, contrast: float = 0.0, bright: float = 0.0) -> Any:
    """Brightness / contrast grade (socket names differ: Bright vs Brightness)."""
    node = new_node(nt, "CompositorNodeBrightContrast")
    if node is None:
        return img
    set_input(node, ("Bright", "Brightness"), float(bright))
    set_input(node, ("Contrast",), float(contrast))
    if not _link(nt, img, find_input(node, ("Image",)) or node.inputs[0]):
        return img
    return node.outputs[0]


def add_exposure(nt: Any, img: Any, exposure: float) -> Any:
    """Linear exposure offset (used by the GS / VHS looks)."""
    node = new_node(nt, "CompositorNodeExposure")
    if node is None:
        return img
    set_input(node, ("Exposure",), float(exposure))
    if not _link(nt, img, find_input(node, ("Image",)) or node.inputs[0]):
        return img
    return node.outputs[0]


def add_gamma(nt: Any, img: Any, gamma: float) -> Any:
    """Power-law transfer; used to reach display space for the print screen."""
    if abs(float(gamma) - 1.0) < 0.001:
        return img
    node = new_node(nt, "CompositorNodeGamma", "ShaderNodeGamma")
    if node is None:
        return img
    if not set_input(node, ("Gamma",), float(gamma)):
        set_prop(node, "gamma", float(gamma))
    if not _link(nt, img, find_input(node, ("Image",)) or node.inputs[0]):
        return img
    return node.outputs[0]


def add_vignette(nt: Any, img: Any, amount: float, width: int, height: int) -> Any:
    """Soft elliptical vignette built from Ellipse Mask → Blur → Multiply."""
    if amount <= 0.001:
        return img
    mask = new_node(nt, "CompositorNodeEllipseMask")
    if mask is None:
        return img
    if not set_input(mask, ("Position",), (0.5, 0.5), "VECTOR"):
        set_prop(mask, "x", 0.5)
        set_prop(mask, "y", 0.5)
    if not set_input(mask, ("Size",), (0.95, 0.95), "VECTOR"):
        set_prop(mask, "mask_width", 0.95)
        set_prop(mask, "mask_height", 0.95)
    set_menu(mask, "Operation", ("Add", "ADD"))
    set_input(mask, ("Value",), 1.0)

    mask_socket = mask.outputs[0]
    blur = new_node(nt, "CompositorNodeBlur")
    if blur is not None:
        soft_x = max(2.0, width * 0.10)
        soft_y = max(2.0, height * 0.10)
        sock = find_input(blur, ("Size",))
        if sock is not None and getattr(sock, "type", None) == "VECTOR":
            try:
                sock.default_value = (soft_x, soft_y)
            except Exception:
                pass
            set_menu(blur, "Type", ("Gaussian", "GAUSS"))
        else:
            set_prop(blur, "use_relative", False)
            set_prop(blur, "size_x", int(soft_x))
            set_prop(blur, "size_y", int(soft_y))
            if sock is not None:
                try:
                    sock.default_value = float(max(soft_x, soft_y))
                except Exception:
                    pass
        if _link(nt, mask_socket, find_input(blur, ("Image",)) or blur.inputs[0]):
            mask_socket = blur.outputs[0]
    return add_mix(nt, img, mask_socket, min(1.0, float(amount)), "MULTIPLY")


def add_translate(nt: Any, img: Any, x: float, y: float) -> Any:
    """Pixel offset (used for NTSC chroma delay / VHS time-base error)."""
    node = new_node(nt, "CompositorNodeTranslate")
    if node is None:
        return img
    set_input(node, ("X",), float(x))
    set_input(node, ("Y",), float(y))
    set_menu(node, ("Extension", "Extension X"), ("Extend", "EXTEND", "Clip"))
    if not _link(nt, img, find_input(node, ("Image",)) or node.inputs[0]):
        return img
    return node.outputs[0]


def _mix_fac(nt: Any, img_a: Any, img_b: Any, fac_socket: Any, blend: str = "MIX") -> Any:
    """Mix two images with a socket-driven factor (a real mask, not a constant)."""
    node = new_node(nt, "CompositorNodeMixRGB", "ShaderNodeMixRGB", "ShaderNodeMix")
    if node is None or fac_socket is None:
        return add_mix(nt, img_a, img_b, 0.0, blend)
    if getattr(node, "bl_idname", "") == "ShaderNodeMix":
        set_prop(node, "data_type", "RGBA")
    set_prop(node, "blend_type", blend)
    rgba_ins = _rgba_inputs(node)
    if len(rgba_ins) < 2:
        return img_a
    fac_sock = _first_value_input(node)
    if fac_sock is None or not _link(nt, fac_socket, fac_sock):
        return img_a
    if not _link(nt, img_a, rgba_ins[0]) or not _link(nt, img_b, rgba_ins[1]):
        return img_a
    out = _rgba_output(node)
    return out if out is not None else img_a


def box_mask_socket(
    nt: Any,
    center: Tuple[float, float],
    size: Tuple[float, float],
    softness: float,
) -> Any:
    """A soft rectangular mask socket in normalised screen space."""
    mask = new_node(nt, "CompositorNodeBoxMask")
    if mask is None:
        return None
    if not set_input(mask, ("Position",), center, "VECTOR"):
        set_prop(mask, "x", center[0])
        set_prop(mask, "y", center[1])
    if not set_input(mask, ("Size",), size, "VECTOR"):
        set_prop(mask, "mask_width", size[0])
        set_prop(mask, "mask_height", size[1])
    set_menu(mask, "Operation", ("Add", "ADD"))
    set_input(mask, ("Value",), 1.0)
    socket = mask.outputs[0]
    blur = new_node(nt, "CompositorNodeBlur")
    if blur is not None:
        soft = max(1.0, float(softness))
        sock = find_input(blur, ("Size",))
        if sock is not None and getattr(sock, "type", None) == "VECTOR":
            try:
                sock.default_value = (soft * 3.0, soft)
            except Exception:
                pass
            set_menu(blur, "Type", ("Gaussian", "GAUSS"))
        else:
            set_prop(blur, "use_relative", False)
            set_prop(blur, "size_x", _legacy_blur_size(soft * 3.0))
            set_prop(blur, "size_y", _legacy_blur_size(soft))
        if _link(nt, socket, find_input(blur, ("Image",)) or blur.inputs[0]):
            socket = blur.outputs[0]
    return socket


def add_noise_grain(nt: Any, img: Any, amount: float, w: int, h: int) -> Any:
    """Additive per-pixel grain from the spatial noise pattern."""
    if amount <= 0.0005:
        return img
    noise = pattern(nt, img, "NOISE", w, h)
    if noise is None:
        return img
    centered = _mop(nt, "SUBTRACT", noise, 0.5)
    scaled = _mop(nt, "MULTIPLY", centered, float(amount) * 2.0)
    grain = _gray_rgba(nt, scaled)
    if grain is None:
        return img
    return add_mix(nt, img, grain, 1.0, "ADD")


def _value_rgb(nt: Any, value: Any) -> Any:
    """Pack a scalar (socket *or* plain float) as a grey RGBA image socket."""
    if isinstance(value, (int, float)):
        node = new_node(nt, "CompositorNodeValue", "ShaderNodeValue")
        if node is None:
            return None
        try:
            node.outputs[0].default_value = float(value)
        except Exception:
            return None
        value = node.outputs[0]
    return _gray_rgba(nt, value)


# ===========================================================================
# 6. FRAMEBUFFER STAGE — fixed-point colour + ordered dithering
# ===========================================================================
def add_quantize(nt: Any, img: Any, steps: float) -> Any:
    """Posterise to ``steps`` levels per channel (no dither; legacy helper)."""
    return add_quantize_dither(nt, img, steps, None, 0.0, 1, 1)


def add_quantize_dither(
    nt: Any,
    img: Any,
    levels: Any,
    dither_socket: Any,
    dither_amount: float,
    w: int,
    h: int,
) -> Any:
    """Round every channel to ``levels`` steps, offset by an ordered dither matrix.

    This is the fixed-point framebuffer of the era: RGB555 has 31 levels per
    channel (``levels=31``), RGB565 uses 63/31 for blue (pass a 3-tuple), a
    4-bit CLUT has 15 and a 1-bit print has 1. Adding ``dither/16`` before
    ``floor`` is exactly what the PS1 GPU / N64 RDP / PS2 GS did when writing
    the smaller framebuffer.
    """
    if isinstance(levels, (tuple, list)):
        per_channel = [max(1.0, float(v)) for v in levels][:3]
        while len(per_channel) < 3:
            per_channel.append(per_channel[-1])
    else:
        value = max(1.0, float(levels))
        per_channel = [value, value, value]

    sep = new_node(nt, "CompositorNodeSeparateColor", "CompositorNodeSepRGBA")
    comb = new_node(nt, "CompositorNodeCombineColor", "CompositorNodeCombRGBA")
    if sep is None or comb is None:
        return img
    legacy = getattr(sep, "bl_idname", "") == "CompositorNodeSepRGBA"
    channels = ("R", "G", "B") if legacy else ("Red", "Green", "Blue")
    alpha = "A" if legacy else "Alpha"

    if not _link(nt, img, find_input(sep, ("Image",)) or sep.inputs[0]):
        return img

    for index, channel in enumerate(channels):
        try:
            sep_sock = sep.outputs[channel]
            comb_sock = comb.inputs[channel]
        except Exception:
            return img

        channel_levels = per_channel[index]
        scaled = _mop(nt, "MULTIPLY", sep_sock, channel_levels)
        if dither_socket is not None and dither_amount > 0.0001:
            offset = _mop(nt, "MULTIPLY", dither_socket, float(dither_amount))
            scaled = _mop(nt, "ADD", scaled, offset)
        floored = _mop(nt, "FLOOR", scaled)
        clamped = _mop(nt, "MINIMUM", floored, channel_levels)
        final = _mop(nt, "DIVIDE", clamped, channel_levels)
        if final is None or not _link(nt, final, comb_sock):
            return img

    try:
        if not _link(nt, sep.outputs[alpha], comb.inputs[alpha]):
            return img
    except Exception:
        return img
    return comb.outputs[0]


def add_chroma_bandwidth(nt: Any, img: Any, radius_x: float, amount: float) -> Any:
    """Limit chroma bandwidth only (NTSC 1.3 MHz / VHS 0.4 MHz vs luma 4.2 MHz).

    Real composite video carries Y at full bandwidth but C through a much
    narrower channel, so colour smears horizontally while edges stay sharp.
    Implemented as ``luma + blur(chroma)`` on a Y/C split, which is the same
    operation the TV's comb filter performs.
    """
    if amount <= 0.001:
        return img
    blurred = add_blur(nt, img, radius_x, 0.0)
    if blurred is img:
        return img
    gray = add_hue_sat(nt, img, 0.0, 1.0)
    gray_blur = add_hue_sat(nt, blurred, 0.0, 1.0)
    chroma = add_mix(nt, img, gray, 1.0, "SUBTRACT")
    chroma_blur = add_mix(nt, blurred, gray_blur, 1.0, "SUBTRACT")
    limited = add_mix(nt, chroma, chroma_blur, min(1.0, float(amount)), "MIX")
    return add_mix(nt, gray, limited, 1.0, "ADD")


def add_scanlines(nt: Any, img: Any, amount: float, w: int, h: int) -> Any:
    """Multiply the frame by the interlace line pattern (dark every 2nd line)."""
    if amount <= 0.001:
        return img
    lines = pattern(nt, img, "SCANLINE2", w, h)
    if lines is None:
        return img
    shade = _mop(nt, "SUBTRACT", 1.0, _mop(nt, "MULTIPLY", lines, float(amount)))
    rgba = _gray_rgba(nt, shade)
    if rgba is None:
        return img
    return add_mix(nt, img, rgba, 1.0, "MULTIPLY")


def add_aperture_mask(nt: Any, img: Any, amount: float, w: int, h: int) -> Any:
    """Shadow-mask RGB phosphor triad: multiply the frame by a 3-pixel RGB grid."""
    if amount <= 0.001:
        return img
    triads = pattern(nt, img, "APERTURE3", w, h)
    if triads is None:
        return img
    white = _value_rgb(nt, 1.0)
    if white is None:
        return img
    # Mix white -> triad so ``amount`` is the mask depth, then multiply (a real
    # shadow mask *blocks* light; it never adds any).
    mask = add_mix(nt, white, triads, min(1.0, float(amount)), "MIX")
    return add_mix(nt, img, mask, 1.0, "MULTIPLY")


# ===========================================================================
# 7. VIDEO STAGE — the signal chain after the framebuffer
# ===========================================================================
def _pre_dc(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """PowerVR2: 2x2 ordered AA resolve, then the VGA DAC's sharpening/LUT."""
    img = add_blur(nt, img, 0.8 * s, 0.8 * s)
    img = add_sharpen(nt, img, 0.45 * s)
    img = add_hue_sat(nt, img, 1.12, 1.02)
    img = add_bright_contrast(nt, img, 5.0 * s, 0.0)
    return add_color_gain(nt, img, (0.98, 1.0, 1.04), 0.40 * s)


def _pre_vhs(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """Tape recording: the signal is already band-limited and desaturated."""
    img = add_hue_sat(nt, img, 1.0 - 0.12 * s, 1.02)
    return add_bright_contrast(nt, img, 5.0 * s, 0.0)


def _pre_print(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """Mono print: desaturate, then move to *display* space before the 1-bit screen.

    A dot screen is a perceptual medium: a 35 % linear grey must become ~62 % of
    dots, not 35 %, otherwise the print comes out almost solid black. The gamma
    step converts scene-linear to sRGB-ish before the ordered dither decides.
    """
    img = add_hue_sat(nt, img, 0.0, 1.0)
    img = add_gamma(nt, img, 1.0 / 2.2)
    return add_bright_contrast(nt, img, 4.0 * s, 0.0)


PRE_STAGES = {
    "DC": _pre_dc,
    "VHS": _pre_vhs,
    "PRINT": _pre_print,
}


def _video_ntsc(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """Composite NTSC: chroma bandwidth loss (1.3 MHz vs 4.2 MHz luma)."""
    radius = max(1.0, w / 160.0)
    return add_chroma_bandwidth(nt, img, radius * (0.8 + 0.4 * s), s)


def _video_ntsc_vi(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """N64: VI deflicker filter is a vertical 3-tap blur on the output."""
    img = add_blur(nt, img, 0.0, max(1.0, h / 240.0))
    return _video_ntsc(nt, img, s, w, h)


def _video_vga(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """Direct RGB: no chroma loss, no scanlines — only the DAC's 8-bit output."""
    return img


def _video_crt_vga(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """Shadow-mask CRT: barrel glass, phosphor glow, triads, scanlines, vignette."""
    img = add_lens_distortion(nt, img, -0.012 * s, 0.006 * s)
    img = add_glare(nt, img, 0.20 * s, threshold=0.78, size=0.45)
    img = add_scanlines(nt, img, 0.26 * s, w, h)
    # Shadow mask dims two of the three phosphors per column; compensate the
    # ~15% light loss so the tube does not look grey.
    img = add_aperture_mask(nt, img, 0.55 * s, w, h)
    img = add_exposure(nt, img, 0.45 * s)
    img = add_color_gain(nt, img, (1.03, 1.0, 0.97), 0.5 * s)
    return add_vignette(nt, img, 0.30 * s, w, h)


def _video_vhs(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """VHS tape: 0.4 MHz chroma, 3 MHz luma, head-switch noise, time-base jitter."""
    # Chroma: 4:1:1 sampling / ~0.4 MHz bandwidth (about 1/3 of NTSC's chroma).
    img = add_chroma_bandwidth(nt, img, max(2.0, w / 44.0) * (0.7 + 0.6 * s), s)
    # Luma: ~3 MHz — a soft horizontal smear, still sharper than the chroma.
    img = add_blur(nt, img, max(1.0, w / 300.0) * (0.8 + 0.5 * s), 0.0)
    # Head-switching noise band along the bottom ~6% of the frame: the video
    # head swap produces a torn, displaced strip with heavy noise.
    mask = box_mask_socket(nt, (0.5, 0.035), (1.0, 0.05), 2.0)
    if mask is not None:
        torn = add_translate(nt, img, max(3.0, w / 60.0) * s, 0.0)
        torn = add_noise_grain(nt, torn, 0.10 * s, w, h)
        img = _mix_fac(nt, img, torn, mask, "MIX")
    img = add_noise_grain(nt, img, 0.02 * s, w, h)
    return add_scanlines(nt, img, 0.14 * s, w, h)


def _video_film(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """35 mm film: grain, halation (red halo), gate weave, lens vignette."""
    img = add_noise_grain(nt, img, 0.035 * s, w, h)
    img = add_glare(nt, img, 0.14 * s, threshold=0.86, size=0.40, color_modulation=0.5)
    img = add_color_gain(nt, img, (1.06, 1.0, 0.94), 0.75 * s)  # warm print stock
    img = add_translate(nt, img, 0.0, 0.4 * s)  # gate weave
    img = add_bright_contrast(nt, img, 7.0 * s, 0.02 * s)
    return add_vignette(nt, img, 0.26 * s, w, h)


def _video_print(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """1-bit output is already the halftone itself: nothing analog happens."""
    return img


VIDEO_STAGES = {
    "NTSC": _video_ntsc,
    "NTSC_VI": _video_ntsc_vi,
    "VGA": _video_vga,
    "CRT_VGA": _video_crt_vga,
    "VHS": _video_vhs,
    "FILM": _video_film,
    "PRINT": _video_print,
}


# ===========================================================================
# 8. STAGES + FILTER BUILDERS
# ===========================================================================
def _framebuffer_stage(nt: Any, img: Any, spec: Dict[str, Any], s: float, w: int, h: int) -> Any:
    """Reduce the frame to the era's fixed-point framebuffer with dithering."""
    bits = spec.get("bits", 8)
    if isinstance(bits, (tuple, list)):
        levels = tuple(float((1 << int(b)) - 1) for b in bits)
        depth = min(int(b) for b in bits)
    else:
        depth = int(bits or 8)
        value = float((1 << depth) - 1)
        levels = (value, value, value)
    if depth >= 8:
        return img
    dither_kind = str(spec.get("dither", "NONE") or "NONE")
    dither_socket = None
    if dither_kind != "NONE":
        dither_socket = pattern(nt, img, dither_kind, w, h)
    return add_quantize_dither(nt, img, levels, dither_socket, max(0.0, min(1.0, s)), w, h)


def _video_stage(nt: Any, img: Any, spec: Dict[str, Any], s: float, w: int, h: int) -> Any:
    """Run the video/signal chain named by the spec."""
    stage = VIDEO_STAGES.get(str(spec.get("video", "VGA")))
    if stage is None:
        return img
    try:
        img = stage(nt, img, s, w, h)
    except Exception:
        return img
    return img


def _pre_stage(nt: Any, img: Any, spec: Dict[str, Any], s: float, w: int, h: int) -> Any:
    """Digital pre-framebuffer work (AA resolve, LUTs, tape/print grading)."""
    stage = PRE_STAGES.get(str(spec.get("pre", "") or ""))
    if stage is None:
        return img
    try:
        return stage(nt, img, s, w, h)
    except Exception:
        return img


def _build_filter(nt: Any, img: Any, s: float, w: int, h: int, spec: Dict[str, Any]) -> Any:
    """One era pipeline, in hardware order.

    1. GPU: vertex/hidden-surface work is already done by the renderer state.
    2. Digital framebuffer ops (AA resolve, LUT, tape grading, palette cycle,
       framebuffer-feedback bloom) — still full precision.
    3. **Write to the fixed-point framebuffer**: quantise + ordered dither.
    4. Analog output stage (composite/VHS bandwidth, CRT mask, film, print).
    """
    img = _pre_stage(nt, img, spec, s, w, h)

    clust = float(spec.get("clut_cycle", 0.0) or 0.0)
    if clust > 0.001:
        # 4-bit CLUT palette cycling: hue drifts because the palette, not the
        # framebuffer, is being animated.
        img = add_hue_sat(nt, img, 1.0 + 0.55 * s, 1.04, hue=clust * s)

    bloom = float(spec.get("bloom", 0.0) or 0.0)
    if bloom > 0.001:
        # PS2 GS "framebuffer feedback" glow: the GS read the framebuffer back
        # in as a texture, which produced a wide additive halo.
        img = add_glare(nt, img, bloom * s, threshold=0.62, size=0.62)

    # --- framebuffer write: the only place the colour grid is set ---------
    img = _framebuffer_stage(nt, img, spec, s, w, h)

    # --- analog output (continuous again after the DAC) -------------------
    img = _video_stage(nt, img, spec, s, w, h)
    return img


# ===========================================================================
# 9. PUBLIC API
# ===========================================================================
def resolve_filter_id(filter_id: str, era_pipeline: str = "") -> str:
    """Expand ``AUTO_ERA`` into a concrete filter id (never returns ``NONE`` for AUTO)."""
    if filter_id == "AUTO_ERA":
        return ERA_DEFAULT_FILTER.get(era_pipeline, "CRT_1997")
    return filter_id


def filter_label(filter_id: str, era_pipeline: str = "") -> str:
    """Human readable label for the (possibly auto-expanded) filter id."""
    return FILTER_LABELS.get(resolve_filter_id(filter_id, era_pipeline), filter_id)


def is_filter_active(props: Any) -> bool:
    """True when a real filter is enabled on this scene."""
    if not bool(getattr(props, "render_filter_enabled", False)):
        return False
    return getattr(props, "render_filter", "NONE") != "NONE"


def spec_for(filter_id: str, era_pipeline: str = "") -> Optional[Dict[str, Any]]:
    """Merged hardware spec for an explicit filter id (``None`` for ``NONE``).

    Shared by the 3D scene (``active_spec``) and by the media styliser, so an
    imported video runs through exactly the same pipelines as a render.
    """
    era = str(era_pipeline or "")
    concrete = resolve_filter_id(str(filter_id or "NONE"), era)
    if concrete == "NONE":
        return None
    overrides = FILTER_PIPELINES.get(concrete)
    if overrides is None:
        base = ERA_PIPELINES.get(era) or ERA_PIPELINES["BRYCE_1997"]
        return dict(base)
    base = dict(ERA_PIPELINES.get(overrides.get("era", era)) or ERA_PIPELINES["BRYCE_1997"])
    base.update({k: v for k, v in overrides.items() if k != "era"})
    base["filter_id"] = concrete
    return base


def active_spec(props: Any) -> Optional[Dict[str, Any]]:
    """Merged hardware spec of the active filter, or ``None`` when disabled."""
    if not is_filter_active(props):
        return None
    return spec_for(
        str(getattr(props, "render_filter", "NONE")),
        str(getattr(props, "era_pipeline", "") or ""),
    )


def append_render_filter(nt: Any, image_socket: Any, props: Any) -> Any:
    """Append the active era pipeline after ``image_socket``.

    Returns the socket that should be wired into the final output. Any failure
    degrades to the untouched ``image_socket`` so the base pipeline still works.
    """
    if nt is None or image_socket is None or props is None:
        return image_socket
    spec = active_spec(props)
    if spec is None:
        return image_socket

    try:
        strength = float(getattr(props, "render_filter_strength", 100.0)) / 100.0
    except Exception:
        strength = 1.0
    if strength <= 0.001:
        return image_socket

    width, height = _scene_resolution()
    try:
        result = _build_filter(nt, image_socket, max(0.0, strength), width, height, spec)
    except Exception:
        return image_socket
    return result if result is not None else image_socket


def apply_render_state(context: Any, props: Any) -> None:
    """Push the era's *renderer* state onto the scene (not a post process).

    Sets the native framebuffer resolution, the hardware sample count (the
    PS1/PS2/PowerVR had none), the box reconstruction filter and the texture
    sampler state. Called by ``scene_composer.apply_render_profile`` before the
    compositor is rebuilt.
    """
    if bpy is None or context is None:
        return
    spec = active_spec(props)
    scene = getattr(context, "scene", None)
    if scene is None:
        return
    render = scene.render

    if spec is None:
        # Filter turned off: leave the renderer in a clean, modern state so a
        # previously applied 320x240 / 1 spp era state does not linger.
        for attr, value in (
            ("filter_size", 1.5),
            ("dither_intensity", 1.0),
            ("pixel_aspect_x", 1.0),
            ("pixel_aspect_y", 1.0),
        ):
            try:
                setattr(render, attr, value)
            except Exception:
                pass
        return

    if bool(getattr(props, "render_filter_native_res", True)):
        try:
            fb_w, fb_h = spec.get("fb", (320, 240))
            render.resolution_x = int(fb_w)
            render.resolution_y = int(fb_h)
            render.resolution_percentage = 100
        except Exception:
            pass

    try:
        render.filter_size = float(spec.get("pixel_filter", 1.0))
    except Exception:
        pass

    # Non-square output pixels: 320x200 mode 13h and the PS2's 512x448 field
    # buffer are both displayed as 4:3, so their pixels were not square.
    sar = float(spec.get("sar", 1.0) or 1.0)
    if sar < 1.0:
        # Blender's pixel_aspect_* is hard-clamped to >= 1.0, so a SAR below 1
        # (taller-than-square pixels) has to be expressed on the Y axis.
        px, py = 1.0, 1.0 / max(0.01, sar)
    else:
        px, py = sar, 1.0
    try:
        render.pixel_aspect_x = px
        render.pixel_aspect_y = py
    except Exception:
        pass

    # No temporal accumulation: these GPUs rendered one discrete frame and had
    # neither motion blur nor depth of field.
    for attr in ("use_motion_blur", "use_dof"):
        try:
            setattr(render, attr, False)
        except Exception:
            pass

    # No output-side dither: the era's dithering happened when the frame was
    # written to the fixed-point framebuffer (see add_quantize_dither). Blender's
    # float->8-bit dither would add a second, non-era grid on top of it.
    try:
        render.dither_intensity = 0.0
    except Exception:
        pass

    # ``samples`` is the hardware's *spatial* sample count (AA on/off). Cycles
    # must converge to the value a rasteriser computed analytically at that one
    # point, otherwise a 1 spp frame is full of Monte-Carlo speckle the
    # hardware never produced.
    samples = int(spec.get("trace_samples", spec.get("samples", 1)) or 1)
    engine = str(getattr(render, "engine", ""))
    if "CYCLES" in engine:
        try:
            scene.cycles.samples = samples
            scene.cycles.use_denoising = False
            scene.cycles.filter_width = float(spec.get("pixel_filter", 1.0))
        except Exception:
            pass
    else:
        # EEVEE's TAA samples ARE spatial (AA) samples and are noise free, so
        # it must keep the hardware count: 1 = the era's single sample per
        # pixel, 4 = the N64's 2x2 coverage. There is no Monte-Carlo speckle to
        # converge away here.
        spatial = int(spec.get("samples", 1) or 1)
        for attr in ("taa_render_samples", "taa_samples"):
            try:
                setattr(scene.eevee, attr, spatial)
            except Exception:
                continue

    apply_sampler_state(str(spec.get("sampler", "BILINEAR")))


def apply_sampler_state(sampler: str) -> None:
    """Set texture filtering to what the era's hardware actually did.

    Only the addon's own ``SDS_Mat_*`` materials are touched, so user
    materials keep their settings.
    """
    if bpy is None:
        return
    mode = {
        "NEAREST": "Closest",
        "BILINEAR": "Linear",
        "TRILINEAR": "Linear",
        "ANISO": "Linear",
    }.get(str(sampler).upper(), "Linear")
    trilinear = str(sampler).upper() == "TRILINEAR"
    for material in bpy.data.materials:
        if not getattr(material, "name", "").startswith("SDS_Mat"):
            continue
        if not getattr(material, "use_nodes", False) or material.node_tree is None:
            continue
        for node in material.node_tree.nodes:
            if getattr(node, "type", "") != "TEX_IMAGE":
                continue
            try:
                node.interpolation = mode
            except Exception:
                pass
            try:
                node.extension = "REPEAT"
            except Exception:
                pass
            image = getattr(node, "image", None)
            if image is not None and trilinear:
                try:
                    image.use_mipmap = True
                except Exception:
                    pass


def _scene_resolution() -> Tuple[int, int]:
    """Current render resolution, used to scale pixel-based effects."""
    try:
        render = bpy.context.scene.render
        width = int(getattr(render, "resolution_x", 640))
        height = int(getattr(render, "resolution_y", 480))
        pct = int(getattr(render, "resolution_percentage", 100))
        width = max(1, width * pct // 100)
        height = max(1, height * pct // 100)
        return width, height
    except Exception:
        return 640, 480


def mechanism_summary(props: Any) -> str:
    """The hardware mechanism chain, shown in the panel and by the operators."""
    spec = active_spec(props)
    if spec is None:
        return "未启用 (off)"
    text = str(spec.get("i18n") or spec.get("label") or "")
    try:
        sar = float(spec.get("sar", 1.0) or 1.0)
    except Exception:
        sar = 1.0
    if abs(sar - 1.0) > 0.001:
        text += f" · SAR {sar:.3f}"
    return text


def filter_summary(props: Any) -> str:
    """One-line summary used by the UI and by operator reports."""
    if not is_filter_active(props):
        return "滤镜未启用 (off)"
    era = str(getattr(props, "era_pipeline", "") or "")
    raw = str(getattr(props, "render_filter", "NONE"))
    concrete = resolve_filter_id(raw, era)
    label = FILTER_LABELS.get(concrete, concrete)
    strength = int(round(float(getattr(props, "render_filter_strength", 100.0))))
    if raw == "AUTO_ERA":
        return f"{label} · 跟随 {era} · 强度 {strength}%"
    return f"{label} · 强度 {strength}%"


def next_filter_id(current: str) -> str:
    """Cycle helper for the "next filter" button."""
    order = [item[0] for item in FILTER_ITEMS if item[0] != "NONE"]
    if current not in order:
        return order[0]
    return order[(order.index(current) + 1) % len(order)]
