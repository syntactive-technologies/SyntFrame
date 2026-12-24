"""Timeline time semantics (D-027): source frames versus project frames.

Every test builds its own project, so order does not matter. Most work on
hand-written documents; the integration tests at the end use short
FFmpeg-generated clips. T-numbers refer to the Phase 1A brief.

Run: pytest tests/test_timeline_timing.py
"""

from __future__ import annotations

import json
import math
import shutil
from fractions import Fraction
from itertools import count

import pytest

from video_editor import project, timeline, timing
from video_editor.media import probe as probe_mod
from video_editor.tools import common

_names = count(1)


def _clip(clip_id="clip_1", *, fps=25.0, duration=2.0, start=0, **fields):
    return {
        "id": clip_id,
        "track": "track_1",
        "start_frame": start,
        "source_in_frame": 0,
        "source_out_frame": None,
        "volume": 1.0,
        "label": None,
        "path": "input/footage/unused.mp4",
        "width": 320,
        "height": 240,
        "fps": fps,
        "video_codec": "h264",
        "audio_codec": None,
        "duration_seconds": duration,
        **fields,
    }


def _audio_clip(clip_id="clip_1", **fields):
    return _clip(
        clip_id,
        **{
            "fps": None,
            "track": "track_2",
            "width": None,
            "height": None,
            "video_codec": None,
            "audio_codec": "pcm_s16le",
            **fields,
        },
    )


def _document(*clips, fps=25.0):
    data = timeline._empty_project(f"___timing_{next(_names)}")
    data["fps"] = fps
    data["clips"] = list(clips)
    data["id_counters"]["clip"] = len(clips)
    return data


def _path(name):
    return timeline.project_path(name)


@pytest.fixture
def saved(project_root):
    """Persist a document and return its project name."""

    def _save(*clips, fps=25.0):
        data = _document(*clips, fps=fps)
        timeline.save_project(data)
        return data["name"]

    return _save


@pytest.fixture
def probed(media, monkeypatch):
    """Make add_clip see a chosen probe summary; returns a usable path."""
    target = media.write("footage", "___timing_stub.mp4", "stub")

    def _probe(*, fps=25.0, duration=2.0, video=True, audio=False):
        rate = None if fps is None else timing.format_rate(Fraction(str(fps)))
        summary = {
            "format": {"duration_seconds": duration},
            "video": [
                {"codec": "h264", "width": 320, "height": 240, "fps": fps,
                 "fps_rational": rate, "pix_fmt": "yuv420p"}
            ] if video else [],
            "audio": [
                {"codec": "aac", "channels": 1, "sample_rate_hz": 44100}
            ] if audio else [],
        }
        monkeypatch.setattr(probe_mod, "probe_media", lambda path: summary)
        return project.rel_of(target)

    return _probe


# ---------------------------------------------------------------------------
# length arithmetic
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source_fps", "source_in", "source_out", "project_fps", "expected"),
    [
        (50, 0, None, 25, 50),  # T01
        (10, 0, None, 25, 50),  # T02
        (50, 0, 100, 25, 50),
        (50, 10, 60, 25, 25),  # T04
        (25, 0, 50, 25, 50),  # T13
        (10, 0, 20, 25, 50),
        (60, 0, 1, 25, 1),  # T05
        (25, 49, None, 25, 1),  # T17
        (50, 0, None, 30, 60),  # T10
        (50, 0, None, 23.976, 48),  # 47.952 rounds up
    ],
)
def test_length_in_project_frames(
    source_fps, source_in, source_out, project_fps, expected
) -> None:
    clip = _clip(
        fps=source_fps, source_in_frame=source_in, source_out_frame=source_out
    )
    assert timeline.clip_length_timeline_frames(clip, project_fps) == expected


def test_broadcast_rate_is_exact() -> None:  # T25
    clip = _clip(
        fps=29.97, fps_rational="30000/1001", duration=1001.0,
        source_out_frame=30_000,
    )
    assert timeline.clip_length_timeline_frames(clip, 25) == 25_025
    # T26: without the rational, the rounded rate is used at face value.
    del clip["fps_rational"]
    expected = math.ceil(Fraction(30_000) / Fraction("29.97") * 25)
    assert timeline.clip_length_timeline_frames(clip, 25) == expected == 25_026


def test_audio_only_and_unknown_lengths() -> None:
    assert timeline.clip_length_timeline_frames(_audio_clip(), 25) == 50  # T20
    # Known duration, unknown fps: placeable, but not trimmable.
    assert timeline.clip_length_timeline_frames(_clip(fps=None), 25) == 50
    assert timeline.clip_length_timeline_frames(_clip(duration=None), 25) is None


@pytest.mark.parametrize("bad", [0, -25, True, "25", math.nan, math.inf])
def test_invalid_project_fps(bad) -> None:  # T12
    with pytest.raises(timeline.TimelineError, match="project fps is invalid"):
        timeline.clip_length_timeline_frames(_clip(), bad)
    errors, _ = timeline.validate_document(_document(_clip(), fps=bad))
    assert any("project fps is invalid" in error for error in errors), errors


# ---------------------------------------------------------------------------
# source trims and malformed metadata
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"source_out_frame": 51}, "may be at most 50"),  # T14
        ({"source_in_frame": 50}, "last usable source_in_frame is 49"),  # T15
        ({"source_in_frame": 500}, "source_in_frame 500 is beyond"),  # T16
        ({"source_in_frame": 5, "source_out_frame": 5}, "must be greater"),  # T18
        ({"source_out_frame": 0}, "must be greater"),
        ({"source_in_frame": -1}, "invalid source_in_frame"),
        ({"source_in_frame": True}, "invalid source_in_frame"),
        ({"source_in_frame": 1.5}, "invalid source_in_frame"),
        ({"source_out_frame": True}, "invalid source_out_frame"),
        ({"source_out_frame": math.nan}, "invalid source_out_frame"),
        ({"duration": 0}, "source duration is invalid"),
        ({"duration": -1.0}, "source duration is invalid"),
        ({"duration": True}, "source duration is invalid"),
        ({"duration": "2.0"}, "source duration is invalid"),
        ({"duration": math.nan}, "source duration is invalid"),
        ({"duration": math.inf}, "source duration is invalid"),
        ({"duration": 0.01}, "too short"),
        ({"fps": 0}, "source fps is invalid"),
        ({"fps": -25}, "source fps is invalid"),
        ({"fps": True}, "source fps is invalid"),
        ({"fps": math.nan}, "source fps is invalid"),
        ({"fps": math.inf}, "source fps is invalid"),
        ({"fps": None, "fps_rational": "1/0"}, "fps_rational is invalid"),
        ({"fps": None, "source_in_frame": 1}, "known source fps"),
        ({"duration": None, "source_out_frame": 10}, "known source duration"),
    ],
)
def test_invalid_source_is_diagnosed(fields, message) -> None:
    clip = _clip(**fields)
    with pytest.raises(timeline.TimelineError, match=message):
        timeline.clip_length_timeline_frames(clip, 25)
    errors, _ = timeline.validate_document(_document(clip))
    assert len(errors) == 1 and message in errors[0] and "clip_1" in errors[0]


@pytest.mark.parametrize("trim", [{"source_in_frame": 1}, {"source_out_frame": 10}])
def test_audio_only_rejects_frame_trims(trim) -> None:  # T21
    with pytest.raises(timeline.TimelineError, match="audio-only"):
        timeline.clip_length_timeline_frames(_audio_clip(**trim), 25)


def test_audio_track_keeps_video_frame_trims_for_av_media() -> None:
    clip = _clip(
        fps=50, track="track_2", audio_codec="aac",
        source_in_frame=10, source_out_frame=60,
    )
    assert timeline.clip_length_timeline_frames(clip, 25) == 25
    assert timeline.validate_document(_document(clip)) == ([], [])


def test_malformed_rational_falls_back_with_warning() -> None:
    clip = _clip(fps_rational="1e999999999")
    errors, warnings = timeline.validate_document(_document(clip))
    assert errors == [] and "fps_rational" in warnings[0], (errors, warnings)


# ---------------------------------------------------------------------------
# placement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("first", "second_start", "overlaps"),
    [
        ({"fps": 50}, 50, False),  # T06; the old arithmetic rejected this (T11)
        ({"fps": 50}, 49, True),  # T07
        ({"fps": 10}, 50, False),
        ({"fps": 10}, 49, True),  # T11: the old arithmetic accepted this
    ],
)
def test_mixed_rate_overlap(saved, probed, first, second_start, overlaps) -> None:
    first = _clip("clip_1", **first)
    errors, _ = timeline.validate_document(
        _document(first, _clip("clip_2", start=second_start))
    )
    assert bool(errors) is overlaps, errors

    name, path = saved(first), probed()
    before = _path(name).read_bytes()
    if overlaps:
        with pytest.raises(timeline.TimelineError, match="overlap"):
            timeline.add_clip(name, path, start_frame=second_start)
        assert _path(name).read_bytes() == before
    else:
        added = timeline.add_clip(name, path, start_frame=second_start)
        assert added["start_frame"] == second_start


def test_overlap_uses_document_fps() -> None:  # T10
    pair = _clip("clip_1", fps=50), _clip("clip_2", start=50)
    assert timeline.validate_document(_document(*pair, fps=25))[0] == []
    errors, _ = timeline.validate_document(_document(*pair, fps=30))
    assert "[0, 60)" in errors[0], errors


def test_parallel_tracks_may_overlap() -> None:  # T08
    pair = _clip("clip_1"), _audio_clip("clip_2")
    assert timeline.validate_document(_document(*pair)) == ([], [])


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"start_frame": 49}, "overlap"),  # T09
        ({"source_out_frame": 51}, "beyond the clip's duration"),  # T19
        ({"source_in_frame": 50}, "beyond the clip's duration"),
    ],
)
def test_failed_update_changes_nothing(saved, changes, message) -> None:
    name = saved(_clip("clip_1", fps=50), _clip("clip_2", start=80))
    before = _path(name).read_bytes()
    with pytest.raises(timeline.TimelineError, match=message):
        timeline.update_clip(name, "clip_2", **changes)
    assert _path(name).read_bytes() == before


def test_failed_add_does_not_consume_an_id(saved, probed) -> None:
    name, path = saved(), probed()
    before = _path(name).read_bytes()
    for trim in ({"source_in_frame": 50}, {"source_out_frame": 51}):
        with pytest.raises(timeline.TimelineError, match="beyond"):
            timeline.add_clip(name, path, **trim)
    assert _path(name).read_bytes() == before
    assert timeline.add_clip(name, path)["id"] == "clip_1"


def test_unknown_length_needs_explicit_placement(saved, probed) -> None:  # T22
    name, path = saved(), probed(duration=None)
    timeline.add_clip(name, path, start_frame=10)
    errors, warnings = timeline.validate_document(timeline.load_project(name))
    assert errors == [] and "duration unknown" in warnings[0], (errors, warnings)
    with pytest.raises(timeline.TimelineError, match="cannot compute a default"):
        timeline.add_clip(name, path)


def test_invalid_legacy_clips_can_be_repaired_one_by_one(saved) -> None:
    name = saved(
        _clip("clip_1", source_in_frame=500),
        _clip("clip_2", start=100, source_in_frame=500),
    )
    timeline.update_clip(name, "clip_1", source_in_frame=0)
    timeline.update_clip(name, "clip_2", source_in_frame=0)
    assert timeline.validate_document(timeline.load_project(name)) == ([], [])


# ---------------------------------------------------------------------------
# persistence
# ---------------------------------------------------------------------------


def _write_v1(*clips):
    name = f"___timing_v1_{next(_names)}"
    timeline.ensure_projects_dir()
    path = _path(name)
    document = {"version": 1, "name": name, "clips": list(clips), "builds": []}
    path.write_text(json.dumps(document), encoding="utf-8")
    return name, path


def _v1_clip(clip_id, **fields):
    clip = _clip(clip_id, **fields)
    for key in ("track", "start_frame", "source_in_frame", "source_out_frame", "volume"):
        del clip[key]
    return clip


def test_v1_migration_places_in_project_frames(project_root) -> None:  # T27
    name, _ = _write_v1(
        _v1_clip("clip_1", fps=50, label="intro"),
        _v1_clip("clip_4", fps=10),
        _v1_clip("clip_5", fps=25),
    )
    data = timeline.load_project(name)
    assert [(c["id"], c["start_frame"]) for c in data["clips"]] == [
        ("clip_1", 0), ("clip_4", 50), ("clip_5", 100),
    ]
    assert data["clips"][0]["label"] == "intro"
    assert timeline.validate_document(data) == ([], [])


def test_v1_migration_failure_keeps_the_original(project_root) -> None:
    name, path = _write_v1(_v1_clip("clip_1", fps=0))
    before = path.read_bytes()
    with pytest.raises(timeline.TimelineError, match="clip_1.*source fps is invalid"):
        timeline.load_project(name)
    assert path.read_bytes() == before


def test_existing_v2_placement_is_untouched(saved) -> None:  # T28
    # Clip 2 sits where the old arithmetic would have appended it.
    name = saved(_clip("clip_1", fps=50, start=7), _clip("clip_9", start=107))
    before = _path(name).read_bytes()
    data = timeline.load_project(name)
    assert [(c["id"], c["start_frame"]) for c in data["clips"]] == [
        ("clip_1", 7), ("clip_9", 107),
    ]
    assert _path(name).read_bytes() == before


# ---------------------------------------------------------------------------
# probing and rendering
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("r_rate", "avg_rate", "fps", "rational"),
    [
        ("30000/1001", "30000/1001", 29.97, "30000/1001"),  # T24
        ("50/2", "0/0", 25.0, "25/1"),
        ("0/0", "24000/1001", 23.976, "24000/1001"),
        ("0/1", "25/1", 25.0, "25/1"),
        ("-25/1", "25/1", 25.0, "25/1"),
        ("25/0", None, None, None),
    ],
)
def test_probe_rate_selection(r_rate, avg_rate, fps, rational) -> None:
    summary = probe_mod._video_summary(
        {"r_frame_rate": r_rate, "avg_frame_rate": avg_rate}
    )
    assert (summary["fps"], summary["fps_rational"]) == (fps, rational)


def test_trim_seconds_keep_microseconds(monkeypatch) -> None:
    """A trim hours into a file must not be cut to six significant digits."""
    captured: list[str] = []
    monkeypatch.setattr(common, "_run_ffmpeg_or_raise", captured.extend)
    summary = {
        "format": {"duration_seconds": 20_000.0},
        "video": [{"width": 320, "height": 240, "fps": 25.0}],
        "audio": [],
    }
    path = project.PROJECT_ROOT / "in.mp4"
    common.run_concat([path], [summary], path, [(12345.68, 12346.72)])
    assert any("start=12345.680000:end=12346.720000" in arg for arg in captured)


def _video(media, name, *, rate, frames):
    return project.rel_of(
        media.generate(
            [
                "-f", "lavfi", "-i", f"testsrc=size=160x120:rate={rate}",
                "-frames:v", str(frames), "-c:v", "libx264", "-pix_fmt", "yuv420p",
            ],
            dest="footage", name=name,
        )
    )


def _new_project(call):
    name = f"___timing_{next(_names)}"
    call("create_timeline_project", {"name": name})
    return name


def test_append_mixed_rates_end_to_end(call, media) -> None:  # T03, T24
    paths = [
        _video(media, "___timing_50.mp4", rate=50, frames=100),
        _video(media, "___timing_25.mp4", rate=25, frames=50),
        _video(media, "___timing_ntsc.mp4", rate="30000/1001", frames=30),
    ]
    name = _new_project(call)
    for path in paths:
        call("add_timeline_clip", {"name": name, "path": path})
    clips = json.loads(_path(name).read_text(encoding="utf-8"))["clips"]
    assert [clip["start_frame"] for clip in clips] == [0, 50, 100]
    assert [clip["fps_rational"] for clip in clips] == [
        "50/1", "25/1", "30000/1001",
    ]
    assert clips[2]["fps"] == 29.97


def test_append_audio_only_end_to_end(call, call_error, media) -> None:  # T20, T21
    path = project.rel_of(
        media.generate(
            ["-f", "lavfi", "-i", "sine=frequency=440:duration=2"],
            dest="audio", name="___timing_tone.wav",
        )
    )
    name = _new_project(call)
    request = {"name": name, "path": path, "track": "track_2"}
    for _ in range(2):
        call("add_timeline_clip", request)
    text = call_error("add_timeline_clip", {**request, "source_out_frame": 10})
    assert "audio-only" in text
    clips = json.loads(_path(name).read_text(encoding="utf-8"))["clips"]
    assert [clip["start_frame"] for clip in clips] == [0, 50]


@pytest.mark.parametrize(
    "trim", [{"source_in_frame": 30}, {"source_in_frame": 5, "source_out_frame": 40}]
)
def test_build_rejects_shortened_media(  # T23
    call, call_error, media, monkeypatch, trim
) -> None:
    long = project.PROJECT_ROOT / _video(media, "___timing_25.mp4", rate=25, frames=50)
    short = project.PROJECT_ROOT / _video(
        media, "___timing_short.mp4", rate=25, frames=25
    )
    target = project.FOOTAGE_DIR / f"___timing_swap_{next(_names)}.mp4"
    shutil.copyfile(long, target)
    name = _new_project(call)
    call("add_timeline_clip", {"name": name, "path": project.rel_of(target), **trim})
    shutil.copyfile(short, target)

    def _no_render(argv):
        raise AssertionError("the renderer must not be reached")

    monkeypatch.setattr(common, "_run_ffmpeg_or_raise", _no_render)
    before = _path(name).read_bytes()
    text = call_error("build_timeline", {"name": name, "clip_ids": ["clip_1"]})
    assert "clip_1" in text and "beyond the clip's duration (25 frames" in text
    assert _path(name).read_bytes() == before


def test_build_source_in_only_reports_duration(call, media) -> None:
    path = _video(media, "___timing_50.mp4", rate=50, frames=100)
    name = _new_project(call)
    call("add_timeline_clip", {"name": name, "path": path, "source_in_frame": 50})
    result = call("build_timeline", {"name": name, "clip_ids": ["clip_1"]})
    assert result["clips"][0]["requested_duration_seconds"] == 1.0
    assert result["output_duration_seconds"] == pytest.approx(1.0, abs=0.05)
