"""M6.0a composite planning model tests: pure planning, no FFmpeg.

``plan_composite`` takes a timeline document dict and freshly probed media
summaries (the ``media.probe.probe_media`` shape) and returns an immutable
``CompositePlan``. These tests feed it synthetic documents and summaries, so
they need no generated media and no transport: every case is independent and
the module can run in any order.

Run: pytest tests/test_compositor.py
"""

from __future__ import annotations

import copy
from dataclasses import FrozenInstanceError
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from video_editor.tools.compositor import (
    AudioInput,
    BackgroundSpec,
    CompositePlan,
    VideoLayer,
    plan_composite,
)


# ---------------------------------------------------------------------------
# synthetic document / summary builders (probe shape, D-014)
# ---------------------------------------------------------------------------


def video_summary(
    *,
    duration: float | None = 2.0,
    width: int = 320,
    height: int = 240,
    fps: float = 25.0,
    codec: str = "h264",
    pix_fmt: str = "yuv420p",
    audio: dict[str, Any] | None = "default",
) -> dict[str, Any]:
    """A one-video-stream probe summary; ``audio='default'`` adds an AAC track."""
    if audio == "default":
        audio = {"codec": "aac", "channels": 2, "sample_rate_hz": 44100}
    return {
        "format": {"duration_seconds": duration},
        "video": [
            {
                "codec": codec,
                "width": width,
                "height": height,
                "fps": fps,
                "pix_fmt": pix_fmt,
            }
        ],
        "audio": [audio] if audio else [],
    }


def audio_summary(
    *,
    duration: float | None = 2.0,
    codec: str = "aac",
    channels: int = 2,
    sample_rate_hz: int = 44100,
) -> dict[str, Any]:
    """An audio-only probe summary (no video streams)."""
    return {
        "format": {"duration_seconds": duration},
        "video": [],
        "audio": [
            {
                "codec": codec,
                "channels": channels,
                "sample_rate_hz": sample_rate_hz,
            }
        ],
    }


def clip(
    clip_id: str,
    track: str,
    start_frame: int,
    *,
    path: str | None = None,
    source_in_frame: int | None = 0,
    source_out_frame: int | None = None,
    volume: float | None = 1.0,
    **extra: Any,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": clip_id,
        "path": path or f"input/footage/{clip_id}.mp4",
        "track": track,
        "start_frame": start_frame,
        "source_in_frame": source_in_frame,
        "source_out_frame": source_out_frame,
        "volume": volume,
    }
    entry.update(extra)
    return entry


def doc(
    clips: list[dict[str, Any]],
    *,
    tracks: list[dict[str, Any]] | None = None,
    fps: float = 25.0,
    name: str | None = "___comp_proj",
    **extra: Any,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": name,
        "fps": fps,
        "tracks": tracks
        if tracks is not None
        else [
            {"id": "track_1", "kind": "video", "label": None},
            {"id": "track_2", "kind": "audio", "label": None},
        ],
        "clips": clips,
    }
    entry.update(extra)
    return entry


def by_id(clips: list[dict[str, Any]], summaries: list[dict[str, Any]]) -> dict[str, Any]:
    """Summaries as a mapping keyed by clip id (the preferred shape)."""
    return {entry["id"]: summary for entry, summary in zip(clips, summaries)}


def plan_error(*args: Any, **kwargs: Any) -> str:
    with pytest.raises(ToolError) as excinfo:
        plan_composite(*args, **kwargs)
    return str(excinfo.value)


# ---------------------------------------------------------------------------
# happy paths: geometry, timing, ordering
# ---------------------------------------------------------------------------


def test_single_untrimmed_video_clip() -> None:
    clips = [clip("clip_1", "track_1", 0)]
    plan = plan_composite(doc(clips), summaries=by_id(clips, [video_summary()]))

    assert isinstance(plan, CompositePlan)
    assert plan.project_name == "___comp_proj"
    assert plan.fps == 25.0 and plan.project_fps == 25.0
    # 2 s at 25 fps = 50 frames; output falls back to the first layer.
    assert plan.total_frames == 50
    assert plan.duration_seconds == 2.0
    assert plan.output_width == 320 and plan.output_height == 240
    assert plan.width == 320 and plan.height == 240
    assert plan.sample_rate_hz == 48000  # DEFAULT_SAMPLE_RATE_HZ
    assert plan.output_sample_rate_hz == 48000
    assert plan.total_timeline_frames == 50
    assert plan.total_duration_seconds == 2.0

    assert len(plan.video_layers) == 1
    layer = plan.video_layers[0]
    assert isinstance(layer, VideoLayer)
    assert layer.clip_id == "clip_1" and layer.input_index == 0
    assert layer.track_id == "track_1"
    assert layer.source_path == "input/footage/clip_1.mp4" and layer.path == layer.source_path
    assert layer.source_in_frame == 0 and layer.source_out_frame is None
    assert layer.source_width == 320 and layer.source_height == 240
    assert layer.source_fps == 25.0
    assert layer.video_codec == "h264" and layer.pix_fmt == "yuv420p"
    assert layer.timeline_start_frame == 0 and layer.timeline_end_frame == 50
    assert layer.start_frame == 0 and layer.end_frame == 50
    assert layer.timeline_start_seconds == 0.0 and layer.timeline_end_seconds == 2.0
    assert plan.layers == plan.video_layers

    # Background is a resolved view of the first layer, not a second input.
    assert isinstance(plan.background, BackgroundSpec)
    assert plan.background.clip_id == layer.clip_id
    assert plan.background.timeline_end_frame == layer.timeline_end_frame
    assert plan.background.source_width == layer.source_width

    # Embedded audio is collected as an AudioInput with the clip's volume.
    assert len(plan.audio_inputs) == 1
    entry = plan.audio_inputs[0]
    assert isinstance(entry, AudioInput)
    assert entry.clip_id == "clip_1" and entry.volume == 1.0
    assert entry.audio_codec == "aac" and entry.audio_channels == 2
    assert entry.audio_sample_rate_hz == 44100
    assert entry.timeline_start_seconds == 0.0 and entry.timeline_end_seconds == 2.0


def test_trimmed_video_clip_seconds_derived_from_frames() -> None:
    clips = [clip("clip_1", "track_1", 25, source_in_frame=25, source_out_frame=50)]
    plan = plan_composite(doc(clips), summaries=by_id(clips, [video_summary()]))

    layer = plan.video_layers[0]
    assert layer.timeline_start_frame == 25 and layer.timeline_end_frame == 50
    assert layer.timeline_start_seconds == 1.0 and layer.timeline_end_seconds == 2.0
    assert plan.total_frames == 50


def test_mixed_fps_trim_converted_exactly() -> None:
    # 20 source frames at 10 fps = 2 s = 50 project frames at 25 fps
    # (the module docstring's example), placed after a 50-frame clip.
    clips = [
        clip("clip_1", "track_1", 0),
        clip("clip_2", "track_1", 50, source_in_frame=0, source_out_frame=20),
    ]
    summaries = by_id(
        clips,
        [
            video_summary(),
            video_summary(width=640, height=480, fps=10.0),
        ],
    )
    plan = plan_composite(doc(clips), summaries=summaries)

    second = plan.video_layers[1]
    assert second.timeline_start_frame == 50 and second.timeline_end_frame == 100
    assert plan.total_frames == 100 and plan.duration_seconds == 4.0
    # Output geometry comes from the first (background) layer, not the second.
    assert plan.output_width == 320 and plan.output_height == 240


def test_fractional_source_fps_untrimmed() -> None:
    # 1 s at 29.97 fps -> round(29.97) = 30 source frames, which convert to
    # round(30 * 25 / 29.97) = 25 project frames.
    clips = [clip("clip_1", "track_1", 0)]
    plan = plan_composite(
        doc(clips), summaries=by_id(clips, [video_summary(duration=1.0, fps=29.97)])
    )
    assert plan.video_layers[0].timeline_end_frame == 25
    assert plan.total_frames == 25


def test_fractional_source_fps_trim() -> None:
    # 30 source frames at 59.94 fps -> round(30 * 25 / 59.94) = 13 project frames.
    clips = [clip("clip_1", "track_1", 0, source_in_frame=0, source_out_frame=30)]
    plan = plan_composite(
        doc(clips), summaries=by_id(clips, [video_summary(duration=1.0, fps=59.94)])
    )
    assert plan.video_layers[0].timeline_end_frame == 13


def test_upper_track_sits_above_regardless_of_clip_order() -> None:
    tracks = [
        {"id": "track_1", "kind": "video", "label": "base"},
        {"id": "track_2", "kind": "audio", "label": None},
        {"id": "track_3", "kind": "video", "label": "overlay"},
    ]
    # Document order lists the overlay clip first; render order must still
    # follow track document order (track_1 below track_3).
    clips = [
        clip("clip_overlay", "track_3", 0),
        clip("clip_base", "track_1", 0),
    ]
    summaries = by_id(clips, [video_summary(), video_summary()])
    plan = plan_composite(doc(clips, tracks=tracks), summaries=summaries)

    assert [layer.clip_id for layer in plan.video_layers] == ["clip_base", "clip_overlay"]
    assert plan.background.clip_id == "clip_base"
    # input_index follows the mapping iteration order, not render order.
    assert plan.video_layers[0].input_index == 1
    assert plan.video_layers[1].input_index == 0


def test_within_track_sorted_by_start_frame() -> None:
    clips = [
        clip("clip_late", "track_1", 50),
        clip("clip_early", "track_1", 0),
    ]
    plan = plan_composite(doc(clips), summaries=by_id(clips, [video_summary(), video_summary()]))
    assert [layer.clip_id for layer in plan.video_layers] == ["clip_early", "clip_late"]


def test_selection_order_never_changes_render_order() -> None:
    clips = [clip("clip_1", "track_1", 0), clip("clip_2", "track_1", 50)]
    summaries = [video_summary(), video_summary()]
    plan = plan_composite(
        doc(clips), selected_clip_ids=["clip_2", "clip_1"], summaries=summaries
    )
    assert [layer.clip_id for layer in plan.video_layers] == ["clip_1", "clip_2"]
    # A list aligned with the selection: input_index follows the selection.
    assert plan.video_layers[0].input_index == 1
    assert plan.video_layers[1].input_index == 0


def test_selection_restricts_plan() -> None:
    clips = [clip("clip_1", "track_1", 0), clip("clip_2", "track_1", 50)]
    plan = plan_composite(
        doc(clips), selected_clip_ids=["clip_2"], summaries=[video_summary()]
    )
    assert [layer.clip_id for layer in plan.video_layers] == ["clip_2"]
    assert plan.total_frames == 100


def test_gap_before_first_clip_is_allowed() -> None:
    clips = [clip("clip_1", "track_1", 100)]
    plan = plan_composite(doc(clips), summaries=by_id(clips, [video_summary()]))
    assert plan.video_layers[0].timeline_start_frame == 100
    assert plan.total_frames == 150


def test_audio_only_untrimmed_uses_project_fps() -> None:
    # 2 s at the 25 fps project rate = 50 frames, minus source_in 10 -> 40.
    clips = [
        clip("clip_1", "track_1", 0),
        clip("clip_2", "track_2", 10, source_in_frame=10, volume=0.5),
    ]
    summaries = by_id(clips, [video_summary(audio=None), audio_summary()])
    plan = plan_composite(doc(clips), summaries=summaries)

    assert len(plan.audio_inputs) == 1
    entry = plan.audio_inputs[0]
    assert entry.clip_id == "clip_2"
    assert entry.timeline_start_frame == 10 and entry.timeline_end_frame == 50
    assert entry.volume == 0.5
    assert entry.timeline_start_seconds == 0.4 and entry.timeline_end_seconds == 2.0
    assert plan.total_frames == 50


def test_audio_only_trimmed_source_frames_are_project_frames() -> None:
    clips = [
        clip("clip_1", "track_1", 0),
        clip("clip_2", "track_2", 0, source_in_frame=5, source_out_frame=25),
    ]
    summaries = by_id(clips, [video_summary(audio=None), audio_summary()])
    plan = plan_composite(doc(clips), summaries=summaries)
    assert plan.audio_inputs[0].timeline_end_frame == 20


def test_total_frames_is_max_of_video_and_audio_ends() -> None:
    clips = [
        clip("clip_1", "track_1", 0),  # ends at 50
        clip("clip_2", "track_2", 40, source_in_frame=0, volume=1.0),  # ends at 90
    ]
    summaries = by_id(clips, [video_summary(audio=None), audio_summary()])
    plan = plan_composite(doc(clips), summaries=summaries)
    assert plan.total_frames == 90 and plan.duration_seconds == 3.6


def test_video_clip_on_audio_track_contributes_audio_only() -> None:
    clips = [
        clip("clip_1", "track_1", 0),
        clip("clip_2", "track_2", 0),
    ]
    summaries = by_id(clips, [video_summary(audio=None), video_summary()])
    plan = plan_composite(doc(clips), summaries=summaries)
    assert [layer.clip_id for layer in plan.video_layers] == ["clip_1"]
    assert [entry.clip_id for entry in plan.audio_inputs] == ["clip_2"]


def test_audio_track_video_clip_converts_length_via_source_fps() -> None:
    # Regression: an audio-track clip with a video stream must convert its
    # source-frame length through the source fps, not crash on a missing
    # source_fps (the audio-only rule applies only when there is no video
    # stream). 20 source frames at 10 fps = 50 project frames at 25 fps.
    clips = [
        clip("clip_1", "track_1", 0),
        clip("clip_2", "track_2", 0, source_in_frame=0, source_out_frame=20),
    ]
    summaries = by_id(
        clips, [video_summary(audio=None), video_summary(fps=10.0)]
    )
    plan = plan_composite(doc(clips), summaries=summaries)
    assert plan.audio_inputs[0].timeline_end_frame == 50
    assert plan.audio_inputs[0].source_fps == 10.0


def test_video_only_clip_has_no_audio_input() -> None:
    clips = [clip("clip_1", "track_1", 0)]
    plan = plan_composite(
        doc(clips), summaries=by_id(clips, [video_summary(audio=None)])
    )
    assert plan.audio_inputs == ()


def test_missing_optional_fields_default() -> None:
    # source_in/out and volume omitted entirely: 0 / None / 1.0.
    entry = clip("clip_1", "track_1", 0)
    entry.pop("source_in_frame")
    entry.pop("source_out_frame")
    entry.pop("volume")
    plan = plan_composite(doc([entry]), summaries=by_id([entry], [video_summary()]))
    layer = plan.video_layers[0]
    assert layer.source_in_frame == 0 and layer.source_out_frame is None
    assert plan.audio_inputs[0].volume == 1.0


# ---------------------------------------------------------------------------
# summary shapes
# ---------------------------------------------------------------------------


def test_summaries_mapping_by_path() -> None:
    clips = [clip("clip_1", "track_1", 0), clip("clip_2", "track_1", 50)]
    summaries = {
        "input/footage/clip_2.mp4": video_summary(),
        "input/footage/clip_1.mp4": video_summary(),
    }
    plan = plan_composite(doc(clips), summaries=summaries)
    assert [layer.clip_id for layer in plan.video_layers] == ["clip_1", "clip_2"]
    assert plan.video_layers[0].input_index == 1
    assert plan.video_layers[1].input_index == 0


def test_summaries_clip_id_key_wins_over_path() -> None:
    clips = [clip("clip_1", "track_1", 0)]
    # Same file under two keys; the clip-id key must be preferred.
    summaries = {
        "input/footage/clip_1.mp4": video_summary(width=999, height=999),
        "clip_1": video_summary(),
    }
    plan = plan_composite(doc(clips), summaries=summaries)
    assert plan.video_layers[0].source_width == 320


def test_summaries_list_of_pairs() -> None:
    clips = [clip("clip_1", "track_1", 0), clip("clip_2", "track_1", 50)]
    summaries = [("clip_2", video_summary()), ("clip_1", video_summary())]
    plan = plan_composite(doc(clips), summaries=summaries)
    assert [layer.clip_id for layer in plan.video_layers] == ["clip_1", "clip_2"]
    assert plan.video_layers[0].input_index == 1


def test_summaries_duplicate_pair_key_rejected() -> None:
    clips = [clip("clip_1", "track_1", 0), clip("clip_2", "track_1", 50)]
    text = plan_error(
        doc(clips),
        summaries=[
            ("clip_1", video_summary()),
            ("clip_2", video_summary()),
            ("clip_1", video_summary(width=999, height=999)),
        ],
    )
    assert "duplicate media summary key 'clip_1'" in text


def test_summaries_list_aligned_with_all_clips() -> None:
    # Length matches doc["clips"] but not the selection: input_index is the
    # document position, independent of selection order.
    clips = [clip("clip_1", "track_1", 0), clip("clip_2", "track_1", 50)]
    summaries = [video_summary(), video_summary()]
    plan = plan_composite(
        doc(clips), selected_clip_ids=["clip_2"], summaries=summaries
    )
    assert plan.video_layers[0].input_index == 1


def test_summaries_shared_file_via_path_mapping() -> None:
    # Two clips referencing one file: a path-keyed mapping resolves both
    # to the same entry.
    clips = [
        clip("clip_1", "track_1", 0, path="input/footage/shared.mp4"),
        clip("clip_2", "track_1", 50, path="input/footage/shared.mp4"),
    ]
    plan = plan_composite(
        doc(clips), summaries={"input/footage/shared.mp4": video_summary()}
    )
    assert plan.video_layers[0].input_index == 0
    assert plan.video_layers[1].input_index == 0


# ---------------------------------------------------------------------------
# project settings
# ---------------------------------------------------------------------------


def test_settings_override_output_geometry_and_sample_rate() -> None:
    clips = [clip("clip_1", "track_1", 0)]
    settings = {"width": 640, "height": 360, "sample_rate_hz": 44100}
    plan = plan_composite(
        doc(clips, settings=settings), summaries=by_id(clips, [video_summary()])
    )
    assert plan.output_width == 640 and plan.output_height == 360
    assert plan.sample_rate_hz == 44100


def test_settings_top_level_aliases() -> None:
    clips = [clip("clip_1", "track_1", 0)]
    plan = plan_composite(
        doc(clips, output_width=1920, output_height=1080, audio_sample_rate_hz=22050),
        summaries=by_id(clips, [video_summary()]),
    )
    assert plan.output_width == 1920 and plan.output_height == 1080
    assert plan.sample_rate_hz == 22050


def test_settings_half_specified_resolution_rejected() -> None:
    clips = [clip("clip_1", "track_1", 0)]
    text = plan_error(
        doc(clips, settings={"width": 640}),
        summaries=by_id(clips, [video_summary()]),
    )
    assert "only one output dimension" in text


def test_settings_invalid_values_rejected() -> None:
    clips = [clip("clip_1", "track_1", 0)]
    summaries = by_id(clips, [video_summary()])
    assert "invalid" in plan_error(doc(clips, settings={"width": 0, "height": 240}), summaries=summaries)
    assert "invalid" in plan_error(
        doc(clips, settings={"sample_rate_hz": -44100}), summaries=summaries
    )
    assert "invalid" in plan_error(
        doc(clips, settings={"sample_rate_hz": "44100"}), summaries=summaries
    )


# ---------------------------------------------------------------------------
# immutability / purity
# ---------------------------------------------------------------------------


def test_plan_is_frozen_and_collections_are_tuples() -> None:
    clips = [clip("clip_1", "track_1", 0)]
    plan = plan_composite(doc(clips), summaries=by_id(clips, [video_summary()]))
    assert isinstance(plan.video_layers, tuple)
    assert isinstance(plan.audio_inputs, tuple)
    with pytest.raises(FrozenInstanceError):
        plan.fps = 30.0  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        plan.video_layers[0].source_width = 999  # type: ignore[misc]


def test_hand_built_plan_normalizes_lists_to_tuples() -> None:
    plan = CompositePlan(
        project_name=None,
        fps=25.0,
        output_width=320,
        output_height=240,
        sample_rate_hz=48000,
        total_frames=50,
        duration_seconds=2.0,
        background=BackgroundSpec(
            clip_id="clip_1",
            input_index=0,
            track_id="track_1",
            source_path="input/footage/clip_1.mp4",
            source_in_frame=0,
            source_out_frame=None,
            source_width=320,
            source_height=240,
            source_fps=25.0,
            video_codec="h264",
            pix_fmt="yuv420p",
            timeline_start_frame=0,
            timeline_end_frame=50,
            timeline_start_seconds=0.0,
            timeline_end_seconds=2.0,
        ),
        video_layers=[],  # type: ignore[arg-type]
        audio_inputs=[],  # type: ignore[arg-type]
    )
    assert plan.video_layers == () and plan.audio_inputs == ()


def test_document_is_not_mutated() -> None:
    clips = [clip("clip_1", "track_1", 0), clip("clip_2", "track_2", 0)]
    document = doc(clips)
    snapshot = copy.deepcopy(document)
    plan_composite(
        document, summaries=by_id(clips, [video_summary(), audio_summary()])
    )
    assert document == snapshot


# ---------------------------------------------------------------------------
# validation errors
# ---------------------------------------------------------------------------


def test_no_summaries_rejected() -> None:
    clips = [clip("clip_1", "track_1", 0)]
    assert "no media summaries" in plan_error(doc(clips))
    assert "must not be empty" in plan_error(doc(clips), summaries={})
    assert "must not be empty" in plan_error(doc(clips), summaries=[])


def test_missing_summary_rejected_not_skipped() -> None:
    clips = [clip("clip_1", "track_1", 0), clip("clip_2", "track_1", 50)]
    text = plan_error(doc(clips), summaries={"clip_1": video_summary()})
    assert "missing media summary for clip 'clip_2'" in text


def test_misaligned_summary_list_rejected() -> None:
    clips = [clip("clip_1", "track_1", 0), clip("clip_2", "track_1", 50)]
    text = plan_error(doc(clips), summaries=[video_summary()])
    assert "do not align with the selection" in text
    text = plan_error(
        doc(clips), summaries=[video_summary(), video_summary(), video_summary()]
    )
    assert "do not align with the selection" in text


def test_invalid_summary_shape_rejected() -> None:
    clips = [clip("clip_1", "track_1", 0)]
    assert "invalid media summary key" in plan_error(doc(clips), summaries={42: video_summary()})
    assert "must be summary objects" in plan_error(doc(clips), summaries=["nope"])
    assert "must be a mapping" in plan_error(doc(clips), summaries="nope")
    assert "invalid media summary" in plan_error(doc(clips), summaries={"clip_1": "nope"})


@pytest.mark.parametrize("bad_doc", [None, [], "project", 42])
def test_non_object_document_rejected(bad_doc: Any) -> None:
    assert "must be a JSON object" in plan_error(bad_doc, summaries=[])


@pytest.mark.parametrize("bad_fps", [None, 0, -25.0, "25", True, float("nan")])
def test_invalid_project_fps_rejected(bad_fps: Any) -> None:
    clips = [clip("clip_1", "track_1", 0)]
    text = plan_error(
        doc(clips, fps=bad_fps), summaries=by_id(clips, [video_summary()])
    )
    assert "project fps is invalid" in text


def test_empty_and_duplicate_document_parts_rejected() -> None:
    clips = [clip("clip_1", "track_1", 0)]
    summaries = by_id(clips, [video_summary()])
    assert "no 'tracks' list" in plan_error(doc(clips, tracks=[]), summaries=summaries)
    assert "no 'tracks' list" in plan_error(doc(clips, tracks="track_1"), summaries=summaries)
    assert "no clips" in plan_error(doc([]), summaries={})
    assert "duplicate track id" in plan_error(
        doc(clips, tracks=[
            {"id": "track_1", "kind": "video"},
            {"id": "track_1", "kind": "audio"},
        ]),
        summaries=summaries,
    )
    assert "duplicate clip id" in plan_error(
        doc([clips[0], dict(clips[0])]), summaries=summaries
    )
    assert "invalid kind" in plan_error(
        doc(clips, tracks=[{"id": "track_1", "kind": "subtitle"}]),
        summaries=summaries,
    )


def test_selection_validation() -> None:
    clips = [clip("clip_1", "track_1", 0)]
    summaries = by_id(clips, [video_summary()])
    assert "must not be empty" in plan_error(doc(clips), selected_clip_ids=[], summaries=summaries)
    assert "duplicates" in plan_error(
        doc(clips), selected_clip_ids=["clip_1", "clip_1"], summaries=summaries
    )
    assert "is not in the timeline project" in plan_error(
        doc(clips), selected_clip_ids=["clip_99"], summaries=summaries
    )
    assert "must be a list" in plan_error(
        doc(clips), selected_clip_ids="clip_1", summaries=summaries  # type: ignore[arg-type]
    )


def test_unknown_track_rejected() -> None:
    clips = [clip("clip_1", "track_99", 0)]
    text = plan_error(doc(clips), summaries=by_id(clips, [video_summary()]))
    assert "references unknown track 'track_99'" in text


def test_invalid_frame_fields_rejected() -> None:
    summaries_one = by_id([clip("clip_1", "track_1", 0)], [video_summary()])
    # Negative start, non-integer start, boolean start.
    for bad_start in (-1, 1.5, True, "0"):
        entry = clip("clip_1", "track_1", 0)
        entry["start_frame"] = bad_start
        assert "invalid start_frame" in plan_error(doc([entry]), summaries=summaries_one)
    clips = [clip("clip_1", "track_1", 0, source_in_frame=25, source_out_frame=25)]
    assert "must be greater than source_in_frame" in plan_error(
        doc(clips), summaries=by_id(clips, [video_summary()])
    )


@pytest.mark.parametrize("bad_volume", [-0.1, 2.01, "loud", float("inf"), True])
def test_volume_out_of_range_rejected_not_clamped(bad_volume: Any) -> None:
    clips = [clip("clip_1", "track_1", 0, volume=bad_volume)]
    text = plan_error(doc(clips), summaries=by_id(clips, [video_summary()]))
    assert "invalid volume" in text


def test_volume_bounds_accepted() -> None:
    for volume in (0.0, 2.0):
        clips = [clip("clip_1", "track_1", 0, volume=volume)]
        plan = plan_composite(
            doc(clips), summaries=by_id(clips, [video_summary()])
        )
        assert plan.audio_inputs[0].volume == volume


def test_video_track_requires_exactly_one_video_stream() -> None:
    clips = [clip("clip_1", "track_1", 0)]
    text = plan_error(doc(clips), summaries={"clip_1": audio_summary()})
    assert "has no video stream" in text

    two_streams = video_summary()
    two_streams["video"].append(dict(two_streams["video"][0]))
    text = plan_error(doc(clips), summaries={"clip_1": two_streams})
    assert "must have exactly one video stream, found 2" in text


def test_video_track_requires_geometry_and_fps() -> None:
    clips = [clip("clip_1", "track_1", 0)]
    no_width = video_summary()
    no_width["video"][0].pop("width")
    assert "no determinable video geometry" in plan_error(
        doc(clips), summaries={"clip_1": no_width}
    )
    no_fps = video_summary()
    no_fps["video"][0]["fps"] = 0
    assert "no determinable fps" in plan_error(doc(clips), summaries={"clip_1": no_fps})


def test_audio_track_requires_audio_stream() -> None:
    clips = [clip("clip_1", "track_1", 0), clip("clip_2", "track_2", 0)]
    summaries = by_id(clips, [video_summary(), video_summary(audio=None)])
    text = plan_error(doc(clips), summaries=summaries)
    assert "has no audio stream" in text


def test_source_out_beyond_duration_rejected() -> None:
    # 2 s at 25 fps: the last usable frame is 50.
    clips = [clip("clip_1", "track_1", 0, source_out_frame=51)]
    text = plan_error(doc(clips), summaries=by_id(clips, [video_summary()]))
    assert "source_out_frame 51 is beyond the clip's duration (50 frames" in text

    # Audio-only: bound is computed at the project frame rate.
    clips = [
        clip("clip_1", "track_1", 0),
        clip("clip_2", "track_2", 0, source_out_frame=51),
    ]
    summaries = by_id(clips, [video_summary(audio=None), audio_summary()])
    text = plan_error(doc(clips), summaries=summaries)
    assert "source_out_frame 51 is beyond" in text


def test_source_in_beyond_duration_rejected_when_untrimmed() -> None:
    clips = [clip("clip_1", "track_1", 0, source_in_frame=25)]
    text = plan_error(doc(clips), summaries=by_id(clips, [video_summary(duration=1.0)]))
    assert "source_in_frame 25 is beyond" in text


def test_untrimmed_clip_without_duration_rejected() -> None:
    clips = [clip("clip_1", "track_1", 0)]
    text = plan_error(doc(clips), summaries={"clip_1": video_summary(duration=None)})
    assert "no determinable duration" in text

    clips = [
        clip("clip_1", "track_1", 0),
        clip("clip_2", "track_2", 0),
    ]
    summaries = by_id(clips, [video_summary(audio=None), audio_summary(duration=None)])
    assert "no determinable duration" in plan_error(doc(clips), summaries=summaries)


def test_trim_converting_to_zero_project_frames_rejected() -> None:
    # One source frame at 10 fps into a 1 fps project: round(0.1) == 0.
    clips = [clip("clip_1", "track_1", 0, source_in_frame=0, source_out_frame=1)]
    text = plan_error(
        doc(clips, fps=1.0), summaries={"clip_1": video_summary(fps=10.0)}
    )
    assert "converts to zero project frames" in text


def test_overlapping_clips_on_same_track_rejected() -> None:
    clips = [
        clip("clip_1", "track_1", 0),  # ends at 50
        clip("clip_2", "track_1", 25),  # starts inside clip_1
    ]
    text = plan_error(doc(clips), summaries=by_id(clips, [video_summary(), video_summary()]))
    assert "overlap on track 'track_1'" in text

    # Touching clips (start == previous end) are fine.
    clips = [clip("clip_1", "track_1", 0), clip("clip_2", "track_1", 50)]
    plan = plan_composite(
        doc(clips), summaries=by_id(clips, [video_summary(), video_summary()])
    )
    assert plan.total_frames == 100


def test_cross_track_overlap_is_a_layer_not_an_error() -> None:
    tracks = [
        {"id": "track_1", "kind": "video"},
        {"id": "track_3", "kind": "video"},
    ]
    clips = [clip("clip_1", "track_1", 0), clip("clip_2", "track_3", 0)]
    plan = plan_composite(doc(clips, tracks=tracks), summaries=by_id(clips, [video_summary(), video_summary()]))
    assert len(plan.video_layers) == 2


def test_no_video_track_footage_rejected() -> None:
    clips = [clip("clip_1", "track_2", 0)]
    text = plan_error(doc(clips), summaries=by_id(clips, [audio_summary()]))
    assert "no usable video-track footage" in text


def test_invalid_duration_in_summary_rejected() -> None:
    clips = [clip("clip_1", "track_1", 0)]
    for bad_duration in (0.0, -1.0, "two"):
        text = plan_error(
            doc(clips), summaries={"clip_1": video_summary(duration=bad_duration)}  # type: ignore[arg-type]
        )
        assert "invalid duration" in text


def test_missing_clip_path_rejected() -> None:
    entry = clip("clip_1", "track_1", 0)
    entry.pop("path")
    text = plan_error(doc([entry]), summaries={"clip_1": video_summary()})
    assert "has no usable 'path'" in text
