"""Tests for the pure audio filter-graph builder (M6.0c).

Plans are constructed synthetically from the compositor's frozen
dataclasses; no media files exist and FFmpeg is never executed. The
tests inspect the generated ``filter_complex`` string only.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from video_editor.tools.composite_audio_graph import build_audio_filter_graph
from video_editor.tools.compositor import (
    AudioInput,
    BackgroundSpec,
    CompositePlan,
    VideoLayer,
)


# ---------------------------------------------------------------------------
# synthetic plan builders
# ---------------------------------------------------------------------------


def audio(
    clip_id: str = "clip_1",
    *,
    input_index: int = 0,
    track_id: str = "track_a1",
    start: int = 0,
    end: int = 50,
    source_in: int = 0,
    source_out: int | None = None,
    volume: float = 1.0,
    audio_sample_rate_hz: int | None = 44100,
    audio_channels: int | None = 2,
    source_fps: float | None = None,
) -> AudioInput:
    return AudioInput(
        clip_id=clip_id,
        input_index=input_index,
        track_id=track_id,
        source_path=f"input/footage/{clip_id}.mp3",
        source_in_frame=source_in,
        source_out_frame=source_out,
        timeline_start_frame=start,
        timeline_end_frame=end,
        timeline_start_seconds=start / 25.0,
        timeline_end_seconds=end / 25.0,
        volume=volume,
        audio_codec="aac",
        audio_channels=audio_channels,
        audio_sample_rate_hz=audio_sample_rate_hz,
        source_fps=source_fps,
    )


def video_layer(
    clip_id: str = "clip_1",
    *,
    input_index: int = 0,
    track_id: str = "track_v1",
    start: int = 0,
    end: int = 50,
    source_in: int = 0,
    source_out: int | None = None,
    source_fps: float = 25.0,
) -> VideoLayer:
    return VideoLayer(
        clip_id=clip_id,
        input_index=input_index,
        track_id=track_id,
        source_path=f"input/footage/{clip_id}.mp4",
        source_in_frame=source_in,
        source_out_frame=source_out,
        source_width=320,
        source_height=240,
        source_fps=source_fps,
        video_codec="h264",
        pix_fmt="yuv420p",
        timeline_start_frame=start,
        timeline_end_frame=end,
        timeline_start_seconds=start / 25.0,
        timeline_end_seconds=end / 25.0,
    )


def background_of(first: VideoLayer) -> BackgroundSpec:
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
    audio_inputs: list[AudioInput] | tuple[AudioInput, ...] = (),
    *,
    video_layers: list[VideoLayer] | tuple[VideoLayer, ...] = (),
    fps: float = 25.0,
    sample_rate_hz: int = 48000,
    total_frames: int | None = None,
) -> CompositePlan:
    ends = [item.end_frame for item in audio_inputs] + [
        item.end_frame for item in video_layers
    ]
    total = total_frames if total_frames is not None else (max(ends) if ends else 50)
    first = video_layers[0] if video_layers else video_layer()
    return CompositePlan(
        project_name="test_project",
        fps=fps,
        output_width=320,
        output_height=240,
        sample_rate_hz=sample_rate_hz,
        total_frames=total,
        duration_seconds=total / fps,
        background=background_of(first),
        video_layers=tuple(video_layers),
        audio_inputs=tuple(audio_inputs),
    )


def graph_error(plan: Any) -> str:
    with pytest.raises(ToolError) as excinfo:
        build_audio_filter_graph(plan)
    return str(excinfo.value)


# ---------------------------------------------------------------------------
# happy paths
# ---------------------------------------------------------------------------


def test_single_audio_input_graph_exact() -> None:
    graph = build_audio_filter_graph(make_plan([audio()]))

    assert graph == (
        "aevalsrc=0|0:d=2:s=48000:c=stereo,aresample=48000,"
        "aformat=sample_fmts=fltp:channel_layouts=stereo[silence];"
        "[0:a]aresample=async=1:first_pts=0,"
        "atrim=start=0,asetpts=PTS-STARTPTS,aresample=48000,"
        "aformat=sample_fmts=fltp:channel_layouts=stereo,volume=1[a0];"
        "[silence][a0]amix=inputs=2:duration=longest:normalize=0[mixed];"
        "[mixed]atrim=0:2,asetpts=PTS-STARTPTS[aout]"
    )
    assert graph.count("[aout]") == 1
    assert graph.endswith("[aout]")
    assert ".mp3" not in graph and "input/" not in graph


def test_multiple_sequential_inputs() -> None:
    first = audio("clip_1", input_index=0, start=0, end=50)
    second = audio("clip_2", input_index=1, start=50, end=100)
    graph = build_audio_filter_graph(make_plan([first, second]))

    assert "d=4:s=48000" in graph  # 100 project frames at 25 fps
    assert graph.index("[0:a]") < graph.index("[1:a]")
    # Placement is an adelay (first clip at frame 0 has none; second
    # starts at frame 50 = 2000 ms).
    assert graph.count("adelay=") == 1
    assert "adelay=2000:all=1" in graph
    assert "amix=inputs=3:duration=longest:normalize=0" in graph
    assert "[mixed]atrim=0:4" in graph


def test_overlapping_inputs_are_mixed() -> None:
    bottom = audio("clip_1", input_index=0, track_id="track_a1", start=0, end=50)
    top = audio("clip_2", input_index=1, track_id="track_a2", start=25, end=75)
    graph = build_audio_filter_graph(make_plan([bottom, top]))

    assert "amix=inputs=3:duration=longest:normalize=0" in graph
    assert "adelay=1000:all=1" in graph  # top clip starts at frame 25
    assert "volume=1" in graph
    assert graph.count("volume=") == 2


def test_different_timeline_start_positions() -> None:
    late = audio(start=50, end=100)
    graph = build_audio_filter_graph(make_plan([late]))

    assert "adelay=2000:all=1" in graph
    # The silence base covers the leading gap, and the final trim pins
    # the output to the full project duration.
    assert graph.startswith("aevalsrc=0|0:d=4:s=48000")
    assert "[mixed]atrim=0:4" in graph

    early = audio(start=0, end=50)
    early_graph = build_audio_filter_graph(make_plan([early]))
    assert "adelay=" not in early_graph


def test_audio_only_trim_uses_project_fps() -> None:
    # Audio-only clips carry no source fps: the planner treats source
    # frames as project frames, so 25..75 at 25 fps trims to 1..3 s.
    graph = build_audio_filter_graph(
        make_plan([audio(start=0, end=50, source_in=25, source_out=75)])
    )
    assert "atrim=start=1:end=3" in graph
    # Untrimmed end runs to the end of the source.
    assert "atrim=start=1:end" not in build_audio_filter_graph(
        make_plan([audio(start=0, end=25, source_in=25)])
    )


def test_audio_track_video_file_trims_at_source_fps() -> None:
    # No video layer for this clip: the rate comes from the audio input.
    graph = build_audio_filter_graph(
        make_plan([audio(end=25, source_in=50, source_out=100, source_fps=50.0)])
    )
    assert "atrim=start=1:end=2" in graph


@pytest.mark.parametrize("bad_fps", [0, -25.0, float("nan"), "25", True])
def test_invalid_audio_source_fps_rejected(bad_fps: Any) -> None:
    assert "source_fps" in graph_error(make_plan([audio(source_fps=bad_fps)]))


def test_embedded_audio_trim_uses_video_source_fps() -> None:
    layer = video_layer(
        "clip_1", input_index=0, track_id="track_v1", start=0, end=50,
        source_in=30, source_out=60, source_fps=30.0,
    )
    embedded = audio(
        "clip_1", input_index=0, track_id="track_v1", start=0, end=50,
        source_in=30, source_out=60,
    )
    graph = build_audio_filter_graph(make_plan([embedded], video_layers=[layer]))

    assert "atrim=start=1:end=2" in graph  # 30/30 and 60/30, not project fps
    assert "fps" not in graph


def test_per_clip_volume() -> None:
    quiet = audio("clip_1", input_index=0, start=0, end=50, volume=0.5)
    loud = audio("clip_2", input_index=1, start=50, end=100, volume=1.75)
    graph = build_audio_filter_graph(make_plan([quiet, loud]))

    assert "volume=0.5" in graph
    assert "volume=1.75" in graph
    assert graph.index("volume=0.5") < graph.index("volume=1.75")
    # Zero volume is valid (muted) and is emitted, not dropped.
    assert "volume=0[a0]" in build_audio_filter_graph(make_plan([audio(volume=0.0)]))


def test_resamples_to_project_sample_rate() -> None:
    graph = build_audio_filter_graph(
        make_plan([audio(audio_sample_rate_hz=22050)], sample_rate_hz=48000)
    )
    assert "aresample=48000" in graph
    assert "22050" not in graph
    assert "aformat=sample_fmts=fltp:channel_layouts=stereo" in graph


def test_silence_before_between_and_after_clips() -> None:
    first = audio("clip_1", input_index=0, start=25, end=50)
    second = audio("clip_2", input_index=1, start=75, end=100)
    graph = build_audio_filter_graph(make_plan([first, second], total_frames=125))

    assert graph.startswith("aevalsrc=0|0:d=5:s=48000")
    assert "adelay=1000:all=1" in graph  # silence before first clip
    assert "adelay=3000:all=1" in graph  # silence between the clips
    assert "[mixed]atrim=0:5" in graph  # silence after the last clip


def test_no_audio_inputs_is_pure_silence() -> None:
    graph = build_audio_filter_graph(make_plan([], video_layers=[video_layer()]))

    assert graph == (
        "aevalsrc=0|0:d=2:s=48000:c=stereo,aresample=48000,"
        "aformat=sample_fmts=fltp:channel_layouts=stereo[aout]"
    )
    assert graph.count("[aout]") == 1
    assert "amix" not in graph and "[0:a]" not in graph


def test_deterministic_output() -> None:
    inputs = [
        audio("clip_1", input_index=0, start=0, end=50, volume=0.5),
        audio("clip_2", input_index=1, start=25, end=75, volume=1.5),
    ]
    plan = make_plan(inputs)

    assert build_audio_filter_graph(plan) == build_audio_filter_graph(plan)
    assert build_audio_filter_graph(make_plan(list(inputs))) == build_audio_filter_graph(plan)


# ---------------------------------------------------------------------------
# M6.0c.1 timing: adelay placement, rounded from the exact frame/fps
# fraction (millisecond precision; asetpts+TB offsets were empirically
# neutralized by the FFmpeg build, see composite_audio_graph docstring)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fps, start_frame, expected_ms",
    [
        (29.97, 1, 33),  # one frame: 33.3667 ms, rounded to nearest ms
        (29.97, 30, 1001),  # 30 frames at 29.97 fps
        (23.976, 24, 1001),
        (59.94, 60, 1001),
        (29.97, 2997, 100000),  # no accumulated rounding over 100 s
    ],
)
def test_fractional_fps_placement_rounds_to_nearest_millisecond(
    fps: float, start_frame: int, expected_ms: int
) -> None:
    clip = audio(start=start_frame, end=start_frame + 10)
    graph = build_audio_filter_graph(make_plan([clip], fps=fps))

    assert f"adelay={expected_ms}:all=1" in graph


def test_fractional_fps_offset_rounds_to_nearest_millisecond() -> None:
    # Frame 1 at 29.97 fps is 33.3667 ms; the delay rounds to the
    # nearest whole millisecond (33 ms), derived absolutely from the
    # frame so sub-millisecond remainders do not accumulate.
    graph = build_audio_filter_graph(make_plan([audio(start=1, end=11)], fps=29.97))

    assert "adelay=33:all=1" in graph


def test_adjacent_clips_share_frame_boundary_without_gap() -> None:
    clips = [
        audio("clip_1", input_index=0, start=0, end=50),
        audio("clip_2", input_index=1, start=50, end=100),
        audio("clip_3", input_index=2, start=100, end=150),
    ]
    graph = build_audio_filter_graph(make_plan(clips))

    # Each clip's offset is exactly its timeline start; clip 2 starts
    # at the frame clip 1 ends on, with no gap or overlap introduced.
    assert graph.count("adelay=") == 2  # first clip starts at frame 0
    assert "adelay=2000:all=1" in graph
    assert "adelay=4000:all=1" in graph
    assert "amix=inputs=4:duration=longest:normalize=0" in graph
    assert "[mixed]atrim=0:6" in graph


@pytest.mark.parametrize(
    "fps, total_frames, expected_duration",
    [
        (29.97, 30, "1.001001"),
        (29.97, 100, "3.33667"),  # 100/29.97 = 3.33667003...; zero stripped
        (59.94, 60, "1.001001"),
        (25.0, 50, "2"),
    ],
)
def test_exact_output_duration_at_fractional_fps(
    fps: float, total_frames: int, expected_duration: str
) -> None:
    # The silence base and the final trim use the same Fraction-derived
    # duration, so the output length is the plan's frame count at the
    # project fps regardless of fractional rate.
    graph = build_audio_filter_graph(
        make_plan([audio(start=0, end=10)], fps=fps, total_frames=total_frames)
    )

    assert graph.startswith(f"aevalsrc=0|0:d={expected_duration}:s=48000")
    assert f"[mixed]atrim=0:{expected_duration}" in graph


def test_embedded_audio_fractional_source_fps() -> None:
    # Source trims convert at the video layer's 29.97 fps, not the
    # 25 fps project rate: 30 source frames is 1.001001 s, not 1.2 s.
    layer = video_layer(
        "clip_1", input_index=0, track_id="track_v1", start=0, end=50,
        source_in=30, source_out=60, source_fps=29.97,
    )
    embedded = audio(
        "clip_1", input_index=0, track_id="track_v1", start=0, end=50,
        source_in=30, source_out=60,
    )
    graph = build_audio_filter_graph(make_plan([embedded], video_layers=[layer]))

    assert "atrim=start=1.001001:end=2.002002" in graph


# ---------------------------------------------------------------------------
# invalid / unsupported plans
# ---------------------------------------------------------------------------


def test_non_plan_input_rejected() -> None:
    assert "CompositePlan" in graph_error(None)
    assert "CompositePlan" in graph_error({})
    assert "CompositePlan" in graph_error("plan")


@pytest.mark.parametrize(
    "bad_volume",
    [-0.1, 2.1, float("nan"), float("inf"), "loud", True],
)
def test_invalid_volume_rejected(bad_volume: Any) -> None:
    assert "invalid volume" in graph_error(make_plan([audio(volume=bad_volume)]))


@pytest.mark.parametrize("bad_rate", [0, -44100, 44100.5, "48000"])
def test_invalid_plan_sample_rate_rejected(bad_rate: Any) -> None:
    plan = make_plan([audio()])
    assert "sample_rate_hz" in graph_error(replace(plan, sample_rate_hz=bad_rate))


def test_invalid_plan_fps_and_total_rejected() -> None:
    assert "plan fps" in graph_error(make_plan([audio()], fps=float("nan")))
    assert "plan fps" in graph_error(replace(make_plan([audio()]), fps=0.0))
    assert "total_frames" in graph_error(make_plan([audio()], total_frames=0))


def test_invalid_timeline_range_rejected() -> None:
    assert "timeline_end_frame" in graph_error(make_plan([audio(start=50, end=25)]))
    assert "timeline_start_frame" in graph_error(make_plan([audio(start=-5, end=25)]))
    assert "extends beyond" in graph_error(make_plan([audio(start=0, end=100)], total_frames=50))


def test_invalid_source_trim_rejected() -> None:
    assert "source_out_frame" in graph_error(
        make_plan([audio(source_in=50, source_out=25)])
    )
    assert "source_in_frame" in graph_error(make_plan([audio(source_in=-1)]))


def test_duplicate_clip_id_and_input_index_rejected() -> None:
    assert "duplicate clip_id" in graph_error(
        make_plan([audio("clip_1", input_index=0), audio("clip_1", input_index=1)])
    )
    assert "duplicate input_index" in graph_error(
        make_plan([audio("clip_1", input_index=0), audio("clip_2", input_index=0)])
    )


def test_embedded_audio_mismatch_rejected() -> None:
    layer = video_layer("clip_1", start=0, end=50)
    mismatched = audio("clip_1", start=0, end=25)  # timeline differs from layer
    assert "does not match the video layer" in graph_error(
        make_plan([mismatched], video_layers=[layer])
    )


def test_invalid_audio_stream_fields_rejected() -> None:
    assert "audio_sample_rate_hz" in graph_error(
        make_plan([audio(audio_sample_rate_hz=0)])
    )
    assert "audio_channels" in graph_error(make_plan([audio(audio_channels=-1)]))


def test_non_audio_input_entry_rejected() -> None:
    plan = make_plan([audio()])
    invalid = replace(plan, audio_inputs=({"clip_id": "clip_1"},))
    assert "AudioInput" in graph_error(invalid)
