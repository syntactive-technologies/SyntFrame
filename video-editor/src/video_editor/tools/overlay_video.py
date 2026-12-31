"""Video-on-video overlay tool: picture-in-picture compositing.

``overlay_video`` composites one video on top of another in a single FFmpeg
render pass (one re-encode, so no cumulative generation loss) — the
video-on-video counterpart of ``compose_media``'s image embed mode, which
only accepts stills:

* the **overlay** clip is trimmed to a window, scaled to an explicit pixel
  width or a fraction of the background width (aspect ratio preserved), and
  placed at a named position (corner or center) with a configurable pixel
  margin;
* the overlay appears from ``start_time`` and runs for ``duration`` seconds
  (or for the rest of its own clip when ``duration`` is omitted), clamped to
  the background's probed duration;
* audio is controlled with ``audio_mode``: keep the background's track
  (``background``, default), mix both tracks (``mix``), keep only the
  overlay's track delayed to its entry time (``overlay``), or drop audio
  entirely (``none``).

Inputs resolve through the same input containment rules as every other tool
(D-005): footage, resources, or earlier renders under ``output/``. Outputs
go to ``output/`` and are never overwritten (D-003); inputs are only ever
read (D-004).
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .common import (
    _AUDIO_ARGS,
    _FASTSTART,
    _SOUND_FROM_START,
    _VIDEO_ARGS,
    _probe_summary,
    _rel,
    _render_result,
    _resolve_input,
    _resolve_output,
    _run_ffmpeg_or_raise,
)

_POSITIONS = ("top-left", "top-right", "bottom-left", "bottom-right", "center")
_AUDIO_MODES = ("background", "mix", "overlay", "none")

# Sizing defaults: the overlay box width as a fraction of the background
# frame width when neither width nor scale is given, and the default margin
# between the box and the frame edge in pixels.
_DEFAULT_SCALE = 0.3
_DEFAULT_MARGIN = 24


def _default_name(resolved: Path) -> str:
    return f"{resolved.stem}_overlay.mp4"


# ---------------------------------------------------------------------------
# validation helpers
# ---------------------------------------------------------------------------


def _as_number(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolError(f"{name} must be a number, got {value!r}")
    value = float(value)
    if not math.isfinite(value):
        raise ToolError(f"{name} must be a finite number, got {value!r}")
    return value


def _as_width(name: str, value: Any) -> int:
    """Coerce an overlay width in pixels to a whole int >= 2."""
    if isinstance(value, bool):
        raise ToolError(f"{name} must be an integer, got {value!r}")
    try:
        coerced = int(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be an integer, got {value!r}") from None
    if coerced != value:
        raise ToolError(f"{name} must be a whole number, got {value!r}")
    if coerced < 2:
        raise ToolError(f"{name} must be >= 2, got {coerced}")
    return coerced


def _as_scale(name: str, value: Any) -> float:
    """Coerce an overlay scale (fraction of the background width) to (0, 1]."""
    value = _as_number(name, value)
    if not 0 < value <= 1:
        raise ToolError(
            f"{name} must be a fraction between 0 (exclusive) and 1, got {value}"
        )
    return value


def _as_margin(name: str, value: Any) -> int:
    """Coerce a pixel margin to a whole int >= 0."""
    if isinstance(value, bool):
        raise ToolError(f"{name} must be an integer, got {value!r}")
    try:
        coerced = int(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be an integer, got {value!r}") from None
    if coerced != value:
        raise ToolError(f"{name} must be a whole number, got {value!r}")
    if coerced < 0:
        raise ToolError(f"{name} must be >= 0, got {coerced}")
    return coerced


def _as_start(name: str, value: Any, background_duration: float) -> float:
    """Validate an entry time: >= 0 and inside the background duration."""
    value = _as_number(name, value)
    if value < 0:
        raise ToolError(f"{name} must be >= 0, got {value}")
    if value >= background_duration:
        raise ToolError(
            f"{name} ({value}) is beyond the background duration "
            f"({background_duration:.2f}s)"
        )
    return value


def _as_window(name: str, value: Any, start: float, background_duration: float) -> float:
    """Validate an explicit overlay duration: > 0 and fitting after *start*."""
    value = _as_number(name, value)
    if value <= 0:
        raise ToolError(f"{name} must be > 0, got {value}")
    if start + value > background_duration:
        raise ToolError(
            f"{name} ({value}) plus start_time ({start}) exceeds the background "
            f"duration ({background_duration:.2f}s); the overlay window must "
            "fit inside the background"
        )
    return value


def _position_xy(position: str, margin: int) -> tuple[str, str]:
    """Return the overlay x/y expressions for a named position.

    ``W``/``H`` are the background frame dimensions and ``w``/``h`` the
    scaled overlay box (FFmpeg overlay-filter variables).
    """
    m = str(margin)
    x = {
        "top-left": m,
        "bottom-left": m,
        "top-right": f"W-w-{margin}",
        "bottom-right": f"W-w-{margin}",
        "center": "(W-w)/2",
    }[position]
    y = {
        "top-left": m,
        "top-right": m,
        "bottom-left": f"H-h-{margin}",
        "bottom-right": f"H-h-{margin}",
        "center": "(H-h)/2",
    }[position]
    return x, y


# ---------------------------------------------------------------------------
# tool registration
# ---------------------------------------------------------------------------


def register(server: MCPServer) -> None:
    """Register the video-overlay tool on *server*."""

    @server.tool(
        name="overlay_video",
        title="Overlay video",
        description=(
            "Composite one video on top of another as picture-in-picture in a "
            "single FFmpeg render (one re-encode). The overlay clip appears "
            "over the background starting at start_time (default 0) and runs "
            "for duration seconds (default: the rest of the overlay clip), "
            "clamped to the background's duration. position is top-left / "
            "top-right / bottom-left / bottom-right / center (default "
            "top-right); margin is the gap to the frame edge in pixels "
            "(default 24). Size the overlay box with at most one of width "
            "(pixels, >= 2, must not exceed the background width) or scale "
            "(fraction of the background width, 0 < scale <= 1); omit both "
            "for a default 30% width. Aspect ratio is always preserved. "
            "audio_mode: 'background' (default) keeps the background's audio "
            "track, 'mix' blends both tracks (overlay track delayed to its "
            "entry time), 'overlay' keeps only the overlay's track (it must "
            "have an audio stream), 'none' drops audio. Both inputs must "
            "have a video stream and live under input/footage/ or "
            "input/resources/<category>/, or output/ (earlier renders chain "
            "in). Output is a bare filename inside output/ (default: <back"
            "ground stem>_overlay.mp4) and is never overwritten."
        ),
    )
    def overlay_video(
        background: str,
        overlay: str,
        position: str = "top-right",
        width: float | None = None,
        scale: float | None = None,
        margin: int = _DEFAULT_MARGIN,
        start_time: float = 0.0,
        duration: float | None = None,
        audio_mode: str = "background",
        output_name: str | None = None,
    ) -> dict[str, Any]:
        bg_path = _resolve_input(background)
        ov_path = _resolve_input(overlay)
        bg_summary = _probe_summary(bg_path)
        ov_summary = _probe_summary(ov_path)

        if not bg_summary["video"]:
            raise ToolError(
                f"{bg_path.name} has no video stream; a video background is required"
            )
        if not ov_summary["video"]:
            raise ToolError(
                f"{ov_path.name} has no video stream; a video overlay is required"
            )
        bg_duration = bg_summary["format"].get("duration_seconds")
        if bg_duration is None:
            raise ToolError(
                f"could not determine the duration of {bg_path.name}; "
                "video overlaying needs a probed duration"
            )

        if position not in _POSITIONS:
            raise ToolError(
                f"position must be one of {', '.join(_POSITIONS)}, got {position!r}"
            )
        if audio_mode not in _AUDIO_MODES:
            raise ToolError(
                f"audio_mode must be one of {', '.join(_AUDIO_MODES)}, "
                f"got {audio_mode!r}"
            )

        bg_width = bg_summary["video"][0]["width"]
        if width is not None and scale is not None:
            raise ToolError(
                "provide at most one of width or scale, not both; width is "
                "pixels and scale is a fraction of the background width"
            )
        if width is not None:
            width_px = _as_width("width", width)
        else:
            fraction = (
                _as_scale("scale", scale) if scale is not None else _DEFAULT_SCALE
            )
            width_px = max(2, math.floor(bg_width * fraction))
        if width_px > bg_width:
            raise ToolError(
                f"width ({width_px}) exceeds the background frame width "
                f"({bg_width}); the overlay must not be wider than the background"
            )

        margin_px = _as_margin("margin", margin)
        start = _as_start("start_time", start_time, bg_duration)
        window = bg_duration - start
        if duration is not None:
            window = min(
                window, _as_window("duration", duration, start, bg_duration)
            )
        ov_duration = ov_summary["format"].get("duration_seconds")
        if ov_duration is not None:
            window = min(window, ov_duration)

        bg_audio = bool(bg_summary["audio"])
        ov_audio = bool(ov_summary["audio"])
        if audio_mode == "overlay" and not ov_audio:
            raise ToolError(
                f"{ov_path.name} has no audio stream; audio_mode 'overlay' "
                "needs one (use 'background', 'mix', or 'none' instead)"
            )

        out_path = _resolve_output(output_name, default=_default_name(bg_path))

        # Video chain: trim the overlay to its window and reset its
        # timestamps, scale it (aspect preserved, height forced even for
        # H.264), match the background's frame rate when the two differ so
        # the overlay filter does not resample on its own, and normalize the
        # sample aspect ratio so the box is not stretched.
        bg_fps = bg_summary["video"][0].get("fps")
        ov_fps = ov_summary["video"][0].get("fps")
        fps_filter = ""
        if bg_fps and ov_fps and abs(ov_fps - bg_fps) > 1e-6:
            fps_filter = f",fps={bg_fps:g}"
        filters: list[str] = [
            f"[1:v]trim=0:{window:.3f},setpts=PTS-STARTPTS,"
            f"scale={width_px}:-2{fps_filter},setsar=1[ov]"
        ]

        x_expr, y_expr = _position_xy(position, margin_px)
        filters.append(
            f"[0:v][ov]overlay=x='{x_expr}':y='{y_expr}'"
            f":enable='between(t,{start:.3f},{start + window:.3f})'[vout]"
        )

        # Audio chain per audio_mode. 'background' and 'none' add no filters:
        # the background track (or nothing) is mapped directly below.
        final_audio: str | None = None
        if audio_mode == "mix":
            sources: list[str] = []
            if bg_audio:
                filters.append(f"[0:a]{_SOUND_FROM_START}[bgaud]")
                sources.append("[bgaud]")
            if ov_audio:
                delay_ms = int(round(start * 1000))
                filters.append(
                    f"[1:a]{_SOUND_FROM_START},"
                    f"atrim=0:{window:.3f},asetpts=PTS-STARTPTS,"
                    f"adelay={delay_ms}:all=1[ovaud]"
                )
                sources.append("[ovaud]")
            if len(sources) == 2:
                filters.append(
                    "[bgaud][ovaud]amix=inputs=2:duration=longest:normalize=0[amixed]"
                )
                final_audio = "[amixed]"
            elif sources:
                final_audio = sources[0]
        elif audio_mode == "overlay":
            delay_ms = int(round(start * 1000))
            filters.append(
                f"[1:a]{_SOUND_FROM_START},"
                    f"atrim=0:{window:.3f},asetpts=PTS-STARTPTS,"
                f"adelay={delay_ms}:all=1[aout]"
            )
            final_audio = "[aout]"

        if final_audio:
            # Trim the composed audio to exactly the background duration and
            # reset its timestamps (same pattern as compose_media).
            filters.append(
                f"{final_audio}atrim=0:{bg_duration:.3f},asetpts=PTS-STARTPTS[aout]"
            )
            final_audio = "[aout]"

        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(bg_path),
            "-i", str(ov_path),
            "-filter_complex", ";".join(filters),
            "-map", "[vout]",
        ]
        if final_audio:
            argv += ["-map", final_audio]
        elif audio_mode == "background":
            argv += ["-map", "0:a:0?"]
        argv += [
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS,
            *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)

        result = _render_result(
            bg_path, out_path, sources=[bg_path, ov_path], tool="overlay_video"
        )
        result.update(
            {
                "overlay": _rel(ov_path),
                "position": position,
                "width_px": width_px,
                "margin": margin_px,
                "start_time": start,
                "duration": window,
                "audio_mode": audio_mode,
            }
        )
        return result
