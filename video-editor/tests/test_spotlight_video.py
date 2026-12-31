"""Tests for ``spotlight_video``: freeze, dim, zoom to a detail, resume.

The main fixture encodes the frame number as brightness, so tests can tell
exactly which source frame each output frame shows. A second, static fixture
has a bright marker away from the centre to check where the zoom goes.

Run: pytest tests/test_spotlight_video.py
"""
from __future__ import annotations

import array
import subprocess
from pathlib import Path
from typing import Any

import pytest

from video_editor import asset_registry, config, project
from video_editor.media import probe as probe_mod
from video_editor.tools import spotlight_video as spotlight

W, H, FPS = 320, 240, 25
COUNTER = "input/footage/___spot_counter.mp4"  # 2 s, luma = 40 + 3 * frame
MARKER = "input/footage/___spot_marker.mp4"  # 1 s, marker at (0.75, 0.25)
SILENT = "input/footage/___spot_silent.mp4"
AUDIO_ONLY = "input/footage/___spot_audio.m4a"


@pytest.fixture(scope="session")
def clips(media) -> None:
    encode = ["-c:v", "libx264", "-crf", "4", "-pix_fmt", "yuv420p"]
    gray = f"color=gray:s={W}x{H}:r={FPS}"
    counter = f"{gray}:d=2,format=yuv420p,geq=lum='40+3*N':cb=128:cr=128"
    tone = "sine=frequency=440:sample_rate=48000:duration=2"
    media.generate(
        ["-f", "lavfi", "-i", counter, "-f", "lavfi", "-i", tone,
         *encode, "-c:a", "aac"],
        dest="footage", name=Path(COUNTER).name,
    )
    media.generate(
        ["-f", "lavfi", "-i",
         f"{gray}:d=1,drawbox=x=230:y=50:w=20:h=20:color=white:t=fill", *encode],
        dest="footage", name=Path(MARKER).name,
    )
    media.generate(
        ["-f", "lavfi", "-i", counter, *encode],
        dest="footage", name=Path(SILENT).name,
    )
    media.generate(
        ["-f", "lavfi", "-i", tone, "-c:a", "aac"],
        dest="footage", name=Path(AUDIO_ONLY).name,
    )


def _decode(path: Path, *args: str) -> bytes:
    return subprocess.run(
        [config.get_toolchain().ffmpeg, "-v", "error", "-i", str(path), *args, "-"],
        capture_output=True, check=True, timeout=60,
    ).stdout


def _frames(relative: str) -> list[bytes]:
    raw = _decode(
        project.PROJECT_ROOT / relative, "-f", "rawvideo", "-pix_fmt", "gray"
    )
    return [raw[i:i + W * H] for i in range(0, len(raw), W * H)]


def _pixel(frame: bytes, x: float, y: float) -> int:
    return frame[int(y * H) * W + int(x * W)]


def _samples(relative: str) -> array.array:
    samples = array.array("h")
    samples.frombytes(_decode(
        project.PROJECT_ROOT / relative,
        "-f", "s16le", "-ac", "1", "-ar", "48000",
    ))
    return samples


def _args(**overrides: Any) -> dict[str, Any]:
    return {
        "input": COUNTER, "time_seconds": 1.0, "x": 0.5, "y": 0.5,
        "freeze_duration": 1.0, **overrides,
    }


# ---------------------------------------------------------------------------
# the complete effect
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("time_seconds, start_frame", [(0, 0), (1.0, 25), (1.99, 49)])
def test_plays_freezes_and_resumes_on_the_same_frame(
    call, clips, time_seconds, start_frame
):
    payload = call("spotlight_video", _args(
        time_seconds=time_seconds, output_name=f"___spot_seq_{start_frame}.mp4",
    ))
    source, output = _frames(COUNTER), _frames(payload["output"])
    expected = [
        *range(start_frame), *[start_frame] * FPS, *range(start_frame, len(source)),
    ]
    assert len(output) == len(expected)
    for frame, index in zip(output, expected):
        # The centre is highlighted, so it is never darkened either.
        assert _pixel(frame, 0.5, 0.5) == pytest.approx(
            _pixel(source[index], 0.5, 0.5), abs=1
        )
    assert payload["freeze_start"] == pytest.approx(start_frame / FPS)
    assert payload["freeze_end"] == pytest.approx(start_frame / FPS + 1)


@pytest.mark.parametrize("shape", ["circle", "rectangle"])
def test_dims_only_outside_the_highlight(call, clips, shape):
    # zoom 1 keeps output coordinates equal to source coordinates.
    payload = call("spotlight_video", _args(
        shape=shape, highlight_width=0.5, zoom=1, dim_strength=0.5,
        output_name=f"___spot_dim_{shape}.mp4",
    ))
    live = _pixel(_frames(COUNTER)[25], 0.5, 0.5)
    output = _frames(payload["output"])
    middle = output[25 + FPS // 2]
    # Frames are decoded to full-range gray, where black is 0.
    dimmed = pytest.approx(live * 0.5, abs=3)
    assert _pixel(middle, 0.5, 0.5) == pytest.approx(live, abs=2)
    assert _pixel(middle, 0.05, 0.05) == dimmed
    # Near the bounding-box corner: inside a rectangle, outside a circle.
    corner = _pixel(middle, 0.29, 0.29)
    assert corner == (pytest.approx(live, abs=2) if shape == "rectangle" else dimmed)
    # The effect enters from, and returns to, the untouched picture.
    assert _pixel(output[25], 0.05, 0.05) == pytest.approx(live, abs=2)
    assert payload["highlight"]["shape"] == shape


def test_zooms_to_the_target_and_back(call, clips):
    payload = call("spotlight_video", _args(
        input=MARKER, time_seconds=0.4, x=0.75, y=0.25,
        output_name="___spot_zoom.mp4",
    ))
    output = _frames(payload["output"])
    first, middle, resumed = output[10], output[10 + FPS // 2], output[10 + FPS]

    def marker_width(frame: bytes) -> int:
        return sum(value > 200 for value in frame) ** 0.5

    assert _pixel(first, 0.75, 0.25) > 200
    # x=0.75, y=0.25 can be centred exactly at zoom 2; the marker doubles.
    assert _pixel(middle, 0.5, 0.5) > 200
    assert marker_width(middle) == pytest.approx(2 * marker_width(first), abs=3)
    assert _pixel(resumed, 0.75, 0.25) > 200
    assert _pixel(resumed, 0.5, 0.5) < 200
    # In and out are smooth: the size never jumps between frames.
    sizes = [marker_width(frame) for frame in output[10:10 + FPS + 1]]
    assert max(abs(b - a) for a, b in zip(sizes, sizes[1:])) < 5


@pytest.mark.parametrize("time_seconds", [0, 1.0])
def test_audio_is_silent_during_the_freeze_then_resumes(call, clips, time_seconds):
    payload = call("spotlight_video", _args(
        time_seconds=time_seconds, output_name=f"___spot_audio_{time_seconds:g}.mp4",
    ))
    source, output = _samples(COUNTER), _samples(payload["output"])
    start, freeze = round(time_seconds * 48000), 48000
    # Keep clear of the cuts: AAC smears a block across them.
    silence = output[start + 3000:start + freeze - 3000]
    assert max(map(abs, silence)) < 50
    before = source[start + 5000:start + 15000]
    after = output[start + freeze + 5000:start + freeze + 15000]
    peak = max(map(abs, before))
    # Same source samples at the shifted position: any drift would show up
    # as a phase difference in the tone.
    assert max(abs(a - b) for a, b in zip(before, after)) < peak * 0.1


def test_input_without_audio(call, clips):
    payload = call("spotlight_video", _args(input=SILENT))
    assert payload["output"] == "output/___spot_silent_spotlight.mp4"
    summary = probe_mod.probe_media(project.PROJECT_ROOT / payload["output"])
    assert summary["audio"] == []
    assert summary["format"]["duration_seconds"] == pytest.approx(3.0, abs=0.05)


def test_lineage_and_no_overwrite(call, call_error, clips):
    args = _args(output_name="___spot_once.mp4")
    payload = call("spotlight_video", args)
    registry = asset_registry.REGISTRY_FILE.read_text(encoding="utf-8")
    assert payload["output"] in registry and "spotlight_video" in registry
    assert "exist" in call_error("spotlight_video", args)


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("overrides, message", [
    ({"time_seconds": -1}, "time_seconds must be >= 0"),
    ({"time_seconds": 5}, "before the end of the video"),
    ({"x": 1.2}, "x must be between 0 and 1"),
    ({"y": -0.1}, "y must be between 0 and 1"),
    ({"shape": "star"}, "shape must be one of circle, rectangle"),
    ({"highlight_width": 0}, "highlight_width must be > 0"),
    ({"highlight_height": 0.2}, "'rectangle' only"),
    ({"shape": "rectangle", "highlight_height": 1.5}, "highlight_height must be"),
    ({"highlight_width": 0.6, "zoom": 2}, "does not fit in the frame"),
    ({"zoom": 0.5}, "zoom must be between 1 and 5"),
    ({"zoom": 6}, "zoom must be between 1 and 5"),
    ({"dim_strength": 1.1}, "dim_strength must be between 0 and 1"),
    ({"freeze_duration": 0}, "freeze_duration must be > 0"),
    ({"freeze_duration": 0.05}, "too short"),
    ({"zoom_in_duration": 0.7, "zoom_out_duration": 0.7}, "must fit in"),
    ({"input": AUDIO_ONLY}, "no video stream"),
])
def test_rejects_invalid_arguments(call_error, clips, overrides, message):
    assert message in call_error("spotlight_video", _args(**overrides))


@pytest.mark.parametrize("given, expected", [
    ((None, None), (1.6, 1.6)),
    ((3.0, None), (3.0, 1.0)),
    ((None, 1.0), (1.6, 1.0)),
    ((2.0, 2.0), (2.0, 2.0)),
])
def test_zoom_duration_defaults(given, expected):
    assert spotlight._zoom_durations(4.0, *given) == pytest.approx(expected)
