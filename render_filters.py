# SPDX-License-Identifier: GPL-3.0-or-later
"""
06 — ONE-CLICK RENDER FILTERS · 一键渲染滤镜 (v4.1)

Adds a library of era-accurate *output filters* that are injected into the
compositor pipeline right before the frame is written out, so a single click
turns a clean render into a 1997 CRT monitor shot, a PS1 15-bit framebuffer,
a Dreamcast VGA signal, a PS2 GS bloom frame, a 1999 VHS tape, or a Bryce
offline film scan.

Design notes
------------
* Everything is built from stock compositor nodes: no external assets, no
  Python-side pixel processing, so the filter also shows up live in the
  Rendered / Material Preview viewport and in animation renders.
* The node graph is rebuilt from scratch every time ``apply_render_profile``
  runs (see ``scene_composer.apply_render_profile``), therefore filters are
  stateless: ``append_render_filter`` simply extends whatever socket it is
  handed and returns the new output socket.
* Blender's compositor API differs a lot between 3.6 / 4.x / 5.x (node names,
  socket vs. property parameters, menu sockets using display names), so every
  helper below degrades gracefully: a missing node or socket silently skips
  that one effect instead of breaking the pipeline.
"""

from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import bpy
except ImportError:
    bpy = None


# ===========================================================================
# 1. FILTER CATALOG — enum items shared by the property, the operators and UI
# ===========================================================================
FILTER_ITEMS = (
    ("NONE", "无滤镜 (Clean)", "保持当前渲染结果，不追加任何后处理"),
    (
        "AUTO_ERA",
        "跟随年代自动选择 (Auto Era)",
        "按场景的年代管线自动挑选对应的年代滤镜（推荐一键使用）",
    ),
    (
        "CRT_1997",
        "1997 CRT 显示器",
        "球面荫罩桶形畸变 + RGB 色散 + 荧光晕 + 扫描线柔化 + 暗角",
    ),
    (
        "PS1_15BIT",
        "PS1 15-bit 帧缓冲",
        "低分辨率像素块 + 每通道 32 阶色深量化 + 轻微模糊与提亮",
    ),
    (
        "N64_AA",
        "N64 VI 抗锯齿",
        "VI 滤波器横向柔化 + 轻微去锐化 + 柔和对比（N64 模糊感）",
    ),
    (
        "DC_VGA",
        "Dreamcast VGA 输出",
        "锐利化 + 高饱和 + 轻微柔光 + 冷调偏移（DC 清晰度）",
    ),
    (
        "PS2_GS",
        "PS2 GS 柔光帧",
        "过曝柔光晕 + 暖雾偏移 + 色散 + 高饱和（GS 帧缓冲辉光）",
    ),
    (
        "VHS_1999",
        "1999 VHS 录像带",
        "横向色度渗溢 + 扫描线模糊 + 色彩偏移 + 暗角 + 轻微畸变",
    ),
    (
        "BRYCE_FILM",
        "1997 Bryce 胶片扫描",
        "暖色胶片偏移 + 柔和高光 + 胶片暗角 + 柔和对比",
    ),
    (
        "LSD_ACID",
        "LSD 迷幻梦境",
        "高饱和 + 色相漂移 + 强对比 + 光晕 + 广角畸变",
    ),
    (
        "POV_MONO",
        "1997 单色点阵打印",
        "近乎单色 + 高对比 + 轻微像素化（POV-Ray 报刊输出）",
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
# 2. NODE / SOCKET COMPATIBILITY HELPERS (Blender 3.6 → 5.x)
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
# 3. INDIVIDUAL EFFECT NODES (each returns the new socket, or ``img`` on skip)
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
        # 4.2/3.6 store the kernel in integer RNA props, so a 0.5 px request
        # silently becomes 0 px (no blur at all) unless we round it up.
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
    """Legacy Blur wants an int radius; keep sub-pixel requests visible."""
    value = int(round(max(0.0, float(size))))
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


def add_quantize(nt: Any, img: Any, steps: int) -> Any:
    """Posterise to ``steps`` levels per channel (5-bit PS1 / 4-bit LSD palettes)."""
    steps = max(2, int(steps))
    sep = new_node(nt, "CompositorNodeSeparateColor", "CompositorNodeSepRGBA")
    comb = new_node(nt, "CompositorNodeCombineColor", "CompositorNodeCombRGBA")
    if sep is None or comb is None:
        return img
    legacy = getattr(sep, "bl_idname", "") == "CompositorNodeSepRGBA"
    channels = ("R", "G", "B") if legacy else ("Red", "Green", "Blue")
    alpha = "A" if legacy else "Alpha"
    sep_out = find_input  # noqa: F841  (kept for readability of the channel loop)

    if not _link(nt, img, find_input(sep, ("Image",)) or sep.inputs[0]):
        return img

    for channel in channels:
        try:
            sep_sock = sep.outputs[channel]
            comb_sock = comb.inputs[channel]
        except Exception:
            return img

        mul = new_node(nt, "CompositorNodeMath", "ShaderNodeMath")
        rnd = new_node(nt, "CompositorNodeMath", "ShaderNodeMath")
        div = new_node(nt, "CompositorNodeMath", "ShaderNodeMath")
        if mul is None or rnd is None or div is None:
            return img
        for node, operation, second in (
            (mul, "MULTIPLY", float(steps)),
            (rnd, "ROUND", None),
            (div, "DIVIDE", float(steps)),
        ):
            try:
                node.operation = operation
            except Exception:
                return img
            if second is not None:
                try:
                    node.inputs[1].default_value = second
                except Exception:
                    pass
        if not _link(nt, sep_sock, mul.inputs[0]):
            return img
        if not _link(nt, mul.outputs[0], rnd.inputs[0]):
            return img
        if not _link(nt, rnd.outputs[0], div.inputs[0]):
            return img
        if not _link(nt, div.outputs[0], comb_sock):
            return img

    try:
        if not _link(nt, sep.outputs[alpha], comb.inputs[alpha]):
            return img
    except Exception:
        return img
    return comb.outputs[0]


# ===========================================================================
# 4. ERA FILTER RECIPES — every builder receives (nt, img, strength, w, h)
# ===========================================================================
def _filter_crt_1997(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """1997 球面 CRT：桶形荫罩 + 荧光晕 + 扫描线柔化 + 暗角。"""
    img = add_lens_distortion(nt, img, -0.015 * s, 0.006 * s)
    img = add_glare(nt, img, 0.22 * s, threshold=0.75, size=0.40)
    img = add_blur(nt, img, 0.5 * s, 0.5 * s)
    img = add_hue_sat(nt, img, 1.0 + 0.06 * s, 1.0 + 0.02 * s)
    img = add_bright_contrast(nt, img, 4.0 * s, 0.0)
    img = add_color_gain(nt, img, (1.03, 1.0, 0.97), 0.55 * s)
    return add_vignette(nt, img, 0.34 * s, w, h)


def _filter_ps1_15bit(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """PS1：低分辨率像素块 + 5-bit 色深量化 + 提亮柔化。"""
    block = max(1, int(round((h / 240.0) * (0.8 + 0.7 * s))))
    img = add_pixelate(nt, img, block)
    img = add_quantize(nt, img, max(4, int(round(32 - 8 * (s - 1.0)))))
    img = add_blur(nt, img, 0.35 * s, 0.35 * s)
    img = add_hue_sat(nt, img, 1.0 + 0.08 * s, 1.0 + 0.03 * s)
    return add_bright_contrast(nt, img, 3.0 * s, 1.0 * s)


def _filter_n64_aa(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """N64：VI 抗锯齿滤波带来的横向柔化。"""
    img = add_blur(nt, img, 1.4 * s, 0.9 * s)
    img = add_hue_sat(nt, img, 0.98 + 0.04 * s, 1.02)
    return add_bright_contrast(nt, img, 2.0 * s, 0.5 * s)


def _filter_dc_vga(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """Dreamcast：VGA 直出的锐利、高饱和与轻微柔光。

    A tiny pre-blur keeps the sharpen pass from amplifying render dither into
    white speckle, which is what a raw sharpen kernel does on noisy frames.
    """
    img = add_blur(nt, img, 0.8 * s, 0.8 * s)
    img = add_sharpen(nt, img, 0.45 * s)
    img = add_hue_sat(nt, img, 1.0 + 0.12 * s, 1.02)
    img = add_bright_contrast(nt, img, 5.0 * s, 0.0)
    img = add_glare(nt, img, 0.10 * s, threshold=0.85, size=0.30)
    return add_color_gain(nt, img, (0.98, 1.0, 1.04), 0.40 * s)


def _filter_ps2_gs(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """PS2 GS：帧缓冲过曝柔光 + 暖雾 + 轻微色散。"""
    img = add_glare(nt, img, 0.45 * s, threshold=0.62, size=0.65)
    img = add_exposure(nt, img, 0.18 * s)
    img = add_lens_distortion(nt, img, -0.004 * s, 0.004 * s)
    img = add_hue_sat(nt, img, 1.0 + 0.16 * s, 1.03)
    img = add_bright_contrast(nt, img, 6.0 * s, 1.0 * s)
    return add_color_gain(nt, img, (1.05, 1.0, 0.94), 0.55 * s)


def _filter_vhs_1999(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """1999 VHS：横向色度渗溢 + 色彩偏移 + 暗角。"""
    img = add_lens_distortion(nt, img, -0.006 * s, 0.020 * s)
    img = add_blur(nt, img, 4.5 * s, 1.0 * s)
    img = add_hue_sat(nt, img, 0.94 - 0.06 * s, 1.02)
    img = add_bright_contrast(nt, img, 7.0 * s, 0.5 * s)
    img = add_color_gain(nt, img, (1.05, 1.0, 0.92), 0.75 * s)
    img = add_vignette(nt, img, 0.28 * s, w, h)
    return add_glare(nt, img, 0.08 * s, threshold=0.9, size=0.25)


def _filter_bryce_film(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """1997 Bryce 离线渲染的胶片扫描感。"""
    img = add_color_gain(nt, img, (1.04, 1.0, 0.95), 0.55 * s)
    img = add_blur(nt, img, 0.35 * s, 0.35 * s)
    img = add_hue_sat(nt, img, 1.0 + 0.05 * s, 1.01)
    img = add_bright_contrast(nt, img, 8.0 * s, 0.05 * s)
    img = add_glare(nt, img, 0.12 * s, threshold=0.88, size=0.35)
    return add_vignette(nt, img, 0.30 * s, w, h)


def _filter_lsd_acid(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """LSD：迷幻高饱和 + 色相漂移 + 强对比 + 宽角畸变。"""
    img = add_lens_distortion(nt, img, -0.035 * s, 0.03 * s)
    img = add_hue_sat(nt, img, 1.0 + 0.55 * s, 1.04, hue=0.035 * s)
    img = add_bright_contrast(nt, img, 18.0 * s, 0.0)
    img = add_glare(nt, img, 0.50 * s, threshold=0.65, size=0.70, color_modulation=0.6)
    return add_vignette(nt, img, 0.22 * s, w, h)


def _filter_pov_mono(nt: Any, img: Any, s: float, w: int, h: int) -> Any:
    """1997 报刊点阵输出：去色 + 高对比 + 轻微像素化。"""
    img = add_hue_sat(nt, img, 1.0 - 0.92 * s, 1.05)
    img = add_bright_contrast(nt, img, 22.0 * s, 2.0 * s)
    img = add_pixelate(nt, img, max(1.0, 1.0 + s))
    return add_color_gain(nt, img, (1.02, 1.0, 0.95), 0.45 * s)


FILTER_BUILDERS = {
    "CRT_1997": _filter_crt_1997,
    "PS1_15BIT": _filter_ps1_15bit,
    "N64_AA": _filter_n64_aa,
    "DC_VGA": _filter_dc_vga,
    "PS2_GS": _filter_ps2_gs,
    "VHS_1999": _filter_vhs_1999,
    "BRYCE_FILM": _filter_bryce_film,
    "LSD_ACID": _filter_lsd_acid,
    "POV_MONO": _filter_pov_mono,
}


# ===========================================================================
# 5. PUBLIC API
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


def append_render_filter(nt: Any, image_socket: Any, props: Any) -> Any:
    """Append the currently selected one-click filter after ``image_socket``.

    Returns the socket that should be wired into the final output. Any failure
    degrades to the untouched ``image_socket`` so the base pipeline still works.
    """
    if nt is None or image_socket is None or props is None:
        return image_socket
    if not is_filter_active(props):
        return image_socket

    era = str(getattr(props, "era_pipeline", "") or "")
    filter_id = resolve_filter_id(str(getattr(props, "render_filter", "NONE")), era)
    builder = FILTER_BUILDERS.get(filter_id)
    if builder is None:
        return image_socket

    try:
        strength = float(getattr(props, "render_filter_strength", 100.0)) / 100.0
    except Exception:
        strength = 1.0
    if strength <= 0.001:
        return image_socket

    width, height = _scene_resolution()
    try:
        result = builder(nt, image_socket, max(0.0, strength), width, height)
    except Exception:
        return image_socket
    return result if result is not None else image_socket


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
