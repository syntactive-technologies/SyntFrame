"""Cut out the pauses in speech: ``remove_pauses``.

Pauses are found by level, as in :mod:`.cut_points`, but more carefully:
deleting a softly spoken word is worse than leaving a pause in.

All cuts fall on whole picture frames. The picture is cut with ``select``. The
sound is cut here instead of in FFmpeg, whose ``aselect`` only works on blocks
of samples: each piece starts at the sample that belongs to its first frame, so
the two cannot drift apart, however many cuts there are.
"""

from __future__ import annotations

import array
import math
import sys
import uuid
from fractions import Fraction
from pathlib import Path
from typing import Any, BinaryIO

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import timing
from . import ducking
from .analysis import _cleanup_pcm, _scratch_dir
from .common import (
    _FASTSTART,
    _SOUND_FROM_START,
    _VIDEO_ARGS,
    _probe_summary,
    _render_result,
    _resolve_input,
    _run_ffmpeg_or_raise,
)
from .cut_points import _number
from .editing import _AUDIO_EXTENSIONS
from .noise import _choose_output

_BLEND = 0.02  # seconds of crossfade at each cut, against clicks
_AUDIO_GRID = Fraction(100)  # cuts per second without a picture
# The list of cuts is part of the FFmpeg command, which Windows limits to
# 32,767 characters.
_MAX_CUTS = 700
_MAX_ENTRIES = 500  # in the answer, to keep it readable
_CHUNK = 1 << 20


def find_cuts(
    sounds: list[tuple[float, float]],
    duration: float,
    grid: Fraction,
    min_pause: float,
    keep_pause: float,
) -> list[tuple[int, int]]:
    """Frames to remove, as (first, end) on *grid*.

    Half of *keep_pause* stays next to each stretch of sound.
    """
    total = math.ceil(Fraction(duration) * grid)
    edges = [0.0, *(edge for sound in sounds for edge in sound), duration]
    shortest = min_pause - ducking.WINDOW / 2  # sound is measured in windows
    cuts = []
    for start, end in zip(edges[::2], edges[1::2]):
        if end - start <= shortest:
            continue
        first = 0
        if start > 0:
            first = math.ceil(Fraction(start + keep_pause / 2) * grid)
        last = total
        if end < duration:
            last = math.floor(Fraction(end - keep_pause / 2) * grid)
        if last > first:
            cuts.append((first, last))
    return cuts


def _select(cuts: list[tuple[int, int]], total: int) -> str:
    """FFmpeg expression that is 1 for the frames to keep.

    A tree of comparisons: a sum with a term for every cut would be nested too
    deeply for FFmpeg.
    """
    edges = [edge for cut in cuts for edge in cut]

    def tree(low: int, high: int) -> str:
        # The frame lies between edges[low - 1] and edges[high].
        if low == high:
            return "1" if low % 2 == 0 else "0"
        middle = (low + high) // 2
        return f"if(lt(n,{edges[middle]}),{tree(low, middle)},{tree(middle + 1, high)})"

    if edges[-1] >= total:
        edges.pop()  # the file may have a frame more than expected
    return tree(0, len(edges))


def _read(source: BinaryIO, start: int, size: int) -> bytes:
    """*size* bytes from *start*, with silence beyond the end of the file."""
    source.seek(start)
    return source.read(size).ljust(size, b"\0")


def _blend(before: bytes, after: bytes, channels: int) -> bytes:
    """Fade from one piece of 16-bit sound into another of the same length."""
    old, new = array.array("h", before), array.array("h", after)
    if sys.byteorder != "little":
        old.byteswap()
        new.byteswap()
    count = len(new) // channels
    for index in range(len(new)):
        share = (index // channels + 0.5) / count
        new[index] = round(old[index] * (1 - share) + new[index] * share)
    if sys.byteorder != "little":
        new.byteswap()
    return new.tobytes()


def cut_sound(
    source: Path,
    target: Path,
    cuts: list[tuple[int, int]],
    total: int,
    grid: Fraction,
    rate: int,
    channels: int,
) -> None:
    """Copy raw 16-bit sound from *source* to *target* without the *cuts*."""
    width = 2 * channels
    edges = [0, *(edge for cut in cuts for edge in cut), total]
    blend = round(_BLEND * rate)
    written_frames = 0
    written = 0  # samples
    with source.open("rb") as reader, target.open("wb") as writer:
        tail = None  # what would have followed the previous piece
        for first, end in zip(edges[::2], edges[1::2]):
            if end <= first:
                continue
            written_frames += end - first
            start = round(first / grid * rate)
            # Measured from the start of the result, so rounding cannot add up.
            size = round(written_frames / grid * rate) - written
            written += size
            position = 0
            if tail is not None:
                position = min(blend, size)
                head = _read(reader, start * width, position * width)
                writer.write(_blend(tail[:position * width], head, channels))
            while position < size:
                step = min(size - position, _CHUNK)
                writer.write(_read(reader, (start + position) * width, step * width))
                position += step
            tail = _read(reader, (start + size) * width, blend * width)


def register(server: MCPServer) -> None:
    """Register ``remove_pauses`` on *server*."""

    @server.tool(
        name="remove_pauses",
        title="Remove pauses",
        description=(
            "Cut the pauses out of a video or audio file with speech, in one "
            "render. Pauses of at least min_pause seconds (0.2-60, default "
            "0.7) are shortened to keep_pause seconds (0-10, default 0.3, "
            "less than min_pause); at the very beginning and end, half of "
            "that stays. A pause is where the sound is at least quiet_db "
            "(6-40, default 24) quieter than the speech. Lower it when pauses "
            "with room noise stay in; raise it when soft words disappear. "
            "Continuous music or loud background noise hides pauses, so add "
            "music afterwards, and run reduce_noise first on a noisy "
            "recording. Also add captions afterwards, since all times "
            "change. The picture jumps at each cut. Returns the removed "
            "parts as cuts [{start, end}], in seconds of the input. To only "
            "see the pauses, use find_cut_points. The input must live under "
            "input/footage/, input/resources/<category>/, or output/. Output "
            "is a bare filename in output/ (default <stem>_tight.mp4, or .m4a "
            "for audio files) and is never overwritten."
        ),
    )
    def remove_pauses(
        input: str,
        min_pause: float = 0.7,
        keep_pause: float = 0.3,
        quiet_db: float = 24.0,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        min_pause = _number(min_pause, "min_pause", 0.2, 60)
        keep_pause = _number(keep_pause, "keep_pause", 0, 10)
        quiet_db = _number(quiet_db, "quiet_db", 6, 40)
        if keep_pause >= min_pause:
            raise ToolError(
                f"keep_pause ({keep_pause:g}) must be less than min_pause "
                f"({min_pause:g})"
            )
        resolved = _resolve_input(input)
        summary = _probe_summary(resolved)
        duration = summary["format"].get("duration_seconds")
        if not summary["audio"] or not duration:
            raise ToolError(f"{resolved.name} has no sound to find pauses in")
        video, out_path, extension = _choose_output(
            resolved, summary, output_name, "tight"
        )
        grid = _AUDIO_GRID
        if video:
            picture = summary["video"][0]
            grid = timing.source_rate(picture.get("fps"), picture.get("fps_rational"))
            if grid is None:
                raise ToolError(f"{resolved.name} has no known frame rate")

        sounds = ducking.loud_ranges(
            ducking.window_powers(resolved),
            bridge=min_pause - ducking.WINDOW / 2,
            range_db=quiet_db,
        )
        if not sounds:
            raise ToolError(f"{resolved.name} is silent from beginning to end")
        # The last window can run past the end of the file.
        sounds = [(start, min(end, duration)) for start, end in sounds]
        cuts = find_cuts(sounds, duration, grid, min_pause, keep_pause)
        if not cuts:
            raise ToolError(
                f"no pauses of {min_pause:g} seconds or more found in "
                f"{resolved.name}; try a shorter min_pause, or a lower quiet_db "
                "if there is background noise"
            )
        if len(cuts) > _MAX_CUTS:
            raise ToolError(
                f"found {len(cuts)} pauses, and at most {_MAX_CUTS} can be cut in "
                "one render; use a longer min_pause or split the file"
            )

        total = math.ceil(Fraction(duration) * grid)
        audio = summary["audio"][0]
        rate = audio.get("sample_rate_hz") or 48000
        channels = 1 if audio.get("channels") == 1 else 2
        raw = ["-f", "s16le", "-ar", str(rate), "-ac", str(channels)]
        scratch = _scratch_dir()
        whole, short = (scratch / f"pauses_{uuid.uuid4().hex}.pcm" for _ in range(2))
        try:
            _run_ffmpeg_or_raise([
                "-hide_banner", "-loglevel", "error", "-i", str(resolved),
                "-map", "0:a:0", "-af", _SOUND_FROM_START, *raw, str(whole),
            ])
            cut_sound(whole, short, cuts, total, grid, rate, channels)
            _cleanup_pcm(whole)
            argv = ["-hide_banner", "-loglevel", "error", "-n"]
            if video:
                exact = timing.format_rate(grid)
                argv += [
                    "-i", str(resolved), *raw, "-i", str(short),
                    "-filter_complex",
                    f"[0:v:0]fps={exact}:start_time=0,"
                    f"select='{_select(cuts, total)}',"
                    f"setpts=N/({exact})/TB,fps={exact},format=yuv420p[v]",
                    "-map", "[v]", "-map", "1:a:0", *_VIDEO_ARGS,
                ]
            else:
                argv += [*raw, "-i", str(short)]
            argv += _AUDIO_EXTENSIONS[extension]["encoders"]
            if extension in (".mp4", ".m4a"):
                argv += _FASTSTART
            _run_ffmpeg_or_raise([*argv, str(out_path)])
        finally:
            _cleanup_pcm(whole)
            _cleanup_pcm(short)

        result = _render_result(resolved, out_path, tool="remove_pauses")
        result.update({
            "input_duration_seconds": duration,
            "pauses_cut": len(cuts),
            "removed_seconds": round(
                float(sum(end - first for first, end in cuts) / grid), 2
            ),
            "cuts": [
                {
                    "start": round(float(first / grid), 2),
                    "end": round(min(float(end / grid), duration), 2),
                }
                for first, end in cuts[:_MAX_ENTRIES]
            ],
        })
        return result
