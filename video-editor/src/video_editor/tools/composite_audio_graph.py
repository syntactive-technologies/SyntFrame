"""Audio filter-graph builder (M6.0c): :class:`CompositePlan` -> filter string.

This module is the pure-Python counterpart of the M6.0a planning layer
(:mod:`video_editor.tools.compositor`) and the M6.0b video graph builder
(:mod:`video_editor.tools.composite_graph`). :func:`build_audio_filter_graph`
translates a validated, immutable plan into a deterministic FFmpeg
``filter_complex`` graph string for the audio output only. The graph is
assembled from the plan's input indices, source trim frames, timeline
positions, per-clip volumes, and sample rate; source paths are never
embedded in filter expressions.

Scope, strictly: graph construction only. This module never imports
FFmpeg or any rendering helper, never reads or writes files, never
executes a subprocess, and is not registered as an MCP tool. Video
graphs, ducking, loudness normalization, and
track-level volume are later increments. Callers pass the plan's inputs
as ``-i`` in ``input_index`` order and map the final ``[aout]`` label.

Conventions reused from the existing codebase:

* anticipated failures raise ``ToolError`` (D-004/D-011), identified by
  clip or track wherever possible;
* per-input normalization follows ``tools.common._concat_reencode``
  (``atrim``, ``asetpts=PTS-STARTPTS``, ``aresample``,
  ``aformat=sample_fmts=fltp:channel_layouts=stereo``);
* placement uses ``adelay`` (the same mechanism as
  ``tools.overlay_video`` / ``tools.compose_media``), and mixing follows
  ``tools.compose_media`` / ``tools.overlay_video`` (``amix`` with
  ``duration=longest:normalize=0`` so per-clip volumes are faithful).

Graph shape
-----------
The base is a finite silence source (``aevalsrc``) trimmed to
``total_frames`` at the project fps -- the audio analogue of the video
builder's black canvas. Every audio input is normalized onto that base
and all inputs are mixed with ``amix=duration=longest:normalize=0``,
so overlapping clips sum and the silence base keeps the output at the
full project duration (periods with no audio are silence, never a
premature end). A final ``atrim`` pins the mix to exactly
``total_frames``. ``apad`` is deliberately not used: ``compose_media``
notes it intermittently deadlocks the filtergraph, and the finite
silence base makes it unnecessary.

Each audio input chain, in plan order:

1. ``aresample=async=1:first_pts=0`` puts silence before sound that starts
   later than the picture, then ``atrim`` by source frames converted to
   seconds -- at the clip's source fps when the file has a video stream (on a video or an audio
   track), or at the project fps for audio-only clips (the planner's
   audio-only rule: source frames are project frames when the clip has
   no video stream).
   ``source_out_frame`` is the exclusive end frame; when it is ``None``
   the trim runs to the end of the source;
2. ``asetpts=PTS-STARTPTS`` followed by ``adelay=<ms>:all=1`` (omitted
   when the offset is 0) -- resets the trimmed timestamps and shifts
   the clip to its timeline position. ``<ms>`` is
   ``timeline_start_frame / plan.fps`` in milliseconds, rounded to the
   nearest millisecond from the exact frame/fps fraction; each offset
   is derived absolutely from its frame, so rounding never accumulates
   across clips. A ``asetpts=PTS-STARTPTS+<offset>/TB`` timestamp shift
   was used originally but was empirically neutralized by this FFmpeg
   build (offset clips played at t=0 and were then cut off by the final
   ``atrim``), so placement uses the ``adelay`` mechanism that
   ``overlay_video`` and ``compose_media`` already rely on. ``amix``
   pads with silence before the clip's first timestamp, and the
   silence base anchors t=0;
3. ``aresample``/``aformat`` -- resamples to ``plan.sample_rate_hz``
   and normalizes to ``fltp``/``stereo``;
4. ``volume=<clip volume>`` -- applied exactly as recorded on the clip
   (validated against the planner's ``MIN_VOLUME``/``MAX_VOLUME``;
   never clamped).

A clip in a transition also fades in or out over the shared frames, right
after ``asetpts``. The curve is ``qsin``, which keeps the loudness of two
different sounds even.

All timing values are derived from integer frames with
:class:`fractions.Fraction` (seconds only at emission, rounded to six
decimal places -- at most 0.5 microseconds of emission rounding), so
identical plans produce byte-identical graphs.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from fractions import Fraction
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from .compositor import (
    MAX_VOLUME,
    MIN_VOLUME,
    AudioInput,
    CompositePlan,
    VideoLayer,
)

__all__ = ["build_audio_filter_graph"]


# ---------------------------------------------------------------------------
# small numeric helpers (all graph values are validated numbers, so no
# filter-expression escaping is needed anywhere in the generated string)
# ---------------------------------------------------------------------------


def _is_int(value: Any) -> bool:
    """True for real integers (``bool`` excluded, as in the planner)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    """True for finite ``int``/``float`` values (``bool`` excluded)."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _format_seconds(frames: int, fps: float) -> str:
    """Seconds for *frames* at *fps*, computed exactly with fractions.

    The result is rounded to six decimal places (microsecond precision,
    far finer than any frame period) and trailing zeros are stripped,
    so the emitted text is deterministic for a given frame/fps pair.
    """
    seconds = Fraction(frames, 1) / Fraction(str(fps))
    rounded = round(seconds * 1_000_000) / 1_000_000
    text = f"{rounded:.6f}"
    return text.rstrip("0").rstrip(".")


def _check_int_field(
    value: Any, *, what: str, minimum: int | None = None, strict_minimum: int | None = None
) -> int:
    if not _is_int(value):
        raise ToolError(f"{what} must be an integer, got {value!r}")
    if minimum is not None and value < minimum:
        raise ToolError(f"{what} must be >= {minimum}, got {value}")
    if strict_minimum is not None and value <= strict_minimum:
        raise ToolError(f"{what} must be > {strict_minimum}, got {value}")
    return value


# ---------------------------------------------------------------------------
# plan validation
# ---------------------------------------------------------------------------


def _validate_audio_input(audio: Any, *, total_frames: int) -> AudioInput:
    """Validate one audio input against the plan invariants the planner sets."""
    if not isinstance(audio, AudioInput):
        raise ToolError(
            f"audio_inputs entries must be AudioInput instances, "
            f"got {type(audio).__name__}"
        )
    label = (
        f"clip {audio.clip_id!r}" if isinstance(audio.clip_id, str) else "an audio input"
    )
    if not isinstance(audio.clip_id, str) or not audio.clip_id:
        raise ToolError(f"{label} has no usable clip_id")
    if not isinstance(audio.track_id, str) or not audio.track_id:
        raise ToolError(f"clip {audio.clip_id!r} has no usable track_id")
    if not isinstance(audio.source_path, str) or not audio.source_path:
        raise ToolError(f"clip {audio.clip_id!r} has no usable source_path")
    _check_int_field(audio.input_index, what=f"clip {audio.clip_id!r} input_index", minimum=0)
    _check_int_field(
        audio.source_in_frame,
        what=f"clip {audio.clip_id!r} source_in_frame",
        minimum=0,
    )
    if audio.source_out_frame is not None:
        _check_int_field(
            audio.source_out_frame,
            what=f"clip {audio.clip_id!r} source_out_frame",
            strict_minimum=audio.source_in_frame,
        )
    _check_int_field(
        audio.timeline_start_frame,
        what=f"clip {audio.clip_id!r} timeline_start_frame",
        minimum=0,
    )
    _check_int_field(
        audio.timeline_end_frame,
        what=f"clip {audio.clip_id!r} timeline_end_frame",
        strict_minimum=audio.timeline_start_frame,
    )
    if audio.timeline_end_frame > total_frames:
        raise ToolError(
            f"clip {audio.clip_id!r} timeline_end_frame "
            f"{audio.timeline_end_frame} extends beyond the plan's "
            f"total_frames {total_frames}"
        )
    length = audio.timeline_end_frame - audio.timeline_start_frame
    for field in ("fade_in_frames", "fade_out_frames"):
        value = _check_int_field(
            getattr(audio, field), what=f"clip {audio.clip_id!r} {field}", minimum=0
        )
        if value > length:
            raise ToolError(
                f"clip {audio.clip_id!r} {field} {value} is longer than the "
                f"clip ({length} frames)"
            )
    if not _is_number(audio.volume) or not MIN_VOLUME <= float(audio.volume) <= MAX_VOLUME:
        raise ToolError(
            f"clip {audio.clip_id!r} has invalid volume {audio.volume!r} "
            f"(expected a finite number between {MIN_VOLUME} and {MAX_VOLUME})"
        )
    if audio.audio_sample_rate_hz is not None:
        _check_int_field(
            audio.audio_sample_rate_hz,
            what=f"clip {audio.clip_id!r} audio_sample_rate_hz",
            minimum=1,
        )
    if audio.audio_channels is not None:
        _check_int_field(
            audio.audio_channels,
            what=f"clip {audio.clip_id!r} audio_channels",
            minimum=1,
        )
    if audio.source_fps is not None and (
        not _is_number(audio.source_fps) or audio.source_fps <= 0
    ):
        raise ToolError(
            f"clip {audio.clip_id!r} source_fps must be a positive number or "
            f"None, got {audio.source_fps!r}"
        )
    if audio.audio_codec is not None and (
        not isinstance(audio.audio_codec, str) or not audio.audio_codec
    ):
        raise ToolError(
            f"clip {audio.clip_id!r} audio_codec must be a non-empty string "
            f"or None, got {audio.audio_codec!r}"
        )
    return audio


def _validate_plan(plan: Any) -> tuple[CompositePlan, tuple[AudioInput, ...]]:
    if not isinstance(plan, CompositePlan):
        raise ToolError(
            f"build_audio_filter_graph needs a CompositePlan, "
            f"got {type(plan).__name__}"
        )
    if not _is_number(plan.fps) or plan.fps <= 0:
        raise ToolError(f"plan fps must be a positive number, got {plan.fps!r}")
    _check_int_field(plan.total_frames, what="plan total_frames", minimum=1)
    _check_int_field(plan.sample_rate_hz, what="plan sample_rate_hz", minimum=1)
    inputs = plan.audio_inputs
    if not isinstance(inputs, Sequence) or isinstance(inputs, (str, bytes)):
        raise ToolError("plan audio_inputs must be a sequence of AudioInput")
    layers = plan.video_layers
    if not isinstance(layers, Sequence) or isinstance(layers, (str, bytes)):
        raise ToolError("plan video_layers must be a sequence of VideoLayer")

    checked = tuple(
        _validate_audio_input(audio, total_frames=plan.total_frames) for audio in inputs
    )
    seen_clip_ids: set[str] = set()
    seen_input_indices: set[int] = set()
    for audio in checked:
        if audio.clip_id in seen_clip_ids:
            raise ToolError(
                f"duplicate clip_id {audio.clip_id!r} in plan audio_inputs"
            )
        if audio.input_index in seen_input_indices:
            raise ToolError(
                f"duplicate input_index {audio.input_index} in plan audio_inputs "
                f"(clip {audio.clip_id!r}); two inputs cannot share one [N:a] stream"
            )
        seen_clip_ids.add(audio.clip_id)
        seen_input_indices.add(audio.input_index)
    return plan, checked


def _source_fps_for(audio: AudioInput, layers: Sequence[Any]) -> float | None:
    """Source fps for *audio*'s trim, or ``None`` when audio-only.

    Audio embedded in a video-track clip shares the video layer's
    source frames, so the layer's ``source_fps`` applies (and the two
    must agree on the shared placement fields, as the planner derives
    both from one resolved clip). An audio input with no matching video
    layer sits on an audio track: its own ``source_fps`` applies, which
    is ``None`` for audio-only files, whose source frames the planner
    already treats as project frames.
    """
    for layer in layers:
        if not isinstance(layer, VideoLayer) or layer.clip_id != audio.clip_id:
            continue
        for field in (
            "input_index",
            "track_id",
            "source_in_frame",
            "source_out_frame",
            "timeline_start_frame",
            "timeline_end_frame",
        ):
            if getattr(layer, field) != getattr(audio, field):
                raise ToolError(
                    f"audio input {audio.clip_id!r} {field} "
                    f"{getattr(audio, field)!r} does not match the video "
                    f"layer for the same clip ({getattr(layer, field)!r}); "
                    "embedded audio must mirror its video layer"
                )
        if not _is_number(layer.source_fps) or layer.source_fps <= 0:
            raise ToolError(
                f"clip {audio.clip_id!r} source_fps must be a positive number, "
                f"got {layer.source_fps!r}"
            )
        return float(layer.source_fps)
    return None if audio.source_fps is None else float(audio.source_fps)


# ---------------------------------------------------------------------------
# graph construction
# ---------------------------------------------------------------------------


def _silence_chain(*, duration: str, sample_rate: int, label: str) -> str:
    """Finite silence source of *duration* seconds at *sample_rate* Hz."""
    return (
        f"aevalsrc=0|0:d={duration}:s={sample_rate}:c=stereo,"
        f"aresample={sample_rate},"
        f"aformat=sample_fmts=fltp:channel_layouts=stereo[{label}]"
    )


def _audio_chain(
    audio: AudioInput,
    *,
    trim_fps: float,
    project_fps: float,
    sample_rate: int,
    label: str,
) -> str:
    """Trim, place, resample, and level one audio input.

    Placement uses ``adelay=<ms>:all=1`` after ``asetpts=PTS-STARTPTS``,
    mirroring ``overlay_video`` and ``compose_media``. The delay is
    computed from the exact frame/fps fraction and rounded to the
    nearest millisecond (at most 0.5 ms of error, derived absolutely
    from the clip's own frame so it never accumulates). An
    ``asetpts=PTS-STARTPTS+<offset>/TB`` timestamp shift was used
    originally, but this FFmpeg build silently neutralizes it (verified
    with two-tone fixtures: offset clips play at t=0), so the delay
    mechanism is used instead. Zero-offset chains omit ``adelay``.
    """
    trim_spec = f"start={_format_seconds(audio.source_in_frame, trim_fps)}"
    if audio.source_out_frame is not None:
        trim_spec += f":end={_format_seconds(audio.source_out_frame, trim_fps)}"
    delay_ms = round(
        (Fraction(audio.timeline_start_frame, 1) / Fraction(str(project_fps)))
        * 1000
    )
    # Sound that starts after the picture gets silence in front, or resetting
    # the timestamps would play it too early.
    parts = [
        f"[{audio.input_index}:a]aresample=async=1:first_pts=0,"
        f"atrim={trim_spec},asetpts=PTS-STARTPTS"
    ]
    if audio.fade_in_frames:
        seconds = _format_seconds(audio.fade_in_frames, project_fps)
        parts.append(f"afade=t=in:st=0:d={seconds}:curve=qsin")
    if audio.fade_out_frames:
        length = audio.timeline_end_frame - audio.timeline_start_frame
        start = _format_seconds(length - audio.fade_out_frames, project_fps)
        seconds = _format_seconds(audio.fade_out_frames, project_fps)
        parts.append(f"afade=t=out:st={start}:d={seconds}:curve=qsin")
    if delay_ms:
        parts.append(f"adelay={delay_ms}:all=1")
    parts.extend(
        [
            f"aresample={sample_rate}",
            "aformat=sample_fmts=fltp:channel_layouts=stereo",
            f"volume={float(audio.volume):g}",
        ]
    )
    return ",".join(parts) + f"[{label}]"


def build_audio_filter_graph(plan: CompositePlan) -> str:
    """Return the deterministic FFmpeg audio ``filter_complex`` graph.

    The graph assumes the plan's inputs are supplied as ``-i`` arguments
    in ``input_index`` order and that the caller maps the final
    ``[aout]`` label. It is audio-only: video layers and sample rates
    of the source streams are used only to resolve trim timing and
    resampling. Plans without audio inputs produce pure silence for the
    full project duration. Identical plans produce byte-identical
    strings.
    """
    plan, inputs = _validate_plan(plan)
    project_fps = float(plan.fps)
    sample_rate = plan.sample_rate_hz
    duration = _format_seconds(plan.total_frames, project_fps)

    if not inputs:
        return _silence_chain(duration=duration, sample_rate=sample_rate, label="aout")

    parts: list[str] = [
        _silence_chain(duration=duration, sample_rate=sample_rate, label="silence")
    ]
    mix_inputs = ["[silence]"]
    for position, audio in enumerate(inputs):
        source_fps = _source_fps_for(audio, plan.video_layers)
        # Files with a video stream trim at their own fps; audio-only
        # source frames are project frames.
        trim_fps = source_fps if source_fps is not None else project_fps
        label = f"a{position}"
        parts.append(
            _audio_chain(
                audio,
                trim_fps=trim_fps,
                project_fps=project_fps,
                sample_rate=sample_rate,
                label=label,
            )
        )
        mix_inputs.append(f"[{label}]")

    parts.append(
        "".join(mix_inputs)
        + f"amix=inputs={len(mix_inputs)}:duration=longest:normalize=0[mixed]"
    )
    parts.append(f"[mixed]atrim=0:{duration},asetpts=PTS-STARTPTS[aout]")
    return ";".join(parts)
