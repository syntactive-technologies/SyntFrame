"""``reframe_video``: turn a video into another shape, such as 9:16 for phones.

Either a part of the picture is cut out, which can move to follow the subject,
or the whole picture is shown on a blurred copy of itself.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .common import (
    _AUDIO_ARGS,
    _FASTSTART,
    _VIDEO_ARGS,
    _probe_summary,
    _render_result,
    _resolve_input,
    _resolve_output,
    _run_ffmpeg_or_raise,
)
from .cut_points import _number
from .effects import _default_name

_MODES = ("crop", "blur")
_MAX_POINTS = 200
_SHRINK = 8  # the background is blurred at a smaller size, which is faster
_BLUR = 0.03  # of the shorter side
_DIM = 0.7  # brightness of the background


@dataclass(frozen=True)
class Point:
    """From *time* on, look at (x, y), getting there in *move* seconds."""

    time: float
    x: float
    y: float
    move: float


def _shape(aspect: str) -> Fraction:
    match = re.fullmatch(r"\s*(\d{1,4})\s*:\s*(\d{1,4})\s*", str(aspect))
    if match and int(match[1]) and int(match[2]):
        ratio = Fraction(int(match[1]), int(match[2]))
        if Fraction(1, 4) <= ratio <= 4:
            return ratio
    raise ToolError(
        f"aspect must be width:height, such as 9:16, 4:5 or 1:1, from 1:4 to "
        f"4:1; got {aspect!r}"
    )


def _even(value: Fraction) -> int:
    return max(2 * round(value / 2), 2)


def parse_points(raw: Any, x: float, y: float, duration: float | None) -> list[Point]:
    """Validate focus points; the first one returned is the starting position."""
    points = [Point(0.0, x, y, 0.0)]
    if raw is None:
        return points
    if not isinstance(raw, list) or len(raw) > _MAX_POINTS:
        raise ToolError(f"focus_points must be a list of at most {_MAX_POINTS} points")
    for index, item in enumerate(raw):
        label = f"focus_points[{index}]"
        if not isinstance(item, dict) or "time" not in item:
            raise ToolError(f"{label} must be an object with a 'time'")
        unknown = set(item) - {"time", "x", "y", "move"}
        if unknown:
            raise ToolError(
                f"{label} has unknown field(s): {', '.join(sorted(unknown))}. "
                "Supported: time, x, y, move."
            )
        previous = points[-1]
        values = {"x": previous.x, "y": previous.y, "move": 0.0, **item}
        for name, value in values.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ToolError(f"{label}.{name} must be a number, got {value!r}")
        point = Point(
            _number(values["time"], f"{label}.time", 0, 1e6),
            _number(values["x"], f"{label}.x", 0, 1),
            _number(values["y"], f"{label}.y", 0, 1),
            _number(values["move"], f"{label}.move", 0, 60),
        )
        if duration is not None and point.time >= duration:
            raise ToolError(
                f"{label}.time ({point.time:g}) is beyond the end of the video "
                f"({duration:g}s)"
            )
        if index and point.time < previous.time + max(previous.move, 1e-3):
            raise ToolError(
                f"{label}.time ({point.time:g}) must come after the point before "
                f"it has been reached ({previous.time + previous.move:g}s)"
            )
        points.append(point)
    return points


def _position(points: list[Point], axis: str, half_frame: float) -> str:
    """FFmpeg expression for where to look at time t, from 0 to 1.

    A tree of comparisons, because FFmpeg limits how deep expressions nest.
    """
    def leaf(index: int) -> str:
        point = points[index]
        end = getattr(point, axis)
        start = getattr(points[index - 1], axis) if index else end
        if not point.move or start == end:
            return f"{end:.6f}"
        # Start and stop gently.
        share = f"clip((t-{point.time:.6f})/{point.move:.6f},0,1)"
        return f"({start:.6f}+{end - start:.6f}*st(0,{share})*ld(0)*(3-2*ld(0)))"

    def tree(low: int, high: int) -> str:
        if low == high:
            return leaf(low)
        middle = (low + high + 1) // 2
        # Times are often rounded, and may be just after their own frame.
        edge = points[middle].time - half_frame
        return f"if(lt(t,{edge:.6f}),{tree(low, middle - 1)},{tree(middle, high)})"

    return tree(0, len(points) - 1)


def _is_hd(width: int, height: int) -> bool:
    return max(width, height) >= 1280 or min(width, height) > 576


def _matrix(video: dict[str, Any], width: int, height: int) -> str:
    """Options for ``scale`` that keep the colours of a video without colour tags.

    Players then go by the size: BT.709 for HD, and BT.601 for anything smaller.
    """
    before, after = _is_hd(video["width"], video["height"]), _is_hd(width, height)
    if "color_space" in video or before == after:
        return ""
    names = {True: "bt709", False: "bt601"}
    return f":in_color_matrix={names[before]}:out_color_matrix={names[after]}"


def register(server: MCPServer) -> None:
    """Register ``reframe_video`` on *server*."""

    @server.tool(
        name="reframe_video",
        title="Reframe video",
        description=(
            "Turn a video into another shape, for example a wide video into a "
            "vertical one for phones. aspect is width:height (default 9:16; "
            "also 4:5, 1:1, 16:9 and others). mode 'crop' (default) fills the "
            "frame with a part of the picture; 'blur' shows the whole picture "
            "on a blurred copy of itself. For a crop, focus_x and focus_y "
            "(0-1, default 0.5, the centre) are the point of the source to "
            "keep in the middle, as far as the edges allow. To follow a "
            "subject, focus_points lists {time, x, y, move}: from time "
            "(seconds) on, look at x, y. move (seconds, default 0) makes it "
            "pan there; without it the view jumps, which suits a shot change. "
            "An omitted x or y stays as it was. Look at the video first with "
            "preview_frames, and get the times of shot changes from "
            "find_cut_points. resolution (240-2160, default 1080) is the "
            "shorter side of the result, so 9:16 gives 1080x1920. Add titles "
            "and captions afterwards, so they fit the new shape. The input "
            "must live under input/footage/, input/resources/<category>/, or "
            "output/. Output is a bare filename in output/ (default "
            "<stem>_reframed.mp4) and is never overwritten."
        ),
    )
    def reframe_video(
        input: str,
        aspect: str = "9:16",
        mode: str = "crop",
        focus_x: float = 0.5,
        focus_y: float = 0.5,
        focus_points: list[dict[str, Any]] | None = None,
        resolution: int = 1080,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        ratio = _shape(aspect)
        if mode not in _MODES:
            raise ToolError(f"mode must be one of {', '.join(_MODES)}, got {mode!r}")
        focus_x = _number(focus_x, "focus_x", 0, 1)
        focus_y = _number(focus_y, "focus_y", 0, 1)
        side = _even(Fraction(_number(resolution, "resolution", 240, 2160)))
        if mode == "blur" and (focus_points or (focus_x, focus_y) != (0.5, 0.5)):
            raise ToolError(
                "mode 'blur' shows the whole picture, so it takes no focus_x, "
                "focus_y or focus_points"
            )
        resolved = _resolve_input(input)
        summary = _probe_summary(resolved)
        if not summary["video"]:
            raise ToolError(f"{resolved.name} has no picture to reframe")
        video = summary["video"][0]
        points = parse_points(
            focus_points, focus_x, focus_y, summary["format"].get("duration_seconds")
        )
        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "reframed")
        )
        if ratio <= 1:
            width, height = side, _even(side / ratio)
        else:
            width, height = _even(side * ratio), side

        # Pixels that are not square, as on DVDs, are made square first.
        square = "[0:v:0]scale=trunc(iw*sar/2)*2:ih,setsar=1"
        matrix = _matrix(video, width, height)
        cover = "force_original_aspect_ratio=increase:force_divisible_by=2"
        if mode == "crop":
            half_frame = 0.5 / (video.get("fps") or 25)
            x, y = (_position(points, axis, half_frame) for axis in "xy")
            graph = (
                f"{square},scale={width}:{height}:{cover}{matrix},"
                f"crop={width}:{height}"
                f":x='clip({x}*iw-ow/2,0,iw-ow)':y='clip({y}*ih-oh/2,0,ih-oh)',"
                "setsar=1,format=yuv420p[out]"
            )
        else:
            small = (_even(Fraction(width, _SHRINK)), _even(Fraction(height, _SHRINK)))
            graph = (
                f"{square},split[a][b];"
                f"[a]scale={small[0]}:{small[1]}:{cover}{matrix},"
                f"crop={small[0]}:{small[1]},format=yuv420p,"
                f"gblur=sigma={min(small) * _BLUR:.3f},"
                f"lutyuv=y=16+(val-16)*{_DIM},"
                f"scale={width}:{height}:flags=bicubic,setsar=1[back];"
                f"[b]scale={width}:{height}:force_original_aspect_ratio=decrease"
                f":force_divisible_by=2{matrix},setsar=1,format=yuv420p[front];"
                "[back][front]overlay=(W-w)/2:(H-h)/2,format=yuv420p[out]"
            )
        _run_ffmpeg_or_raise([
            "-hide_banner", "-loglevel", "error", "-n", "-i", str(resolved),
            "-filter_complex", graph, "-map", "[out]", "-map", "0:a:0?",
            *_VIDEO_ARGS, *_AUDIO_ARGS, *_FASTSTART, str(out_path),
        ])
        result = _render_result(resolved, out_path, tool="reframe_video")
        result.update({"mode": mode, "width": width, "height": height})
        return result
