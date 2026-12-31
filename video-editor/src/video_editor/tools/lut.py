"""``apply_lut``: give a video the colour look of a ``.cube`` file.

A LUT (lookup table) lists the new colour for a grid of colours. The file is
read and checked here, because FFmpeg rejects common variants without saying
why and accepts invalid numbers. A clean copy, mixed with the original
colours for a lower strength, goes to FFmpeg's ``lut3d`` or ``lut1d``.
"""

from __future__ import annotations

import math
import shutil
from dataclasses import dataclass
from pathlib import Path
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

_MAX_BYTES = 100_000_000
_SIZES = {"LUT_1D_SIZE": (1, 65536), "LUT_3D_SIZE": (3, 129)}  # dimensions, limit
_RANGES = ("DOMAIN_MIN", "DOMAIN_MAX", "LUT_1D_INPUT_RANGE", "LUT_3D_INPUT_RANGE")


@dataclass(frozen=True)
class Lut:
    dimensions: int  # 1: a curve per colour channel; 3: a full colour table
    size: int
    colours: list[tuple[float, float, float]]  # red changes fastest


def read_cube(path: Path) -> Lut:
    """Read and check a ``.cube`` file."""
    if path.suffix.lower() != ".cube":
        raise ToolError(f"lut must be a .cube file, got {path.name}")
    if path.stat().st_size > _MAX_BYTES:
        raise ToolError(f"{path.name} is too large for a LUT")

    def fail(problem: str) -> ToolError:
        return ToolError(f"{path.name} is not a usable LUT: {problem}")

    dimensions = size = 0
    colours: list[tuple[float, float, float]] = []
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    for number, line in enumerate(text.splitlines(), start=1):
        words = line.split()
        if not words or words[0].startswith("#"):
            continue
        keyword = words[0].upper()
        if keyword[0].isalpha() and keyword not in ("NAN", "INF", "INFINITY"):
            if keyword in _SIZES:
                if size:
                    raise fail("it holds two tables, which is not supported")
                dimensions, limit = _SIZES[keyword]
                size = int(words[1]) if len(words) == 2 and words[1].isdecimal() else 0
                if not 2 <= size <= limit:
                    raise fail(f"{keyword} must be between 2 and {limit}")
            elif keyword in _RANGES:
                expected = {"DOMAIN_MIN": {0.0}, "DOMAIN_MAX": {1.0}}.get(
                    keyword, {0.0, 1.0}
                )
                try:
                    found = {float(word) for word in words[1:]}
                except ValueError:
                    found = set()
                if found != expected:
                    raise fail(f"only an input range of 0 to 1 is supported (line {number})")
            # TITLE and keywords of other programs do not change the colours.
            continue
        try:
            red, green, blue = map(float, words)
        except ValueError:
            raise fail(f"line {number} should hold three numbers") from None
        if not all(map(math.isfinite, (red, green, blue))):
            raise fail(f"line {number} holds an invalid number")
        colours.append((red, green, blue))

    if not size:
        raise fail("LUT_3D_SIZE or LUT_1D_SIZE is missing")
    if len(colours) != size**dimensions:
        raise fail(f"it should list {size**dimensions} colours, but has {len(colours)}")
    return Lut(dimensions, size, colours)


def write_cube(lut: Lut, strength: float, path: Path) -> None:
    """Write *lut*, mixed with the original colours, for FFmpeg."""
    size, last = lut.size, lut.size - 1
    lines = [f"LUT_{lut.dimensions}D_SIZE {size}"]
    if strength == 1:
        lines += ["%.6f %.6f %.6f" % colour for colour in lut.colours]
    for index, colour in enumerate(lut.colours if strength != 1 else ()):
        if lut.dimensions == 1:
            position = (index, index, index)
        else:
            position = (index % size, index // size % size, index // size**2)
        lines.append(" ".join(
            f"{value * strength + step / last * (1 - strength):.6f}"
            for value, step in zip(colour, position)
        ))
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


def _untagged_hd(video: dict[str, Any]) -> bool:
    """HD video that does not say how its colours are stored.

    Players take that as BT.709, but FFmpeg would read it as BT.601.
    """
    return "color_space" not in video and (
        max(video["width"], video["height"]) >= 1280
        or min(video["width"], video["height"]) > 576
    )


def register(server: MCPServer) -> None:
    """Register ``apply_lut`` on *server*."""

    @server.tool(
        name="apply_lut",
        title="Apply a LUT",
        description=(
            "Give a video the colour look of a LUT, a .cube file as used by "
            "DaVinci Resolve, Premiere, and cameras. lut is the path of the "
            "file, for example input/resources/other/look.cube. strength "
            "(0-1, default 1) mixes the look with the original colours; "
            "around 0.5 is often enough for a creative look. A LUT expects a "
            "certain kind of footage: one made for log footage (names with "
            "Log, S-Log3, V-Log, C-Log, ...) makes normal video far too "
            "contrasty, and a creative look leaves log footage flat, so check "
            "the result with preview_frames. The audio is kept. The input "
            "must live under input/footage/, input/resources/<category>/, or "
            "output/. Output is a bare filename in output/ (default "
            "<stem>_lut.mp4) and is never overwritten."
        ),
    )
    def apply_lut(
        input: str,
        lut: str,
        strength: float = 1.0,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        if not math.isfinite(strength) or not 0 < strength <= 1:
            raise ToolError(
                f"strength must be above 0 and at most 1, got {strength!r}"
            )
        resolved = _resolve_input(input)
        summary = _probe_summary(resolved)
        if not summary["video"]:
            raise ToolError(f"{resolved.name} has no picture to apply a LUT to")
        lut_path = _resolve_input(lut)
        table = read_cube(lut_path)
        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "lut")
        )

        tmp_dir = _make_tmp_dir()
        try:
            clean = tmp_dir / "lut.cube"
            write_cube(table, strength, clean)
            filters = [
                # 16 bits keep the rounding of the conversions invisible.
                "format=gbrp16le",
                f"lut{table.dimensions}d=file={_quote(clean.as_posix())}",
                "format=yuv420p",
            ]
            if _untagged_hd(summary["video"][0]):
                filters.insert(0, "setparams=colorspace=bt709")
            _run_ffmpeg_or_raise([
                "-hide_banner", "-loglevel", "error", "-n",
                "-i", str(resolved),
                "-vf", ",".join(filters),
                "-map", "0:v:0", "-map", "0:a:0?",
                *_VIDEO_ARGS, *_AUDIO_ARGS, *_FASTSTART, str(out_path),
            ])
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        result = _render_result(resolved, out_path, tool="apply_lut")
        result["lut"] = _rel(lut_path)
        result["strength"] = strength
        return result
