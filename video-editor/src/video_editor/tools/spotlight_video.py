"""Documentary-style detail highlight (``spotlight_video``).

One call renders the whole effect: the video plays to a timestamp, the frame
freezes, everything but a circle or rectangle is dimmed, the picture zooms
towards that detail and back out, and playback resumes from the same source
frame. The output is longer than the input by exactly the freeze.

Implementation, in a single FFmpeg render:

* The timestamp is snapped to a source frame ``k``. The video is split into
  the frames before ``k``, a still of ``k`` repeated for the freeze, and the
  frames from ``k`` on, so no source frame is lost.
* The dim layer is a black frame whose alpha is zero inside the highlight.
  It is drawn once (``geq``), then looped, faded in and out, and overlaid on
  the still *before* zooming, so it cannot drift from the picture.
* The zoom uses ``perspective`` rather than ``zoompan``: ``zoompan`` rounds
  the crop to whole pixels, which visibly jitters in a slow zoom.
* All geometry is expressed through FFmpeg's own ``W``/``H``, so files with
  rotation metadata (whose probed size is not the displayed size) work.
* Audio is silent during the freeze and resumes at frame ``k``.
"""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import timing
from ..media import ffmpeg as runner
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
from .effects import _check_finite, _default_name

_SHAPES = ("circle", "rectangle")
_MAX_FREEZE = 60.0
_MAX_ZOOM = 5.0
# Share of the freeze given to each zoom phase when its duration is omitted.
_DEFAULT_ZOOM_SHARE = 0.4
# The dimming fades with the zoom, but never slower than this.
_MAX_DIM_FADE = 0.5
# Short fades around the inserted silence prevent clicks at the cuts.
_DECLICK = 0.01


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------


def _in_range(name: str, value: float, low: float, high: float) -> float:
    _check_finite(name, value)
    if not low <= value <= high:
        raise ToolError(f"{name} must be between {low:g} and {high:g}, got {value:g}")
    return float(value)


def _positive(name: str, value: float, high: float) -> float:
    _check_finite(name, value)
    if not 0 < value <= high:
        raise ToolError(f"{name} must be > 0 and <= {high:g}, got {value:g}")
    return float(value)


def _highlight_size(
    shape: str, width: float, height: float | None, zoom: float
) -> tuple[float, float]:
    """Validate the highlight size and that it still fits at full zoom."""
    width = _positive("highlight_width", width, 1.0)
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
            else _positive("highlight_height", height, 1.0)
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
        zoom_in = _positive("zoom_in_duration", zoom_in, freeze)
    if zoom_out is not None:
        zoom_out = _positive("zoom_out_duration", zoom_out, freeze)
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


def _video_duration(path: Path) -> float | None:
    """Duration of the video stream itself; None if the container omits it.

    The container duration can exceed it when the audio track runs longer.
    """
    try:
        raw = runner.run_ffprobe([
            "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=duration", "-of", "csv=p=0", str(path),
        ])
        return float(raw.strip().splitlines()[0].strip(","))
    except (runner.FFmpegError, ValueError, IndexError):
        return None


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


def _video_filters(
    *, rate: str, start_frame: int, frames: int, fade_in: int, fade_out: int,
    alpha: str, zoom_filter: str,
) -> list[str]:
    loop = f"loop=loop={frames - 1}:size=1:start=0,setpts=N/({rate})/TB"
    pads = ["still", "after"]
    if start_frame:
        pads.insert(0, "before")
    filters = [
        f"[0:v:0]fps={rate}:start_time=0,format=yuv420p,split={len(pads)}"
        + "".join(f"[{pad}]" for pad in pads)
    ]
    if start_frame:
        filters.append(f"[before]trim=end_frame={start_frame}[v0]")
    filters += [
        # 4:4:4 keeps the highlight edge and the zoom free of chroma stepping.
        f"[still]trim=start_frame={start_frame}:end_frame={start_frame + 1},"
        "setpts=PTS-STARTPTS,format=yuv444p,split[base][shade]",
        f"[base]{loop}[frozen]",
        "[shade]format=yuva444p,"
        f"geq=lum=16:cb=128:cr=128:a='{alpha}',{loop},"
        f"fade=t=in:s=0:n={fade_in}:alpha=1,"
        f"fade=t=out:s={frames - fade_out}:n={fade_out}:alpha=1[dim]",
        f"[frozen][dim]overlay=format=yuv444,{zoom_filter},format=yuv420p[v1]",
        f"[after]trim=start_frame={start_frame},setpts=PTS-STARTPTS[v2]",
    ]
    inputs = "[v0][v1][v2]" if start_frame else "[v1][v2]"
    # Every segment holds whole frames, so number them instead of rounding the
    # joined timestamps back onto the grid, which can drop one at a cut.
    filters.append(
        f"{inputs}concat=n={len(pads)}:v=1:a=0,"
        f"setpts=N/({rate})/TB,fps={rate}[vout]"
    )
    return filters


def _audio_filters(start: float, freeze: float) -> list[str]:
    """Insert *freeze* seconds of silence at *start* (seconds)."""
    source = "[0:a:0]aresample=async=1:first_pts=0"
    fade_in = f"afade=t=in:d={_DECLICK}"
    if start <= 0:
        # Milliseconds: adelay misreads fractional values with an "s" suffix.
        return [f"{source},{fade_in},adelay={freeze * 1000:.3f}:all=1[aout]"]
    fade_at = max(start - _DECLICK, 0.0)
    return [
        f"{source},asplit[a_before][a_after]",
        f"[a_before]atrim=end={start:.6f},"
        f"afade=t=out:st={fade_at:.6f}:d={_DECLICK},"
        f"apad=whole_dur={start + freeze:.6f}[a0]",
        f"[a_after]atrim=start={start:.6f},asetpts=PTS-STARTPTS,{fade_in}[a1]",
        "[a0][a1]concat=n=2:v=0:a=1[aout]",
    ]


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
        x = _in_range("x", x, 0, 1)
        y = _in_range("y", y, 0, 1)
        shape = str(shape).strip().lower()
        if shape not in _SHAPES:
            raise ToolError(
                f"shape must be one of {', '.join(_SHAPES)}, got {shape!r}"
            )
        dim_strength = _in_range("dim_strength", dim_strength, 0, 1)
        zoom = _in_range("zoom", zoom, 1, _MAX_ZOOM)
        width, height = _highlight_size(
            shape, highlight_width, highlight_height, zoom
        )
        freeze = _positive("freeze_duration", freeze_duration, _MAX_FREEZE)
        zoom_in, zoom_out = _zoom_durations(
            freeze, zoom_in_duration, zoom_out_duration
        )
        _check_finite("time_seconds", time_seconds)
        if time_seconds < 0:
            raise ToolError(f"time_seconds must be >= 0, got {time_seconds:g}")

        summary = _probe_summary(resolved)
        if not summary["video"]:
            raise ToolError(f"{_rel(resolved)} has no video stream to spotlight")
        rate = timing.parse_rate(summary["video"][0].get("fps_rational"))
        if not rate:
            raise ToolError(
                f"could not determine the frame rate of {_rel(resolved)}"
            )
        duration = (
            _video_duration(resolved) or summary["format"]["duration_seconds"]
        )
        if not duration or duration <= 0:
            raise ToolError(f"could not determine the duration of {_rel(resolved)}")
        if time_seconds >= duration:
            raise ToolError(
                f"time_seconds ({time_seconds:g}) must be before the end of "
                f"the video ({duration:.3f}s)"
            )

        # Whole frames from here on, so picture and sound share exact cuts.
        last_frame = max(round(Fraction(duration) * rate) - 1, 0)
        start_frame = min(round(Fraction(time_seconds) * rate), last_frame)
        frames = round(Fraction(freeze) * rate)
        if frames < 3:
            raise ToolError(
                f"freeze_duration ({freeze:g}s) is too short: it must cover "
                f"at least 3 frames at {float(rate):g} fps"
            )
        start = float(start_frame / rate)
        freeze = float(frames / rate)

        def frame_count(seconds: float) -> int:
            return max(round(Fraction(seconds) * rate), 1)

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "spotlight")
        )
        filters = _video_filters(
            rate=timing.format_rate(rate),
            start_frame=start_frame,
            frames=frames,
            fade_in=frame_count(min(zoom_in, _MAX_DIM_FADE)),
            fade_out=frame_count(min(zoom_out, _MAX_DIM_FADE)),
            alpha=_dim_alpha(shape, x, y, width, height, dim_strength),
            zoom_filter=_zoom_filter(
                x, y, zoom, frames, frame_count(zoom_in), frame_count(zoom_out)
            ),
        )
        maps = ["-map", "[vout]"]
        if summary["audio"]:
            filters += _audio_filters(start, freeze)
            maps += ["-map", "[aout]"]
        _run_ffmpeg_or_raise([
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-filter_complex", ";".join(filters),
            *maps,
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ])

        # Containers without a video-stream duration can claim more than the
        # picture covers. FFmpeg then finds no frame to freeze and succeeds
        # without the effect; do not report that as a finished render.
        rendered = _video_duration(out_path)
        if rendered is None or rendered + 0.5 / rate < start + freeze:
            out_path.unlink(missing_ok=True)
            raise ToolError(
                f"{_rel(resolved)} has no video frame at {time_seconds:g}s; "
                "choose an earlier time_seconds"
            )

        result = _render_result(resolved, out_path, tool="spotlight_video")
        result.update({
            "freeze_start": start,
            "freeze_end": start + freeze,
            "freeze_duration": freeze,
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
