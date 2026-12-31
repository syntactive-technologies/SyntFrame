"""``replace_background``: put another picture or video behind a subject that
was filmed in front of a green or blue screen.

FFmpeg's ``chromakey`` decides per pixel whether it is screen, which leaves
coloured fringes and loses hair. Here the share of screen in every pixel is
calculated instead: how much its green exceeds its red and blue, compared with
the bare screen. That much screen colour is taken out, and the same share of
the new background is added:

    result = (pixel without its screen colour) + share * background

Both parts depend only on the colour of the pixel, so they are written as
lookup tables, which FFmpeg applies quickly.
"""

from __future__ import annotations

import math
import shutil
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .captions import _make_tmp_dir, _quote
from .common import (
    _AUDIO_ARGS,
    _FASTSTART,
    _VIDEO_ARGS,
    _probe_summary,
    _rel,
    _render_result,
    _resolve_input,
    _resolve_output,
    _run_ffmpeg_or_raise,
)
from .effects import _default_name
from .lut import Lut, _untagged_hd, write_cube

_CHANNELS = {"green": 1, "blue": 2}
_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".bmp")

_SAMPLES = 5  # frames looked at to find the screen
_SAMPLE_WIDTH = 160
_MIN_EXCESS = 25  # of 255: less is not a coloured screen
_MIN_SATURATION = 0.2
_MIN_COVERAGE = 0.05  # of the picture

_TABLE_SIZE = 65
_OPAQUE_BELOW = 0.05  # smaller shares of screen are noise in the subject


@dataclass(frozen=True)
class Screen:
    name: str
    colour: tuple[float, float, float]  # typical, 0-255
    clean: float  # excess that nearly all of the bare screen reaches


def _excess(pixel: tuple[float, ...], channel: int) -> float:
    """How much *channel* exceeds the stronger of the other two."""
    return pixel[channel] - max(pixel[:channel] + pixel[channel + 1:])


def find_screen(pixels: list[tuple[int, int, int]], wanted: str) -> Screen:
    """Find the green or blue screen among sampled *pixels*."""
    names = _CHANNELS if wanted == "auto" else (wanted,)
    found: list[tuple[int, str, list[tuple[int, int, int]]]] = []
    for name in names:
        channel = _CHANNELS[name]
        coloured = [
            pixel for pixel in pixels
            if _excess(pixel, channel)
            > max(_MIN_EXCESS, _MIN_SATURATION * pixel[channel])
        ]
        found.append((len(coloured), name, coloured))
    count, name, coloured = max(found)
    if count < _MIN_COVERAGE * len(pixels):
        raise ToolError(
            f"no {'green or blue' if wanted == 'auto' else wanted} screen found "
            "in this video"
        )
    channel = _CHANNELS[name]
    typical = median(_excess(pixel, channel) for pixel in coloured)
    # Leave out edges and faintly coloured things.
    bare = [pixel for pixel in coloured if _excess(pixel, channel) > typical / 2]
    excesses = sorted(_excess(pixel, channel) for pixel in bare)
    red, green, blue = (median(pixel[i] for pixel in bare) for i in range(3))
    return Screen(name, (red, green, blue), excesses[len(excesses) // 20])


def key_tables(screen: Screen, tolerance: float) -> tuple[Lut, Lut]:
    """The subject without the screen, and the share of screen."""
    channel = _CHANNELS[screen.name]
    full = max(_excess(screen.colour, channel), 1.0)
    # From half to twice the measured level; 0.9 leaves room for noise.
    clean = max(screen.clean * 0.9 * 2 ** (1 - 2 * tolerance), 1.0)
    steps = [255 * i / (_TABLE_SIZE - 1) for i in range(_TABLE_SIZE)]
    screen_red, screen_green, screen_blue = screen.colour
    subject, shares = [], []
    # Over 270,000 colours, so this is written for speed.
    for blue in steps:
        for green in steps:
            for red in steps:
                if channel == 1:
                    excess = green - (red if red > blue else blue)
                else:
                    excess = blue - (red if red > green else green)
                if excess <= 0:
                    shares.append((0.0, 0.0, 0.0))
                    subject.append((red / 255, green / 255, blue / 255))
                    continue
                share = (excess / clean - _OPAQUE_BELOW) / (1 - _OPAQUE_BELOW)
                if share >= 1:
                    shares.append((1.0, 1.0, 1.0))
                    subject.append((0.0, 0.0, 0.0))
                    continue
                share = max(share, 0.0)
                shares.append((share, share, share))
                amount = excess / full
                # A share above the measured amount (a dark screen counts as
                # bare) must dim the subject as well, or the sum is too bright.
                keep = (1 - share) / (1 - amount) if amount < share else 1.0
                subject.append((
                    max(red - amount * screen_red, 0.0) * keep / 255,
                    max(green - amount * screen_green, 0.0) * keep / 255,
                    max(blue - amount * screen_blue, 0.0) * keep / 255,
                ))
    return Lut(3, _TABLE_SIZE, subject), Lut(3, _TABLE_SIZE, shares)


def _to_rgb(video: dict[str, Any], image: bool = False) -> str:
    """Filters that turn a decoded picture into 16-bit RGB with exact colours."""
    # Untagged HD video is BT.709; JPEG images are BT.601 at any size.
    hd = not image and _untagged_hd(video)
    tagged = "setparams=colorspace=bt709," if hd else ""
    return f"{tagged}scale=flags=bicubic+accurate_rnd+full_chroma_int,format=gbrp16le"


def _sample(
    source: Path, video: dict[str, Any], duration: float, tmp_dir: Path
) -> list[tuple[int, int, int]]:
    """Pixels of a few small frames spread over the video."""
    pixels: list[tuple[int, int, int]] = []
    for index in range(_SAMPLES):
        raw = tmp_dir / f"sample{index}.rgb"
        _run_ffmpeg_or_raise([
            "-hide_banner", "-loglevel", "error",
            "-ss", f"{duration * (index + 0.5) / _SAMPLES:.3f}", "-i", str(source),
            "-map", "0:v:0", "-frames:v", "1",
            "-vf", f"{_to_rgb(video)},scale={_SAMPLE_WIDTH}:-2:flags=area,format=rgb24",
            "-f", "rawvideo", str(raw),
        ])
        if raw.exists():
            data = raw.read_bytes()
            pixels += zip(data[::3], data[1::3], data[2::3])
    if not pixels:
        raise ToolError(f"could not read the picture of {source.name}")
    return pixels


def register(server: MCPServer) -> None:
    """Register ``replace_background`` on *server*."""

    @server.tool(
        name="replace_background",
        title="Replace a green screen",
        description=(
            "Replace the green or blue screen behind a subject with another "
            "picture or video. The colour of the screen is measured, so "
            "uneven light is fine. background is an image or a video; it "
            "fills the frame (the edges may be cropped), repeats when it is "
            "too short, and its sound is not used. screen is auto (default), "
            "green, or blue. tolerance (0-1, default 0.5): raise it when "
            "parts of the screen stay visible, lower it when the subject "
            "becomes see-through or fine hair disappears. Things in the "
            "subject with the colour of the screen become see-through too, "
            "and things beside the screen stay visible: crop them off first "
            "with crop_video. Check the result with preview_frames. The sound "
            "of the input is kept. Files must live under input/footage/, "
            "input/resources/<category>/, or output/. Output is a bare "
            "filename in output/ (default <stem>_background.mp4) and is never "
            "overwritten."
        ),
    )
    def replace_background(
        input: str,
        background: str,
        screen: str = "auto",
        tolerance: float = 0.5,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        if screen not in ("auto", *_CHANNELS):
            raise ToolError(f"screen must be auto, green, or blue, got {screen!r}")
        if not math.isfinite(tolerance) or not 0 <= tolerance <= 1:
            raise ToolError(f"tolerance must be between 0 and 1, got {tolerance!r}")
        resolved = _resolve_input(input)
        summary = _probe_summary(resolved)
        duration = summary["format"].get("duration_seconds")
        if not summary["video"] or not duration:
            raise ToolError(f"{resolved.name} is not a video")
        back_path = _resolve_input(background)
        back_summary = _probe_summary(back_path)
        if not back_summary["video"]:
            raise ToolError(f"{back_path.name} has no picture to use as background")
        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "background")
        )

        video, back = summary["video"][0], back_summary["video"][0]
        width, height = video["width"], video["height"]
        if video.get("rotation", 0) % 180:
            width, height = height, width
        width, height = width // 2 * 2, height // 2 * 2
        rate = video.get("fps_rational") or "25"

        tmp_dir = _make_tmp_dir()
        try:
            found = find_screen(_sample(resolved, video, duration, tmp_dir), screen)
            paths = tmp_dir / "subject.cube", tmp_dir / "share.cube"
            for table, path in zip(key_tables(found, tolerance), paths):
                write_cube(table, 1.0, path)
            subject, share = (_quote(path.as_posix()) for path in paths)
            image = back_path.suffix.lower() in _IMAGE_SUFFIXES
            repeat = (
                ["-f", "image2", "-pattern_type", "none", "-loop", "1",
                 "-framerate", rate]
                if image
                else ["-stream_loop", "-1"]
            )
            _run_ffmpeg_or_raise([
                "-hide_banner", "-loglevel", "error", "-n",
                "-i", str(resolved), *repeat, "-i", str(back_path),
                "-filter_complex",
                f"[0:v:0]{_to_rgb(video)},crop={width}:{height}:0:0,setsar=1,"
                "split[a][b];"
                f"[a]lut3d=file={subject}[subject];"
                f"[b]lut3d=file={share}[share];"
                f"[1:v:0]fps={rate},{_to_rgb(back, image)},"
                f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},setsar=1,format=gbrp16le[back];"
                "[share][back]blend=all_mode=multiply:shortest=1[behind];"
                "[subject][behind]blend=all_mode=addition:shortest=1,"
                "scale=out_color_matrix=bt709:out_range=tv:"
                "flags=accurate_rnd+full_chroma_int,format=yuv420p[out]",
                "-map", "[out]", "-map", "0:a:0?",
                *_VIDEO_ARGS, "-colorspace", "bt709",
                *_AUDIO_ARGS, *_FASTSTART, str(out_path),
            ])
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        result = _render_result(
            resolved, out_path, sources=[resolved, back_path],
            tool="replace_background",
        )
        result["background"] = _rel(back_path)
        result["screen"] = found.name
        result["screen_color"] = "#" + "".join(
            f"{round(value):02x}" for value in found.colour
        )
        result["tolerance"] = tolerance
        return result
