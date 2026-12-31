"""Tests for transitions between timeline clips.

Solid colours show exactly which clip is visible in every frame, and a tone
per clip shows which sound plays.
"""

from __future__ import annotations

import array
import json
import math

import pytest

from video_editor import project, timeline
from video_editor.tools import runner

RED, BLUE, GREEN, WHITE = (
    f"input/footage/___tt_{name}.mp4" for name in ("red", "blue", "green", "white")
)
LOW, HIGH = "input/footage/___tt_low.wav", "input/footage/___tt_high.wav"
RGB = {"red": (255, 0, 0), "blue": (0, 0, 255), "green": (0, 128, 0)}
W, H, RATE = 160, 120, 48000


@pytest.fixture(scope="module", autouse=True)
def clips(media) -> None:
    def video(name, frequency, rate="25", seconds=2):
        media.generate(
            [
                "-f", "lavfi", "-i", f"color=c={name}:s={W}x{H}:r={rate}:d={seconds}",
                "-f", "lavfi", "-i", f"sine=frequency={frequency}:duration={seconds}",
                "-c:v", "libx264", "-crf", "5", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest",
            ],
            dest="footage", name=f"___tt_{name}.mp4", timeout=60,
        )

    video("red", 440)
    video("blue", 1760)
    video("green", 880, rate="30000/1001")
    video("white", 220, seconds=6)
    for name, frequency in (("low", 440), ("high", 1760)):
        media.generate(
            ["-f", "lavfi", "-i", f"sine=frequency={frequency}:duration=2"],
            dest="footage", name=f"___tt_{name}.wav", timeout=60,
        )


@pytest.fixture
def make(call, request):
    """Create a project with clips placed back to back on the first track."""
    name = "___tt_" + "".join(c if c.isalnum() else "_" for c in request.node.name)

    def _make(*paths, **first):
        call("create_timeline_project", {"name": name})
        for index, path in enumerate(paths):
            extra = first if index == 0 else {}
            call("add_timeline_clip", {"name": name, "path": path, **extra})
        return name

    return _make


def _starts(name: str) -> dict[str, int]:
    return {c["id"]: c["start_frame"] for c in timeline.load_project(name)["clips"]}


def _decode(output: str, *arguments: str) -> bytes:
    raw = project.OUTPUT_DIR / "___tt.raw"
    try:
        runner.run_ffmpeg(
            ["-v", "error", "-y", "-i", str(project.PROJECT_ROOT / output),
             *arguments, str(raw)],
            timeout=60,
        )
        return raw.read_bytes()
    finally:
        raw.unlink(missing_ok=True)


def _frames(output: str) -> list[bytes]:
    data = _decode(output, "-f", "rawvideo", "-pix_fmt", "rgb24")
    size = W * H * 3
    return [data[i:i + size] for i in range(0, len(data), size)]


def _pixel(frame: bytes, x: int = W // 2, y: int = H // 2) -> tuple[int, ...]:
    at = (y * W + x) * 3
    return tuple(frame[at:at + 3])


def _level(output: str, frequency: int, start: float, seconds: float = 0.08) -> float:
    """Amplitude of one tone."""
    samples = array.array(
        "f", _decode(output, "-vn", "-ac", "1", "-ar", str(RATE), "-f", "f32le")
    )
    part = samples[int(start * RATE):int((start + seconds) * RATE)]
    turn = 2 * math.pi * frequency / RATE
    real = sum(v * math.cos(turn * i) for i, v in enumerate(part))
    imaginary = sum(v * math.sin(turn * i) for i, v in enumerate(part))
    return 2 * math.hypot(real, imaginary) / len(part)


def _render(call, name: str, **extra) -> dict:
    return call("render_composite", {"name": name, **extra})


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------


def test_fade_mixes_picture_and_sound(call, make) -> None:
    name = make(RED, BLUE)
    payload = call(
        "set_timeline_transition",
        {"name": name, "clip_id": "clip_2", "duration_frames": 20},
    )
    assert payload["clip"]["start_frame"] == 30, json.dumps(payload)
    assert payload["moved_clips"] == [{"id": "clip_2", "start_frame": 30}]

    result = _render(call, name)
    frames = _frames(result["output"])
    assert len(frames) == 80
    for index, frame in enumerate(frames):
        share = min(max((index - 30) / 20, 0), 1)
        wanted = (255 * (1 - share), 0, 255 * share)
        assert _pixel(frame) == pytest.approx(wanted, abs=14), index

    output = result["output"]
    full = _level(output, 440, 0.5)
    assert _level(output, 1760, 0.5) < full * 0.02
    # Halfway, both play at 0.71 of their level.
    assert _level(output, 440, 1.56) == pytest.approx(full * 0.71, rel=0.15)
    assert _level(output, 1760, 1.56) == pytest.approx(full * 0.71, rel=0.15)
    assert _level(output, 440, 2.3) < full * 0.02
    assert _level(output, 1760, 2.3) == pytest.approx(full, rel=0.1)


@pytest.mark.parametrize(
    ("direction", "first_side"),
    [("left_to_right", "left"), ("right_to_left", "right")],
)
def test_wipe_direction(call, make, direction, first_side) -> None:
    name = make(RED, BLUE)
    call(
        "set_timeline_transition",
        {
            "name": name, "clip_id": "clip_2", "transition": "wipe",
            "direction": direction, "duration_frames": 20,
        },
    )
    frame = _frames(_render(call, name)["output"])[40]
    left, right = _pixel(frame, 20), _pixel(frame, W - 20)
    new, old = (left, right) if first_side == "left" else (right, left)
    assert new == pytest.approx(RGB["blue"], abs=14)
    assert old == pytest.approx(RGB["red"], abs=14)


def test_chain_on_upper_track_with_other_frame_rate(call, make) -> None:
    """Three joined clips, placed later, over a clip on a lower track."""
    name = make(WHITE)
    track = call("add_timeline_track", {"name": name, "kind": "video"})["track"]["id"]
    for path, start in ((GREEN, 10), (BLUE, None), (RED, None)):
        call(
            "add_timeline_clip",
            {"name": name, "path": path, "track": track, "start_frame": start},
        )
    for clip_id in ("clip_3", "clip_4"):
        call(
            "set_timeline_transition",
            {"name": name, "clip_id": clip_id, "duration_frames": 10},
        )
    starts = _starts(name)
    length = starts["clip_3"] + 10 - 10  # green, rounded up to whole frames
    assert length in (50, 51)
    assert starts["clip_4"] == starts["clip_3"] + 40

    result = _render(call, name)
    frames = _frames(result["output"])
    assert len(frames) == 150
    end = starts["clip_4"] + 50
    for index, colour in (
        (9, (255, 255, 255)), (10, RGB["green"]),
        (starts["clip_3"] - 1, RGB["green"]), (starts["clip_3"] + 10, RGB["blue"]),
        (starts["clip_4"] - 1, RGB["blue"]), (starts["clip_4"] + 10, RGB["red"]),
        (end - 1, RGB["red"]), (end, (255, 255, 255)),
    ):
        assert _pixel(frames[index]) == pytest.approx(colour, abs=14), index
    # The last frames of the outgoing clip must not flash black.
    late = _pixel(frames[starts["clip_3"] + 9])
    assert late == pytest.approx((0, 13, 230), abs=16)


@pytest.mark.parametrize("fps", [29.97, 23.976, 60])
def test_project_frame_rates(call, make, fps) -> None:
    name = make()
    data = timeline.load_project(name)
    data["fps"] = fps
    timeline.save_project(data)
    for path in (GREEN, BLUE, GREEN):
        call("add_timeline_clip", {"name": name, "path": path})
    for clip_id in ("clip_2", "clip_3"):
        call(
            "set_timeline_transition",
            {"name": name, "clip_id": clip_id, "duration_frames": 12},
        )
    result = _render(call, name)
    frames = _frames(result["output"])
    assert abs(len(frames) - result["plan"]["total_frames"]) <= 1
    start = _starts(name)["clip_2"]
    assert _pixel(frames[start - 1]) == pytest.approx(RGB["green"], abs=14)
    assert _pixel(frames[start + 6]) == pytest.approx((0, 64, 128), abs=26)
    assert _pixel(frames[start + 13]) == pytest.approx(RGB["blue"], abs=14)


def test_audio_track_crossfade(call, call_error, make) -> None:
    name = make(WHITE, volume=0)
    for path in (LOW, HIGH):
        call("add_timeline_clip", {"name": name, "path": path, "track": "track_2"})
    text = call_error(
        "set_timeline_transition",
        {"name": name, "clip_id": "clip_3", "transition": "wipe"},
    )
    assert "only use 'fade'" in text
    call(
        "set_timeline_transition",
        {"name": name, "clip_id": "clip_3", "duration_frames": 20},
    )
    output = _render(call, name)["output"]
    full = _level(output, 440, 0.5)
    assert _level(output, 440, 1.56) == pytest.approx(full * 0.71, rel=0.15)
    assert _level(output, 1760, 1.56) == pytest.approx(full * 0.71, rel=0.15)
    assert _level(output, 440, 2.3) < full * 0.02


def test_subset_without_the_previous_clip(call, make) -> None:
    name = make(RED, BLUE)
    call("set_timeline_transition", {"name": name, "clip_id": "clip_2"})
    result = _render(call, name, clip_ids=["clip_2"])
    frames = _frames(result["output"])
    assert _pixel(frames[24]) == pytest.approx((0, 0, 0), abs=8)
    assert _pixel(frames[25]) == pytest.approx(RGB["blue"], abs=14)


def test_build_timeline_warns(call, make) -> None:
    name = make(RED, BLUE)
    call("set_timeline_transition", {"name": name, "clip_id": "clip_2"})
    payload = call(
        "build_timeline", {"name": name, "clip_ids": ["clip_1", "clip_2"]}
    )
    assert any("render_composite" in w for w in payload["validation_warnings"])


# ---------------------------------------------------------------------------
# editing the project
# ---------------------------------------------------------------------------


def test_change_and_remove_move_later_clips(call, make) -> None:
    name = make(RED, BLUE, RED)
    original = _starts(name)
    call("set_timeline_transition", {"name": name, "clip_id": "clip_2"})
    assert _starts(name) == {"clip_1": 0, "clip_2": 25, "clip_3": 75}
    call(
        "set_timeline_transition",
        {
            "name": name, "clip_id": "clip_2", "transition": "slide",
            "direction": "top_to_bottom", "duration_frames": 10,
        },
    )
    assert _starts(name) == {"clip_1": 0, "clip_2": 40, "clip_3": 90}
    payload = call(
        "set_timeline_transition",
        {"name": name, "clip_id": "clip_2", "transition": "none"},
    )
    assert "transition" not in payload["clip"]
    assert _starts(name) == original


def test_edits_may_not_break_a_transition(call, call_error, make) -> None:
    name = make(RED, BLUE)
    call("set_timeline_transition", {"name": name, "clip_id": "clip_2"})
    before = timeline.load_project(name)
    for change in (
        {"clip_id": "clip_2", "start_frame": 60},
        {"clip_id": "clip_1", "source_out_frame": 40},
    ):
        text = call_error("update_timeline_clip", {"name": name, **change})
        assert "remove the transition first" in text
    assert timeline.load_project(name) == before
    # Changes that leave it intact still work.
    call("update_timeline_clip", {"name": name, "clip_id": "clip_1", "volume": 0.5})
    assert timeline.validate_document(timeline.load_project(name)) == ([], [])


def test_removing_the_previous_clip_drops_the_transition(call, make) -> None:
    name = make(RED, BLUE)
    call("set_timeline_transition", {"name": name, "clip_id": "clip_2"})
    call("remove_timeline_clip", {"name": name, "clip_id": "clip_1"})
    data = timeline.load_project(name)
    assert "transition" not in data["clips"][0]
    assert timeline.validate_document(data) == ([], [])


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"clip_id": "clip_1"}, "no clip before it"),
        ({"clip_id": "clip_9"}, "is not in timeline project"),
        ({"clip_id": "clip_2", "transition": "explode"}, "must be one of"),
        (
            {"clip_id": "clip_2", "transition": "wipe", "direction": "up"},
            "direction must be one of",
        ),
        ({"clip_id": "clip_2", "duration_frames": 1}, "integer >= 2"),
        ({"clip_id": "clip_2", "duration_frames": 51}, "does not fit"),
        ({"clip_id": "clip_3"}, "clips that touch"),
    ],
)
def test_rejected(call, call_error, make, arguments, message) -> None:
    name = make(RED, BLUE)
    call("add_timeline_clip", {"name": name, "path": RED, "start_frame": 110})
    before = timeline.load_project(name)
    text = call_error("set_timeline_transition", {"name": name, **arguments})
    assert message in text
    assert timeline.load_project(name) == before


def test_two_transitions_must_fit_in_the_middle_clip(call, call_error, make) -> None:
    name = make(RED, BLUE, RED)
    call(
        "set_timeline_transition",
        {"name": name, "clip_id": "clip_2", "duration_frames": 30},
    )
    text = call_error(
        "set_timeline_transition",
        {"name": name, "clip_id": "clip_3", "duration_frames": 30},
    )
    assert "20 frames available" in text


def test_other_overlaps_are_still_rejected(call, call_error, make) -> None:
    name = make(RED, BLUE)
    call("set_timeline_transition", {"name": name, "clip_id": "clip_2"})
    text = call_error(
        "add_timeline_clip", {"name": name, "path": RED, "start_frame": 60}
    )
    assert "would overlap" in text
    data = timeline.load_project(name)
    data["clips"][1]["start_frame"] += 5
    errors, _ = timeline.validate_document(data)
    assert any("overlap" in error for error in errors)
