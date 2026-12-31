"""Two-clip transition tool (``wipe_video``).

Joins two videos with a transition in a single FFmpeg render. The outgoing
video plays alone until ``duration`` seconds before its end; during that
window the incoming video progressively takes over; afterwards the incoming
video plays alone to its end. The output duration is therefore
``outgoing + incoming - duration`` and both clips must cover the transition
window (``duration <= min(outgoing, incoming)``).

Implementation: FFmpeg's ``xfade`` filter. The ``transition`` parameter
selects the family: ``wipe``, ``slide`` and ``smooth`` take a ``direction``
(``left_to_right`` -> ``*right``, ``right_to_left`` -> ``*left``,
``top_to_bottom`` -> ``*down``, ``bottom_to_top`` -> ``*up``), while
``fade``, ``dissolve``, ``fadeblack``, ``fadewhite`` and ``fadegrays`` are
direction-independent. ``xfade`` is given ``duration`` set to the transition
length and ``offset`` set to ``outgoing_duration - duration``. ``xfade``
requires both inputs to share resolution, frame rate and pixel format, so
each clip is first normalised onto the outgoing geometry (aspect preserved,
centred on a black pad, same scaling convention as
``common._concat_reencode``), resampled to the outgoing frame rate, and
converted to ``yuv420p``. ``xfade`` has no boundary-line option, so the
wipe/slide edges are hard edges (``softedge=0``); a coloured boundary line
is not supported by this implementation.

Audio crossfades by default (``mix``: the outgoing track fades out and the
incoming track fades in, delayed to the transition start, then ``amix``-ed);
``outgoing``/``incoming`` keep a single track and ``none`` drops audio.
``xfade`` has no audio handling of its own, so the audio chain is built
separately and finalised to exactly the total duration. The render is
encoded once (libx264 CRF 18 + AAC 192k, ``yuv420p``, ``+faststart``).

This is a standalone two-input tool. The timeline/compositor has no
transition concept yet (``composite_graph`` explicitly defers transitions),
so wiring a wipe into ``render_composite`` needs a new plan/graph increment.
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
    _VIDEO_ARGS,
    _probe_summary,
    _rel,
    _render_result,
    _resolve_input,
    _resolve_output,
    _run_ffmpeg_or_raise,
)

_DIRECTIONS = (
    "left_to_right",
    "right_to_left",
    "top_to_bottom",
    "bottom_to_top",
)
# ``xfade`` names its wipes by the direction the incoming clip sweeps in
# from, which is the opposite of the boundary's direction of travel:
# ``wiperight`` reveals the incoming clip from the left edge.
# Directional transition families. ``direction`` names the direction of
# travel, and each family's xfade name carries the matching suffix:
# ``wiperight`` reveals the incoming clip from the left edge and
# ``slideright`` slides it in from the left, both moving right.
_DIRECTIONAL_TRANSITIONS = {
    "wipe": {
        "left_to_right": "wiperight",
        "right_to_left": "wipeleft",
        "top_to_bottom": "wipedown",
        "bottom_to_top": "wipeup",
    },
    "slide": {
        "left_to_right": "slideright",
        "right_to_left": "slideleft",
        "top_to_bottom": "slidedown",
        "bottom_to_top": "slideup",
    },
    "smooth": {
        "left_to_right": "smoothright",
        "right_to_left": "smoothleft",
        "top_to_bottom": "smoothdown",
        "bottom_to_top": "smoothup",
    },
}
# Non-directional transitions: ``direction`` does not apply.
_NONDIECTIONAL_TRANSITIONS = {
    "fade": "fade",
    "dissolve": "dissolve",
    "fadeblack": "fadeblack",
    "fadewhite": "fadewhite",
    "fadegrays": "fadegrays",
}
_TRANSITIONS = (
    *tuple(_DIRECTIONAL_TRANSITIONS),
    *tuple(_NONDIECTIONAL_TRANSITIONS),
)
_AUDIO_MODES = ("mix", "outgoing", "incoming", "none")
_DEFAULT_DURATION = 1.0


def _default_name(resolved: Path, transition: str = "wipe") -> str:
    return f"{resolved.stem}_{transition}.mp4"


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


def _as_duration(value: Any, out_duration: float, in_duration: float) -> float:
    """Validate a transition duration: > 0 and covered by both inputs."""
    duration = _as_number("duration", value)
    if duration <= 0:
        raise ToolError(f"duration must be > 0, got {duration}")
    shorter = min(out_duration, in_duration)
    if duration > shorter:
        raise ToolError(
            f"duration ({duration}) exceeds the shorter input duration "
            f"({shorter:.2f}s); both clips must cover the transition window "
            "(the wipe starts duration seconds before the outgoing clip ends "
            "and the incoming clip's first duration seconds play during it)"
        )
    return duration


# ---------------------------------------------------------------------------
# filtergraph helpers
# ---------------------------------------------------------------------------


def _fmt(value: float) -> str:
    """Format a time value the way the other two-video tools do."""
    return f"{value:.3f}"


def _normalize_chain(
    index: int,
    *,
    trim_end: float,
    fps: float,
    width: int,
    height: int,
    fmt: str,
    label: str,
) -> str:
    """Trim/reset one input onto the output canvas.

    Same scaling convention as ``common._concat_reencode``: aspect preserved,
    centred on a black pad, sample aspect normalised, resampled to *fps*.
    ``xfade`` positions the transition itself via its ``offset``, so both
    inputs start at 0 here.
    """
    return (
        f"[{index}:v]trim=0:{_fmt(trim_end)},"
        f"setpts=PTS-STARTPTS,"
        f"fps={fps:g},"
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
        f"format={fmt}[{label}]"
    )


def _audio_chain(
    index: int,
    *,
    trim_end: float,
    delay_ms: int,
    fade: tuple[str, float, float] | None,
    label: str,
) -> str:
    """One audio source trimmed, delayed to the transition, optionally faded.

    ``fade`` is ``(kind, start, duration)`` with kind ``in`` or ``out``; the
    fade start is in the delayed stream's own timestamps, so it is the
    transition start for both tracks.
    """
    parts = [f"[{index}:a]atrim=0:{_fmt(trim_end)},asetpts=PTS-STARTPTS"]
    if delay_ms:
        parts.append(f"adelay={delay_ms}:all=1")
    if fade is not None:
        kind, start, duration = fade
        parts.append(f"afade=t={kind}:st={_fmt(start)}:d={_fmt(duration)}")
    return ",".join(parts) + f"[{label}]"


# ---------------------------------------------------------------------------
# tool registration
# ---------------------------------------------------------------------------


def register(server: MCPServer) -> None:
    """Register the two-clip transition tool on *server*."""

    @server.tool(
        name="wipe_video",
        title="Transition",
        description=(
            "Join two videos with a transition in one render. The outgoing "
            "clip plays alone until duration seconds before its end, then "
            "the incoming clip takes over over duration seconds, and then "
            "plays alone to its end. Output duration is outgoing + "
            "incoming - duration, so duration must be > 0 and no longer "
            "than the shorter input. transition: 'wipe' (default, straight "
            "moving boundary), 'slide' and 'smooth' (incoming clip slides "
            "in with a hard or feathered edge), or a direction-independent "
            "'fade', 'dissolve', 'fadeblack', 'fadewhite', or 'fadegrays'. "
            "direction applies to wipe/slide/smooth only: 'left_to_right' "
            "(default), 'right_to_left', 'top_to_bottom', or "
            "'bottom_to_top'; it is ignored for the others. The incoming "
            "clip is scaled (aspect preserved, centred) to the outgoing "
            "clip's resolution and frame rate. The wipe/slide edge is a "
            "hard edge; no boundary line is drawn. audio_mode: 'mix' "
            "(default, crossfade), 'outgoing', 'incoming', or 'none'. "
            "Inputs must live under input/footage/, "
            "input/resources/<category>/, or output/ (earlier renders "
            "chain in). Output is a bare filename inside output/ (default: "
            "<outgoing stem>_<transition>.mp4) and is never overwritten."
        ),
    )
    def wipe_video(
        outgoing: str,
        incoming: str,
        duration: float = _DEFAULT_DURATION,
        transition: str = "wipe",
        direction: str = "left_to_right",
        audio_mode: str = "mix",
        output_name: str | None = None,
    ) -> dict[str, Any]:
        out_path_in = _resolve_input(outgoing)
        in_path = _resolve_input(incoming)
        out_summary = _probe_summary(out_path_in)
        in_summary = _probe_summary(in_path)

        if not out_summary["video"]:
            raise ToolError(
                f"{out_path_in.name} has no video stream; "
                "a video outgoing clip is required"
            )
        if not in_summary["video"]:
            raise ToolError(
                f"{in_path.name} has no video stream; "
                "a video incoming clip is required"
            )
        out_duration = out_summary["format"].get("duration_seconds")
        if out_duration is None or out_duration <= 0:
            raise ToolError(
                f"could not determine the duration of {out_path_in.name}; "
                "the wipe needs a probed duration"
            )
        in_duration = in_summary["format"].get("duration_seconds")
        if in_duration is None or in_duration <= 0:
            raise ToolError(
                f"could not determine the duration of {in_path.name}; "
                "the wipe needs a probed duration"
            )

        if transition not in _TRANSITIONS:
            raise ToolError(
                f"transition must be one of {', '.join(_TRANSITIONS)}, "
                f"got {transition!r}"
            )
        if transition in _DIRECTIONAL_TRANSITIONS:
            if direction not in _DIRECTIONS:
                raise ToolError(
                    f"direction must be one of {', '.join(_DIRECTIONS)}, "
                    f"got {direction!r}"
                )
            xfade_name = _DIRECTIONAL_TRANSITIONS[transition][direction]
            result_direction: str | None = direction
        else:
            # Direction-independent transition: ``direction`` is ignored.
            xfade_name = _NONDIECTIONAL_TRANSITIONS[transition]
            result_direction = None
        if audio_mode not in _AUDIO_MODES:
            raise ToolError(
                f"audio_mode must be one of {', '.join(_AUDIO_MODES)}, "
                f"got {audio_mode!r}"
            )
        transition_duration = _as_duration(duration, out_duration, in_duration)

        out_video = out_summary["video"][0]
        width, height = out_video.get("width"), out_video.get("height")
        fps = out_video.get("fps")
        if not width or not height or width <= 0 or height <= 0:
            raise ToolError(
                f"could not determine the resolution of {out_path_in.name}; "
                "the wipe needs a probed frame size"
            )
        if not fps or fps <= 0:
            raise ToolError(
                f"could not determine the frame rate of {out_path_in.name}; "
                "the wipe needs a probed frame rate"
            )

        out_audio = bool(out_summary["audio"])
        in_audio = bool(in_summary["audio"])
        if audio_mode == "outgoing" and not out_audio:
            raise ToolError(
                f"{out_path_in.name} has no audio stream; audio_mode "
                "'outgoing' needs one (use 'incoming', 'mix', or 'none' instead)"
            )
        if audio_mode == "incoming" and not in_audio:
            raise ToolError(
                f"{in_path.name} has no audio stream; audio_mode 'incoming' "
                "needs one (use 'outgoing', 'mix', or 'none' instead)"
            )

        start = out_duration - transition_duration
        total = out_duration + in_duration - transition_duration
        delay_ms = int(round(start * 1000))

        resolved_out = _resolve_output(
            output_name, default=_default_name(out_path_in, transition)
        )

        # Video chain: normalise both clips onto the outgoing geometry
        # (xfade requires identical resolution, frame rate and pixel
        # format), then let xfade run the transition: it starts ``duration``
        # seconds before the outgoing clip ends and runs for ``duration``
        # seconds, after which the incoming clip continues to its end.
        filters: list[str] = [
            _normalize_chain(
                0, trim_end=out_duration, fps=fps,
                width=width, height=height, fmt="yuv420p", label="a",
            ),
            _normalize_chain(
                1, trim_end=in_duration, fps=fps,
                width=width, height=height, fmt="yuv420p", label="b",
            ),
            f"[a][b]xfade=transition={xfade_name}"
            f":duration={_fmt(transition_duration)}:offset={_fmt(start)}[vout]",
        ]

        # Audio chain per audio_mode, finalised to exactly the total duration.
        final_audio: str | None = None
        if audio_mode == "mix":
            sources: list[str] = []
            if out_audio:
                filters.append(
                    _audio_chain(
                        0, trim_end=out_duration, delay_ms=0,
                        fade=("out", start, transition_duration), label="aud_o",
                    )
                )
                sources.append("[aud_o]")
            if in_audio:
                filters.append(
                    _audio_chain(
                        1, trim_end=in_duration, delay_ms=delay_ms,
                        fade=("in", start, transition_duration), label="aud_i",
                    )
                )
                sources.append("[aud_i]")
            if len(sources) == 2:
                filters.append(
                    "[aud_o][aud_i]amix=inputs=2:duration=longest:normalize=0[amixed]"
                )
                final_audio = "[amixed]"
            elif sources:
                final_audio = sources[0]
        elif audio_mode == "outgoing":
            filters.append(
                _audio_chain(
                    0, trim_end=out_duration, delay_ms=0, fade=None, label="aud_o"
                )
            )
            final_audio = "[aud_o]"
        elif audio_mode == "incoming":
            filters.append(
                _audio_chain(
                    1, trim_end=in_duration, delay_ms=delay_ms, fade=None, label="aud_i"
                )
            )
            final_audio = "[aud_i]"

        if final_audio:
            # The pad must be bounded: FFmpeg 9.1 can spin forever on an endless
            # apad, even with atrim behind it.
            filters.append(
                f"{final_audio}apad=whole_dur={_fmt(total)},"
                f"atrim=0:{_fmt(total)},asetpts=PTS-STARTPTS[aout]"
            )
            final_audio = "[aout]"

        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(out_path_in),
            "-i", str(in_path),
            "-filter_complex", ";".join(filters),
            "-map", "[vout]",
        ]
        if final_audio:
            argv += ["-map", final_audio]
        argv += [
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS,
            *_FASTSTART,
            str(resolved_out),
        ]
        _run_ffmpeg_or_raise(argv)

        result = _render_result(
            out_path_in, resolved_out, sources=[out_path_in, in_path], tool="wipe_video"
        )
        result.update(
            {
                "outgoing": _rel(out_path_in),
                "incoming": _rel(in_path),
                "transition": transition,
                "direction": result_direction,
                "duration": transition_duration,
                "transition_start": start,
                "audio_mode": audio_mode,
                "width": width,
                "height": height,
                "fps": fps,
            }
        )
        return result
