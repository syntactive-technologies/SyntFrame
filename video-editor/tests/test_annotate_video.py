"""Tests for ``annotate_video``: freeze, mute colours, draw, label, resume.

Run: pytest tests/test_annotate_video.py
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from video_editor import config, project
from video_editor.media import probe as probe_mod

W, H, FPS = 320, 240, 25
START, FREEZE = 10, 50  # frames: freeze at 0.4 s for 2 s
CLIP = "input/footage/___annot_clip.mp4"  # 1 s of flat green, with a tone
GREEN = (40, 160, 60)
RED = (255, 0, 0)


@pytest.fixture(scope="session")
def clip(media) -> None:
    media.generate(
        ["-f", "lavfi", "-i", f"color=0x28A03C:s={W}x{H}:r={FPS}:d=1",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1",
         "-c:v", "libx264", "-crf", "4", "-pix_fmt", "yuv420p", "-c:a", "aac"],
        dest="footage", name=Path(CLIP).name,
    )


def _args(**overrides: Any) -> dict[str, Any]:
    return {
        "input": CLIP, "time_seconds": START / FPS, "x": 0.5, "y": 0.5,
        "freeze_duration": FREEZE / FPS, "color": "#FF0000", **overrides,
    }


def _frames(relative: str) -> list[bytes]:
    raw = subprocess.run(
        [config.get_toolchain().ffmpeg, "-v", "error",
         "-i", str(project.PROJECT_ROOT / relative),
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True, timeout=60,
    ).stdout
    size = W * H * 3
    return [raw[i:i + size] for i in range(0, len(raw), size)]


def _pixel(frame: bytes, x: float, y: float) -> tuple[int, ...]:
    at = (round(y) * W + round(x)) * 3
    return tuple(frame[at:at + 3])


def _near(color: tuple[int, ...], wanted: tuple[int, ...], by: int = 45) -> bool:
    return all(abs(a - b) <= by for a, b in zip(color, wanted))


def _count(frame: bytes, wanted: tuple[int, ...]) -> int:
    return sum(
        _near(tuple(frame[i:i + 3]), wanted) for i in range(0, len(frame), 3)
    )


def _reddish(color: tuple[int, ...]) -> bool:
    """On the marker; its thin edge is blended at this small frame size."""
    return color[0] > max(color[1:]) + 80


def _grey(color: tuple[int, ...]) -> bool:
    return max(color) - min(color) <= 6


def test_circle_is_drawn_around_the_point_then_playback_resumes(call, clip):
    payload = call("annotate_video", _args(
        marker_size=0.5, saturation=0, output_name="___annot_circle.mp4",
    ))
    output = _frames(payload["output"])
    assert len(output) == FPS + FREEZE
    assert payload["freeze_start"] == pytest.approx(START / FPS)

    middle = output[START + FREEZE // 2]
    radius = 0.5 * H / 2
    for dx, dy in ((radius, 0), (-radius, 0), (0, radius), (0, -radius)):
        assert _reddish(_pixel(middle, W / 2 + dx, H / 2 + dy))
    # The marked point itself stays visible, without its colour.
    assert _grey(_pixel(middle, W / 2, H / 2))
    # Drawing is gradual, clockwise from the top.
    early = output[START + 6]
    assert 0 < _count(early, RED) < _count(middle, RED)
    assert not _reddish(_pixel(early, W / 2 - radius, H / 2))
    # Nothing is left of it once playback resumes.
    for frame in (output[START - 1], output[START + FREEZE]):
        assert _count(frame, RED) == 0
        assert _near(_pixel(frame, W / 2, H / 2), GREEN, 8)


@pytest.mark.parametrize("x, y", [(0.1, 0.1), (0.9, 0.1), (0.1, 0.9), (0.9, 0.9)])
def test_arrow_points_at_the_target_from_inside_the_frame(call, clip, x, y):
    payload = call("annotate_video", _args(
        x=x, y=y, marker="arrow", marker_size=0.4,
        output_name=f"___annot_arrow_{x}_{y}.mp4",
    ))
    middle = _frames(payload["output"])[START + FREEZE // 2]
    # A point on the arrow: 0.1 of the short side back from the target.
    right, down = (1 if x < 0.5 else -1), (1 if y < 0.5 else -1)
    on_arrow = _pixel(
        middle, x * W + right * 0.8 * 0.1 * H, y * H + down * 0.6 * 0.1 * H
    )
    assert _reddish(on_arrow)
    # The target is not covered.
    assert not _reddish(_pixel(middle, x * W, y * H))


@pytest.mark.parametrize("marker", ["circle", "arrow"])
@pytest.mark.parametrize("x, y", [(0.0, 0.0), (1.0, 1.0), (0.5, 0.5)])
def test_label_is_shown_after_drawing_and_stays_in_frame(call, clip, marker, x, y):
    payload = call("annotate_video", _args(
        x=x, y=y, marker=marker,
        text="It's 100%: a \"long\" label, wrapped; [twice] \\ over",
        output_name=f"___annot_label_{marker}_{x}.mp4",
    ))
    output = _frames(payload["output"])
    white = (255, 255, 255)
    middle = output[START + FREEZE // 2]
    assert _count(middle, white) > 100
    assert _count(output[START + 5], white) == 0
    assert _count(output[START + FREEZE], white) == 0
    edge = [
        _pixel(middle, column, row)
        for column in (0, W - 1) for row in range(H)
    ]
    assert not any(_near(color, white) for color in edge)


def test_audio_keeps_pace_with_the_picture(call, clip):
    payload = call("annotate_video", _args(color="#F00"))
    assert payload["output"] == "output/___annot_clip_annotated.mp4"
    summary = probe_mod.probe_media(project.PROJECT_ROOT / payload["output"])
    assert summary["audio"]
    assert summary["format"]["duration_seconds"] == pytest.approx(3.0, abs=0.05)


@pytest.mark.parametrize("overrides, message", [
    ({"marker": "star"}, "marker must be one of circle, arrow"),
    ({"marker_size": 0.9}, "marker_size must be between"),
    ({"x": 2}, "x must be between 0 and 1"),
    ({"saturation": -1}, "saturation must be between 0 and 1"),
    ({"color": "#FF000080"}, "color must be opaque"),
    ({"color": "#F008"}, "color must be opaque"),
    ({"color": "not a color"}, "color must be a color"),
    ({"text": "x" * 101}, "at most 100 characters"),
    ({"font": "fonts/missing.ttf"}, "font file not found"),
    ({"time_seconds": 9}, "before the end of the video"),
    ({"freeze_duration": 0.05}, "too short"),
])
def test_rejects_invalid_arguments(call_error, clip, overrides, message):
    assert message in call_error("annotate_video", _args(**overrides))
