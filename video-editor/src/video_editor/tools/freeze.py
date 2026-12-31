"""Freeze a frame, run an effect on it, resume playback.

Shared by the tools that stop the picture to point something out
(``spotlight_video``, ``annotate_video``). They supply the filters that turn
the still into the effect; this module owns the timing around it:

* The timestamp is snapped to a source frame ``k``. The video is split into
  the frames before ``k``, a still of ``k`` for the freeze, and the frames
  from ``k`` on, so no source frame is lost.
* Audio is silent during the freeze and resumes at frame ``k``.
* Everything happens in one FFmpeg render.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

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
    _run_ffmpeg_or_raise,
)
from .effects import _check_finite

MAX_FREEZE = 60.0
# Short fades around the inserted silence prevent clicks at the cuts.
_DECLICK = 0.01


def in_range(name: str, value: float, low: float, high: float) -> float:
    _check_finite(name, value)
    if not low <= value <= high:
        raise ToolError(f"{name} must be between {low:g} and {high:g}, got {value:g}")
    return float(value)


def positive(name: str, value: float, high: float) -> float:
    _check_finite(name, value)
    if not 0 < value <= high:
        raise ToolError(f"{name} must be > 0 and <= {high:g}, got {value:g}")
    return float(value)


@dataclass(frozen=True)
class Freeze:
    """A freeze in whole frames, so picture and sound share exact cuts."""

    source: Path
    rate: Fraction
    start_frame: int
    frames: int
    short_side: int  # pixels; unaffected by rotation metadata
    has_audio: bool

    @property
    def start(self) -> float:
        return float(self.start_frame / self.rate)

    @property
    def duration(self) -> float:
        return float(self.frames / self.rate)

    def frame_count(self, seconds: float) -> int:
        """*seconds* as whole frames, at least one."""
        return max(round(Fraction(seconds) * self.rate), 1)

    def hold(self, frames: int | None = None) -> str:
        """Filters repeating a single frame for *frames* (default: all)."""
        count = self.frames if frames is None else frames
        return f"loop=loop={count - 1}:size=1:start=0,{self.renumber()}"

    def renumber(self) -> str:
        return f"setpts=N/({timing.format_rate(self.rate)})/TB"


def plan_freeze(source: Path, time_seconds: float, freeze: float) -> Freeze:
    """Validate the timing against *source* and snap it to frames."""
    freeze = positive("freeze_duration", freeze, MAX_FREEZE)
    _check_finite("time_seconds", time_seconds)
    if time_seconds < 0:
        raise ToolError(f"time_seconds must be >= 0, got {time_seconds:g}")

    summary = _probe_summary(source)
    if not summary["video"]:
        raise ToolError(f"{_rel(source)} has no video stream")
    video = summary["video"][0]
    rate = timing.parse_rate(video.get("fps_rational"))
    if not rate or not video.get("width") or not video.get("height"):
        raise ToolError(
            f"could not determine the frame rate and size of {_rel(source)}"
        )
    duration = _video_duration(source) or summary["format"]["duration_seconds"]
    if not duration or duration <= 0:
        raise ToolError(f"could not determine the duration of {_rel(source)}")
    if time_seconds >= duration:
        raise ToolError(
            f"time_seconds ({time_seconds:g}) must be before the end of "
            f"the video ({duration:.3f}s)"
        )
    frames = round(Fraction(freeze) * rate)
    if frames < 3:
        raise ToolError(
            f"freeze_duration ({freeze:g}s) is too short: it must cover "
            f"at least 3 frames at {float(rate):g} fps"
        )
    last_frame = max(round(Fraction(duration) * rate) - 1, 0)
    return Freeze(
        source=source,
        rate=rate,
        start_frame=min(round(Fraction(time_seconds) * rate), last_frame),
        frames=frames,
        short_side=min(video["width"], video["height"]),
        has_audio=bool(summary["audio"]),
    )


def render_freeze(
    plan: Freeze, effect: list[str], out_path: Path, *, tool: str
) -> dict[str, Any]:
    """Render *plan* and return the shared result plus the freeze times.

    *effect* holds filter chains that read the still as ``[frame]`` (one
    4:4:4 frame) and write ``[effect]`` (``plan.frames`` frames).
    """
    filters = _video_filters(plan, effect)
    maps = ["-map", "[vout]"]
    if plan.has_audio:
        filters += _audio_filters(plan.start, plan.duration)
        maps += ["-map", "[aout]"]
    _run_ffmpeg_or_raise([
        "-hide_banner", "-loglevel", "error", "-n",
        "-i", str(plan.source),
        "-filter_complex", ";".join(filters),
        *maps,
        *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
        *_AUDIO_ARGS, *_FASTSTART,
        str(out_path),
    ])

    # Containers without a video-stream duration can claim more than the
    # picture covers. FFmpeg then finds no frame to freeze and succeeds
    # without the effect; do not report that as a finished render.
    end = plan.start + plan.duration
    rendered = _video_duration(out_path)
    if rendered is None or rendered + 0.5 / plan.rate < end:
        out_path.unlink(missing_ok=True)
        raise ToolError(
            f"{_rel(plan.source)} has no video frame at {plan.start:g}s; "
            "choose an earlier time_seconds"
        )
    result = _render_result(plan.source, out_path, tool=tool)
    result.update({
        "freeze_start": plan.start,
        "freeze_end": end,
        "freeze_duration": plan.duration,
    })
    return result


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


def _video_filters(plan: Freeze, effect: list[str]) -> list[str]:
    rate, start = timing.format_rate(plan.rate), plan.start_frame
    pads = ["still", "after"]
    if start:
        pads.insert(0, "before")
    filters = [
        f"[0:v:0]fps={rate}:start_time=0,format=yuv420p,split={len(pads)}"
        + "".join(f"[{pad}]" for pad in pads)
    ]
    if start:
        filters.append(f"[before]trim=end_frame={start}[v0]")
    filters += [
        # 4:4:4 keeps drawn edges and motion free of chroma stepping.
        f"[still]trim=start_frame={start}:end_frame={start + 1},"
        "setpts=PTS-STARTPTS,format=yuv444p[frame]",
        *effect,
        "[effect]format=yuv420p[v1]",
        f"[after]trim=start_frame={start},setpts=PTS-STARTPTS[v2]",
    ]
    inputs = "[v0][v1][v2]" if start else "[v1][v2]"
    # Every segment holds whole frames, so number them instead of rounding the
    # joined timestamps back onto the grid, which can drop one at a cut.
    filters.append(
        f"{inputs}concat=n={len(pads)}:v=1:a=0,"
        f"{plan.renumber()},fps={rate}[vout]"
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
