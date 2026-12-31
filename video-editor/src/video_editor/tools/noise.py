"""``reduce_noise``: remove steady background noise from a recording.

FFmpeg's ``afftdn`` does very little with its default settings unless the
noise happens to sit near -50 dB. This tool finds a stretch with only noise,
plays it to the filter first so that it learns what to remove, and shifts the
sound to the level where the filter works. Both are undone afterwards.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import ducking
from .common import (
    _FASTSTART,
    _probe_summary,
    _render_result,
    _resolve_input,
    _resolve_output,
    _run_ffmpeg_or_raise,
)
from .editing import _AUDIO_EXTENSIONS

_MAX_STRENGTH_DB = 40.0
_MIN_SAMPLE = 0.3  # seconds
_MAX_SAMPLE = 1.5  # longer adds nothing; close to the speech is better
_EDGE = 0.1  # kept clear of the sound around a pause
_SILENT_DB = -75.0

_RATE = 48000  # the filter's delay is known at this rate
_FILTER_DELAY = 1200  # samples
_WORKING_DB = -55.0  # noise level at which afftdn is effective but gentle


def _find_noise(source: Path) -> tuple[float, float]:
    """A stretch of typical background noise, in seconds."""
    powers = ducking.window_powers(source)
    sounds = ducking.loud_ranges(powers, bridge=0.25)
    end_of_file = len(powers) * ducking.WINDOW
    edges = [0.0, *(edge for sound in sounds for edge in sound), end_of_file]

    found = []
    for start, end in zip(edges[::2], edges[1::2]):
        first = start + _EDGE if start > 0 else start
        last = end - _EDGE if end < end_of_file else end
        if last - first < _MIN_SAMPLE:
            continue
        # Next to the sound: a title card far away may be quieter.
        if end < end_of_file:
            first = max(first, last - _MAX_SAMPLE)
        else:
            last = min(last, first + _MAX_SAMPLE)
        windows = powers[round(first / ducking.WINDOW):round(last / ducking.WINDOW)]
        level = sum(windows) / len(windows)
        found.append((level, first, last))
    if not sounds or not found:
        raise ToolError(
            f"{source.name} has no pause to learn the noise from; pass "
            "noise_start and noise_end for a stretch with only noise"
        )
    audible = sorted(item for item in found if item[0] > 10 ** (_SILENT_DB / 10))
    if not audible:
        raise ToolError(f"{source.name} has no noticeable noise in its pauses")
    # The middle one: not a breath, and not an unusually quiet moment.
    _, first, last = audible[len(audible) // 2]
    return first, last


def _check_range(start: Any, end: Any, duration: float) -> tuple[float, float]:
    if start is None or end is None:
        raise ToolError("noise_start and noise_end go together; pass both or neither")
    if not (math.isfinite(start) and math.isfinite(end)):
        raise ToolError("noise_start and noise_end must be finite numbers")
    if not 0 <= start < end <= duration:
        raise ToolError(
            f"noise_start and noise_end must lie within the file (0 to "
            f"{duration:.2f} s) in that order, got {start:g} and {end:g}"
        )
    if end - start < _MIN_SAMPLE:
        raise ToolError(f"the noise sample must last at least {_MIN_SAMPLE:g} s")
    return float(start), float(min(end, start + 10))


def _level(source: Path, start: float, end: float) -> float:
    """RMS level in dB of a stretch, at the file's own rate and channels."""
    report = _run_ffmpeg_or_raise([
        "-hide_banner", "-loglevel", "error",
        "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", str(source),
        "-map", "0:a:0", "-af",
        "astats=metadata=1,ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-",
        "-f", "null", "-",
    ])
    levels = re.findall(r"RMS_level=(-?[\d.]+)", report)
    level = float(levels[-1]) if levels else -math.inf
    if level < _SILENT_DB:
        raise ToolError(
            f"{source.name} has no noticeable noise at {start:.2f}-{end:.2f} s"
        )
    return level


def _filter_graph(level: float, strength_db: float, rate: int) -> str:
    """Input 0 is the noise sample, input 1 the recording."""
    shift = _WORKING_DB - level
    same = f"aresample={_RATE},aformat=sample_fmts=fltp"
    return (
        # One second of noise to learn from, then the recording itself, with
        # room at the end for the delay of the filter.
        f"[0:a:0]{same},aloop=loop=-1:size={_RATE},atrim=end_sample={_RATE},"
        "asetpts=PTS-STARTPTS[noise];"
        # Sound that starts later than the picture gets silence in front.
        f"[1:a:0]aresample=async=1:first_pts=0,{same},apad=pad_len={_FILTER_DELAY}[sound];"
        "[noise][sound]concat=n=2:v=0:a=1,"
        f"volume={shift:.2f}dB:precision=float,"
        "asendcmd=c='0.05 afftdn sn start; 0.95 afftdn sn stop',"
        f"afftdn=nr={strength_db:g},"
        f"volume={-shift:.2f}dB:precision=float,"
        f"atrim=start_sample={_RATE + _FILTER_DELAY},asetpts=PTS-STARTPTS,"
        f"aresample={rate}[clean]"
    )


def _choose_output(
    source: Path, summary: dict[str, Any], output_name: str | None, label: str
) -> tuple[bool, Path, str]:
    """Whether *source* has a picture, the output path, and its extension.

    Sound without a picture gives an audio file.
    """
    # The cover art of a music file is also listed as video.
    video = bool(summary["video"]) and (
        source.suffix.lower() == ".mp4"
        or source.suffix.lower() not in _AUDIO_EXTENSIONS
    )
    suffix = ".mp4" if video else ".m4a"
    out_path = _resolve_output(output_name, default=f"{source.stem}_{label}{suffix}")
    extension = ".mp4" if video else out_path.suffix.lower()
    if extension not in _AUDIO_EXTENSIONS:
        raise ToolError(
            f"unsupported audio extension {extension!r}; supported: "
            f"{', '.join(sorted(_AUDIO_EXTENSIONS))}"
        )
    return video, out_path, extension


def register(server: MCPServer) -> None:
    """Register ``reduce_noise`` on *server*."""

    @server.tool(
        name="reduce_noise",
        title="Reduce noise",
        description=(
            "Remove steady background noise, such as hiss, hum, or a fan, "
            "from a video or audio file. The noise is learned from a pause "
            "in the recording, found automatically. strength_db (1-40, "
            "default 12) is how much quieter the noise gets; above about 20 "
            "voices can start to sound hollow or watery. If the wrong noise "
            "is removed, or there is no pause, pass noise_start and noise_end "
            "(seconds, at least 0.3 s apart) around a moment with only noise. "
            "Changing noise such as traffic, wind, music, or other voices is "
            "not removed well. The picture is copied unchanged. The result "
            "reports noise_level_db and the noise_sample used. Run this "
            "before normalize_loudness, music, or cutting out pauses. The "
            "input must live under input/footage/, input/resources/"
            "<category>/, or output/. Output is a bare filename in output/ "
            "(default <stem>_denoised.mp4, or .m4a for audio files, which can "
            "also be .mp3, .wav, .flac and so on) and is never overwritten."
        ),
    )
    def reduce_noise(
        input: str,
        strength_db: float = 12.0,
        noise_start: float | None = None,
        noise_end: float | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        if not math.isfinite(strength_db) or not 1 <= strength_db <= _MAX_STRENGTH_DB:
            raise ToolError(
                f"strength_db must be between 1 and {_MAX_STRENGTH_DB:g}, "
                f"got {strength_db!r}"
            )
        resolved = _resolve_input(input)
        summary = _probe_summary(resolved)
        duration = summary["format"].get("duration_seconds")
        if not summary["audio"] or duration is None:
            raise ToolError(f"{resolved.name} has no sound to clean up")

        chosen = None
        if noise_start is not None or noise_end is not None:
            chosen = _check_range(noise_start, noise_end, duration)

        video, out_path, extension = _choose_output(
            resolved, summary, output_name, "denoised"
        )

        start, end = chosen or _find_noise(resolved)
        level = _level(resolved, start, end)

        rate = summary["audio"][0].get("sample_rate_hz") or _RATE
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", str(resolved),
            "-i", str(resolved),
        ]
        if video:
            # A separate input for the picture: when it shared one with the
            # sound, FFmpeg 8.0 stopped forever on sound that starts late.
            argv += ["-i", str(resolved)]
        argv += [
            "-filter_complex", _filter_graph(level, strength_db, rate),
        ]
        if video:
            argv += ["-map", "2:v:0", "-c:v", "copy"]
        argv += ["-map", "[clean]", *_AUDIO_EXTENSIONS[extension]["encoders"]]
        if extension in (".mp4", ".m4a"):
            argv += _FASTSTART
        _run_ffmpeg_or_raise([*argv, str(out_path)])

        result = _render_result(resolved, out_path, tool="reduce_noise")
        result["strength_db"] = strength_db
        result["noise_level_db"] = round(level, 1)
        result["noise_sample"] = {"start": round(start, 2), "end": round(end, 2)}
        return result
