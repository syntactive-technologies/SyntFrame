"""Tests for the pure video filter-graph builder (M6.0b).

Plans are constructed synthetically from the compositor's frozen
dataclasses; no media files exist and FFmpeg is never executed. The
tests inspect the generated ``filter_complex`` string only.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from video_editor.tools.composite_graph import build_video_filter_graph
from video_editor.tools.compositor import (
    BackgroundSpec,
    CompositePlan,
    VideoLayer,
)


# ---------------------------------------------------------------------------
# synthetic plan builders
# ---------------------------------------------------------------------------


def layer(
    clip_id: str = "clip_1",
    *,
    input_index: int = 0,
    track_id: str = "track_1",
    start: int = 0,
    end: int = 50,
    source_in: int = 0,
    source_out: int | None = None,
    source_fps: float = 25.0,
    source_width: int = 320,
    source_height: int = 240,
    source_path: str | None = None,
    timeline_start_seconds: float | None = None,
    timeline_end_seconds: float | None = None,
) -> VideoLayer:
    return VideoLayer(
        clip_id=clip_id,
        input_index=input_index,
        track_id=track_id,
        source_path=source_path or f"input/footage/{clip_id}.mp4",
        source_in_frame=source_in,
        source_out_frame=source_out,
        source_width=source_width,
        source_height=source_height,
        source_fps=source_fps,
        video_codec="h264",
        pix_fmt="yuv420p",
        timeline_start_frame=start,
        timeline_end_frame=end,
        timeline_start_seconds=(
            start / 25.0 if timeline_start_seconds is None else timeline_start_seconds
        ),
        timeline_end_seconds=(
            end / 25.0 if timeline_end_seconds is None else timeline_end_seconds
        ),
    )


def background_of(first: VideoLayer) -> BackgroundSpec:
    """BackgroundSpec mirroring *first*, as the planner produces it."""
    return BackgroundSpec(
        clip_id=first.clip_id,
        input_index=first.input_index,
        track_id=first.track_id,
        source_path=first.source_path,
        source_in_frame=first.source_in_frame,
        source_out_frame=first.source_out_frame,
        source_width=first.source_width,
        source_height=first.source_height,
        source_fps=first.source_fps,
        video_codec=first.video_codec,
        pix_fmt=first.pix_fmt,
        timeline_start_frame=first.timeline_start_frame,
        timeline_end_frame=first.timeline_end_frame,
        timeline_start_seconds=first.timeline_start_seconds,
        timeline_end_seconds=first.timeline_end_seconds,
    )


def make_plan(
    layers: list[VideoLayer],
    *,
    fps: float = 25.0,
    width: int = 320,
    height: int = 240,
    total_frames: int | None = None,
) -> CompositePlan:
    total = total_frames if total_frames is not None else max(item.end_frame for item in layers)
    return CompositePlan(
        project_name="test_project",
        fps=fps,
        output_width=width,
        output_height=height,
        sample_rate_hz=48000,
        total_frames=total,
        duration_seconds=total / fps,
        background=background_of(layers[0]),
        video_layers=tuple(layers),
        audio_inputs=(),
    )


def graph_error(plan: Any) -> str:
    with pytest.raises(ToolError) as excinfo:
        build_video_filter_graph(plan)
    return str(excinfo.value)


# ---------------------------------------------------------------------------
# happy paths
# ---------------------------------------------------------------------------


def test_single_layer_graph_exact() -> None:
    graph = build_video_filter_graph(make_plan([layer()]))

    assert graph == (
        "color=black:size=320x240:rate=25:duration=2[canvas];"
        "[0:v]trim=start=0,setpts=PTS-STARTPTS+0/TB,fps=25,"
        "scale=320:240:force_original_aspect_ratio=decrease,"
        "pad=320:240:(ow-iw)/2:(oh-ih)/2,setsar=1,"
        "format=yuv420p[v0];"
        "[canvas][v0]overlay=x=0:y=0:eof_action=pass:shortest=0"
        ":enable='between(t,0,2)'[vout]"
    )
    # One final video output, no audio, no source paths embedded.
    assert graph.count("[vout]") == 1
    assert graph.endswith("[vout]")
    assert graph.count("overlay=") == 1
    assert "[0:a]" not in graph
    assert "input/" not in graph and ".mp4" not in graph


def test_trimmed_layer_uses_source_frames() -> None:
    # source frames 25..50 at 25 source fps -> trim 1..2 s; placed at
    # project frame 25 -> offset 1 s, window 1..2 s.
    graph = build_video_filter_graph(
        make_plan([layer(start=25, end=50, source_in=25, source_out=50)])
    )
    assert "trim=start=1:end=2" in graph
    assert "setpts=PTS-STARTPTS+1/TB" in graph
    assert "enable='between(t,1,2)'" in graph
    # Untrimmed end (source_out=None) trims only the start.
    assert "trim=start=0:end" not in build_video_filter_graph(make_plan([layer()]))


def test_two_sequential_clips() -> None:
    first = layer("clip_1", input_index=0, start=0, end=50, source_out=50)
    second = layer("clip_2", input_index=1, start=50, end=100, source_out=50)
    graph = build_video_filter_graph(make_plan([first, second]))

    assert "duration=4" in graph  # 100 project frames at 25 fps
    assert graph.index("[0:v]") < graph.index("[1:v]")
    assert graph.index("[canvas][v0]") < graph.index("[comp0][v1]")
    assert "[comp0][v1]overlay" in graph
    assert "enable='between(t,0,2)'" in graph
    assert "enable='between(t,2,4)'" in graph
    assert "setpts=PTS-STARTPTS+2/TB" in graph  # second clip shifted 50 frames
    assert graph.count("overlay=") == 2


def test_overlapping_clips_on_different_tracks() -> None:
    bottom = layer("clip_1", input_index=0, track_id="track_1", start=0, end=50)
    top = layer("clip_2", input_index=1, track_id="track_2", start=25, end=75)
    graph = build_video_filter_graph(make_plan([bottom, top]))

    # The upper track is composited second, above the lower track.
    assert graph.index("[canvas][v0]") < graph.index("[comp0][v1]")
    assert "enable='between(t,0,2)'" in graph
    assert "enable='between(t,1,3)'" in graph
    assert "setpts=PTS-STARTPTS+1/TB" in graph  # top clip starts at frame 25
    assert "eof_action=pass" in graph  # bottom clip ending must not freeze


def test_gap_shows_black_canvas() -> None:
    # No layer covers frames 25..50; the black canvas must show there.
    first = layer("clip_1", input_index=0, start=0, end=25)
    second = layer("clip_2", input_index=1, start=50, end=75)
    graph = build_video_filter_graph(make_plan([first, second]))

    assert graph.startswith("color=black:size=320x240:rate=25:duration=3[canvas]")
    assert "enable='between(t,0,1)'" in graph
    assert "enable='between(t,2,3)'" in graph
    assert "between(t,1,2)" not in graph


def test_trailing_gap_extends_canvas_not_last_layer() -> None:
    # total_frames beyond the only layer's end: canvas duration follows
    # the plan total, not the clip.
    graph = build_video_filter_graph(
        make_plan([layer(start=0, end=25)], total_frames=75)
    )
    assert "duration=3" in graph
    assert "enable='between(t,0,1)'" in graph


def test_mixed_source_and_project_frame_rates() -> None:
    # 20 source frames at 10 fps = 2 s = 50 project frames at 25 fps.
    clip = layer(
        start=0, end=50, source_in=0, source_out=20, source_fps=10.0
    )
    graph = build_video_filter_graph(make_plan([clip]))

    assert "trim=start=0:end=2" in graph  # source frames / source fps
    assert "fps=25" in graph  # resampled to the project rate
    assert "enable='between(t,0,2)'" in graph  # window from project frames


def test_fractional_source_fps_trim_is_exact() -> None:
    clip = layer(start=0, end=25, source_out=30, source_fps=29.97)
    graph = build_video_filter_graph(make_plan([clip]))

    # 30 / 29.97 = 1.001001001... -> six-decimal, no float drift.
    assert "trim=start=0:end=1.001001" in graph
    assert "fps=25" in graph


def test_track_order_follows_plan_not_input_index() -> None:
    # Bottom track happens to be input 1, upper track input 0: the
    # graph must still composite in plan order.
    bottom = layer("clip_1", input_index=1, track_id="track_1", start=0, end=50)
    top = layer("clip_2", input_index=0, track_id="track_2", start=25, end=75)
    graph = build_video_filter_graph(make_plan([bottom, top]))

    assert graph.index("[1:v]") < graph.index("[0:v]")
    assert graph.index("[canvas][v0]") < graph.index("[comp0][v1]")


def test_timing_comes_from_frames_not_seconds_fields() -> None:
    # Deliberately wrong seconds fields: the graph must derive timing
    # from integer frames only.
    clip = layer(
        start=25, end=50, timeline_start_seconds=999.0, timeline_end_seconds=999.0
    )
    graph = build_video_filter_graph(make_plan([clip]))

    assert "999" not in graph
    assert "setpts=PTS-STARTPTS+1/TB" in graph
    assert "enable='between(t,1,2)'" in graph


def test_output_resolution_and_project_fps_drive_canvas_and_scale() -> None:
    clip = layer(source_width=640, source_height=480, source_fps=30.0)
    graph = build_video_filter_graph(
        make_plan([clip], fps=30.0, width=1280, height=720)
    )

    assert "color=black:size=1280x720:rate=30:duration=1.666667[canvas]" in graph
    assert "fps=30" in graph
    assert "scale=1280:720:force_original_aspect_ratio=decrease" in graph


def test_deterministic_output() -> None:
    layers = [
        layer("clip_1", input_index=0, track_id="track_1", start=0, end=50),
        layer("clip_2", input_index=1, track_id="track_2", start=25, end=75),
    ]
    plan = make_plan(layers)

    assert build_video_filter_graph(plan) == build_video_filter_graph(plan)
    # A separately built but equal plan produces the same graph.
    assert build_video_filter_graph(make_plan(list(layers))) == build_video_filter_graph(plan)


# ---------------------------------------------------------------------------
# invalid / unsupported plans
# ---------------------------------------------------------------------------


def test_non_plan_input_rejected() -> None:
    assert "CompositePlan" in graph_error(None)
    assert "CompositePlan" in graph_error({})
    assert "CompositePlan" in graph_error("plan")


def test_no_video_layers_rejected() -> None:
    # Hand-built plan bypassing the helper's layers[0] assumption.
    plan = CompositePlan(
        project_name="x",
        fps=25.0,
        output_width=320,
        output_height=240,
        sample_rate_hz=48000,
        total_frames=50,
        duration_seconds=2.0,
        background=background_of(layer()),
        video_layers=(),
        audio_inputs=(),
    )
    assert "no video layers" in graph_error(plan)


def test_layer_extending_beyond_total_frames_rejected() -> None:
    plan = make_plan([layer(start=0, end=100)], total_frames=50)
    assert "extends beyond the plan's total_frames" in graph_error(plan)


def test_invalid_source_trim_rejected() -> None:
    assert "source_out_frame" in graph_error(
        make_plan([layer(source_in=50, source_out=25)])
    )
    assert "source_in_frame" in graph_error(make_plan([layer(source_in=-1)]))


def test_invalid_timeline_range_rejected() -> None:
    assert "timeline_end_frame" in graph_error(make_plan([layer(start=50, end=25)]))
    assert "timeline_start_frame" in graph_error(make_plan([layer(start=-5, end=25)]))


def test_invalid_rates_and_dimensions_rejected() -> None:
    assert "source_fps" in graph_error(make_plan([layer(source_fps=0.0)]))
    assert "plan fps" in graph_error(make_plan([layer()], fps=float("nan")))
    # fps=0 cannot go through make_plan (it derives duration_seconds
    # from fps); mutate a valid plan instead so the builder sees it.
    assert "plan fps" in graph_error(replace(make_plan([layer()]), fps=0.0))
    assert "output_width" in graph_error(make_plan([layer()], width=0))
    assert "total_frames" in graph_error(make_plan([layer()], total_frames=0))


def test_same_track_overlap_rejected() -> None:
    first = layer("clip_1", start=0, end=50)
    second = layer("clip_2", start=25, end=75)
    assert "overlap on track 'track_1'" in graph_error(make_plan([first, second]))
    # Touching clips on one track are fine.
    assert build_video_filter_graph(
        make_plan([layer("clip_1", start=0, end=50), layer("clip_2", start=50, end=100)])
    ).endswith("[vout]")


def test_duplicate_clip_id_rejected() -> None:
    assert "duplicate clip_id" in graph_error(
        make_plan([layer("clip_1", start=0, end=50), layer("clip_1", start=50, end=100)])
    )


def test_background_mismatch_rejected() -> None:
    plan = make_plan([layer("clip_1")])
    mismatched = CompositePlan(
        project_name=plan.project_name,
        fps=plan.fps,
        output_width=plan.output_width,
        output_height=plan.output_height,
        sample_rate_hz=plan.sample_rate_hz,
        total_frames=plan.total_frames,
        duration_seconds=plan.duration_seconds,
        background=background_of(layer("clip_other")),
        video_layers=plan.video_layers,
        audio_inputs=plan.audio_inputs,
    )
    assert "background clip_id" in graph_error(mismatched)


def test_non_layer_entry_rejected() -> None:
    plan = make_plan([layer()])
    invalid = CompositePlan(
        project_name=plan.project_name,
        fps=plan.fps,
        output_width=plan.output_width,
        output_height=plan.output_height,
        sample_rate_hz=plan.sample_rate_hz,
        total_frames=plan.total_frames,
        duration_seconds=plan.duration_seconds,
        background=plan.background,
        video_layers=({"clip_id": "clip_1"},),
        audio_inputs=plan.audio_inputs,
    )
    assert "VideoLayer" in graph_error(invalid)
