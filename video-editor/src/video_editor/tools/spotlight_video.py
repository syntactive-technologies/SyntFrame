"""Documentary-style detail highlight (``spotlight_video``).

One call renders the whole effect: the video plays to a timestamp, the frame
freezes, everything but a circle or rectangle is dimmed, the picture zooms
towards that detail and back out, and playback resumes from the same source
frame. The output is longer than the input by exactly the freeze.

The freeze itself, its timing and its audio are in ``freeze.py``. Here:

* The dim layer is a black frame whose alpha is zero inside the highlight.
  It is drawn once (``geq``), then looped, faded in and out, and overlaid on
  the still *before* zooming, so it cannot drift from the picture.
* The zoom uses ``perspective`` rather than ``zoompan``: ``zoompan`` rounds
  the crop to whole pixels, which visibly jitters in a slow zoom.
* All geometry is expressed through FFmpeg's own ``W``/``H``, so files with
  rotation metadata (whose probed size is not the displayed size) work.
"""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .common import _resolve_input, _resolve_output
from .effects import _default_name
from .freeze import MAX_FREEZE, in_range, plan_freeze, positive, render_freeze

_SHAPES = ("circle", "rectangle")
_MAX_ZOOM = 5.0
# Share of the freeze given to each zoom phase when its duration is omitted.
_DEFAULT_ZOOM_SHARE = 0.4
# The dimming fades with the zoom, but never slower than this.
_MAX_DIM_FADE = 0.5


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------


def _highlight_size(
    shape: str, width: float, height: float | None, zoom: float
) -> tuple[float, float]:
    """Validate the highlight size and that it still fits at full zoom."""
    width = positive("highlight_width", width, 1.0)
    if shape == "circle":
        if height is not None:
            raise ToolError(
                "highlight_height applies to shape 'rectangle' only; a "
                "circle's diameter is highlight_width"
            )
        height = width
    else:
        height = (
            width if height is None
            else positive("highlight_height", height, 1.0)
        )
    largest = max(width, height)
    if largest * zoom > 1 + 1e-9:
        raise ToolError(
            f"a highlight of size {largest:g} does not fit in the frame at "
            f"zoom {zoom:g}; use a zoom of at most {1 / largest:.2f} or a "
            f"highlight of at most {1 / zoom:.2f}"
        )
    return width, height


def _zoom_durations(
    freeze: float, zoom_in: float | None, zoom_out: float | None
) -> tuple[float, float]:
    """Resolve omitted zoom durations and check both fit in the freeze."""
    if zoom_in is not None:
        zoom_in = positive("zoom_in_duration", zoom_in, freeze)
    if zoom_out is not None:
        zoom_out = positive("zoom_out_duration", zoom_out, freeze)
    share = freeze * _DEFAULT_ZOOM_SHARE
    if zoom_in is None:
        zoom_in = min(share, freeze - (zoom_out or 0.0))
    if zoom_out is None:
        zoom_out = min(share, freeze - zoom_in)
    if zoom_in <= 0 or zoom_out <= 0 or zoom_in + zoom_out > freeze + 1e-9:
        raise ToolError(
            f"zoom_in_duration + zoom_out_duration must fit in "
            f"freeze_duration ({freeze:g}s) and leave time for both phases"
        )
    return zoom_in, zoom_out


# ---------------------------------------------------------------------------
# filtergraph
# ---------------------------------------------------------------------------


def _dim_alpha(
    shape: str, x: float, y: float, width: float, height: float, dim: float
) -> str:
    """``geq`` alpha: 0 inside the highlight, *dim* outside.

    The anti-aliased edge lies entirely outside the shape, so nothing inside
    it is darkened.
    """
    dx, dy = f"X+0.5-{x:.6f}*W", f"Y+0.5-{y:.6f}*H"
    if shape == "circle":
        distance = f"hypot({dx},{dy})-{width / 2:.6f}*min(W,H)"
    else:
        distance = (
            f"max(abs({dx})-{width / 2:.6f}*W,abs({dy})-{height / 2:.6f}*H)"
        )
    edge = "max(1,min(W,H)/400)"
    return f"{255 * dim:.3f}*clip(({distance})/{edge},0,1)"


def _zoom_filter(
    x: float, y: float, zoom: float, frames: int, in_frames: int, out_frames: int
) -> str:
    """Eased zoom towards (x, y) and back, as a ``perspective`` filter.

    At full zoom the target is centred, or as near as the frame edge allows.
    The view travels there in proportion to its shrinking size, i.e. it zooms
    about one fixed point, so it never leaves the frame.
    """
    # ``on`` is 1 on the first frame. The first freeze frame and the resumed
    # frame that follows the last one are both at zoom 1.
    progress = f"clip(min((on-1)/{in_frames},({frames}+1-on)/{out_frames}),0,1)"
    # Smoothstep easing on a geometric scale gives an even perceived speed.
    view = f"st(0,{progress});st(1,pow({zoom:.6f},-ld(0)*ld(0)*(3-2*ld(0))));"

    def corners(target: float, size: str) -> tuple[str, str]:
        final = min(max(target - 0.5 / zoom, 0.0), 1 - 1 / zoom)
        rate = final / (1 - 1 / zoom) if zoom > 1 else 0.0
        near = f"{rate:.6f}*(1-ld(1))"
        return f"'{view}{size}*({near})'", f"'{view}{size}*({near}+ld(1))'"

    left, right = corners(x, "W")
    top, bottom = corners(y, "H")
    return (
        f"perspective=x0={left}:y0={top}:x1={right}:y1={top}"
        f":x2={left}:y2={bottom}:x3={right}:y3={bottom}"
        ":interpolation=cubic:eval=frame"
    )


# ---------------------------------------------------------------------------
# tool registration
# ---------------------------------------------------------------------------


def register(server: MCPServer) -> None:
    """Register the spotlight tool on *server*."""

    @server.tool(
        name="spotlight_video",
        title="Spotlight detail",
        description=(
            "Draw attention to a detail, documentary style, in one call: "
            "play to time_seconds, freeze that frame, dim everything except "
            "a highlighted circle or rectangle, slowly zoom towards it, zoom "
            "back out, then resume normal playback from the same moment. The "
            "output is freeze_duration seconds longer than the input; audio "
            "is silent during the freeze and stays in sync. x and y are the "
            "centre of the detail as fractions of the frame (0,0 top left, "
            "1,1 bottom right); use extract_thumbnail at the same time to "
            "locate it. shape: 'circle' (default; highlight_width is the "
            "diameter as a fraction of the frame's shorter side) or "
            "'rectangle' (highlight_width and highlight_height are fractions "
            "of the frame width and height; height defaults to the same "
            "fraction as width). The highlight must fit in the frame at full "
            "zoom: size * zoom <= 1. dim_strength 0-1 (default 0.65), zoom "
            "1-5 (default 2). zoom_in_duration and zoom_out_duration default "
            "to 40% of freeze_duration each; the time left is held at full "
            "zoom. Inputs must live under input/footage/, "
            "input/resources/<category>/, or output/ (earlier renders chain "
            "in). Output is a bare filename inside output/ (default: "
            "<input stem>_spotlight.mp4) and is never overwritten."
        ),
    )
    def spotlight_video(
        input: str,
        time_seconds: float,
        x: float,
        y: float,
        shape: str = "circle",
        highlight_width: float = 0.25,
        highlight_height: float | None = None,
        dim_strength: float = 0.65,
        zoom: float = 2.0,
        freeze_duration: float = 4.0,
        zoom_in_duration: float | None = None,
        zoom_out_duration: float | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        x = in_range("x", x, 0, 1)
        y = in_range("y", y, 0, 1)
        shape = str(shape).strip().lower()
        if shape not in _SHAPES:
            raise ToolError(
                f"shape must be one of {', '.join(_SHAPES)}, got {shape!r}"
            )
        dim_strength = in_range("dim_strength", dim_strength, 0, 1)
        zoom = in_range("zoom", zoom, 1, _MAX_ZOOM)
        width, height = _highlight_size(
            shape, highlight_width, highlight_height, zoom
        )
        freeze_duration = positive("freeze_duration", freeze_duration, MAX_FREEZE)
        zoom_in, zoom_out = _zoom_durations(
            freeze_duration, zoom_in_duration, zoom_out_duration
        )
        plan = plan_freeze(resolved, time_seconds, freeze_duration)
        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "spotlight")
        )

        alpha = _dim_alpha(shape, x, y, width, height, dim_strength)
        fade_in = plan.frame_count(min(zoom_in, _MAX_DIM_FADE))
        fade_out = plan.frame_count(min(zoom_out, _MAX_DIM_FADE))
        zoom_filter = _zoom_filter(
            x, y, zoom, plan.frames,
            plan.frame_count(zoom_in), plan.frame_count(zoom_out),
        )
        effect = [
            "[frame]split[base][shade]",
            f"[base]{plan.hold()}[frozen]",
            "[shade]format=yuva444p,"
            f"geq=lum=16:cb=128:cr=128:a='{alpha}',{plan.hold()},"
            f"fade=t=in:s=0:n={fade_in}:alpha=1,"
            f"fade=t=out:s={plan.frames - fade_out}:n={fade_out}:alpha=1[dim]",
            f"[frozen][dim]overlay=format=yuv444,{zoom_filter}[effect]",
        ]
        result = render_freeze(plan, effect, out_path, tool="spotlight_video")
        result.update({
            "zoom": zoom,
            "zoom_in_duration": zoom_in,
            "zoom_out_duration": zoom_out,
            "dim_strength": dim_strength,
            "highlight": {
                "shape": shape, "x": x, "y": y,
                "width": width, "height": height,
            },
        })
        return result
