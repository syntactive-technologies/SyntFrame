"""Video filter-graph builder (M6.0b): :class:`CompositePlan` -> filter string.

This module is the pure-Python counterpart of the M6.0a planning layer
(:mod:`video_editor.tools.compositor`). :func:`build_video_filter_graph`
translates a validated, immutable plan into a deterministic FFmpeg
``filter_complex`` graph string for the video output only. The graph is
assembled from the plan's input indices, source trim frames, timeline
positions, and track ordering; source paths are never embedded in filter
expressions.

Scope, strictly: graph construction only. This module never imports
FFmpeg or any rendering helper, never reads or writes files, never
executes a subprocess, and is not registered as an MCP tool. Audio
graphs, mixing, volume, and keyframes are later
increments; titles are in :mod:`.title_graph`. Callers pass the plan's inputs as ``-i`` in ``input_index``
order and map the final ``[vout]`` label.

Conventions reused from the existing codebase:

* anticipated failures raise ``ToolError`` (D-004/D-011), identified by
  clip or track wherever possible;
* per-input normalization follows ``tools.common._concat_reencode``
  (``trim``, ``setpts=PTS-STARTPTS``, ``scale`` with
  ``force_original_aspect_ratio=decrease`` plus ``pad``, ``setsar=1``,
  ``format=yuv420p``) and the ``fps`` matching of
  ``tools.overlay_video``;
* overlay windows use the ``enable='between(t,...)'`` idiom from
  ``tools.overlay_video``.

Graph shape
-----------
The base canvas is a finite black ``color`` source sized to the plan's
output resolution and trimmed to ``total_frames`` at the project fps; it
is *not* the first video layer. Every layer is normalized onto that
canvas in plan order (bottom-to-top: document track order, then
``start_frame`` within a track) with an ``overlay`` filter, so higher
tracks composite above lower tracks and gaps show black.

Each layer chain, in order:

1. ``trim`` by source frames converted to seconds at the layer's
   source fps (``source_out_frame`` is the exclusive end frame; when it
   is ``None`` the trim runs to the end of the source);
2. ``setpts=PTS-STARTPTS+<offset>/TB`` — resets the trimmed timestamps
   and shifts them by the layer's timeline start, expressed in project
   frames, so the overlay input is aligned with the canvas timeline.
   The offset is divided by ``TB`` because filter-expression constants
   are in timebase units, not seconds: a bare ``+<offset>`` shifts by
   only that many timebase ticks and the layer renders at t=0;
3. ``fps=<project fps>`` — resamples the layer to the project frame
   rate, so clips of any source frame rate share one timeline;
4. scale/pad to the output resolution, ``setsar=1``, ``format=yuv420p``.

The overlay uses ``eof_action=pass`` (when a clip ends, the canvas
passes through unchanged instead of freezing the last frame) and
``shortest=0``, so shorter clips never terminate the composition; the
finite canvas alone determines the output length. The ``enable``
window (timeline start/end, in project frames) additionally gates the
overlay to the clip's placed interval.

Layers joined by transitions are first combined into one picture with
``xfade``, and then placed like a single layer. ``xfade`` stops early when
the outgoing layer runs out, so that layer is held on its last frame up to
its planned length.

A layer with a layout, or a still image, is scaled to its own size instead of
being padded with black, and keeps its transparency, so the layers below show
around it. In a transition between such layers, colours are multiplied by
their transparency during ``xfade``: mixing them with the black behind
transparent pixels would make them darker halfway.

All timing values are derived from integer frames with
:class:`fractions.Fraction` (seconds only at emission, rounded to six
decimal places), so identical plans produce byte-identical graphs.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from fractions import Fraction
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from .. import layout as layouts
from .. import transitions
from .compositor import BackgroundSpec, CompositePlan, VideoLayer

__all__ = ["build_video_filter_graph"]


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


def _format_fps(value: float) -> str:
    """Render a frame rate the way existing tools do (``:g``)."""
    return f"{value:g}"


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


def _validate_layer(layer: Any, *, total_frames: int) -> VideoLayer:
    """Validate one layer against the plan invariants the planner sets."""
    if not isinstance(layer, VideoLayer):
        raise ToolError(
            f"video_layers entries must be VideoLayer instances, "
            f"got {type(layer).__name__}"
        )
    label = f"clip {layer.clip_id!r}" if isinstance(layer.clip_id, str) else "a video layer"
    if not isinstance(layer.clip_id, str) or not layer.clip_id:
        raise ToolError(f"{label} has no usable clip_id")
    if not isinstance(layer.track_id, str) or not layer.track_id:
        raise ToolError(f"clip {layer.clip_id!r} has no usable track_id")
    if not isinstance(layer.source_path, str) or not layer.source_path:
        raise ToolError(f"clip {layer.clip_id!r} has no usable source_path")
    _check_int_field(layer.input_index, what=f"clip {layer.clip_id!r} input_index", minimum=0)
    _check_int_field(
        layer.source_width, what=f"clip {layer.clip_id!r} source_width", minimum=1
    )
    _check_int_field(
        layer.source_height, what=f"clip {layer.clip_id!r} source_height", minimum=1
    )
    if not _is_number(layer.source_fps) or layer.source_fps <= 0:
        raise ToolError(
            f"clip {layer.clip_id!r} source_fps must be a positive number, "
            f"got {layer.source_fps!r}"
        )
    _check_int_field(
        layer.source_in_frame,
        what=f"clip {layer.clip_id!r} source_in_frame",
        minimum=0,
    )
    if layer.source_out_frame is not None:
        _check_int_field(
            layer.source_out_frame,
            what=f"clip {layer.clip_id!r} source_out_frame",
            strict_minimum=layer.source_in_frame,
        )
    _check_int_field(
        layer.timeline_start_frame,
        what=f"clip {layer.clip_id!r} timeline_start_frame",
        minimum=0,
    )
    _check_int_field(
        layer.timeline_end_frame,
        what=f"clip {layer.clip_id!r} timeline_end_frame",
        strict_minimum=layer.timeline_start_frame,
    )
    if layer.timeline_end_frame > total_frames:
        raise ToolError(
            f"clip {layer.clip_id!r} timeline_end_frame "
            f"{layer.timeline_end_frame} extends beyond the plan's "
            f"total_frames {total_frames}"
        )
    _check_int_field(
        layer.transition_frames,
        what=f"clip {layer.clip_id!r} transition_frames",
        minimum=0,
    )
    if layer.layout is not None and (problem := layouts.check(layer.layout)):
        raise ToolError(f"clip {layer.clip_id!r}: {problem}")
    names = {
        transitions.resolve(name, direction)[0]
        for name in transitions.TRANSITIONS
        for direction in transitions.DIRECTIONS
    }
    if (layer.transition_frames > 0) != (layer.transition is not None) or (
        layer.transition is not None and layer.transition not in names
    ):
        raise ToolError(
            f"clip {layer.clip_id!r} has an invalid transition "
            f"{layer.transition!r} of {layer.transition_frames} frames"
        )
    return layer


def _validate_plan(plan: Any) -> tuple[CompositePlan, tuple[VideoLayer, ...]]:
    if not isinstance(plan, CompositePlan):
        raise ToolError(
            f"build_video_filter_graph needs a CompositePlan, "
            f"got {type(plan).__name__}"
        )
    if not _is_number(plan.fps) or plan.fps <= 0:
        raise ToolError(
            f"plan fps must be a positive number, got {plan.fps!r}"
        )
    _check_int_field(plan.output_width, what="plan output_width", minimum=1)
    _check_int_field(plan.output_height, what="plan output_height", minimum=1)
    _check_int_field(plan.total_frames, what="plan total_frames", minimum=1)
    layers = plan.video_layers
    if not isinstance(layers, Sequence) or isinstance(layers, (str, bytes)):
        raise ToolError("plan video_layers must be a sequence of VideoLayer")
    if not layers:
        raise ToolError("plan has no video layers; nothing to composite")

    checked = tuple(
        _validate_layer(layer, total_frames=plan.total_frames) for layer in layers
    )
    seen_ids: set[str] = set()
    for layer in checked:
        if layer.clip_id in seen_ids:
            raise ToolError(
                f"duplicate clip_id {layer.clip_id!r} in plan video_layers"
            )
        seen_ids.add(layer.clip_id)
    # Same-track clips must not overlap (the planner enforces this);
    # touching clips (next start == previous end) are fine. Overlap
    # across different tracks is expected and allowed.
    by_track: dict[str, list[VideoLayer]] = {}
    for layer in checked:
        by_track.setdefault(layer.track_id, []).append(layer)
    for track_id, on_track in by_track.items():
        ordered = sorted(on_track, key=lambda item: item.timeline_start_frame)
        for previous, current in zip(ordered, ordered[1:]):
            overlap = previous.timeline_end_frame - current.timeline_start_frame
            if current.transition_frames:
                if overlap != current.transition_frames:
                    raise ToolError(
                        f"clip {current.clip_id!r} has a transition of "
                        f"{current.transition_frames} frames but overlaps "
                        f"{previous.clip_id!r} by {overlap}"
                    )
            elif overlap > 0:
                raise ToolError(
                    f"clips {previous.clip_id!r} and {current.clip_id!r} "
                    f"overlap on track {track_id!r} "
                    f"({previous.timeline_start_frame}-"
                    f"{previous.timeline_end_frame} vs "
                    f"{current.timeline_start_frame}-"
                    f"{current.timeline_end_frame})"
                )

    background = plan.background
    if not isinstance(background, BackgroundSpec):
        raise ToolError(
            "plan background must be a BackgroundSpec, "
            f"got {type(background).__name__}"
        )
    first = checked[0]
    for field in (
        "clip_id",
        "input_index",
        "track_id",
        "timeline_start_frame",
        "timeline_end_frame",
    ):
        if getattr(background, field) != getattr(first, field):
            raise ToolError(
                f"plan background {field} {getattr(background, field)!r} "
                f"does not match video_layers[0] {getattr(first, field)!r}; "
                "background must be a view of the first video layer"
            )
    return plan, checked


# ---------------------------------------------------------------------------
# graph construction
# ---------------------------------------------------------------------------


def _layer_chain(
    layer: VideoLayer,
    *,
    project_fps: float,
    width: int,
    height: int,
    label: str,
    offset_frames: int,
    hold: bool = False,
) -> str:
    """Normalize one layer to the output resolution/frame rate.

    It starts at *offset_frames*. With *hold*, it lasts exactly its planned
    length, repeating the last picture where the source is shorter.
    """
    trim_spec = f"start={_format_seconds(layer.source_in_frame, layer.source_fps)}"
    if layer.source_out_frame is not None:
        trim_spec += f":end={_format_seconds(layer.source_out_frame, layer.source_fps)}"
    offset = _format_seconds(offset_frames, project_fps)
    length = layer.timeline_end_frame - layer.timeline_start_frame
    held = f",tpad=stop={length}:stop_mode=clone,trim=end_frame={length}" if hold else ""
    return (
        f"[{layer.input_index}:v]trim={trim_spec},"
        f"setpts=PTS-STARTPTS+{offset}/TB,"
        f"fps={_format_fps(project_fps)},"
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
        f"format=yuv420p{held}[{label}]"
    )


def _is_placed(layer: VideoLayer) -> bool:
    """True when the layer does not simply cover the whole frame."""
    return layer.layout is not None or layer.still


def _layer_box(layer: VideoLayer, *, width: int, height: int) -> layouts.Box:
    if not _is_placed(layer):
        return layouts.Box(0, 0, width, height, cover=False)
    source = (layer.source_width, layer.source_height)
    return layouts.place(layer.layout, source=source, canvas=(width, height))


def _placed_chain(
    layer: VideoLayer,
    *,
    project_fps: float,
    width: int,
    height: int,
    label: str,
    offset_frames: int,
    hold: bool = False,
    frame: layouts.Box | None = None,
    hd: bool | None = None,
) -> str:
    """Scale one layer to its place, keeping its transparency.

    *width* and *height* are those of the output. With *frame*, the layer is
    put in a transparent picture of that part of the output. *hd* chooses the
    colour standard for still images; by default the size of the output does.
    """
    box = _layer_box(layer, width=width, height=height)
    trim_spec = f"start={_format_seconds(layer.source_in_frame, layer.source_fps)}"
    if layer.source_out_frame is not None:
        trim_spec += f":end={_format_seconds(layer.source_out_frame, layer.source_fps)}"
    offset = _format_seconds(offset_frames, project_fps)
    scale = f"scale={box.width}:{box.height}"
    if box.cover:
        scale += ":force_original_aspect_ratio=increase"
    if layer.still:
        # Players read HD video as BT.709; FFmpeg would write BT.601.
        if hd is None:
            hd = max(width, height) >= 1280 or min(width, height) > 576
        scale += f":out_color_matrix={'bt709' if hd else 'bt601'}:out_range=tv"
    steps = [
        f"[{layer.input_index}:v]trim={trim_spec}",
        f"setpts=PTS-STARTPTS+{offset}/TB",
        f"fps={_format_fps(project_fps)}",
        "format=yuva420p" if not layer.still else "null",
        scale,
    ]
    if box.cover:
        steps.append(f"crop={box.width}:{box.height}")
    steps += ["setsar=1", "format=yuva420p"]
    opacity = 1.0 if layer.layout is None else layer.layout["opacity"]
    if opacity < 1:
        steps.append(f"lutyuv=a=val*{opacity:.4f}")
    if frame is not None:
        steps.append(
            f"pad={frame.width}:{frame.height}:{box.x - frame.x}:{box.y - frame.y}"
            ":color=black@0"
        )
        steps.append("premultiply=inplace=1")
    if hold or layer.still:
        # A still image is a single frame, repeated for the length of the clip.
        length = layer.timeline_end_frame - layer.timeline_start_frame
        steps.append(f"tpad=stop={length}:stop_mode=clone")
        steps.append(f"trim=end_frame={length}")
    return ",".join(steps) + f"[{label}]"


def _joined_chain(
    group: list[VideoLayer], *, project_fps: float, width: int, height: int,
    label: str, hd: bool | None = None,
) -> tuple[list[str], int, int]:
    """Combine layers joined by transitions into one placed picture.

    Returns the filters and where the picture goes.
    """
    first = group[0]
    placed = any(_is_placed(layer) for layer in group)
    # Layers in the same place keep the transition inside that place.
    boxes = {_layer_box(layer, width=width, height=height) for layer in group}
    if len({(box.x, box.y, box.width, box.height) for box in boxes}) == 1:
        frame = boxes.pop()
    else:
        frame = layouts.Box(0, 0, width, height, cover=False)
    parts = []
    for index, layer in enumerate(group):
        arguments: dict[str, Any] = {
            "project_fps": project_fps,
            "width": width,
            "height": height,
            "label": f"{label}_{index}",
            "offset_frames": 0,
            "hold": index < len(group) - 1,
        }
        if _is_placed(layer):
            parts.append(_placed_chain(layer, **arguments, frame=frame, hd=hd))
        else:
            chain = _layer_chain(layer, **arguments)
            if placed:
                chain = chain.replace("format=yuv420p", "format=yuva420p")
            parts.append(chain)
    previous = f"{label}_0"
    for index, layer in enumerate(group[1:], start=1):
        start = layer.timeline_start_frame - first.timeline_start_frame
        joined = f"{label}_x{index}"
        parts.append(
            f"[{previous}][{label}_{index}]xfade=transition={layer.transition}"
            f":duration={_format_seconds(layer.transition_frames, project_fps)}"
            f":offset={_format_seconds(start, project_fps)}[{joined}]"
        )
        previous = joined
    offset = _format_seconds(first.timeline_start_frame, project_fps)
    restore = "unpremultiply=inplace=1," if placed else ""
    parts.append(f"[{previous}]{restore}setpts=PTS+{offset}/TB[{label}]")
    return parts, frame.x, frame.y


def build_video_filter_graph(
    plan: CompositePlan, output: str = "vout", hd: bool | None = None
) -> str:
    """Return the deterministic FFmpeg video ``filter_complex`` graph.

    The graph assumes the plan's inputs are supplied as ``-i`` arguments
    in ``input_index`` order and that the caller uses the final
    ``[vout]`` label, or *output* instead. It is video-only: audio inputs, volumes, and
    sample rates in the plan are ignored. Identical plans produce
    byte-identical strings. *hd* chooses the colour standard for still images
    when the size of the output should not.
    """
    plan, layers = _validate_plan(plan)
    width, height = plan.output_width, plan.output_height
    project_fps = float(plan.fps)

    duration = _format_seconds(plan.total_frames, project_fps)
    parts: list[str] = [
        f"color=black:size={width}x{height}:rate={_format_fps(project_fps)}"
        f":duration={duration}[canvas]"
    ]
    # The planner lists a track's layers in order, so a layer with a
    # transition directly follows the one it is joined to.
    groups: list[list[VideoLayer]] = []
    for layer in layers:
        if layer.transition_frames:
            if not groups or groups[-1][-1].track_id != layer.track_id:
                raise ToolError(
                    f"clip {layer.clip_id!r} has a transition but no clip before it"
                )
            groups[-1].append(layer)
        else:
            groups.append([layer])

    previous = "canvas"
    for position, group in enumerate(groups):
        layer_label = f"v{position}"
        x = y = 0
        if len(group) == 1 and _is_placed(group[0]):
            box = _layer_box(group[0], width=width, height=height)
            x, y = box.x, box.y
            parts.append(
                _placed_chain(
                    group[0],
                    project_fps=project_fps,
                    width=width,
                    height=height,
                    label=layer_label,
                    offset_frames=group[0].timeline_start_frame,
                    hd=hd,
                )
            )
        elif len(group) == 1:
            parts.append(
                _layer_chain(
                    group[0],
                    project_fps=project_fps,
                    width=width,
                    height=height,
                    label=layer_label,
                    offset_frames=group[0].timeline_start_frame,
                )
            )
        else:
            chains, x, y = _joined_chain(
                group,
                project_fps=project_fps,
                width=width,
                height=height,
                label=layer_label,
                hd=hd,
            )
            parts.extend(chains)
        start = _format_seconds(group[0].timeline_start_frame, project_fps)
        end = _format_seconds(group[-1].timeline_end_frame, project_fps)
        output_label = output if position == len(groups) - 1 else f"comp{position}"
        parts.append(
            f"[{previous}][{layer_label}]overlay=x={x}:y={y}"
            f":eof_action=pass:shortest=0"
            f":enable='between(t,{start},{end})'[{output_label}]"
        )
        previous = output_label
    return ";".join(parts)
