"""Media-composition tool: background music, sound effects, image overlays.

``compose_media`` layers the project's resource library onto an input video
in a single FFmpeg render pass (one re-encode, so no cumulative generation
loss):

* ``music`` — one background track, either mixed over the existing audio
  (``mode: "mix"``) or replacing it entirely (``mode: "replace"``). The
  track is looped so it always covers the full video duration. An
  optional ``start`` delays where it enters the *video* timeline (0 to
  the video duration); an optional ``start_in_track`` seeks into the
  *music track itself* before looping (0 to the track duration), so a
  short clip can start part-way through a long track. An optional
  ``duck_db`` lowers the music while the video's own audio is active
  (see :mod:`.ducking`).
* ``sound_effects`` — short clips played additively on top of the audio at
  a given start time; they never replace anything.
* ``images`` — stills shown over the footage, either full-screen
  (``mode: "full"``, cover-cropped to the frame) or embedded
  picture-in-picture (``mode: "embed"``, a cover-cropped box at a corner or
  center position).

All three sections are optional, but at least one must be present. Resource
files resolve through the same input containment rules as every other tool
(D-005): footage, ``input/resources/<category>/``, or ``output/`` (earlier
renders chain in, D-020).
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import ducking
from .common import (
    _AUDIO_ARGS,
    _FASTSTART,
    _SOUND_FROM_START,
    _VIDEO_ARGS,
    _probe_summary,
    _render_result,
    _resolve_input,
    _resolve_output,
    _run_ffmpeg_or_raise,
)

# Allowed fields per section object; unknown fields are rejected so typos
# fail loudly instead of being silently ignored.
_MUSIC_KEYS = frozenset({"file", "mode", "volume", "start", "start_in_track", "duck_db"})
_SFX_KEYS = frozenset({"file", "start", "volume"})
_IMAGE_KEYS = frozenset({"file", "start", "end", "mode", "position", "width_pct"})

_MUSIC_MODES = ("mix", "replace")
_IMAGE_MODES = ("full", "embed")
_POSITIONS = ("top-left", "top-right", "bottom-left", "bottom-right", "center")

# Volume bounds (amix runs with normalize=0, so 1.0 is a faithful pass-through
# and 2.0 is the practical ceiling before clipping becomes the caller's job).
_MAX_VOLUME = 2.0
_DEFAULT_MIX_VOLUME = 0.5
_DEFAULT_VOLUME = 1.0
_MAX_DUCK_DB = 40.0

# Picture-in-picture defaults: box width as a percentage of the frame width,
# and the margin between the box and the frame edge in pixels.
_DEFAULT_WIDTH_PCT = 30
_MIN_WIDTH_PCT = 5
_MAX_WIDTH_PCT = 100
_OVERLAY_MARGIN = 24


def _default_name(resolved: Path) -> str:
    return f"{resolved.stem}_composed.mp4"


# ---------------------------------------------------------------------------
# validation helpers
# ---------------------------------------------------------------------------


def _check_time(raw: Any, label: str, unit: str = "seconds") -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ToolError(f"{label} must be a number of {unit}, got {raw!r}")
    value = float(raw)
    if not math.isfinite(value):
        raise ToolError(f"{label} must be a finite number, got {raw!r}")
    return value


def _check_volume(raw: Any, label: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ToolError(f"{label} must be a number, got {raw!r}")
    value = float(raw)
    if not math.isfinite(value) or not 0.0 <= value <= _MAX_VOLUME:
        raise ToolError(
            f"{label} must be a finite number between 0 and {_MAX_VOLUME}, "
            f"got {raw!r}"
        )
    return value


def _check_start(raw: Any, label: str, duration: float) -> float:
    value = _check_time(raw, label)
    if value < 0:
        raise ToolError(f"{label} must be >= 0, got {value}")
    if value >= duration:
        raise ToolError(
            f"{label} ({value}) is beyond the input duration ({duration:.2f}s)"
        )
    return value


def _reject_unknown(item: dict, allowed: frozenset[str], label: str) -> None:
    unknown = set(item) - allowed
    if unknown:
        raise ToolError(
            f"{label} has unknown field(s): {', '.join(sorted(unknown))}. "
            f"Supported: {', '.join(sorted(allowed))}."
        )


def _resolve_audio_file(raw: Any, label: str) -> Path:
    """Resolve a resource path and require it to carry an audio stream."""
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError(f"{label}.file must be a non-empty string")
    resolved = _resolve_input(raw.strip())
    summary = _probe_summary(resolved)
    if not summary["audio"]:
        raise ToolError(f"{resolved.name} has no audio stream; an audio file is required")
    return resolved


def _resolve_image_file(raw: Any, label: str) -> Path:
    """Resolve a resource path and require it to be viewable as a still."""
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError(f"{label}.file must be a non-empty string")
    resolved = _resolve_input(raw.strip())
    summary = _probe_summary(resolved)
    if not summary["video"]:
        raise ToolError(f"{resolved.name} has no video/image stream; an image file is required")
    return resolved


# ---------------------------------------------------------------------------
# section parsers
# ---------------------------------------------------------------------------


def _parse_music(raw: Any, duration: float) -> dict[str, Any]:
    """Validate the ``music`` object and apply defaults.

    ``mode`` defaults to ``mix``; ``volume`` defaults to 0.5 in mix mode and
    1.0 in replace mode; ``start`` defaults to 0 and must fall inside the
    probed input duration; ``start_in_track`` defaults to 0 and must fall
    inside the probed music-track duration. The two starts are independent:
    ``start`` positions the music within the video timeline, while
    ``start_in_track`` seeks into the track itself before it loops.
    """
    if not isinstance(raw, dict):
        raise ToolError(f"music must be an object, got {type(raw).__name__}")
    _reject_unknown(raw, _MUSIC_KEYS, "music")

    mode = raw.get("mode", "mix")
    if mode not in _MUSIC_MODES:
        raise ToolError(
            f"music.mode must be one of {', '.join(_MUSIC_MODES)}, got {mode!r}"
        )

    default_volume = _DEFAULT_MIX_VOLUME if mode == "mix" else _DEFAULT_VOLUME
    volume = (
        _check_volume(raw["volume"], "music.volume")
        if raw.get("volume") is not None
        else default_volume
    )
    duck_db = 0.0
    if raw.get("duck_db") is not None:
        duck_db = _check_time(raw["duck_db"], "music.duck_db", "decibels")
        if not 0 <= duck_db <= _MAX_DUCK_DB:
            raise ToolError(
                f"music.duck_db must be between 0 and {_MAX_DUCK_DB:g}, "
                f"got {raw['duck_db']!r}"
            )
    if duck_db and mode == "replace":
        raise ToolError(
            "music.duck_db needs mode 'mix'; 'replace' removes the audio the "
            "music would make room for"
        )
    start = _check_start(raw["start"], "music.start", duration) if raw.get("start") is not None else 0.0

    path = _resolve_audio_file(raw.get("file"), "music")
    start_in_track = 0.0
    if raw.get("start_in_track") is not None:
        start_in_track = _check_time(raw["start_in_track"], "music.start_in_track")
        if start_in_track < 0:
            raise ToolError(
                f"music.start_in_track must be >= 0, got {start_in_track}"
            )
        track_duration = _probe_summary(path)["format"].get("duration_seconds")
        if track_duration is None:
            raise ToolError(
                f"could not determine the duration of {path.name}; "
                "music.start_in_track needs a probed track duration"
            )
        if start_in_track >= track_duration:
            raise ToolError(
                f"music.start_in_track ({start_in_track}) is beyond the "
                f"music track duration ({track_duration:.2f}s)"
            )

    return {
        "path": path,
        "mode": mode,
        "volume": volume,
        "start": start,
        "start_in_track": start_in_track,
        "duck_db": duck_db,
    }


def _parse_sound_effects(raw: Any, duration: float) -> list[dict[str, Any]]:
    """Validate the ``sound_effects`` list and normalize every entry."""
    if not isinstance(raw, list) or not raw:
        raise ToolError("sound_effects must be a non-empty list of sound-effect objects")
    parsed: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        label = f"sound_effects[{index}]"
        if not isinstance(item, dict):
            raise ToolError(f"{label} must be an object, got {type(item).__name__}")
        _reject_unknown(item, _SFX_KEYS, label)
        start = _check_start(item.get("start"), f"{label}.start", duration)
        volume = (
            _check_volume(item["volume"], f"{label}.volume")
            if item.get("volume") is not None
            else _DEFAULT_VOLUME
        )
        parsed.append(
            {
                "path": _resolve_audio_file(item.get("file"), label),
                "start": start,
                "volume": volume,
            }
        )
    return parsed


def _parse_images(raw: Any, duration: float) -> list[dict[str, Any]]:
    """Validate the ``images`` list and normalize every entry.

    ``end`` is optional (default: the probed input duration) and clamps to
    it; ``position``/``width_pct`` only apply to ``embed`` mode.
    """
    if not isinstance(raw, list) or not raw:
        raise ToolError("images must be a non-empty list of image objects")
    parsed: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        label = f"images[{index}]"
        if not isinstance(item, dict):
            raise ToolError(f"{label} must be an object, got {type(item).__name__}")
        _reject_unknown(item, _IMAGE_KEYS, label)

        mode = item.get("mode", "embed")
        if mode not in _IMAGE_MODES:
            raise ToolError(
                f"{label}.mode must be one of {', '.join(_IMAGE_MODES)}, got {mode!r}"
            )

        start = _check_start(item.get("start"), f"{label}.start", duration)
        if item.get("end") is not None:
            end = _check_time(item["end"], f"{label}.end")
            if end <= start:
                raise ToolError(
                    f"{label}.end ({end}) must be greater than start ({start})"
                )
            end = min(end, duration)
        else:
            end = duration

        position = item.get("position", "top-right")
        if position not in _POSITIONS:
            raise ToolError(
                f"{label}.position must be one of {', '.join(_POSITIONS)}, "
                f"got {position!r}"
            )
        width_pct = (
            item["width_pct"]
            if item.get("width_pct") is not None
            else _DEFAULT_WIDTH_PCT
        )
        if isinstance(width_pct, bool) or not isinstance(width_pct, (int, float)):
            raise ToolError(f"{label}.width_pct must be a number, got {width_pct!r}")
        width_pct = float(width_pct)
        if not math.isfinite(width_pct) or not _MIN_WIDTH_PCT <= width_pct <= _MAX_WIDTH_PCT:
            raise ToolError(
                f"{label}.width_pct must be a number between {_MIN_WIDTH_PCT} "
                f"and {_MAX_WIDTH_PCT}, got {width_pct!r}"
            )
        if mode == "full" and ("position" in item or "width_pct" in item):
            raise ToolError(
                f"{label}.position and {label}.width_pct apply to 'embed' mode "
                "only; remove them for a full-screen image"
            )

        parsed.append(
            {
                "path": _resolve_image_file(item.get("file"), label),
                "start": start,
                "end": end,
                "mode": mode,
                "position": position,
                "width_pct": width_pct,
            }
        )
    return parsed


# ---------------------------------------------------------------------------
# filtergraph construction
# ---------------------------------------------------------------------------


def _overlay_position(position: str) -> tuple[str, str]:
    """Return the overlay x/y expressions for a named position."""
    margin = str(_OVERLAY_MARGIN)
    x = {
        "top-left": margin,
        "bottom-left": margin,
        "top-right": "W-w-24",
        "bottom-right": "W-w-24",
        "center": "(W-w)/2",
    }[position]
    y = {
        "top-left": margin,
        "top-right": margin,
        "bottom-left": "H-h-24",
        "bottom-right": "H-h-24",
        "center": "(H-h)/2",
    }[position]
    return x, y


def _image_scale_filter(spec: dict[str, Any], width: int, height: int) -> str:
    """Cover-crop an image to the full frame or its embed box, then normalize
    the sample aspect ratio so the overlay is not stretched."""
    if spec["mode"] == "full":
        return (
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},setsar=1"
        )
    box_w = max(2, round(width * spec["width_pct"] / 100))
    box_h = max(2, round(box_w * 9 / 16))
    return (
        f"scale={box_w}:{box_h}:force_original_aspect_ratio=increase,"
        f"crop={box_w}:{box_h},setsar=1"
    )


# ---------------------------------------------------------------------------
# tool registration
# ---------------------------------------------------------------------------


def register(server: MCPServer) -> None:
    """Register the media-composition tool on *server*."""

    @server.tool(
        name="compose_media",
        title="Compose media",
        description=(
            "Layer background music, sound effects, and image overlays onto "
            "an input video in a single FFmpeg render (one re-encode). At "
            "least one of music/sound_effects/images is required. music: "
            "{file, mode?, volume?, start?, start_in_track?} — one "
            "background track; mode 'mix' (default) layers it over the "
            "video's existing audio, 'replace' swaps the audio track for "
            "it; the track is looped to cover the full duration; volume "
            "0-2 (default 0.5 in mix mode, 1.0 in replace mode); start "
            "optionally delays where the music enters the video timeline "
            "(seconds, inside the input duration); start_in_track "
            "optionally seeks into the music track itself before it "
            "loops (seconds, inside the track duration) — use it to "
            "start a short clip part-way through a long track; duck_db "
            "(0-40, default 0 = off; 12 is a good start) lowers the music by "
            "that many decibels while the video's own audio is active, such "
            "as speech, and raises it again in pauses — to duck under a "
            "separate narration file, first add it to the video with "
            "compose_media, then add the music to that render. "
            "sound_effects: a list of {file, start, volume?} clips played "
            "additively on top of the audio at start (seconds; must be "
            "inside the input duration). images: a list of {file, start, "
            "end?, mode?, position?, width_pct?} stills shown over the "
            "footage; mode 'full' covers the whole frame (cover-cropped), "
            "'embed' (default) shows a picture-in-picture box; position is "
            "top-left/top-right/bottom-left/bottom-right/center (default "
            "top-right); width_pct is the box width as a percent of the "
            "frame width (5-100, default 30, embed mode only); end is "
            "optional and clamps to the input duration. All resource files "
            "must live under input/footage/ or input/resources/<category>/, or output/ (earlier renders chain in). "
            "Output is a bare filename inside output/ (default: <input stem>"
            "_composed.mp4) and is never overwritten."
        ),
    )
    def compose_media(
        input: str,
        # ``Any`` on purpose (same rationale as add_captions): the strict
        # annotations would make framework validation reject bad shapes with
        # a raw pydantic dump; the parsers below raise friendly ToolErrors.
        music: Any = None,
        sound_effects: Any = None,
        images: Any = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        summary = _probe_summary(resolved)
        duration = summary["format"].get("duration_seconds")
        if duration is None:
            raise ToolError(
                f"could not determine the duration of {resolved.name}; "
                "media composition needs a probed duration"
            )
        if not summary["video"]:
            raise ToolError(
                f"{resolved.name} has no video stream; there is nothing to "
                "compose onto"
            )
        if music is None and not sound_effects and not images:
            raise ToolError(
                "nothing to compose: provide at least one of music, "
                "sound_effects, or images"
            )
        width = summary["video"][0]["width"]
        height = summary["video"][0]["height"]
        has_audio = bool(summary["audio"])

        music_spec = _parse_music(music, duration) if music is not None else None
        if music_spec is not None and music_spec["duck_db"] and not has_audio:
            raise ToolError(
                f"music.duck_db: {resolved.name} has no audio for the music "
                "to make room for"
            )
        sfx_specs = _parse_sound_effects(sound_effects, duration) if sound_effects else []
        image_specs = _parse_images(images, duration) if images else []

        out_path = _resolve_output(output_name, default=_default_name(resolved))

        # Input layout: 0 = video, then music, then sound effects, then
        # images. Every looped input (-stream_loop -1 music, -loop 1 images)
        # is capped with -t so it reaches EOF. An unbounded loop never EOFs:
        # the endless music keeps amix=duration=longest spinning forever, and
        # overlay's output runs for the longest input, so an uncapped image
        # would stretch the result past the video. The music cap carries a
        # +1s margin (the graph re-trims to the video duration anyway) and,
        # when ``start_in_track`` seeks into the track, enough loop
        # iterations to supply the full video duration; image caps use
        # exactly the video duration so the overlay output is never
        # stretched beyond it.
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
        ]
        filters: list[str] = []
        next_index = 1
        if music_spec is not None:
            track_start = music_spec["start_in_track"]
            if track_start > 0:
                # Seek into the looped track and keep looping from there.
                # Cap generously: a seek near the end of a short track needs
                # many loop iterations to supply the video duration, and
                # the +1s margin covers the atrim window's edge.
                track_duration = _probe_summary(music_spec["path"])["format"].get(
                    "duration_seconds"
                ) or duration
                loops = math.ceil(duration / max(track_duration - track_start, 1e-9))
                cap = track_start + loops * track_duration + 1.0
            else:
                cap = duration + 1.0
            argv += [
                "-stream_loop", "-1",
                "-t", f"{cap:.3f}",
                "-i", str(music_spec["path"]),
            ]
            music_spec["index"] = next_index
            next_index += 1
        for spec in sfx_specs:
            argv += ["-i", str(spec["path"])]
            spec["index"] = next_index
            next_index += 1
        for spec in image_specs:
            argv += ["-loop", "1", "-t", f"{duration:.3f}", "-i", str(spec["path"])]
            spec["index"] = next_index
            next_index += 1

        ducked: list[tuple[float, float]] = []
        curve_path: Path | None = None
        if music_spec is not None and music_spec["duck_db"]:
            ducked = ducking.find_sound(resolved)
            curve_path = ducking.write_curve(
                ducking.gain_curve(ducked, music_spec["duck_db"], duration + 1.0)
            )
            argv += [
                "-f", "s16le", "-ar", str(ducking.CURVE_RATE), "-ac", "1",
                "-i", str(curve_path),
            ]
            curve_index = next_index

        # Video chain: chain one overlay per image; the final label is the
        # last [voutN] (or the raw input stream when there are no images).
        prev_video = "[0:v]"
        for position, spec in enumerate(image_specs):
            label = f"[img{position}]"
            filters.append(
                f"[{spec['index']}:v]{_image_scale_filter(spec, width, height)}{label}"
            )
            x_expr, y_expr = _overlay_position(spec["position"])
            filters.append(
                f"{prev_video}{label}overlay=x='{x_expr}':y='{y_expr}'"
                f":enable='between(t,{spec['start']},{spec['end']})'[vout{position}]"
            )
            prev_video = f"[vout{position}]"

        # Audio chain: the background music (looped, trimmed, optionally
        # delayed and leveled) plus every sound effect delayed to its start
        # time. In mix mode the original audio stays in the mix; in replace
        # mode it does not. Sound effects always layer on top.
        audio_sources: list[str] = []
        if music_spec is not None:
            track_start = music_spec["start_in_track"]
            if track_start > 0:
                chain = (
                    f"atrim={track_start}:{track_start + duration},"
                    "asetpts=PTS-STARTPTS"
                )
            else:
                chain = f"atrim=0:{duration},asetpts=PTS-STARTPTS"
            if music_spec["start"] > 0:
                chain += f",adelay={int(round(music_spec['start'] * 1000))}:all=1"
            chain += f",volume={music_spec['volume']}"
            if curve_path is not None:
                # amultiply needs both inputs in the same format. The curve
                # adapts to the music: converting mono music to stereo would
                # make it 3 dB quieter.
                track = _probe_summary(music_spec["path"])["audio"][0]
                mono = track.get("channels") == 1
                layout = "mono" if mono else "stereo"
                same = (
                    f"aresample={track.get('sample_rate_hz') or 48000},"
                    f"aformat=sample_fmts=fltp:channel_layouts={layout}"
                )
                copies = "c0=c0" if mono else "c0=c0|c1=c0"
                filters.append(
                    f"[{curve_index}:a]pan={layout}|{copies},{same}[duck]"
                )
                filters.append(
                    f"[{music_spec['index']}:a]{chain},{same}[music];"
                    "[music][duck]amultiply[bgm]"
                )
            else:
                filters.append(f"[{music_spec['index']}:a]{chain}[bgm]")
            if music_spec["mode"] == "replace":
                audio_sources.append("[bgm]")
            else:
                if has_audio:
                    filters.append(f"[0:a]{_SOUND_FROM_START}[original]")
                    audio_sources.append("[original]")
                audio_sources.append("[bgm]")
        for spec in sfx_specs:
            label = f"[fx{spec['index']}]"
            filters.append(
                f"[{spec['index']}:a]adelay={int(round(spec['start'] * 1000))}:all=1,"
                f"volume={spec['volume']}{label}"
            )
            audio_sources.append(label)

        if audio_sources:
            if len(audio_sources) > 1:
                joined = "".join(audio_sources)
                filters.append(
                    f"{joined}amix=inputs={len(audio_sources)}:"
                    f"duration=longest:normalize=0[amixed]"
                )
                final_audio = "[amixed]"
            else:
                final_audio = audio_sources[0]
            # Trim the composed audio to exactly the video duration and reset
            # its timestamps. The apad=whole_dur pad that used to run here was
            # removed: it intermittently deadlocks the filtergraph at frame 0
            # with this ffmpeg build. Background music is looped and trimmed to
            # the video duration anyway, so the mix already spans the clip.
            filters.append(
                f"{final_audio}atrim=0:{duration},asetpts=PTS-STARTPTS[aout]"
            )

        if filters:
            argv += ["-filter_complex", ";".join(filters)]
        if image_specs:
            argv += ["-map", prev_video]
        else:
            argv += ["-map", "0:v:0"]
        if audio_sources:
            argv += ["-map", "[aout]"]
        else:
            argv += ["-map", "0:a:0?"]
        argv += [
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS,
            *_FASTSTART,
            str(out_path),
        ]
        try:
            _run_ffmpeg_or_raise(argv)
        finally:
            if curve_path is not None:
                curve_path.unlink(missing_ok=True)

        result = _render_result(resolved, out_path, tool="compose_media")
        if music_spec is not None:
            result["music_mode"] = music_spec["mode"]
            if music_spec["duck_db"]:
                result["music_ducked_seconds"] = round(
                    sum(max(min(end, duration) - start, 0) for start, end in ducked), 2
                )
        result["sound_effect_count"] = len(sfx_specs)
        result["image_count"] = len(image_specs)
        return result
