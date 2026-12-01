# -*- coding: utf-8 -*-
"""Direct media stylisation: feed a video or an image through an era pipeline.

The 3D side of this addon stylises a *rendered scene*. This module takes the
same hardware mechanism chain (:mod:`render_filters`) and applies it to an
existing video clip or still image, so a modern clip can be pushed through the
PS1 / N64 / Dreamcast / PS2 / Bryce / VHS pipelines and written back out as a
stylised file.

How it works
------------
A dedicated, throw-away scene ("SDS_Media_Stylizer") is built once:

    CompositorNodeImage (the media)  ->  render_filters._build_filter()  ->  output

The scene renders with EEVEE at the era's framebuffer size, so every frame of
the source is pushed through exactly the stages a 3D render would get:

    digital stage -> fixed-point framebuffer write (quantise + ordered dither)
                  -> analog output stage (NTSC / VHS / CRT mask / film / print)

Movie decoding is Blender's own: a MOVIE image datablock advances with the
scene frame, so nothing is decoded by hand and no external codec is needed.

Video encoding
--------------
Three strategies, tried in order:

1. Blender's own FFmpeg output (4.x) — writes the .mp4 directly.
2. A PNG sequence encoded by an external ``ffmpeg`` binary (5.x rejects
   ``image_settings.file_format = "FFMPEG"``).
3. If neither works, the PNG sequence is kept and reported.

The encoder is searched in ``SDS_FFMPEG``, ``PATH`` and a few common Windows
install locations.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple

try:
    import bpy
except Exception:  # pragma: no cover - only when imported outside Blender
    bpy = None

from . import render_filters

# ---------------------------------------------------------------------------
# Media classification
# ---------------------------------------------------------------------------
VIDEO_EXTENSIONS = {
    ".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm", ".ogv",
    ".mpg", ".mpeg", ".wmv", ".flv", ".ts", ".mts", ".mxf",
}
IMAGE_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp",
    ".tga", ".exr", ".hdr", ".dpx", ".cin", ".jp2", ".avif",
}

MEDIA_SCENE_NAME = "SDS_Media_Stylizer"
MEDIA_SCENE_LABEL = "媒体风格化 / Media Stylizer"

#: Output modes exposed in the UI.
OUTPUT_MODES = (
    ("VIDEO", "视频 (MP4/H.264)", "把处理后的帧编码成一个视频文件"),
    ("SEQUENCE", "图像序列 (PNG)", "逐帧输出 PNG，像素完全无损"),
    ("STILL", "单帧 PNG", "只处理第 1 帧，用来快速预览"),
)

#: How the source aspect ratio is mapped onto the era's raster.
RESOLUTION_MODES = (
    ("AUTO_ASPECT", "保持源宽高比", "按硬件扫描线数渲染，宽度跟随源比例（不拉伸、无黑边）"),
    ("HARDWARE", "硬件光栅", "严格使用硬件分辨率（320×240 等），比例不符时自动留黑边"),
)


def media_kind(path: str) -> str:
    """``"VIDEO"``, ``"IMAGE"`` or ``""`` for an unknown extension."""
    ext = os.path.splitext(str(path or ""))[1].lower()
    if ext in VIDEO_EXTENSIONS:
        return "VIDEO"
    if ext in IMAGE_EXTENSIONS:
        return "IMAGE"
    return ""


# ---------------------------------------------------------------------------
# Spec / resolution helpers
# ---------------------------------------------------------------------------
def media_spec(props: Any) -> Optional[Dict[str, Any]]:
    """Merged hardware spec for the filter chosen for media work."""
    if props is None:
        return None
    filter_id = str(getattr(props, "media_filter", "NONE") or "NONE")
    era = str(getattr(props, "era_pipeline", "") or "")
    return render_filters.spec_for(filter_id, era)


def _even(value: int) -> int:
    value = int(max(2, value))
    return value if value % 2 == 0 else value - 1


def media_resolution(props: Any, source_size: Tuple[int, int]) -> Tuple[int, int]:
    """Output raster for the media job, honouring the era's framebuffer."""
    spec = media_spec(props) or render_filters.ERA_PIPELINES["BRYCE_1997"]
    fb_w, fb_h = spec.get("fb", (640, 480))
    fb_w, fb_h = int(fb_w), int(fb_h)
    src_w, src_h = (int(source_size[0]) or 1), (int(source_size[1]) or 1)
    mode = str(getattr(props, "media_resolution_mode", "AUTO_ASPECT") or "AUTO_ASPECT")
    if mode == "HARDWARE":
        return _even(fb_w), _even(fb_h)
    # Keep the era's scanline count, follow the source aspect ratio horizontally.
    aspect = src_w / float(src_h)
    return _even(round(fb_h * aspect)), _even(fb_h)


def _apply_scene_state(scene: Any, props: Any, resolution: Tuple[int, int], spec: Dict[str, Any]) -> None:
    """Make the media scene behave like the era's display path."""
    render = scene.render
    width, height = resolution
    render.resolution_x = width
    render.resolution_y = height
    render.resolution_percentage = 100
    render.pixel_aspect_x = 1.0
    render.pixel_aspect_y = 1.0
    sar = float(spec.get("sar", 1.0) or 1.0)
    if sar < 1.0:
        render.pixel_aspect_y = 1.0 / max(0.01, sar)
    elif sar > 1.0:
        render.pixel_aspect_x = sar
    # The media is already a finished picture: no output-side dither, because
    # the era's dither happens in the framebuffer stage.
    try:
        render.dither_intensity = 0.0
    except Exception:
        pass
    for attr, value in (("use_motion_blur", False), ("use_dof", False)):
        try:
            setattr(render, attr, value)
        except Exception:
            pass
    view = scene.view_settings
    for attr, value in (("view_transform", "Standard"), ("look", "None"), ("exposure", 0.0), ("gamma", 1.0)):
        try:
            setattr(view, attr, value)
        except Exception:
            pass


def _eevee(scene: Any) -> str:
    for name in ("BLENDER_EEVEE_NEXT", "BLENDER_EEVEE"):
        try:
            scene.render.engine = name
            return name
        except Exception:
            continue
    return str(scene.render.engine)


# ---------------------------------------------------------------------------
# The styliser scene
# ---------------------------------------------------------------------------
def _ensure_camera(scene: Any) -> None:
    if scene.camera is not None:
        return
    name = "SDS_Media_Camera"
    cam_data = bpy.data.cameras.get(name) or bpy.data.cameras.new(name)
    camera = bpy.data.objects.get(name)
    if camera is None:
        camera = bpy.data.objects.new(name, cam_data)
    if camera.name not in scene.collection.objects:
        try:
            scene.collection.objects.link(camera)
        except Exception:
            pass
    scene.camera = camera


def media_scene() -> Any:
    """Create or reuse the dedicated styliser scene."""
    scene = bpy.data.scenes.get(MEDIA_SCENE_NAME)
    if scene is None:
        scene = bpy.data.scenes.new(MEDIA_SCENE_NAME)
    _eevee(scene)
    _ensure_camera(scene)
    scene.render.use_compositing = True
    scene.render.use_sequencer = False
    scene.render.film_transparent = False
    scene.render.resolution_percentage = 100
    try:
        scene.render.image_settings.color_mode = "RGB"
        scene.render.image_settings.color_depth = "8"
    except Exception:
        pass
    return scene


def _compositor_tree(scene: Any) -> Any:
    """The scene's compositor node tree, created in a version-safe way."""
    try:
        tree = scene.node_tree  # Blender <= 4.x
        legacy = True
    except AttributeError:
        tree = None
        legacy = False
    if legacy:
        if tree is None:
            try:
                scene.use_nodes = True
            except Exception:
                pass
            tree = getattr(scene, "node_tree", None)
        if tree is not None:
            return tree
    group = getattr(scene, "compositing_node_group", None)  # Blender 5.x
    if group is None:
        group = bpy.data.node_groups.new(MEDIA_SCENE_NAME, "CompositorNodeTree")
        scene.compositing_node_group = group
    return group


def _output_node(tree: Any) -> Any:
    """Composite node (4.x) or group output (5.x)."""
    if hasattr(bpy.types, "CompositorNodeComposite"):
        node = tree.nodes.get("SDS_Media_Output")
        if node is None or node.bl_idname != "CompositorNodeComposite":
            node = tree.nodes.new("CompositorNodeComposite")
            node.name = "SDS_Media_Output"
        return node
    node = tree.nodes.get("SDS_Media_Output")
    if node is None or node.bl_idname != "NodeGroupOutput":
        node = tree.nodes.new("NodeGroupOutput")
        node.name = "SDS_Media_Output"
    if not any(item.in_out == "OUTPUT" for item in tree.interface.items_tree):
        tree.interface.new_socket(name="Image", in_out="OUTPUT", socket_type="NodeSocketColor")
    return node


def _fit_source(tree: Any, socket: Any, image: Any, resolution: Tuple[int, int]) -> Any:
    """Scale the imported frame to fill the render raster.

    The compositor Image node draws the media 1:1 at its native pixel size in the
    middle of the canvas, so a 320x180 clip on a 852x480 canvas would sit inside a
    huge black border. A Scale node in RENDER_SIZE space maps the frame edge to edge;
    Frame Type keeps the aspect untouched (STRETCH) when the canvas already matches
    the source, and letterboxes (FIT) when a hardware raster forces another aspect.
    """
    size = tuple(getattr(image, "size", (0, 0)) or (0, 0))
    try:
        src_w, src_h = int(size[0]), int(size[1])
    except (TypeError, ValueError, IndexError):
        src_w, src_h = 0, 0
    if src_w <= 0 or src_h <= 0:
        return socket
    node = render_filters.new_node(tree, "CompositorNodeScale")
    if node is None:
        return socket
    node.name = "SDS_Media_Fit"
    node.label = "帧缓冲适配 / Fit"
    ratio = (src_w / float(src_h)) / (resolution[0] / float(max(1, resolution[1])))
    method = "STRETCH" if abs(ratio - 1.0) < 0.01 else "FIT"
    if hasattr(node, "space"):  # Blender 4.x: RNA props
        render_filters.set_prop(node, "space", "RENDER_SIZE")
        render_filters.set_prop(node, "frame_method", method)
        for name in ("X", "Y"):
            sock = render_filters.find_input(node, (name,))
            if sock is not None:
                try:
                    sock.default_value = 1.0
                except Exception:
                    pass
    else:  # Blender 5.x: menu sockets
        render_filters.set_menu(node, "Type", ("Render Size", "RENDER_SIZE"))
        render_filters.set_menu(node, "Frame Type", (method.title(), method))
        for name in ("Extension X", "Extension Y"):
            render_filters.set_menu(node, name, ("Extend", "EXTEND", "Clip", "CLIP"))
    render_filters._link(tree, socket, node.inputs[0])
    return node.outputs[0]


def build_tree(scene: Any, image: Any, props: Any, resolution: Tuple[int, int]) -> str:
    """Wire ``image -> era pipeline -> output`` into the styliser scene.

    Returns the human readable filter label that was applied.
    """
    tree = _compositor_tree(scene)
    for node in list(tree.nodes):
        tree.nodes.remove(node)

    source = tree.nodes.new("CompositorNodeImage")
    source.name = "SDS_Media_Source"
    source.label = "媒体源 / Media"
    source.image = image
    for attr, value in (("frame_start", 1), ("frame_offset", 0)):
        try:
            setattr(source, attr, value)
        except Exception:
            pass
    frames = int(getattr(image, "frame_duration", 0) or 0)
    if frames > 0:
        try:
            source.frame_duration = frames
        except Exception:
            pass
        try:
            source.use_cyclic = False
        except Exception:
            pass

    spec = media_spec(props)
    socket = source.outputs[0]
    socket = _fit_source(tree, socket, source.image, resolution)
    label = "原始画面 (无滤镜)"
    if spec is not None:
        strength = float(getattr(props, "media_strength", 100.0) or 0.0) / 100.0
        if strength > 0.001:
            width, height = resolution
            try:
                applied = render_filters._build_filter(tree, socket, max(0.0, strength), width, height, spec)
            except Exception:
                applied = None
            if applied is not None:
                socket = applied
                label = str(spec.get("i18n") or spec.get("label") or "滤镜")

    tree.links.new(socket, _output_node(tree).inputs[0])
    return label


def _frame_count(image: Any, props: Any) -> int:
    frames = int(getattr(image, "frame_duration", 0) or 0)
    if frames <= 0:
        frames = 1
    limit = int(getattr(props, "media_max_frames", 0) or 0)
    if limit > 0:
        frames = min(frames, limit)
    return max(1, frames)


def _source_fps(image: Any) -> float:
    fps = float(getattr(image, "fps", 0.0) or 0.0)
    if fps <= 0.0:
        fps = 24.0
    return max(1.0, min(120.0, fps))


def _render(scene: Any, write_still: bool, animation: bool = False) -> None:
    """Render the styliser scene regardless of which scene is active."""
    kwargs = {"write_still": write_still}
    if animation:
        kwargs["animation"] = True
    window = getattr(bpy.context, "window", None)
    if window is not None:
        previous = window.scene
        try:
            window.scene = scene
            bpy.ops.render.render(**kwargs)
            return
        except Exception:
            pass
        finally:
            try:
                window.scene = previous
            except Exception:
                pass
    with bpy.context.temp_override(scene=scene):
        bpy.ops.render.render(**kwargs)


# ---------------------------------------------------------------------------
# Encoding
# ---------------------------------------------------------------------------
def ffmpeg_binary() -> str:
    """Locate an ``ffmpeg`` executable, or ``""`` when there is none."""
    candidates: List[str] = []
    env = os.environ.get("SDS_FFMPEG", "").strip('"')
    if env:
        candidates.append(env)
    found = shutil.which("ffmpeg")
    if found:
        candidates.append(found)
    candidates.extend(
        (
            r"E:\ffmpeg-6.1.1-essentials_build\ffmpeg-6.1.1-essentials_build\bin\ffmpeg.exe",
            r"C:\ffmpeg\bin\ffmpeg.exe",
            "/usr/bin/ffmpeg",
            "/usr/local/bin/ffmpeg",
            "/opt/homebrew/bin/ffmpeg",
        )
    )
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return ""


def _encode_with_ffmpeg(frames_dir: str, pattern: str, fps: float, target: str) -> bool:
    cli = ffmpeg_binary()
    if not cli:
        return False
    source = os.path.join(frames_dir, pattern)
    command = [
        cli, "-y", "-loglevel", "error",
        "-framerate", str(fps),
        "-start_number", "1",
        "-i", source,
        "-c:v", "libx264",
        "-preset", "slow",
        "-crf", "16",
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        target,
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=3600)
    except Exception:
        return False
    return result.returncode == 0 and os.path.isfile(target) and os.path.getsize(target) > 0


def _encode_with_blender(scene: Any, path_without_extension: str, fps: float, frames: int) -> str:
    """Ask Blender to write the movie itself; returns the produced path."""
    render = scene.render
    try:
        render.image_settings.file_format = "FFMPEG"
    except Exception:
        return ""
    try:
        render.ffmpeg.format = "MPEG4"
        render.ffmpeg.codec = "H264"
        render.ffmpeg.constant_rate_factor = "HIGH"
        render.ffmpeg.ffmpeg_preset = "GOOD"
        render.ffmpeg.audio_codec = "NONE"
        render.ffmpeg.gopsize = 12
    except Exception:
        pass
    render.filepath = path_without_extension
    try:
        render.fps = int(round(fps))
        render.fps_base = max(0.01, float(render.fps) / fps) if fps else 1.0
    except Exception:
        pass
    try:
        _render(scene, write_still=False, animation=True)
    except Exception:
        return ""
    folder = os.path.dirname(path_without_extension) or "."
    stem = os.path.basename(path_without_extension)
    produced = [name for name in os.listdir(folder) if name.startswith(stem) and name.lower().endswith(".mp4")]
    if not produced:
        return ""
    produced.sort(key=lambda name: os.path.getmtime(os.path.join(folder, name)))
    return os.path.join(folder, produced[-1])


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------
def stylize(context: Any, props: Any) -> Dict[str, Any]:
    """Run the whole media job described by ``props``.

    Returns a dict with ``ok``, ``message``, ``frames``, ``width``, ``height``,
    ``outputs`` and ``label`` so operators/tests can report precisely.
    """
    source_path = str(getattr(props, "media_input", "") or "").strip('"')
    output_dir = str(getattr(props, "media_output", "") or "").strip('"')
    kind = media_kind(source_path)
    report: Dict[str, Any] = {"ok": False, "message": "", "frames": 0, "outputs": [], "label": ""}

    if not source_path or not os.path.isfile(source_path):
        report["message"] = f"找不到输入文件：{source_path or '(空)'}"
        return report
    if not kind:
        report["message"] = f"不支持的格式：{os.path.splitext(source_path)[1]}"
        return report
    if not output_dir:
        output_dir = os.path.dirname(source_path)
    try:
        os.makedirs(output_dir, exist_ok=True)
    except Exception as exc:
        report["message"] = f"无法创建输出目录：{exc}"
        return report

    image = bpy.data.images.load(source_path, check_existing=True)
    try:
        if image.source == "MOVIE":
            image.reload()
    except Exception:
        pass

    stem = os.path.splitext(os.path.basename(source_path))[0]
    filter_id = render_filters.resolve_filter_id(
        str(getattr(props, "media_filter", "NONE") or "NONE"),
        str(getattr(props, "era_pipeline", "") or ""),
    )
    tag = "raw" if filter_id == "NONE" else filter_id

    scene = media_scene()
    source_size = (int(image.size[0]), int(image.size[1]))
    resolution = media_resolution(props, source_size)
    spec = media_spec(props) or render_filters.ERA_PIPELINES["BRYCE_1997"]
    _apply_scene_state(scene, props, resolution, spec)
    label = build_tree(scene, image, props, resolution)
    report["label"] = label
    report["width"], report["height"] = resolution

    frames = _frame_count(image, props) if kind == "VIDEO" else 1
    fps = _source_fps(image)
    mode = str(getattr(props, "media_output_mode", "VIDEO") or "VIDEO")
    if kind == "IMAGE":
        mode = "STILL"

    scene.frame_start = 1
    scene.frame_end = frames
    render = scene.render
    render.use_file_extension = True
    render.image_settings.file_format = "PNG"
    render.image_settings.color_mode = "RGB"
    render.image_settings.color_depth = "8"

    manager = getattr(bpy.context, "window_manager", None)
    if manager is not None:
        try:
            manager.progress_begin(0, max(1, frames))
        except Exception:
            manager = None

    outputs: List[str] = []
    try:
        if mode == "STILL":
            scene.frame_set(1)
            target = os.path.join(output_dir, f"{stem}_{tag}.png")
            render.filepath = target
            _render(scene, write_still=True)
            outputs.append(target)
        elif mode == "SEQUENCE":
            render.filepath = os.path.join(output_dir, f"{stem}_{tag}_")
            if manager is not None:
                for frame in range(1, frames + 1):
                    scene.frame_set(frame)
                    render.filepath = os.path.join(output_dir, f"{stem}_{tag}_{frame:04d}.png")
                    _render(scene, write_still=True)
                    outputs.append(render.filepath)
                    try:
                        manager.progress_update(frame)
                    except Exception:
                        pass
            else:
                _render(scene, write_still=False, animation=True)
                outputs.extend(
                    os.path.join(output_dir, name)
                    for name in sorted(os.listdir(output_dir))
                    if name.startswith(f"{stem}_{tag}_") and name.lower().endswith(".png")
                )
        else:  # VIDEO
            target = os.path.join(output_dir, f"{stem}_{tag}.mp4")
            wrote = _encode_with_blender(scene, os.path.join(output_dir, f"{stem}_{tag}"), fps, frames)
            if wrote:
                if os.path.abspath(wrote) != os.path.abspath(target):
                    try:
                        if os.path.exists(target):
                            os.remove(target)
                        os.replace(wrote, target)
                    except Exception:
                        target = wrote
                outputs.append(target)
            else:
                frames_dir = os.path.join(output_dir, f"{stem}_{tag}_frames")
                os.makedirs(frames_dir, exist_ok=True)
                render.image_settings.file_format = "PNG"
                for frame in range(1, frames + 1):
                    scene.frame_set(frame)
                    render.filepath = os.path.join(frames_dir, f"f_{frame:04d}.png")
                    _render(scene, write_still=True)
                    if manager is not None:
                        try:
                            manager.progress_update(frame)
                        except Exception:
                            pass
                if _encode_with_ffmpeg(frames_dir, "f_%04d.png", fps, target):
                    outputs.append(target)
                    for name in os.listdir(frames_dir):
                        try:
                            os.remove(os.path.join(frames_dir, name))
                        except Exception:
                            pass
                    try:
                        os.rmdir(frames_dir)
                    except Exception:
                        pass
                else:
                    outputs.extend(
                        os.path.join(frames_dir, name) for name in sorted(os.listdir(frames_dir))
                    )
                    report["message"] = "未找到 ffmpeg，已保留无损 PNG 序列"
    finally:
        if manager is not None:
            try:
                manager.progress_end()
            except Exception:
                pass

    report["outputs"] = outputs
    report["frames"] = frames if mode != "STILL" else 1
    report["ok"] = bool(outputs)
    if report["ok"] and not report["message"]:
        report["message"] = f"{report['frames']} 帧 · {resolution[0]}×{resolution[1]} · {label}"
    return report


def preview(context: Any, props: Any) -> Dict[str, Any]:
    """Render only the first frame of the configured media job."""
    mode = str(getattr(props, "media_output_mode", "VIDEO") or "VIDEO")
    if not hasattr(props, "media_output_mode"):
        return {"ok": False, "message": "缺少媒体属性", "outputs": []}
    original = mode
    try:
        props.media_output_mode = "STILL"
        result = stylize(context, props)
    finally:
        try:
            props.media_output_mode = original
        except Exception:
            pass
    return result


def media_summary(props: Any) -> str:
    """One-line state shown in the panel."""
    if props is None:
        return ""
    source = str(getattr(props, "media_input", "") or "")
    if not source:
        return "未选择媒体文件"
    kind = media_kind(source)
    name = os.path.basename(source)
    kind_label = {"VIDEO": "视频", "IMAGE": "图像"}.get(kind, "未知格式")
    filter_id = render_filters.resolve_filter_id(
        str(getattr(props, "media_filter", "NONE") or "NONE"),
        str(getattr(props, "era_pipeline", "") or ""),
    )
    label = render_filters.FILTER_LABELS.get(filter_id, filter_id)
    return f"{kind_label}：{name} → {label}"


def output_summary(props: Any) -> str:
    """The raster / mode line shown under the buttons."""
    mode = str(getattr(props, "media_output_mode", "VIDEO") or "VIDEO")
    mode_label = next((item[1] for item in OUTPUT_MODES if item[0] == mode), mode)
    spec = media_spec(props)
    if spec is None:
        return f"{mode_label} · 直通（无滤镜）"
    fb_w, fb_h = spec.get("fb", (640, 480))
    return f"{mode_label} · 硬件光栅 {int(fb_w)}×{int(fb_h)}"


def ffmpeg_status() -> str:
    """Short status line for the UI."""
    cli = ffmpeg_binary()
    if cli:
        return f"视频编码：Blender 内置 或 ffmpeg CLI（{os.path.basename(cli)}）"
    return "视频编码：仅 Blender 内置（未找到 ffmpeg CLI）"
