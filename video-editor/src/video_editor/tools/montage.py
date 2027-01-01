"""``create_montage``: clips that change on the beat of a piece of music.

Every shot is rendered on its own and the shots are then joined without
encoding them again, so a montage of many clips does not need to have all of
them open at once.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import timing
from ..media import beats as beat_finder
from .analysis import _read_pcm
from .captions import _make_tmp_dir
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
from .cut_points import _number, _scene_changes
from .reframe import _even, _is_hd, _matrix, _shape

_MAX_CLIPS = 50
_MAX_SHOTS = 300
_MAX_BEATS = 32
_MUSIC_SECONDS = 1200  # longer music is not analysed further
_MIN_SHOT = 0.2  # seconds
_FADE_OUT = 1.5  # seconds of music at the end
_MARGIN = 0.05  # seconds to stay away from a shot change in the footage
_SOFT_CHANGE = 5.0  # scdet score; also avoids changes that may not be cuts
_UNCLEAR = 0.45  # music scores 0.7 and more, speech and noise below 0.3


@dataclass(frozen=True)
class Clip:
    path: Path
    summary: dict[str, Any]
    duration: float
    start: float | None  # chosen by the caller
    changes: tuple[float, ...] = ()  # shot changes in the footage


def find_music_beats(
    source: Path, start: float, length: float
) -> beat_finder.Beats | None:
    """The beats in *length* seconds of *source*, counted from its beginning."""
    tmp_dir = _make_tmp_dir()
    try:
        sound = tmp_dir / "bands.pcm"
        bands = beat_finder.BANDS
        filters = [
            f"[0:a:0]{_SOUND_FROM_START},atrim={start:.6f}:{start + length:.6f},"
            f"asetpts=PTS-STARTPTS,aresample={beat_finder.RATE},"
            f"aformat=sample_fmts=fltp:channel_layouts=mono,asplit={len(bands)}"
            + "".join(f"[s{i}]" for i in range(len(bands)))
        ]
        for index, (low, high) in enumerate(bands):
            chain = [f"highpass=f={low}"] if low else []
            chain += [f"lowpass=f={high}"] if high else []
            filters.append(f"[s{index}]{','.join(chain)}[b{index}]")
        pads = "".join(f"[b{i}]" for i in range(len(bands)))
        filters.append(f"{pads}amerge=inputs={len(bands)}[out]")
        _run_ffmpeg_or_raise([
            "-hide_banner", "-loglevel", "error", "-i", str(source),
            "-filter_complex", ";".join(filters), "-map", "[out]",
            "-f", "s16le", "-c:a", "pcm_s16le", str(sound),
        ])
        found = beat_finder.find_beats(_read_pcm(sound))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    if found is None:
        return None
    return beat_finder.Beats(
        [start + time for time in found.times],
        found.first_of_bar, found.bpm, found.clarity,
    )


def cut_times(
    beats: list[float], first: int, every: int, length: float
) -> list[float]:
    """Every *every*-th beat from *first* on, for about *length* seconds.

    Stops at the beat that is nearest to *length*, after at least one shot.
    """
    chosen = beats[first::every]
    if len(chosen) < 2:
        return []
    goal = chosen[0] + length
    last = min(range(1, len(chosen)), key=lambda i: abs(chosen[i] - goal))
    return chosen[:last + 1]


def choose_starts(clip: Clip, lengths: list[float]) -> list[float]:
    """Where in *clip* to take shots of these *lengths*.

    They are spread over the footage. They avoid its own shot changes, which
    would be off the beat, and each other, as long as there is room for that.
    """
    starts: list[float] = []
    if clip.start is not None:
        # One after another from the chosen start, and again from there.
        time = clip.start
        for length in lengths:
            if time + length > clip.duration + 1e-6:
                time = clip.start
            starts.append(time)
            time += length
        return starts
    edges = [0.0, *clip.changes, clip.duration]
    scenes = [
        (a + (_MARGIN if a else 0.0), b - (_MARGIN if b < clip.duration else 0.0))
        for a, b in zip(edges, edges[1:])
    ]
    used: list[tuple[float, float]] = []
    for index, length in enumerate(lengths):
        wish = (clip.duration - length) * (index + 0.5) / len(lengths)
        free = [(a, b - length) for a, b in scenes if b - a >= length]
        fresh = free
        for begin, end in used:
            fresh = [
                part for a, b in fresh
                for part in ((a, min(b, begin - length)), (max(a, end), b))
                if part[1] >= part[0]
            ]
        options = fresh or free or [(wish, wish)]
        start = min(
            (min(max(wish, a), b) for a, b in options), key=lambda t: abs(t - wish)
        )
        starts.append(start)
        used.append((start, start + length))
    return starts


def _parse_clips(raw: Any) -> list[tuple[Path, float | None]]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= _MAX_CLIPS:
        raise ToolError(f"clips must be a list of 1 to {_MAX_CLIPS} videos")
    parsed = []
    for index, item in enumerate(raw):
        label = f"clips[{index}]"
        if isinstance(item, str):
            item = {"input": item}
        if not isinstance(item, dict) or not isinstance(item.get("input"), str):
            raise ToolError(f"{label} must be a path, or an object with input and start")
        unknown = set(item) - {"input", "start"}
        if unknown:
            raise ToolError(f"{label} has unknown fields: {', '.join(sorted(unknown))}")
        start = item.get("start")
        if start is not None:
            if isinstance(start, bool) or not isinstance(start, (int, float)):
                raise ToolError(f"{label}.start must be a number, got {start!r}")
            start = _number(start, f"{label}.start", 0, 86400)
        parsed.append((_resolve_input(item["input"]), start))
    return parsed


def _load_clip(path: Path, start: float | None) -> Clip:
    summary = _probe_summary(path)
    if not summary["video"] or not summary["video"][0].get("width"):
        raise ToolError(f"{path.name} has no picture")
    duration = summary["format"].get("duration_seconds")
    if not duration:
        raise ToolError(f"could not determine the duration of {path.name}")
    if start is not None and start >= duration:
        raise ToolError(f"start {start:g} is past the end of {path.name}")
    return Clip(path, summary, duration, start)


def _render_shot(
    clip: Clip, start: float, frames: int, rate: Fraction,
    size: tuple[int, int], out_path: Path,
) -> None:
    width, height = size
    video = clip.summary["video"][0]
    space = "bt709" if _is_hd(width, height) else "smpte170m"
    # The same size, rate and colour tags for every shot, or they cannot be joined.
    chain = [
        "scale=trunc(iw*sar/2)*2:ih", "setsar=1",
        f"scale={width}:{height}:force_original_aspect_ratio=increase"
        f":force_divisible_by=2:out_range=tv{_matrix(video, width, height)}",
        f"crop={width}:{height}", "setsar=1",
        f"fps={timing.format_rate(rate)}:start_time=0",
        "tpad=stop_mode=clone:stop=-1", "format=yuv420p",
        f"setparams=range=tv:color_primaries={space}:color_trc={space}"
        f":colorspace={space}",
    ]
    seconds = float(frames / rate)
    _run_ffmpeg_or_raise([
        "-hide_banner", "-loglevel", "error", "-n",
        "-ss", f"{start:.6f}", "-t", f"{seconds + 1:.6f}", "-i", str(clip.path),
        "-map", "0:v:0", "-vf", ",".join(chain), "-frames:v", str(frames),
        *_VIDEO_ARGS, "-bf", "0", "-video_track_timescale",
        str(rate.numerator * 100), "-map_metadata", "-1", str(out_path),
    ])


def register(server: MCPServer) -> None:
    """Register ``create_montage`` on *server*."""

    @server.tool(
        name="create_montage",
        title="Create montage",
        description=(
            "Cut clips to the beat of a piece of music: finds the beats and "
            "renders a montage that changes clip on them, in one call. clips "
            "is a list of video paths, in the order to show them, or objects "
            "{input, start} to choose where in the file (seconds) to begin. "
            "Without start, good parts are spread over the file, away from "
            "its own shot changes. The list repeats until the montage is long "
            "enough, showing other parts of the clips. music is an audio file "
            "or a video with sound. beats_per_clip (1-32, default 4, one bar "
            "in most music) sets how long each clip shows: 2 or 1 is faster, "
            "8 is calmer. duration (seconds, default 30) is approximate, since "
            "the montage ends on a beat; it is shorter when the music is. "
            "music_start (seconds, default 0) skips an intro; the montage "
            "begins at the first bar after it. aspect (such as 16:9 or 9:16) "
            "and resolution (240-2160, the shorter side) default to those of "
            "the first clip; other shapes are cropped to fill the frame. The "
            "sound of the clips is not used. Returns the tempo and every cut. "
            "beats_clear=false means that the music has no clear beat, so "
            "check the result. Inputs must live under input/footage/, "
            "input/resources/<category>/, or output/. Output is a bare "
            "filename in output/ (default <music stem>_montage.mp4) and is "
            "never overwritten."
        ),
    )
    def create_montage(
        clips: Any,
        music: str,
        beats_per_clip: int = 4,
        duration: float = 30.0,
        music_start: float = 0.0,
        aspect: str | None = None,
        resolution: int | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(beats_per_clip, bool) or not 1 <= beats_per_clip <= _MAX_BEATS:
            raise ToolError(
                f"beats_per_clip must be between 1 and {_MAX_BEATS}, got {beats_per_clip}"
            )
        duration = _number(duration, "duration", 1, 1200)
        music_start = _number(music_start, "music_start", 0, 86400)
        ratio = None if aspect is None else _shape(aspect)
        if resolution is not None:
            _number(resolution, "resolution", 240, 2160)
        chosen = _parse_clips(clips)
        music_path = _resolve_input(music)
        out_path = _resolve_output(
            output_name, default=f"{music_path.stem}_montage.mp4"
        )
        music_summary = _probe_summary(music_path)
        music_length = music_summary["format"].get("duration_seconds")
        if not music_summary["audio"] or not music_length:
            raise ToolError(f"{music_path.name} has no sound")
        if music_start >= music_length:
            raise ToolError(f"music_start is past the end of {music_path.name}")
        loaded = [_load_clip(path, start) for path, start in chosen]

        # Some music after the end helps to recognise the last beats.
        found = find_music_beats(
            music_path, music_start,
            min(duration + 30, music_length - music_start, _MUSIC_SECONDS + 30),
        )
        if found is None:
            raise ToolError(
                f"no beat found in {music_path.name} from {music_start:g} s on; "
                "choose music with a clear rhythm, or at least 8 seconds of it"
            )
        times = cut_times(found.times, found.first_of_bar, beats_per_clip, duration)
        if not times:
            raise ToolError(
                f"the music has too few beats for one clip of {beats_per_clip} beats"
            )
        if len(times) - 1 > _MAX_SHOTS:
            raise ToolError(
                f"this takes {len(times) - 1} cuts, and {_MAX_SHOTS} is the limit; "
                "use a shorter duration or more beats_per_clip"
            )

        first = loaded[0].summary["video"][0]
        shape = ratio or Fraction(first["width"], first["height"])
        side = _even(Fraction(
            resolution or min(first["width"], first["height"], 2160)
        ))
        size = (side, _even(side / shape)) if shape <= 1 else (_even(side * shape), side)
        rate = timing.source_rate(first.get("fps"), first.get("fps_rational"))
        if rate is None or not 10 <= rate <= 60:
            rate = Fraction(30)

        # Rounded from the start each time, so that errors do not add up.
        marks = [round((time - times[0]) * rate) for time in times]
        frames = [after - before for before, after in zip(marks, marks[1:])]
        if min(frames) / rate < _MIN_SHOT:
            raise ToolError("the clips would flash by; use more beats_per_clip")
        plan = _plan(loaded, [float(count / rate) for count in frames])

        tmp_dir = _make_tmp_dir()
        try:
            names = []
            for index, (clip, start) in enumerate(plan):
                name = f"shot{index}.mp4"
                _render_shot(clip, start, frames[index], rate, size, tmp_dir / name)
                names.append(f"file '{name}'\n")
            (tmp_dir / "shots.txt").write_text("".join(names), encoding="utf-8")
            length = float(marks[-1] / rate)
            fade = min(_FADE_OUT, length / 4)
            _run_ffmpeg_or_raise([
                "-hide_banner", "-loglevel", "error", "-n",
                "-f", "concat", "-i", str(tmp_dir / "shots.txt"),
                "-i", str(music_path),
                "-filter_complex",
                f"[1:a:0]{_SOUND_FROM_START},atrim={times[0]:.6f}:"
                f"{times[0] + length:.6f},asetpts=PTS-STARTPTS,"
                f"afade=t=in:d=0.01,afade=t=out:st={length - fade:.6f}:d={fade:.6f}"
                "[music]",
                "-map", "0:v:0", "-map", "[music]", "-c:v", "copy",
                *_AUDIO_ARGS, *_FASTSTART, str(out_path),
            ])
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        sources = list(dict.fromkeys([*(clip.path for clip in loaded), music_path]))
        result = _render_result(
            loaded[0].path, out_path, sources=sources, tool="create_montage"
        )
        del result["input"]
        result.update({
            "music": _rel(music_path),
            "music_start": round(times[0], 3),
            "bpm": round(found.bpm, 1),
            "beats_clear": found.clarity >= _UNCLEAR,
            "width": size[0],
            "height": size[1],
            "shot_count": len(plan),
            "shots": [
                {
                    "time": round(float(mark / rate), 3),
                    "input": _rel(clip.path),
                    "source_start": round(start, 3),
                }
                for mark, (clip, start) in zip(marks, plan)
            ],
        })
        return result


def _plan(clips: list[Clip], lengths: list[float]) -> list[tuple[Clip, float]]:
    """The clip and its start for every shot; the clips take turns."""
    plan: list[tuple[Clip, float] | None] = [None] * len(lengths)
    changes: dict[Path, tuple[float, ...]] = {}
    for offset, clip in enumerate(clips):
        turns = range(offset, len(lengths), len(clips))
        wanted = [lengths[index] for index in turns]
        if not wanted:
            continue
        room = clip.duration - (clip.start or 0.0)
        # A frame too few does not show; the last one is held.
        if max(wanted) > room + 0.05:
            raise ToolError(
                f"{clip.path.name} has {room:.2f} s to show, and its turn takes "
                f"{max(wanted):.2f} s; use fewer beats_per_clip or a longer clip"
            )
        if clip.start is None:
            if clip.path not in changes:
                changes[clip.path] = tuple(
                    change["time"]
                    for change in _scene_changes(clip.path, None, _SOFT_CHANGE)
                )
            clip = Clip(
                clip.path, clip.summary, clip.duration, None, changes[clip.path]
            )
        for index, start in zip(turns, choose_starts(clip, wanted)):
            plan[index] = (clip, max(start, 0.0))
    return [shot for shot in plan if shot is not None]
