"""Freeze-frame annotation (``annotate_video``).

One call plays to a timestamp, freezes the frame, mutes its colours, draws a
circle or arrow onto it as if by hand, shows an optional label, and resumes
playback. The freeze itself, its timing and its audio are in ``freeze.py``.

The marker is drawn from a distance function (``geq``), so it has clean edges
at any size and needs no image assets. ``geq`` is slow, so it works on a canvas
just large enough for the marker, and only while the marker is being drawn.
"""

from __future__ import annotations

import math
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import timing
from .captions import (
    _check_color,
    _make_tmp_dir,
    _resolve_font,
    _wrap_text,
)
from .common import _resolve_input, _resolve_output
from .drawn_text import Pen, _quote, blocks, breaks_show
from .effects import _default_name
from .freeze import Freeze, in_range, plan_freeze, render_freeze

_MARKERS = ("circle", "arrow")
_MAX_TEXT_CHARS = 100
_WRAP_CHARS = 24

# Timing: the marker takes this share of the freeze to draw, and colours,
# marker and label ease in and out over the fade.
_DRAW_SHARE, _MAX_DRAW = 0.3, 0.8
_FADE_SHARE, _MAX_FADE = 0.15, 0.3

# Sizes as fractions of the frame's shorter side.
_STROKE = 0.009
_OUTLINE = 0.0025
_HEAD_LENGTH, _HEAD_WIDTH = 0.05, 0.022  # width is measured from the axis
_GAP = 0.02
_FONT_SIZE = 0.055

# Direction from the arrow's tip to its tail (a unit vector).
_ARROW_X, _ARROW_Y = 0.8, 0.6


# The drawing canvas stores distance in gray levels, 128 being the edge.
_LEVELS_PER_PIXEL = 16


@dataclass(frozen=True)
class _Marker:
    """A marker on its own small canvas, with the target at (dx, dy)."""

    width: int
    height: int
    dx: int
    dy: int
    distance: str  # geq expression: signed pixels from the marker's edge


def _toward_centre(position: float) -> int:
    return 1 if position <= 0.5 else -1


def _circle(size: float, side: int, drawn: str) -> _Marker:
    """A ring drawn clockwise from the top."""
    radius, stroke = size * side / 2, _STROKE * side
    canvas = 2 * math.ceil(radius + stroke + _OUTLINE * side + 2)
    dx = dy = canvas // 2
    x, y = f"(X+0.5-{dx})", f"(Y+0.5-{dy})"
    ring = f"abs(hypot({x},{y})-{radius:.3f})-{stroke / 2:.3f}"
    # Angle from the top, 0-1, against a front that ends just past a full turn.
    angle = f"mod(atan2({x},-{y})/(2*PI)+1,1)"
    front = f"({angle}-1.02*{drawn})*{2 * math.pi * radius:.3f}"
    return _Marker(canvas, canvas, dx, dy, f"max({ring},{front})")


def _arrow(size: float, side: int, drawn: str, right: int, down: int) -> _Marker:
    """An arrow growing from its tail; (right, down) is where the tail lies."""
    length, gap, stroke = size * side, _GAP * side, _STROKE * side
    head, half = _HEAD_LENGTH * side, _HEAD_WIDTH * side
    margin = math.ceil(half + _OUTLINE * side + 2)
    width = math.ceil((gap + length) * _ARROW_X) + 2 * margin
    height = math.ceil((gap + length) * _ARROW_Y) + 2 * margin
    dx = margin if right > 0 else width - margin
    dy = margin if down > 0 else height - margin
    x, y = f"(X+0.5-{dx})", f"(Y+0.5-{dy})"
    ux, uy = right * _ARROW_X, down * _ARROW_Y
    # ld(1): distance behind the moving tip; ld(2): distance off the axis.
    along = f"({x}*{ux:.3f}+{y}*{uy:.3f}-{gap:.3f})"
    slope = head / math.hypot(head, half)
    shaft = (
        f"max(ld(2)-{stroke / 2:.3f},"
        f"max({head * 0.9:.3f}-ld(1),{along}-{length:.3f}))"
    )
    tip = f"max((ld(2)-{half / head:.6f}*ld(1))*{slope:.6f},ld(1)-{head:.3f})"
    return _Marker(width, height, dx, dy, (
        f"st(1,{along}-{max(length - head, 0):.3f}*(1-{drawn}));"
        f"st(2,abs({y}*{ux:.3f}-{x}*{uy:.3f}));"
        f"min({shaft},{tip})"
    ))


def _label_position(
    marker: str, x: float, y: float, size: float, side: int
) -> tuple[str, str]:
    """drawtext x/y placing the label beside the marker, inside the frame."""
    pad = 2 * _GAP * side
    right, down = _toward_centre(x), _toward_centre(y)
    if marker == "arrow":
        # Continue from the tail, away from the target.
        reach = (_GAP + size) * side
        edge = f"{x:.6f}*w+{right * (reach * _ARROW_X + pad):.3f}"
        left = edge if right > 0 else f"{edge}-text_w"
        top = f"{y:.6f}*h+{down * reach * _ARROW_Y:.3f}-text_h/2"
    else:
        # Below a target in the upper half, above one in the lower half.
        left = f"{x:.6f}*w-text_w/2"
        edge = f"{y:.6f}*h+{down * (size * side / 2 + pad):.3f}"
        top = edge if down > 0 else f"{edge}-text_h"
    return (
        f"max({pad:.3f},min({left},w-text_w-{pad:.3f}))",
        f"max({pad:.3f},min({top},h-text_h-{pad:.3f}))",
    )


def _label_font(font: str | None) -> Path | None:
    """The requested font, else Arial, else None for FFmpeg's own default."""
    if font is not None:
        return _resolve_font(font, "font")
    try:
        return _resolve_font("arial", "font")
    except ToolError:
        return None  # no font lookup on this machine


def _label_filter(
    text_path: Path, font: Path | None, position: tuple[str, str],
    side: int, alpha: str,
) -> str:
    size = max(round(_FONT_SIZE * side), 8)

    def drawn(path: Path, x: str, y: str, *options: str) -> str:
        parts = [
            f"textfile={_quote(path.as_posix())}", "expansion=none",
            f"fontsize={size}", f"x='{x}'", f"y='{y}'", f"alpha='{alpha}'", *options,
        ]
        if font is not None:
            parts.insert(0, f"fontfile={_quote(font.as_posix())}")
        return "drawtext=" + ":".join(parts)

    white = "fontcolor=white"
    box = ["box=1", "boxcolor=black@0.6", f"boxborderw={max(round(_GAP * side / 2), 2)}"]
    x, y = position
    text = "\n".join(text_path.read_text(encoding="utf-8").splitlines())
    if "\n" not in text or not breaks_show(font, text_path.parent):
        return drawn(text_path, x, y, white, *box, "text_align=C")
    pen = Pen(font, text_path.parent)
    block = blocks(pen, [text], size)[text]
    return ",".join([
        drawn(
            pen.store(block.widest), block.x(x, 0),
            y.replace("text_h", str(block.height)),
            "fontcolor=black@0", *box, "y_align=font", f"boxh={block.height}",
        ),
        *(
            drawn(pen.store(line), block.x(x, 0.5), block.y(y, index),
                  white, "y_align=font")
            for index, line in enumerate(block.lines) if line
        ),
    ])


def _effect(
    plan: Freeze, *, marker: str, x: float, y: float, size: float,
    color: str, saturation: float, text_path: Path | None, font: Path | None,
) -> list[str]:
    draw = plan.frame_count(min(plan.duration * _DRAW_SHARE, _MAX_DRAW))
    fade = plan.frame_count(min(plan.duration * _FADE_SHARE, _MAX_FADE))
    fade_s, side = float(fade / plan.rate), plan.short_side
    # Everything has faded out again by the frame playback resumes on.
    leaving = f"({plan.duration:.6f}-t)/{fade_s:.6f}"

    muted = f"clip(min(t/{fade_s:.6f},{leaving}),0,1)"
    # Smoothstep over the drawing frames; N is 0 on the first one.
    step = f"((N+1)/{draw})"
    drawn = f"({step}*{step}*(3-2*{step}))"
    if marker == "circle":
        art = _circle(size, side, drawn)
    else:
        art = _arrow(size, side, drawn, _toward_centre(x), _toward_centre(y))
    label = ""
    if text_path is not None:
        shown = float(draw / plan.rate)
        label = "," + _label_filter(
            text_path, font, _label_position(marker, x, y, size, side), side,
            f"clip(min((t-{shown:.6f})/{fade_s:.6f},{leaving}),0,1)",
        )
    canvas = f"s={art.width}x{art.height}:r={timing.format_rate(plan.rate)}"
    at = f"x='round({x:.6f}*W)-{art.dx}':y='round({y:.6f}*H)-{art.dy}'"
    scale = _LEVELS_PER_PIXEL

    def layer(name: str, paint: str, grow: float) -> list[str]:
        """*paint* covering the marker, widened by *grow* pixels."""
        # One pixel of anti-aliasing, centred on the edge.
        alpha = f"clip(255*(0.5+{grow:.3f}-(val-128)/{scale}),0,255)"
        return [
            f"color=c={_quote(paint)}:{canvas},trim=end_frame=1,"
            f"format=yuv444p,{plan.hold()}[{name}_paint]",
            f"[{name}_shape]lut=y='{alpha}'[{name}_alpha]",
            f"[{name}_paint][{name}_alpha]alphamerge,"
            f"fade=t=out:s={plan.frames - fade}:n={fade}:alpha=1[{name}]",
        ]

    return [
        f"[frame]{plan.hold()},hue=s='1-{1 - saturation:.6f}*{muted}'[frozen]",
        # geq is slow: draw only the frames that change, then hold the last.
        f"color=c=black:{canvas},trim=end_frame=1,format=gray,{plan.hold(draw)},"
        f"geq=lum='st(0,{art.distance});clip(128+{scale}*ld(0),0,255)',"
        f"loop=loop={plan.frames - draw}:size=1:start={draw - 1},"
        f"{plan.renumber()},split[outline_shape][ink_shape]",
        # A dark outline keeps the marker readable on its own colour.
        *layer("outline", "black", max(_OUTLINE * side, 1)),
        *layer("ink", color, 0),
        f"[frozen][outline]overlay={at}:format=yuv444[outlined]",
        f"[outlined][ink]overlay={at}:format=yuv444{label}[effect]",
    ]


def register(server: MCPServer) -> None:
    """Register the annotation tool on *server*."""

    @server.tool(
        name="annotate_video",
        title="Annotate freeze-frame",
        description=(
            "Point something out on a freeze-frame, in one call: play to "
            "time_seconds, freeze that frame, mute its colours, draw an "
            "animated circle around a point or an arrow to it, show an "
            "optional text label beside it, then resume normal playback from "
            "the same moment. The output is freeze_duration seconds longer "
            "than the input; audio is silent during the freeze and stays in "
            "sync. x and y are the point as fractions of the frame (0,0 top "
            "left, 1,1 bottom right); use extract_thumbnail at the same time "
            "to locate it. marker: 'circle' (default) or 'arrow'. "
            "marker_size (0.05-0.8, default 0.25) is the circle's diameter "
            "or the arrow's length as a fraction of the frame's shorter "
            "side. The arrow comes from the side with the most room, and the "
            "label is placed automatically. text: up to 100 characters, "
            "wrapped; font: font name or file path. color: #RRGGBB or a "
            "named color. saturation 0-1 (default 0.5; 0 is grayscale, 1 "
            "keeps the colours). To dim and zoom instead, use "
            "spotlight_video. Inputs must live under input/footage/, "
            "input/resources/<category>/, or output/ (earlier renders chain "
            "in). Output is a bare filename inside output/ (default: "
            "<input stem>_annotated.mp4) and is never overwritten."
        ),
    )
    def annotate_video(
        input: str,
        time_seconds: float,
        x: float,
        y: float,
        text: str | None = None,
        marker: str = "circle",
        marker_size: float = 0.25,
        color: str = "#FF3B30",
        saturation: float = 0.5,
        freeze_duration: float = 3.0,
        font: str | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        x = in_range("x", x, 0, 1)
        y = in_range("y", y, 0, 1)
        marker = str(marker).strip().lower()
        if marker not in _MARKERS:
            raise ToolError(
                f"marker must be one of {', '.join(_MARKERS)}, got {marker!r}"
            )
        marker_size = in_range("marker_size", marker_size, 0.05, 0.8)
        saturation = in_range("saturation", saturation, 0, 1)
        color = _check_color(color, "color")
        if color.startswith(("#", "0x")) and not re.fullmatch(
            r"(#|0x)[0-9a-fA-F]{6}", color
        ):
            raise ToolError(
                f"color must be opaque: #RRGGBB or a named color, got {color!r}"
            )
        text = (text or "").strip()
        if len(text) > _MAX_TEXT_CHARS:
            raise ToolError(
                f"text must be at most {_MAX_TEXT_CHARS} characters, "
                f"got {len(text)}"
            )
        label_font = _label_font(font) if text or font is not None else None
        plan = plan_freeze(resolved, time_seconds, freeze_duration)
        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "annotated")
        )

        tmp_dir = _make_tmp_dir() if text else None
        try:
            text_path = None
            if tmp_dir is not None:
                text_path = tmp_dir / "label.txt"
                # One character per line break: drawtext renders a CRLF, which
                # Windows would write, as a break plus a blank line.
                text_path.write_text(
                    _wrap_text(text, _WRAP_CHARS), encoding="utf-8", newline="\r"
                )
            result = render_freeze(
                plan,
                _effect(
                    plan, marker=marker, x=x, y=y, size=marker_size,
                    color=color, saturation=saturation,
                    text_path=text_path, font=label_font,
                ),
                out_path, tool="annotate_video",
            )
        finally:
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)
        result.update({
            "marker": marker, "x": x, "y": y, "marker_size": marker_size,
            "color": color, "saturation": saturation, "text": text or None,
        })
        return result
