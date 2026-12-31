"""Composite planning (M6.0a): timeline document + fresh probes -> plan.

This module is the pure-Python planning layer for the multi-track
compositor. :func:`plan_composite` translates a loaded timeline document
(:mod:`video_editor.timeline`) and freshly probed media summaries (the
``media.probe.probe_media`` shape) into a validated, immutable
:class:`CompositePlan` that a future graph builder can consume without
inspecting the original timeline document again.

Scope, strictly: planning only. This module never imports FFmpeg or any
rendering helper, never reads or writes files, and never modifies a
project document. Rendering, filter-graph generation and audio mixing
are later increments; nothing here is registered as an MCP tool.

Conventions reused from the existing codebase:

* anticipated failures raise ``ToolError`` (D-004/D-011), identified by
  clip or track wherever possible, and invalid media is never skipped
  silently;
* track kinds come from ``timeline.TRACK_KINDS`` and clip/track lookup
  follows the same document conventions as the build gate;
* the first audio stream is the authoritative audio stream, as in
  ``timeline.add_clip`` and ``tools.common._audio_signature``;
* a ``source_out_frame`` beyond the probed duration is rejected, using
  the M5.4 nearest-frame bound (``round(duration * fps)``);
* volume is bounded to 0.0--2.0 (the ``compose_media`` ceiling) and is
  never silently clamped.

Frame semantics
---------------
``start_frame`` is project-relative; ``source_in_frame`` /
``source_out_frame`` are source-relative (source frames). A clip's
timeline length is derived from its *source-frame* length and converted
to project frames with the ratio ``project_fps / source_fps``, computed
with :class:`fractions.Fraction` so no cumulative floating-point error
accrues and mixed source frame rates are handled exactly (a 20-frame
trim of a 10 fps source is 2 s, i.e. 50 frames at a 25 fps project rate).
The total extent is the maximum integer ``timeline_end_frame`` over all
layers and audio inputs. Seconds are only ever derived at the end, as
``frame / project_fps``.

Audio-only media has no source fps, so its source trim frames are
interpreted in project frames -- the only frame rate defined for it --
and its untrimmed length is ``round(duration * project_fps)`` minus
``source_in_frame``. This extends the existing
``timeline.clip_length_frames`` fallback (``source_out - source_in``)
to the untrimmed case.

Track ordering
--------------
Rendering order follows the *document order* of ``doc["tracks"]``:
the first video track is the bottom layer and later video tracks sit
above it. Numeric suffixes in track ids are never parsed. Within a
track, clips are ordered by ``start_frame`` (stable, so document order
breaks ties). Selection order never influences rendering order.

Summaries and input indexes
---------------------------
``summaries`` may be given as:

* a mapping keyed by clip id (preferred when several clips share a
  file), or by project-relative path; ``input_index`` is the entry's
  position in the mapping's iteration order; or
* a list aligned with ``selected_clip_ids`` (the ``build_timeline``
  convention), or with ``doc["clips"]`` when the counts do not match
  the selection; ``input_index`` is the entry's position in that list.

The first video-track clip in rendering order (bottom track, earliest
start) becomes :attr:`CompositePlan.background`; it is also present as
``video_layers[0]`` -- the background is a resolved view of that layer,
not a second input.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from .. import layout as layouts
from .. import timeline, transitions
from ..timeline import MIN_TRANSITION_FRAMES

__all__ = [
    "AudioInput",
    "BackgroundSpec",
    "CompositePlan",
    "VideoLayer",
    "DEFAULT_SAMPLE_RATE_HZ",
    "MAX_VOLUME",
    "MIN_VOLUME",
    "plan_composite",
]

# Output audio sample rate when the project document records none.
DEFAULT_SAMPLE_RATE_HZ = 48000

# Volume bounds (compose_media's ceiling); out-of-range values are
# rejected, never clamped.
MIN_VOLUME = 0.0
MAX_VOLUME = 2.0

_MISSING = object()


# ---------------------------------------------------------------------------
# plan data structures (frozen: a plan is a resolved, immutable snapshot)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BackgroundSpec:
    """Resolved bottom layer: the base footage a future graph normalizes.

    Mirrors :class:`VideoLayer` for the first video-track clip in
    rendering order, so a graph builder can build the canvas from this
    alone. ``source_width``/``source_height``/``source_fps`` come from
    the freshly probed summary, never from the clip's stored snapshot.
    """

    clip_id: str
    input_index: int
    track_id: str
    source_path: str
    source_in_frame: int
    source_out_frame: int | None
    source_width: int
    source_height: int
    source_fps: float
    video_codec: str | None
    pix_fmt: str | None
    timeline_start_frame: int
    timeline_end_frame: int
    timeline_start_seconds: float
    timeline_end_seconds: float

    @property
    def path(self) -> str:
        """Alias for ``source_path``."""
        return self.source_path

    @property
    def start_frame(self) -> int:
        """Alias for ``timeline_start_frame``."""
        return self.timeline_start_frame

    @property
    def end_frame(self) -> int:
        """Alias for ``timeline_end_frame``."""
        return self.timeline_end_frame


@dataclass(frozen=True)
class VideoLayer:
    """One clip placed on a video track, in bottom-to-top render order."""

    clip_id: str
    input_index: int
    track_id: str
    source_path: str
    source_in_frame: int
    source_out_frame: int | None
    source_width: int
    source_height: int
    source_fps: float
    video_codec: str | None
    pix_fmt: str | None
    timeline_start_frame: int
    timeline_end_frame: int
    timeline_start_seconds: float
    timeline_end_seconds: float
    # xfade name and overlap with the layer before it on the same track.
    transition: str | None = None
    transition_frames: int = 0
    # Stored layout (video_editor.layout), or None to fill the frame.
    layout: dict[str, Any] | None = None
    still: bool = False
    # Degrees FFmpeg turns the picture by when decoding, as phones store it.
    rotation: int = 0

    @property
    def path(self) -> str:
        """Alias for ``source_path``."""
        return self.source_path

    @property
    def start_frame(self) -> int:
        """Alias for ``timeline_start_frame``."""
        return self.timeline_start_frame

    @property
    def end_frame(self) -> int:
        """Alias for ``timeline_end_frame``."""
        return self.timeline_end_frame


@dataclass(frozen=True)
class AudioInput:
    """One clip contributing audio, in document-track order.

    Includes audio-only clips on audio tracks and the audio stream
    embedded in video-track clips (first audio stream only). ``volume``
    is preserved exactly as recorded on the clip. ``source_fps`` is the
    rate the source frames count in, or ``None`` for audio-only files,
    whose source frames are project frames.
    """

    clip_id: str
    input_index: int
    track_id: str
    source_path: str
    source_in_frame: int
    source_out_frame: int | None
    timeline_start_frame: int
    timeline_end_frame: int
    timeline_start_seconds: float
    timeline_end_seconds: float
    volume: float
    audio_codec: str | None
    audio_channels: int | None
    audio_sample_rate_hz: int | None
    source_fps: float | None = None
    # Overlap with the clips before and after it, for the crossfade.
    fade_in_frames: int = 0
    fade_out_frames: int = 0

    @property
    def path(self) -> str:
        """Alias for ``source_path``."""
        return self.source_path

    @property
    def start_frame(self) -> int:
        """Alias for ``timeline_start_frame``."""
        return self.timeline_start_frame

    @property
    def end_frame(self) -> int:
        """Alias for ``timeline_end_frame``."""
        return self.timeline_end_frame


@dataclass(frozen=True)
class CompositePlan:
    """A fully resolved, immutable composite of the selected clips.

    ``video_layers`` is bottom-to-top (document track order, then
    ``start_frame`` within a track) and ``audio_inputs`` follows
    document track order. ``background`` is a resolved view of
    ``video_layers[0]``. ``total_frames`` / ``duration_seconds`` are
    the maximum timeline end across both, in integer frames.
    """

    project_name: str | None
    fps: float
    output_width: int
    output_height: int
    sample_rate_hz: int
    total_frames: int
    duration_seconds: float
    background: BackgroundSpec
    video_layers: tuple[VideoLayer, ...]
    audio_inputs: tuple[AudioInput, ...]

    def __post_init__(self) -> None:
        # Frozen objects may still hold a mutable list if constructed
        # by hand; normalize to tuples so a plan cannot be mutated
        # through its collections.
        object.__setattr__(self, "video_layers", tuple(self.video_layers))
        object.__setattr__(self, "audio_inputs", tuple(self.audio_inputs))

    @property
    def project_fps(self) -> float:
        """Alias for ``fps``."""
        return self.fps

    @property
    def width(self) -> int:
        """Alias for ``output_width``."""
        return self.output_width

    @property
    def height(self) -> int:
        """Alias for ``output_height``."""
        return self.output_height

    @property
    def output_sample_rate_hz(self) -> int:
        """Alias for ``sample_rate_hz``."""
        return self.sample_rate_hz

    @property
    def total_timeline_frames(self) -> int:
        """Alias for ``total_frames``."""
        return self.total_frames

    @property
    def total_duration_seconds(self) -> float:
        """Alias for ``duration_seconds``."""
        return self.duration_seconds

    @property
    def layers(self) -> tuple[VideoLayer, ...]:
        """Alias for ``video_layers``."""
        return self.video_layers


@dataclass(frozen=True)
class _ResolvedClip:
    """Internal per-clip resolution, before partition into layers/audio."""

    clip_id: str
    track_id: str
    kind: str
    source_path: str
    input_index: int
    start_frame: int
    end_frame: int
    source_in_frame: int
    source_out_frame: int | None
    source_fps: float | None
    volume: float
    video_stream: dict[str, Any] | None
    audio_stream: dict[str, Any] | None
    transition: str | None = None  # xfade name
    fade_in_frames: int = 0
    fade_out_frames: int = 0
    layout: dict[str, Any] | None = None
    still: bool = False


# ---------------------------------------------------------------------------
# small validation / arithmetic helpers
# ---------------------------------------------------------------------------


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _to_fraction(value: float) -> Fraction:
    """Exact decimal fraction for an int/float fps or duration.

    ``str()`` keeps values such as 59.94 or 29.97 exact instead of
    importing binary float error into frame arithmetic.
    """
    return Fraction(str(value))


def _round_half_up(value: Fraction) -> int:
    """Nearest integer to *value*, halves rounding up (non-negative)."""
    return math.floor(value + Fraction(1, 2))


def _frame_field(
    clip: dict[str, Any], field: str, clip_id: str, *, required: bool
) -> int | None:
    value = clip.get(field, _MISSING)
    if value is _MISSING or value is None:
        if required:
            raise ToolError(f"clip {clip_id!r} has no usable {field!r}")
        return None
    if not _is_int(value) or value < 0:
        raise ToolError(
            f"clip {clip_id!r} has invalid {field} {value!r} "
            f"(expected an integer >= 0)"
        )
    return value


# ---------------------------------------------------------------------------
# document shape
# ---------------------------------------------------------------------------


def _parse_tracks(doc: dict[str, Any]) -> list[dict[str, Any]]:
    tracks = doc.get("tracks")
    if not isinstance(tracks, list) or not tracks:
        raise ToolError("timeline document has no 'tracks' list")
    seen: set[str] = set()
    parsed: list[dict[str, Any]] = []
    for track in tracks:
        if not isinstance(track, dict):
            raise ToolError("track entry is not a JSON object")
        track_id = track.get("id")
        if not isinstance(track_id, str) or not track_id:
            raise ToolError("track entry has no usable 'id'")
        if track_id in seen:
            raise ToolError(f"duplicate track id {track_id!r}")
        seen.add(track_id)
        if track.get("kind") not in timeline.TRACK_KINDS:
            raise ToolError(
                f"track {track_id!r} has invalid kind {track.get('kind')!r} "
                f"(expected one of {list(timeline.TRACK_KINDS)})"
            )
        parsed.append(track)
    return parsed


def _parse_clips(doc: dict[str, Any]) -> list[dict[str, Any]]:
    clips = doc.get("clips")
    if not isinstance(clips, list):
        raise ToolError("timeline document field 'clips' must be a list")
    if not clips:
        raise ToolError(
            "timeline project has no clips; add clips with add_timeline_clip first"
        )
    seen: set[str] = set()
    parsed: list[dict[str, Any]] = []
    for clip in clips:
        if not isinstance(clip, dict):
            raise ToolError("clip entry is not a JSON object")
        clip_id = clip.get("id")
        if not isinstance(clip_id, str) or not clip_id:
            raise ToolError("clip entry has no usable 'id'")
        if clip_id in seen:
            raise ToolError(f"duplicate clip id {clip_id!r}")
        seen.add(clip_id)
        parsed.append(clip)
    return parsed


def _resolve_selection(
    clips: list[dict[str, Any]], selected_clip_ids: Any
) -> list[str]:
    """Selected clip ids, in the order the caller supplied them.

    ``None`` means every clip in document order. An explicit selection
    must be a non-empty list of known, unique ids -- the same rules as
    ``build_timeline``.
    """
    if selected_clip_ids is None:
        return [clip["id"] for clip in clips]
    if not isinstance(selected_clip_ids, (list, tuple)):
        raise ToolError(
            "selected_clip_ids must be a list of clip ids (or None for all clips), "
            f"got {type(selected_clip_ids).__name__}"
        )
    if not selected_clip_ids:
        raise ToolError(
            "selected_clip_ids must not be empty; pass None to plan all clips "
            "or list at least one clip"
        )
    known = {clip["id"] for clip in clips}
    seen: set[str] = set()
    ordered: list[str] = []
    for clip_id in selected_clip_ids:
        if not isinstance(clip_id, str) or not clip_id:
            raise ToolError(
                f"invalid clip selection entry {clip_id!r} "
                "(expected a non-empty clip id string)"
            )
        if clip_id in seen:
            raise ToolError(
                f"selected_clip_ids must not contain duplicates; "
                f"{clip_id!r} appears more than once"
            )
        seen.add(clip_id)
        if clip_id not in known:
            raise ToolError(
                f"clip {clip_id!r} is not in the timeline project"
            )
        ordered.append(clip_id)
    return ordered


# ---------------------------------------------------------------------------
# summary resolution
# ---------------------------------------------------------------------------


def _lookup_from_entries(
    entries: list[tuple[str, int, Any]],
    ordered_ids: list[str],
    clip_by_id: dict[str, dict[str, Any]],
) -> dict[str, tuple[int, Any]]:
    """Resolve clip ids against (key, input_index, summary) entries.

    Keys match clip ids first, then project-relative paths (for callers
    that probed by file). Unmatched clips are a missing-summary error,
    never a silent skip.
    """
    resolved: dict[str, tuple[int, Any]] = {}
    missing: list[str] = []
    for clip_id in ordered_ids:
        for key, index, summary in entries:
            if key == clip_id:
                resolved[clip_id] = (index, summary)
                break
        else:
            missing.append(clip_id)
    for clip_id in list(missing):
        path = clip_by_id[clip_id].get("path")
        if not isinstance(path, str):
            continue
        for key, index, summary in entries:
            if key == path:
                resolved[clip_id] = (index, summary)
                missing.remove(clip_id)
                break
    if missing:
        raise ToolError(
            f"missing media summary for clip {missing[0]!r}; "
            "every selected clip needs a freshly probed summary"
        )
    return resolved


def _resolve_summaries(
    clips: list[dict[str, Any]],
    ordered_ids: list[str],
    summaries: Any,
) -> dict[str, tuple[int, Any]]:
    """Map each selected clip id to (input_index, summary).

    See the module docstring for the accepted summary shapes.
    """
    if summaries is None:
        raise ToolError(
            "no media summaries provided; plan_composite needs one freshly "
            "probed summary per selected clip"
        )
    clip_by_id = {clip["id"]: clip for clip in clips}
    if isinstance(summaries, Mapping):
        if not summaries:
            raise ToolError("media summaries must not be empty")
        entries = []
        for key, summary in summaries.items():
            if not isinstance(key, str) or not key:
                raise ToolError(
                    f"invalid media summary key {key!r} "
                    "(expected a clip id or path string)"
                )
            entries.append((key, len(entries), summary))
        return _lookup_from_entries(entries, ordered_ids, clip_by_id)
    if isinstance(summaries, (list, tuple)):
        if not summaries:
            raise ToolError("media summaries must not be empty")
        if all(
            isinstance(item, (list, tuple))
            and len(item) == 2
            and isinstance(item[0], str)
            and isinstance(item[1], dict)
            for item in summaries
        ):
            entries = [
                (item[0], index, item[1]) for index, item in enumerate(summaries)
            ]
            seen_keys: set[str] = set()
            for key, _index, _summary in entries:
                if key in seen_keys:
                    raise ToolError(
                        f"duplicate media summary key {key!r}; each (key, "
                        "summary) pair must use a unique clip id or path"
                    )
                seen_keys.add(key)
            return _lookup_from_entries(entries, ordered_ids, clip_by_id)
        if all(isinstance(item, dict) for item in summaries):
            if len(summaries) == len(ordered_ids):
                # Aligned with the selection, as in build_timeline.
                return {
                    clip_id: (index, summaries[index])
                    for index, clip_id in enumerate(ordered_ids)
                }
            if len(summaries) == len(clips):
                # Aligned with doc["clips"]; input_index is the document
                # position, independent of the selection order.
                by_id = {
                    clip["id"]: (index, summaries[index])
                    for index, clip in enumerate(clips)
                }
                return {clip_id: by_id[clip_id] for clip_id in ordered_ids}
            raise ToolError(
                f"media summaries do not align with the selection: got "
                f"{len(summaries)} summaries, expected {len(ordered_ids)} "
                f"(one per selected clip) or {len(clips)} (one per "
                "document clip)"
            )
        raise ToolError(
            "media summaries must be summary objects (or (key, summary) "
            "pairs), got non-summary entries"
        )
    raise ToolError(
        "media summaries must be a mapping keyed by clip id or path, or a "
        f"list aligned with the selection, got {type(summaries).__name__}"
    )


# ---------------------------------------------------------------------------
# per-clip resolution
# ---------------------------------------------------------------------------


def _summary_parts(
    clip_id: str, summary: Any
) -> tuple[list[Any], list[Any], float | None]:
    if not isinstance(summary, dict):
        raise ToolError(
            f"clip {clip_id!r} has an invalid media summary "
            f"(expected a probe summary object, got {type(summary).__name__})"
        )
    video = summary.get("video", [])
    audio = summary.get("audio", [])
    if not isinstance(video, list):
        raise ToolError(f"clip {clip_id!r} summary 'video' must be a list")
    if not isinstance(audio, list):
        raise ToolError(f"clip {clip_id!r} summary 'audio' must be a list")
    fmt = summary.get("format")
    duration: Any = fmt.get("duration_seconds") if isinstance(fmt, dict) else None
    if duration is not None and (not _is_number(duration) or duration <= 0):
        raise ToolError(
            f"clip {clip_id!r} has an invalid duration in its media summary: "
            f"{duration!r} (expected a positive number of seconds)"
        )
    return video, audio, float(duration) if duration is not None else None


def _timeline_length(
    *,
    clip_id: str,
    source_in: int,
    source_out: int | None,
    duration: float | None,
    source_fps: float | None,
    has_video_stream: bool,
    project_fps: Fraction,
) -> int:
    """Project-frame length of a clip's trimmed segment (integer only).

    Source-frame lengths are converted by the fps ratio with exact
    fractions; see the module docstring for the audio-only rule.
    """
    if not has_video_stream:
        # Audio-only: source frames are project frames (no source fps).
        if source_out is not None:
            if duration is not None:
                max_frame = _round_half_up(_to_fraction(duration) * project_fps)
                if source_out > max_frame:
                    raise ToolError(
                        f"clip {clip_id!r}: source_out_frame {source_out} is "
                        f"beyond the clip's duration ({max_frame} frames at "
                        f"{float(project_fps):g} fps; the last usable frame "
                        f"is {max_frame})"
                    )
            return source_out - source_in
        if duration is None:
            raise ToolError(
                f"clip {clip_id!r} has no determinable duration in its media "
                "summary, so its untrimmed timeline length cannot be computed"
            )
        total = _round_half_up(_to_fraction(duration) * project_fps)
        if source_in >= total:
            raise ToolError(
                f"clip {clip_id!r}: source_in_frame {source_in} is beyond "
                f"the clip's duration ({total} frames at "
                f"{float(project_fps):g} fps)"
            )
        return total - source_in

    assert source_fps is not None  # validated by the caller
    source_fps_frac = _to_fraction(source_fps)
    if source_out is not None:
        if duration is not None:
            max_frame = _round_half_up(_to_fraction(duration) * source_fps_frac)
            if source_out > max_frame:
                raise ToolError(
                    f"clip {clip_id!r}: source_out_frame {source_out} is "
                    f"beyond the clip's duration ({max_frame} frames at "
                    f"{source_fps:g} fps; the last usable frame is {max_frame})"
                )
        source_length = source_out - source_in
    else:
        if duration is None:
            raise ToolError(
                f"clip {clip_id!r} has no determinable duration in its media "
                "summary, so its untrimmed timeline length cannot be computed"
            )
        total_source = _round_half_up(_to_fraction(duration) * source_fps_frac)
        if source_in >= total_source:
            raise ToolError(
                f"clip {clip_id!r}: source_in_frame {source_in} is beyond "
                f"the clip's duration ({total_source} frames at "
                f"{source_fps:g} fps)"
            )
        source_length = total_source - source_in
    length = _round_half_up(Fraction(source_length) * project_fps / source_fps_frac)
    if length <= 0:
        raise ToolError(
            f"clip {clip_id!r}: trimmed segment of {source_length} source "
            f"frame(s) at {source_fps:g} fps converts to zero project "
            f"frames at {float(project_fps):g} fps"
        )
    return length


def _resolve_clip(
    clip: dict[str, Any],
    *,
    track_by_id: dict[str, dict[str, Any]],
    input_index: int,
    summary: Any,
    project_fps: float,
) -> _ResolvedClip:
    clip_id = clip["id"]
    path = clip.get("path")
    if not isinstance(path, str) or not path.strip():
        raise ToolError(f"clip {clip_id!r} has no usable 'path'")

    track_id = clip.get("track")
    track = track_by_id.get(track_id) if isinstance(track_id, str) else None
    if track is None:
        raise ToolError(
            f"clip {clip_id!r} references unknown track {track_id!r}"
        )
    kind = track["kind"]

    start_frame = _frame_field(clip, "start_frame", clip_id, required=True)
    assert start_frame is not None
    source_in = _frame_field(clip, "source_in_frame", clip_id, required=False) or 0
    source_out = _frame_field(clip, "source_out_frame", clip_id, required=False)
    if source_out is not None and source_out <= source_in:
        raise ToolError(
            f"clip {clip_id!r}: source_out_frame {source_out} must be greater "
            f"than source_in_frame {source_in}"
        )

    raw_volume = clip.get("volume", _MISSING)
    if raw_volume is _MISSING or raw_volume is None:
        volume = 1.0
    elif not _is_number(raw_volume) or not MIN_VOLUME <= float(raw_volume) <= MAX_VOLUME:
        raise ToolError(
            f"clip {clip_id!r} has invalid volume {raw_volume!r} "
            f"(expected a finite number between {MIN_VOLUME} and {MAX_VOLUME})"
        )
    else:
        volume = float(raw_volume)

    video, audio, duration = _summary_parts(clip_id, summary)

    video_stream: dict[str, Any] | None = None
    source_fps: float | None = None
    if kind == "video":
        if not video:
            raise ToolError(
                f"clip {clip_id!r} is on video track {track_id!r} but has no "
                "video stream in its media summary"
            )
        if len(video) != 1:
            raise ToolError(
                f"clip {clip_id!r} ({path}) must have exactly one video "
                f"stream, found {len(video)}"
            )
        first = video[0]
        if not isinstance(first, dict):
            raise ToolError(f"clip {clip_id!r} has an invalid video stream summary")
        width, height = first.get("width"), first.get("height")
        if not _is_int(width) or width <= 0 or not _is_int(height) or height <= 0:
            raise ToolError(
                f"clip {clip_id!r} ({path}) has no determinable video "
                f"geometry in its media summary (width={width!r}, "
                f"height={height!r})"
            )
        fps_value = first.get("fps")
        if not _is_number(fps_value) or fps_value <= 0:
            raise ToolError(
                f"clip {clip_id!r} ({path}) has no determinable fps in its "
                f"media summary (fps={fps_value!r})"
            )
        source_fps = float(fps_value)
        video_stream = first
    elif not audio:
        raise ToolError(
            f"clip {clip_id!r} is on audio track {track_id!r} but has no "
            "audio stream in its media summary"
        )
    if kind != "video" and video:
        # An audio-track clip carrying a video stream still converts its
        # source-frame length through the source fps (the audio-only rule
        # applies only when there is no video stream at all), so read the
        # first stream's fps here too.
        first = video[0]
        if not isinstance(first, dict):
            raise ToolError(f"clip {clip_id!r} has an invalid video stream summary")
        fps_value = first.get("fps")
        if not _is_number(fps_value) or fps_value <= 0:
            raise ToolError(
                f"clip {clip_id!r} ({path}) has no determinable fps in its "
                f"media summary (fps={fps_value!r})"
            )
        source_fps = float(fps_value)

    audio_stream: dict[str, Any] | None = None
    if audio:
        if not isinstance(audio[0], dict):
            raise ToolError(f"clip {clip_id!r} has an invalid audio stream summary")
        audio_stream = audio[0]  # first audio stream, per project convention

    layout = clip.get("layout")
    if layout is not None and (problem := layouts.check(layout)):
        raise ToolError(f"clip {clip_id!r}: {problem}")
    still = "duration_frames" in clip
    if still:
        length = _frame_field(clip, "duration_frames", clip_id, required=True)
        if not length:
            raise ToolError(f"clip {clip_id!r} has no duration_frames")
    else:
        length = _timeline_length(
            clip_id=clip_id,
            source_in=source_in,
            source_out=source_out,
            duration=duration,
            source_fps=source_fps,
            has_video_stream=bool(video),
            project_fps=_to_fraction(project_fps),
        )
    return _ResolvedClip(
        clip_id=clip_id,
        track_id=track_id,
        kind=kind,
        source_path=path,
        input_index=input_index,
        start_frame=start_frame,
        end_frame=start_frame + length,
        source_in_frame=source_in,
        source_out_frame=source_out,
        source_fps=source_fps,
        volume=volume,
        video_stream=video_stream,
        audio_stream=audio_stream,
        layout=layout,
        still=still,
    )


# ---------------------------------------------------------------------------
# project settings (read-only; no schema changes in this increment)
# ---------------------------------------------------------------------------


def _settings_value(
    doc: dict[str, Any], settings: dict[str, Any], keys: tuple[str, ...]
) -> Any:
    for key in keys:
        value = settings.get(key, _MISSING)
        if value is not _MISSING and value is not None:
            return value
    for key in keys:
        value = doc.get(key, _MISSING)
        if value is not _MISSING and value is not None:
            return value
    return None


def _project_settings(doc: dict[str, Any]) -> tuple[int | None, int | None, int | None]:
    """Optional output resolution / sample rate recorded on the document.

    Reads ``doc["settings"]`` first, then top-level aliases. Current
    project documents carry neither, so callers fall back to the first
    video layer's geometry and :data:`DEFAULT_SAMPLE_RATE_HZ`. A
    half-specified resolution or a malformed value is an error, not a
    guess.
    """
    raw_settings = doc.get("settings", None)
    if raw_settings is None:
        settings: dict[str, Any] = {}
    elif isinstance(raw_settings, dict):
        settings = raw_settings
    else:
        raise ToolError(f"project 'settings' must be an object, got {raw_settings!r}")

    width = _settings_value(doc, settings, ("width", "output_width", "video_width"))
    height = _settings_value(
        doc, settings, ("height", "output_height", "video_height")
    )
    sample_rate = _settings_value(
        doc,
        settings,
        ("sample_rate_hz", "audio_sample_rate_hz", "output_sample_rate_hz", "sample_rate"),
    )

    parsed: dict[str, int | None] = {}
    for label, value in (("width", width), ("height", height)):
        if value is None:
            parsed[label] = None
        elif _is_int(value) and value > 0:
            parsed[label] = value
        else:
            raise ToolError(
                f"project settings {label} is invalid: {value!r} "
                "(expected a positive integer)"
            )
    if (parsed["width"] is None) != (parsed["height"] is None):
        raise ToolError(
            "project settings specify only one output dimension; provide "
            "both width and height, or neither to use the first video "
            "clip's geometry"
        )
    if sample_rate is None:
        parsed_sample_rate = None
    elif _is_int(sample_rate) and sample_rate > 0:
        parsed_sample_rate = sample_rate
    elif isinstance(sample_rate, float) and sample_rate.is_integer() and sample_rate > 0:
        parsed_sample_rate = int(sample_rate)
    else:
        raise ToolError(
            f"project settings sample rate is invalid: {sample_rate!r} "
            "(expected a positive integer)"
        )
    return parsed["width"], parsed["height"], parsed_sample_rate


# ---------------------------------------------------------------------------
# ordering helpers
# ---------------------------------------------------------------------------


def _sorted_on_track(
    resolved: list[_ResolvedClip], track_id: str
) -> list[_ResolvedClip]:
    """Clips of one track ordered by start_frame (stable: document order)."""
    return sorted(
        (clip for clip in resolved if clip.track_id == track_id),
        key=lambda clip: clip.start_frame,
    )


def _check_overlap(group: list[_ResolvedClip]) -> None:
    for previous, current in zip(group, group[1:]):
        if current.start_frame + current.fade_in_frames < previous.end_frame:
            raise ToolError(
                f"clips {previous.clip_id!r} and {current.clip_id!r} overlap "
                f"on track {current.track_id!r}: "
                f"[{previous.start_frame}, {previous.end_frame}) intersects "
                f"[{current.start_frame}, {current.end_frame})"
            )


def _join_transitions(
    group: list[_ResolvedClip], clip_by_id: dict[str, dict[str, Any]]
) -> list[_ResolvedClip]:
    """Apply the stored transitions to the clips of one track.

    A transition only applies when the clip before it is selected as well.
    Lengths are measured again here and can differ by a rounded frame from
    those in the project, so the outgoing clip's end follows the transition.
    """
    joined = list(group)
    for index in range(1, len(joined)):
        previous, current = joined[index - 1], joined[index]
        transition = clip_by_id[current.clip_id].get("transition")
        if transition is None:
            continue
        frames = transition.get("duration_frames") if isinstance(transition, dict) else None
        if not _is_int(frames) or frames < MIN_TRANSITION_FRAMES:
            raise ToolError(
                f"clip {current.clip_id!r} has an invalid transition {transition!r}"
            )
        try:
            xfade_name, _ = transitions.resolve(
                transition.get("type"), transition.get("direction")
            )
        except ValueError as exc:
            raise ToolError(f"clip {current.clip_id!r}: {exc}") from exc
        end = current.start_frame + frames
        if abs(previous.end_frame - end) > 1:
            continue  # an overlap is reported by _check_overlap
        joined[index - 1] = replace(previous, end_frame=end, fade_out_frames=frames)
        joined[index] = replace(current, transition=xfade_name, fade_in_frames=frames)
    return joined


def _to_video_layer(clip: _ResolvedClip, fps: float) -> VideoLayer:
    stream = clip.video_stream
    assert stream is not None  # only video-track clips reach here
    return VideoLayer(
        clip_id=clip.clip_id,
        input_index=clip.input_index,
        track_id=clip.track_id,
        source_path=clip.source_path,
        source_in_frame=clip.source_in_frame,
        source_out_frame=clip.source_out_frame,
        source_width=stream["width"],
        source_height=stream["height"],
        source_fps=float(stream["fps"]),
        video_codec=stream.get("codec") if isinstance(stream.get("codec"), str) else None,
        pix_fmt=stream.get("pix_fmt") if isinstance(stream.get("pix_fmt"), str) else None,
        timeline_start_frame=clip.start_frame,
        timeline_end_frame=clip.end_frame,
        timeline_start_seconds=clip.start_frame / fps,
        timeline_end_seconds=clip.end_frame / fps,
        transition=clip.transition,
        transition_frames=clip.fade_in_frames,
        layout=clip.layout,
        still=clip.still,
        rotation=stream["rotation"] if _is_int(stream.get("rotation")) else 0,
    )


def _to_audio_input(clip: _ResolvedClip, fps: float) -> AudioInput:
    stream = clip.audio_stream
    assert stream is not None  # callers only pass clips with audio
    codec = stream.get("codec")
    channels = stream.get("channels")
    sample_rate = stream.get("sample_rate_hz")
    return AudioInput(
        clip_id=clip.clip_id,
        input_index=clip.input_index,
        track_id=clip.track_id,
        source_path=clip.source_path,
        source_in_frame=clip.source_in_frame,
        source_out_frame=clip.source_out_frame,
        timeline_start_frame=clip.start_frame,
        timeline_end_frame=clip.end_frame,
        timeline_start_seconds=clip.start_frame / fps,
        timeline_end_seconds=clip.end_frame / fps,
        volume=clip.volume,
        audio_codec=codec if isinstance(codec, str) else None,
        audio_channels=channels if _is_int(channels) else None,
        audio_sample_rate_hz=sample_rate if _is_int(sample_rate) else None,
        source_fps=clip.source_fps,
        fade_in_frames=clip.fade_in_frames,
        fade_out_frames=clip.fade_out_frames,
    )


def _background_from_layer(layer: VideoLayer) -> BackgroundSpec:
    return BackgroundSpec(
        clip_id=layer.clip_id,
        input_index=layer.input_index,
        track_id=layer.track_id,
        source_path=layer.source_path,
        source_in_frame=layer.source_in_frame,
        source_out_frame=layer.source_out_frame,
        source_width=layer.source_width,
        source_height=layer.source_height,
        source_fps=layer.source_fps,
        video_codec=layer.video_codec,
        pix_fmt=layer.pix_fmt,
        timeline_start_frame=layer.timeline_start_frame,
        timeline_end_frame=layer.timeline_end_frame,
        timeline_start_seconds=layer.timeline_start_seconds,
        timeline_end_seconds=layer.timeline_end_seconds,
    )


# ---------------------------------------------------------------------------
# planner entry point
# ---------------------------------------------------------------------------


def plan_composite(
    doc: dict[str, Any],
    selected_clip_ids: list[str] | tuple[str, ...] | None = None,
    summaries: Any = None,
) -> CompositePlan:
    """Build a :class:`CompositePlan` from *doc* and fresh *summaries*.

    Pure planning: *doc* is a loaded timeline document (as returned by
    ``timeline.load_project``) and *summaries* are freshly probed media
    summaries in the ``media.probe.probe_media`` shape, one per selected
    clip (see the module docstring for the accepted forms). When
    ``selected_clip_ids`` is None, every clip in the document is
    planned. Selection order never affects rendering order.

    Raises :class:`ToolError` for an invalid document, an invalid or
    missing selection, missing or misaligned summaries, clips without
    the stream their track requires, out-of-range volume, or a project
    without usable video-track footage. Nothing is written and no
    external process is invoked.
    """
    if not isinstance(doc, dict):
        raise ToolError("timeline document must be a JSON object")

    project_name = doc.get("name")
    if project_name is not None and (
        not isinstance(project_name, str) or not project_name
    ):
        raise ToolError("timeline document has no usable 'name'")

    fps_raw = doc.get("fps")
    if not _is_number(fps_raw) or fps_raw <= 0:
        raise ToolError(
            f"project fps is invalid: {fps_raw!r} (expected a positive number)"
        )
    fps = float(fps_raw)

    tracks = _parse_tracks(doc)
    clips = _parse_clips(doc)
    track_by_id = {track["id"]: track for track in tracks}

    ordered_ids = _resolve_selection(clips, selected_clip_ids)
    summary_by_clip = _resolve_summaries(clips, ordered_ids, summaries)
    selected = set(ordered_ids)

    # Resolve in document order so stable start_frame sorts keep the
    # document order as their tie-breaker.
    resolved: list[_ResolvedClip] = []
    for clip in clips:
        if clip["id"] not in selected:
            continue
        input_index, summary = summary_by_clip[clip["id"]]
        resolved.append(
            _resolve_clip(
                clip,
                track_by_id=track_by_id,
                input_index=input_index,
                summary=summary,
                project_fps=fps,
            )
        )

    clip_by_id = {clip["id"]: clip for clip in clips}
    groups = {
        track["id"]: _join_transitions(
            _sorted_on_track(resolved, track["id"]), clip_by_id
        )
        for track in tracks
    }

    video_layers: list[VideoLayer] = []
    for track in tracks:
        if track["kind"] != "video":
            continue
        group = groups[track["id"]]
        _check_overlap(group)
        video_layers.extend(_to_video_layer(clip, fps) for clip in group)
    if not video_layers:
        raise ToolError(
            "timeline project has no usable video-track footage; the "
            "composite needs at least one selected clip on a video track "
            "with a video stream"
        )

    audio_inputs: list[AudioInput] = []
    for track in tracks:
        group = groups[track["id"]]
        _check_overlap(group)
        audio_inputs.extend(
            _to_audio_input(clip, fps) for clip in group if clip.audio_stream is not None
        )

    settings_width, settings_height, settings_sample_rate = _project_settings(doc)
    if settings_width is not None and settings_height is not None:
        output_width, output_height = settings_width, settings_height
    else:
        # An image such as a logo does not decide the size of the render.
        reference = next((v for v in video_layers if not v.still), None)
        if reference is not None:
            output_width = reference.source_width
            output_height = reference.source_height
        else:
            output_width = max(video_layers[0].source_width // 2 * 2, 2)
            output_height = max(video_layers[0].source_height // 2 * 2, 2)
    sample_rate = (
        settings_sample_rate
        if settings_sample_rate is not None
        else DEFAULT_SAMPLE_RATE_HZ
    )

    total_frames = max(
        [layer.timeline_end_frame for layer in video_layers]
        + [entry.timeline_end_frame for entry in audio_inputs]
    )
    if total_frames <= 0:
        raise ToolError("planned timeline has no frames; check clip placements")

    return CompositePlan(
        project_name=project_name,
        fps=fps,
        output_width=output_width,
        output_height=output_height,
        sample_rate_hz=sample_rate,
        total_frames=total_frames,
        duration_seconds=total_frames / fps,
        background=_background_from_layer(video_layers[0]),
        video_layers=tuple(video_layers),
        audio_inputs=tuple(audio_inputs),
    )
