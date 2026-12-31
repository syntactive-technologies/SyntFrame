"""``stabilize_video``: smooth out camera shake.

Two passes with FFmpeg's vid.stab filters: the first measures how the picture
moves, the second moves every frame to follow a smooth path and zooms in to
hide the edges. Without a limit, footage the filter misreads (leaves close to
the lens, say) is zoomed in by more than half and shakes more than before, so
the correction is limited, and the remaining shake is measured and reported.
"""

from __future__ import annotations

import math
import re
import shutil
from pathlib import Path
from statistics import fmean, median
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .captions import _make_tmp_dir, _quote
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
from .effects import _default_name

_MAX_SMOOTHNESS = 5.0
_MAX_ZOOM = 50.0
_MAX_SHIFT = 500  # pixels; limit of the filter
_MAX_ANGLE = 0.05  # radians, about 3 degrees
_MEASURE_WIDTH = 640

# vid.stab aborts the whole process on odd sizes.
_EVEN = "crop=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p"


def _detect_options() -> str:
    """Options for vidstabdetect; raises when this FFmpeg does not have it."""
    listing = _run_ffmpeg_or_raise(["-hide_banner", "-h", "filter=vidstabdetect"])
    if "shakiness" not in listing:
        raise ToolError(
            "this FFmpeg build cannot stabilize: it lacks the vid.stab filters "
            "(libvidstab). Install a full build of FFmpeg."
        )
    # Newer builds write a binary file unless asked for text.
    return "shakiness=8" + (":fileformat=ascii" if "fileformat" in listing else "")


def _shake(path: Path, fps: float) -> float:
    """How far the picture typically is from a smooth path, in percent of its
    width.

    The smooth path is the average over half a second, so a steady pan counts
    as zero. The median keeps cuts from mattering.
    """
    x = y = 0.0
    points = [(x, y)]
    for line in path.read_text(encoding="ascii", errors="replace").splitlines():
        fields = [
            (int(dx), int(dy))
            for dx, dy in re.findall(r"LM (-?\d+) (-?\d+) ", line)
        ]
        if not line.startswith("Frame") or not fields:
            continue
        # The motion most of the picture agrees on. Averaging the fields near
        # the median is finer than the whole pixels of a single field.
        middle = median(dx for dx, _ in fields), median(dy for _, dy in fields)
        agreeing = [
            field for field in fields
            if abs(field[0] - middle[0]) <= 2 and abs(field[1] - middle[1]) <= 2
        ] or [middle]
        x += fmean(dx for dx, _ in agreeing)
        y += fmean(dy for _, dy in agreeing)
        points.append((x, y))

    reach = max(1, round(fps / 4))
    distances = []
    for index in range(reach, len(points) - reach):
        around = points[index - reach:index + reach + 1]
        smooth = fmean(p[0] for p in around), fmean(p[1] for p in around)
        distances.append(math.dist(points[index], smooth))
    return median(distances) / _MEASURE_WIDTH * 100 if distances else 0.0


def register(server: MCPServer) -> None:
    """Register ``stabilize_video`` on *server*."""

    @server.tool(
        name="stabilize_video",
        title="Stabilize video",
        description=(
            "Smooth out camera shake, for example in handheld footage. The "
            "picture is zoomed in slightly to hide the moving edges. "
            "smoothness (seconds, 0.1-5, default 1) is how slowly the camera "
            "may still move: higher is steadier, but follows quick pans less "
            "well. max_zoom (percent, 1-50, default 18) limits how much of "
            "the edges may be lost; strong shake needs more. The result "
            "reports shake_before and shake_after (how far the picture is off "
            "a smooth path, in percent of its width): if shake_after is not "
            "clearly lower, stabilizing did not help, so keep the original. "
            "That can happen when something close to the lens or moving fills "
            "the frame. Blur caused by the shake stays. This takes longer "
            "than playing the video, so trim long footage first, but add "
            "captions and other effects afterwards. The input must live under "
            "input/footage/, input/resources/<category>/, or output/. Output "
            "is a bare filename in output/ (default <stem>_stabilized.mp4) "
            "and is never overwritten."
        ),
    )
    def stabilize_video(
        input: str,
        smoothness: float = 1.0,
        max_zoom: float = 18.0,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        for name, value, low, high in (
            ("smoothness", smoothness, 0.1, _MAX_SMOOTHNESS),
            ("max_zoom", max_zoom, 1.0, _MAX_ZOOM),
        ):
            if not math.isfinite(value) or not low <= value <= high:
                raise ToolError(
                    f"{name} must be between {low:g} and {high:g}, got {value!r}"
                )
        resolved = _resolve_input(input)
        summary = _probe_summary(resolved)
        if not summary["video"]:
            raise ToolError(f"{resolved.name} has no picture to stabilize")
        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "stabilized")
        )
        detect = _detect_options()

        video = summary["video"][0]
        fps = video.get("fps") or 25
        frames = max(1, round(smoothness * fps))
        # Shifting by s pixels takes a zoom of 2s / side to hide the edge.
        side = min(video["width"], video["height"])
        shift = min(max(1, int(side * max_zoom / 200)), _MAX_SHIFT)

        tmp_dir = _make_tmp_dir()
        try:
            motion, before, after = (
                tmp_dir / f"{name}.trf" for name in ("motion", "before", "after")
            )

            def measure(path: Path) -> str:
                return (
                    f"scale={_MEASURE_WIDTH}:-2,vidstabdetect="
                    f"result={_quote(path.as_posix())}:{detect},nullsink"
                )

            start = ["-hide_banner", "-loglevel", "error", "-n", "-i", str(resolved)]
            _run_ffmpeg_or_raise([
                *start, "-filter_complex",
                f"[0:v:0]{_EVEN},split[full][small];"
                f"[full]vidstabdetect=result={_quote(motion.as_posix())}:{detect}[out];"
                f"[small]{measure(before)}",
                "-map", "[out]", "-f", "null", "-",
            ])
            _run_ffmpeg_or_raise([
                *start, "-filter_complex",
                f"[0:v:0]{_EVEN},vidstabtransform="
                f"input={_quote(motion.as_posix())}:smoothing={frames}:"
                f"maxshift={shift}:maxangle={_MAX_ANGLE},split[out][small];"
                f"[small]{measure(after)}",
                "-map", "[out]", "-map", "0:a:0?",
                *_VIDEO_ARGS, *_AUDIO_ARGS, *_FASTSTART, str(out_path),
            ])
            shake_before, shake_after = _shake(before, fps), _shake(after, fps)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        result = _render_result(resolved, out_path, tool="stabilize_video")
        result["smoothness"] = smoothness
        result["max_zoom"] = max_zoom
        result["shake_before"] = round(shake_before, 2)
        result["shake_after"] = round(shake_after, 2)
        return result
