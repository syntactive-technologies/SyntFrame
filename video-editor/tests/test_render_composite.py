"""M6.1 render_composite tests: layered rendering of timeline projects.

Generates synthetic clips once per session through the ``clips`` fixture
inside the isolated project tree provided by the ``project_root``
fixture, then drives ``render_composite`` through the in-process
``call``/``call_error`` fixtures (no transport needed).

The suite is one sequential lifecycle: the tests run in definition
order and share the ``___rc_proj`` project (clips clip_1..clip_3 and
builds build_1..build_2 accumulate across tests), mirroring
``test_timeline.py``. Do not randomize or parallelize this module.

Run: pytest tests/test_render_composite.py
"""

from __future__ import annotations

import array
import json
import os
import re
from pathlib import Path

import pytest

from video_editor import project
from video_editor.media import probe as probe_mod
from video_editor.tools import runner

PROJECT_NAME = "___rc_proj"
GAP_PROJECT = "___rc_gap"
SILENT_PROJECT = "___rc_silent"
AUDIO_ONLY_PROJECT = "___rc_audio_only"
TWICE_PROJECT = "___rc_twice"
COLOR_PROJECT = "___rc_color"
AUDIO_TRIM_PROJECT = "___rc_audio_trim"

FIXTURE_A = "___rc_a.mp4"  # 2 s, 320x240@25, 440 Hz sine (audio+video)
FIXTURE_B = "___rc_b.mp4"  # 2 s, 640x480@10, 880 Hz sine (incompatible)
FIXTURE_C = "___rc_c.mp4"  # 2 s, 320x240@25, video only (no audio)
FIXTURE_D = "___rc_d.mp3"  # 2 s audio only
FIXTURE_RED = "___rc_red.mp4"   # 2 s, 320x240@25, solid red, 440 Hz sine
FIXTURE_BLUE = "___rc_blue.mp4" # 2 s, 320x240@25, solid blue, 880 Hz sine

FIXTURE_A_POSIX = f"input/footage/{FIXTURE_A}"
FIXTURE_B_POSIX = f"input/footage/{FIXTURE_B}"
FIXTURE_C_POSIX = f"input/footage/{FIXTURE_C}"
FIXTURE_D_POSIX = f"input/footage/{FIXTURE_D}"
FIXTURE_RED_POSIX = f"input/footage/{FIXTURE_RED}"
FIXTURE_BLUE_POSIX = f"input/footage/{FIXTURE_BLUE}"

OUT_LAYERED = "___rc_proj_composite.mp4"  # all clips, default name
OUT_SUBSET = "___rc_subset.mp4"           # clip_1 only
OUT_GAP = "___rc_gap_composite.mp4"
OUT_SILENT = "___rc_silent_composite.mp4"
OUT_TWICE = "___rc_twice_composite.mp4"
OUT_COLOR = "___rc_color_composite.mp4"


def _first(text: str) -> str:
    line = text.strip().splitlines()
    return line[0][:140] if line else ""


def _probe_output(name: str) -> dict:
    path = project.OUTPUT_DIR / name
    assert path.is_file(), f"expected render {name!r} to exist"
    return probe_mod.probe_media(path)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def clips(media) -> dict[str, Path]:
    """Generate the four fixture files (A/B audio+video, C video-only, D audio-only)."""
    return {
        "a": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-shortest",
            ],
            dest="footage", name=FIXTURE_A, timeout=120,
        ),
        "b": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=2:size=640x480:rate=10",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-shortest",
            ],
            dest="footage", name=FIXTURE_B, timeout=120,
        ),
        "c": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
                "-an",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
            ],
            dest="footage", name=FIXTURE_C, timeout=120,
        ),
        "d": media.generate(
            [
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                "-c:a", "libmp3lame", "-b:a", "128k",
            ],
            dest="footage", name=FIXTURE_D, timeout=120,
        ),
        "red": media.generate(
            [
                "-f", "lavfi", "-i", "color=c=red:size=320x240:rate=25:duration=2",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-shortest",
            ],
            dest="footage", name=FIXTURE_RED, timeout=120,
        ),
        "blue": media.generate(
            [
                "-f", "lavfi", "-i", "color=c=blue:size=320x240:rate=25:duration=2",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-shortest",
            ],
            dest="footage", name=FIXTURE_BLUE, timeout=120,
        ),
    }


def test_fixture_creation(clips) -> None:
    sizes = {key: path.stat().st_size for key, path in clips.items()}
    assert all(size > 0 for size in sizes.values()), json.dumps(sizes)


# ---------------------------------------------------------------------------
# project setup + error gates
# ---------------------------------------------------------------------------


def test_create_project(call) -> None:
    payload = call("create_timeline_project", {"name": PROJECT_NAME})
    assert payload["project"] == PROJECT_NAME, json.dumps(payload)


def test_create_project_duplicate(call_error) -> None:
    text = call_error("create_timeline_project", {"name": PROJECT_NAME})
    assert "already exists" in text, _first(text)


def test_render_missing_project(call_error) -> None:
    text = call_error("render_composite", {"name": "___rc_no_such_project"})
    assert "no timeline project named" in text, _first(text)


def test_render_empty_project(call_error) -> None:
    text = call_error("render_composite", {"name": PROJECT_NAME})
    assert "no clips to render" in text, _first(text)


def test_render_empty_clip_ids(call_error) -> None:
    text = call_error(
        "render_composite", {"name": PROJECT_NAME, "clip_ids": []}
    )
    assert "must not be empty" in text, _first(text)


def test_add_layered_clips(call, clips) -> None:
    # A on track_1 (frames 0-49); B on a second video track overlapping
    # frames 25-44; D (audio-only) on track_2.
    overlay = call(
        "add_timeline_track", {"name": PROJECT_NAME, "kind": "video"}
    )
    track_id = overlay["track"]["id"]
    assert track_id == "track_3", json.dumps(overlay)

    clip1 = call(
        "add_timeline_clip",
        {"name": PROJECT_NAME, "path": FIXTURE_A_POSIX},
    )
    clip2 = call(
        "add_timeline_clip",
        {
            "name": PROJECT_NAME,
            "path": FIXTURE_B_POSIX,
            "track": track_id,
            "start_frame": 25,
        },
    )
    clip3 = call(
        "add_timeline_clip",
        {"name": PROJECT_NAME, "path": FIXTURE_D_POSIX, "track": "track_2"},
    )
    assert (
        clip1["clip"]["id"] == "clip_1"
        and clip2["clip"]["id"] == "clip_2"
        and clip3["clip"]["id"] == "clip_3"
        and clip3["clip_count"] == 3
    ), json.dumps([clip1, clip2, clip3])


def test_render_unknown_clip_id(call_error) -> None:
    text = call_error(
        "render_composite", {"name": PROJECT_NAME, "clip_ids": ["clip_99"]}
    )
    assert "clip_99" in text and "not in timeline project" in text, _first(text)


def test_render_duplicate_clip_ids(call_error) -> None:
    text = call_error(
        "render_composite",
        {"name": PROJECT_NAME, "clip_ids": ["clip_1", "clip_1"]},
    )
    assert "duplicates" in text, _first(text)


# ---------------------------------------------------------------------------
# renders
# ---------------------------------------------------------------------------


def test_render_layered_overlap(call, clips) -> None:
    payload = call("render_composite", {"name": PROJECT_NAME})
    summary = _probe_output(OUT_LAYERED)
    video = summary.get("video") or []
    audio = summary.get("audio") or []
    plan = payload.get("plan") or {}
    duration = payload.get("output_duration_seconds")
    assert (
        payload["project"] == PROJECT_NAME
        and payload["method"] == "composite"
        and payload["output"] == f"output/{OUT_LAYERED}"
        and payload["clip_ids"] == ["clip_1", "clip_2", "clip_3"]
        and payload["output_size_bytes"] > 0
        and payload.get("build_id") == "build_1"
        and duration is not None
        and 2.9 <= duration <= 3.1
        and plan.get("fps") == 25.0
        and plan.get("output_width") == 320
        and plan.get("output_height") == 240
        # B's 2 s at 10 fps spans 50 project frames, so it ends at
        # 25 + 50 = 75 and sets the total (A and D end at 50).
        and plan.get("total_frames") == 75
        and plan.get("audio_input_count") == 3
        and len(plan.get("video_layers") or []) == 2
        and len(video) == 1
        and video[0].get("width") == 320
        and video[0].get("height") == 240
        and len(audio) == 1
    ), json.dumps(payload)


def test_render_refuses_overwrite(call_error) -> None:
    text = call_error("render_composite", {"name": PROJECT_NAME})
    assert "already exists" in text, _first(text)


def test_render_subset(call, clips) -> None:
    payload = call(
        "render_composite",
        {"name": PROJECT_NAME, "clip_ids": ["clip_1"], "output_name": OUT_SUBSET},
    )
    plan = payload.get("plan") or {}
    duration = payload.get("output_duration_seconds")
    assert (
        payload["output"] == f"output/{OUT_SUBSET}"
        and payload["clip_ids"] == ["clip_1"]
        and payload.get("build_id") == "build_2"
        and duration is not None
        and 1.9 <= duration <= 2.1
        and len(plan.get("video_layers") or []) == 1
        and plan.get("audio_input_count") == 1
    ), json.dumps(payload)


def test_render_gap_renders_black_lead_in(call, clips) -> None:
    # Single clip starting at frame 25: the first second is black canvas.
    # B's 2 s at 10 fps spans 50 project frames, so the total is
    # 25 + 50 = 75 frames -> 3.0 s at the project fps.
    call("create_timeline_project", {"name": GAP_PROJECT})
    call(
        "add_timeline_clip",
        {
            "name": GAP_PROJECT,
            "path": FIXTURE_B_POSIX,
            "start_frame": 25,
        },
    )
    payload = call("render_composite", {"name": GAP_PROJECT})
    summary = _probe_output(OUT_GAP)
    video = summary.get("video") or []
    duration = payload.get("output_duration_seconds")
    assert (
        payload["output"] == f"output/{OUT_GAP}"
        and duration is not None
        and 2.9 <= duration <= 3.1
        and payload["plan"]["total_frames"] == 75
        and len(video) == 1
        and video[0].get("width") == 640
        and video[0].get("height") == 480
    ), json.dumps(payload)


def _mean_luma_at(video_path: Path, seconds: float) -> float:
    """Mean luma (YAVG) of the first second of *video_path* at *seconds*.

    Mirrors ``test_effects._edge_energy``: ``signalstats`` + a relative
    ``metadata=print`` file (absolute Windows paths carry a drive colon
    that av_dict_parse_string splits on). A black canvas in limited-range
    ``yuv420p`` measures 16.0 (not 0); ``testsrc`` measures well above 20.
    """
    meta_name = f".tmp_luma_{os.getpid()}_{int(round(seconds * 10))}.txt"
    try:
        runner.run_ffmpeg(
            [
                "-hide_banner", "-loglevel", "error",
                "-ss", f"{seconds}",
                "-t", "1",
                "-i", str(video_path),
                "-vf", "signalstats,metadata=print:file=" + meta_name,
                "-f", "null", "-",
            ],
            timeout=120,
        )
        text = Path(meta_name).read_text(encoding="utf-8")
    finally:
        Path(meta_name).unlink(missing_ok=True)
    values = [
        float(value)
        for value in re.findall(r"lavfi\.signalstats\.YAVG=([0-9.]+)", text)
    ]
    if not values:
        raise AssertionError(f"no YAVG samples captured for {video_path} @ {seconds}s")
    return sum(values[:5]) / len(values[:5])


def test_render_gap_lead_in_black_then_clip_shows(clips) -> None:
    # Regression: a clip placed at a non-zero frame must appear at its
    # timeline position, not at t=0. The setpts/asetpts offset is in
    # timebase units, so a bare ``+<seconds>`` shifted by only a few
    # ticks and every non-first layer rendered black (gap project:
    # fixture B alone, frame 25 -> 1.0 s, total 3.0 s).
    out_path = project.OUTPUT_DIR / OUT_GAP
    assert out_path.is_file(), f"expected gap render {OUT_GAP!r} to exist"
    lead_in = _mean_luma_at(out_path, 0.5)
    clip_window = _mean_luma_at(out_path, 2.0)
    assert lead_in < 20.0, f"lead-in should be black canvas, YAVG={lead_in}"
    assert clip_window > 20.0, f"clip should be visible at 2.0s, YAVG={clip_window}"


def test_render_video_only_produces_silence_audio(call, clips) -> None:
    # No audio inputs at all: the graph still emits a full-length silence
    # track so the render always carries an audio stream.
    call("create_timeline_project", {"name": SILENT_PROJECT})
    call(
        "add_timeline_clip",
        {"name": SILENT_PROJECT, "path": FIXTURE_C_POSIX},
    )
    payload = call("render_composite", {"name": SILENT_PROJECT})
    summary = _probe_output(OUT_SILENT)
    video = summary.get("video") or []
    audio = summary.get("audio") or []
    duration = payload.get("output_duration_seconds")
    assert (
        payload["output"] == f"output/{OUT_SILENT}"
        and payload["plan"]["audio_input_count"] == 0
        and duration is not None
        and 1.9 <= duration <= 2.1
        and len(video) == 1
        and len(audio) == 1
    ), json.dumps(payload)


def test_render_same_file_twice(call, clips) -> None:
    # The same path added twice (sequential placements) gets distinct
    # input indexes and renders as one 4 s composite.
    call("create_timeline_project", {"name": TWICE_PROJECT})
    call(
        "add_timeline_clip",
        {"name": TWICE_PROJECT, "path": FIXTURE_A_POSIX},
    )
    call(
        "add_timeline_clip",
        {"name": TWICE_PROJECT, "path": FIXTURE_A_POSIX, "start_frame": 50},
    )
    payload = call("render_composite", {"name": TWICE_PROJECT})
    duration = payload.get("output_duration_seconds")
    assert (
        payload["output"] == f"output/{OUT_TWICE}"
        and duration is not None
        and 3.9 <= duration <= 4.1
        and payload["plan"]["total_frames"] == 100
        and len(payload["plan"]["video_layers"]) == 2
    ), json.dumps(payload)


def test_render_audio_only_project_rejected(call, call_error, clips) -> None:
    # Audio-only footage can never produce a video canvas: the planner
    # refuses rather than rendering a black frame sequence.
    call("create_timeline_project", {"name": AUDIO_ONLY_PROJECT})
    call(
        "add_timeline_clip",
        {
            "name": AUDIO_ONLY_PROJECT,
            "path": FIXTURE_D_POSIX,
            "track": "track_2",
        },
    )
    text = call_error("render_composite", {"name": AUDIO_ONLY_PROJECT})
    assert "no usable video" in text or "video" in text.lower(), _first(text)


def _peaks(video_path: Path, window: float = 0.1) -> list[int]:
    """Loudest sample (0-32767) in each *window* seconds of the audio."""
    raw_path = video_path.with_suffix(".pcm")
    try:
        runner.run_ffmpeg(
            [
                "-hide_banner", "-loglevel", "error", "-i", str(video_path),
                "-map", "0:a:0", "-ac", "1", "-ar", "48000",
                "-f", "s16le", str(raw_path),
            ],
            timeout=120,
        )
        samples = array.array("h", raw_path.read_bytes())
    finally:
        raw_path.unlink(missing_ok=True)
    step = int(48000 * window)
    return [
        max(map(abs, samples[i:i + step])) for i in range(0, len(samples), step)
    ]


def test_audio_track_video_file_trims_at_its_own_fps(call, clips, media) -> None:
    # The 50 fps file is only audible between 1 s and 2 s. Its frames 50-100
    # are exactly that second; read at the project's 25 fps they would be
    # 2-4 s, which is silent.
    media.generate(
        [
            "-f", "lavfi", "-i", "testsrc=duration=4:size=320x240:rate=50",
            "-f", "lavfi", "-i",
            "aevalsrc='0.5*sin(2*PI*440*t)*between(t,1,2)':d=4:s=48000",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le",
        ],
        dest="footage", name="___rc_beep.mkv", timeout=120,
    )
    call("create_timeline_project", {"name": AUDIO_TRIM_PROJECT})
    call("add_timeline_clip",
         {"name": AUDIO_TRIM_PROJECT, "path": FIXTURE_C_POSIX})
    call(
        "add_timeline_clip",
        {
            "name": AUDIO_TRIM_PROJECT,
            "path": "input/footage/___rc_beep.mkv",
            "track": "track_2",
            "source_in_frame": 50,
            "source_out_frame": 100,
        },
    )
    payload = call("render_composite", {"name": AUDIO_TRIM_PROJECT})
    peaks = _peaks(project.PROJECT_ROOT / payload["output"])
    # A 2 s render: the beep fills the first second, then silence.
    assert min(peaks[1:9]) > 10000, peaks
    assert max(peaks[11:19]) < 500, peaks


@pytest.mark.parametrize(
    ("source_in", "silent"), [(0, range(1, 9)), (15, range(1, 3))]
)
def test_sound_that_starts_late_stays_in_sync(
    call, media, source_in, silent
) -> None:
    # The sound starts 1 s after the picture and lasts until the end.
    media.generate(
        [
            "-f", "lavfi", "-i", "color=c=red:size=320x240:rate=25:duration=3",
            "-itsoffset", "1", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        ],
        dest="footage", name="___rc_late.mp4", timeout=120,
    )
    name = f"___rc_late_{source_in}"
    call("create_timeline_project", {"name": name})
    call(
        "add_timeline_clip",
        {
            "name": name, "path": "input/footage/___rc_late.mp4",
            "source_in_frame": source_in,
        },
    )
    payload = call("render_composite", {"name": name})
    peaks = _peaks(project.PROJECT_ROOT / payload["output"])
    assert max(peaks[i] for i in silent) < 500, peaks
    first = silent.stop + 2
    assert min(peaks[first:first + 15]) > 2000, peaks


def _chroma_at(video_path: Path, seconds: float) -> dict[str, float]:
    """Mean YAVG/UAVG/VAVG of the first second of *video_path* at *seconds*.

    Same ``signalstats`` + relative metadata-file pattern as
    ``_mean_luma_at``. Pure red measures VAVG ~255 / UAVG ~85; pure blue
    measures UAVG ~255 / VAVG ~107, so chroma separates solid colors
    that luma alone cannot.
    """
    meta_name = f".tmp_chroma_{os.getpid()}_{int(round(seconds * 10))}.txt"
    try:
        runner.run_ffmpeg(
            [
                "-hide_banner", "-loglevel", "error",
                "-ss", f"{seconds}",
                "-t", "1",
                "-i", str(video_path),
                "-vf", "signalstats,metadata=print:file=" + meta_name,
                "-f", "null", "-",
            ],
            timeout=120,
        )
        text = Path(meta_name).read_text(encoding="utf-8")
    finally:
        Path(meta_name).unlink(missing_ok=True)
    out: dict[str, float] = {}
    for key in ("YAVG", "UAVG", "VAVG"):
        values = [
            float(value)
            for value in re.findall(
                rf"lavfi\.signalstats\.{key}=([0-9.]+)", text
            )
        ]
        if not values:
            raise AssertionError(
                f"no {key} samples captured for {video_path} @ {seconds}s"
            )
        out[key] = sum(values[:5]) / len(values[:5])
    return out


def test_color_layer_project_setup(call, clips) -> None:
    # Red base on track_1 from frame 0; blue on a second video track from
    # frame 25 (1.0 s) — parallel tracks, overlapping in time.
    call("create_timeline_project", {"name": COLOR_PROJECT})
    overlay = call(
        "add_timeline_track", {"name": COLOR_PROJECT, "kind": "video"}
    )
    assert overlay["track"]["id"] == "track_3", json.dumps(overlay)
    clip1 = call(
        "add_timeline_clip",
        {"name": COLOR_PROJECT, "path": FIXTURE_RED_POSIX},
    )
    clip2 = call(
        "add_timeline_clip",
        {
            "name": COLOR_PROJECT,
            "path": FIXTURE_BLUE_POSIX,
            "track": "track_3",
            "start_frame": 25,
        },
    )
    assert (
        clip1["clip"]["id"] == "clip_1"
        and clip2["clip"]["id"] == "clip_2"
        and clip2["clip"]["track"] == "track_3"
        and clip2["clip"]["start_frame"] == 25
    ), json.dumps([clip1, clip2])


def test_render_color_layers_top_track_wins(call, clips) -> None:
    # End-to-end parallel-track compositing: before frame 25 only the red
    # base shows; during the overlap the top (blue) track covers it; after
    # red ends at 2.0 s only blue remains until frame 75 (3.0 s).
    payload = call("render_composite", {"name": COLOR_PROJECT})
    summary = _probe_output(OUT_COLOR)
    video = summary.get("video") or []
    duration = payload.get("output_duration_seconds")
    assert (
        payload["output"] == f"output/{OUT_COLOR}"
        and duration is not None
        and 2.9 <= duration <= 3.1
        and payload["plan"]["total_frames"] == 75
        and payload["plan"]["audio_input_count"] == 2
        and len(payload["plan"]["video_layers"]) == 2
        and len(video) == 1
        and video[0].get("width") == 320
        and video[0].get("height") == 240
    ), json.dumps(payload)
    out_path = project.OUTPUT_DIR / OUT_COLOR
    base_only = _chroma_at(out_path, 0.5)
    assert base_only["VAVG"] > 200 and base_only["UAVG"] < 150, base_only
    overlap = _chroma_at(out_path, 1.5)
    assert overlap["UAVG"] > 200 and overlap["VAVG"] < 170, overlap
    tail = _chroma_at(out_path, 2.5)
    assert tail["UAVG"] > 200 and tail["VAVG"] < 170, tail
