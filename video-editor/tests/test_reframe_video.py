"""Tests for ``reframe_video``.

The test picture gets brighter from left to right, and redder from top to
bottom, so the colour of a pixel tells which part of the source it shows.
"""

from __future__ import annotations

import pytest

from video_editor import project
from video_editor.media import probe as probe_mod
from video_editor.tools import reframe, runner

F = "input/footage/___rf_"
WIDE, TALL, DVD, SOUND = f"{F}wide.mp4", f"{F}tall.mp4", f"{F}dvd.mp4", f"{F}s.wav"
FPS = 30000 / 1001


@pytest.fixture(scope="module", autouse=True)
def clips(media) -> None:
    def make(name, size, extra="", sound=False):
        media.generate(
            ["-f", "lavfi", "-i",
             f"color=black:s={size}:r=30000/1001:d=3,format=gbrp,"
             f"geq=r='255*Y/H':g='255*X/W':b=0{extra},format=yuv420p",
             *(["-f", "lavfi", "-i", "sine=440:d=3"] if sound else []),
             "-c:v", "libx264", "-crf", "5", "-c:a", "aac"],
            dest="footage", name=name, timeout=60,
        )

    make("___rf_wide.mp4", "640x360", sound=True)
    make("___rf_tall.mp4", "180x320")
    make("___rf_dvd.mp4", "360x360", ",setsar=16/9")
    media.generate(["-f", "lavfi", "-i", "sine=440:d=1"], dest="footage",
                   name="___rf_s.wav", timeout=60)


@pytest.fixture(autouse=True)
def same_output_name():
    yield
    for path in project.OUTPUT_DIR.glob("___rf_*_reframed.mp4"):
        path.unlink()


def _picture(path: str, frame: int = 0) -> tuple[list[bytes], int]:
    """Rows of rgb24 pixels of one frame."""
    raw = project.OUTPUT_DIR / "___rf.raw"
    source = project.PROJECT_ROOT / path
    try:
        runner.run_ffmpeg(
            ["-v", "error", "-y", "-i", str(source), "-vf", f"select='eq(n,{frame})'",
             "-frames:v", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", str(raw)],
            timeout=60,
        )
        data = raw.read_bytes()
    finally:
        raw.unlink(missing_ok=True)
    width = probe_mod.probe_media(source)["video"][0]["width"]
    return [data[i:i + width * 3] for i in range(0, len(data), width * 3)], width


def _seen(path: str, across: float, down: float, frame: int = 0) -> tuple[float, float]:
    """Which point of the source shows at a place in the result."""
    rows, width = _picture(path, frame)
    row = rows[min(int(down * len(rows)), len(rows) - 1)]
    x = min(int(across * width), width - 1) * 3
    return row[x + 1] / 255, row[x] / 255


@pytest.mark.parametrize(
    ("arguments", "size", "left", "right"),
    [
        ({}, (240, 426), 0.34, 0.66),
        ({"focus_x": 0.7}, (240, 426), 0.54, 0.86),
        ({"focus_x": 0.0}, (240, 426), 0.0, 0.32),
        ({"focus_x": 1.0, "aspect": "1:1"}, (240, 240), 0.44, 1.0),
        ({"aspect": "4:5"}, (240, 300), 0.275, 0.725),
    ],
)
def test_crop(call, arguments, size, left, right) -> None:
    payload = call("reframe_video", {"input": WIDE, "resolution": 240, **arguments})
    assert (payload["width"], payload["height"]) == size
    summary = probe_mod.probe_media(project.PROJECT_ROOT / payload["output"])
    video = summary["video"][0]
    assert (video["width"], video["height"]) == size
    assert summary["audio"]
    assert summary["format"]["duration_seconds"] == pytest.approx(3, abs=0.06)
    assert _seen(payload["output"], 0, 0.5)[0] == pytest.approx(left, abs=0.03)
    assert _seen(payload["output"], 1, 0.5)[0] == pytest.approx(right, abs=0.03)
    # The full height is kept.
    assert _seen(payload["output"], 0.5, 0)[1] == pytest.approx(0, abs=0.04)
    assert _seen(payload["output"], 0.5, 1)[1] == pytest.approx(1, abs=0.04)


def test_tall_to_wide(call) -> None:
    payload = call("reframe_video", {"input": TALL, "aspect": "16:9",
                                     "resolution": 240, "focus_y": 0.25})
    assert (payload["width"], payload["height"]) == (426, 240)
    top, bottom = (_seen(payload["output"], 0.5, down)[1] for down in (0, 1))
    assert (top + bottom) / 2 == pytest.approx(0.25, abs=0.03)
    assert bottom - top == pytest.approx(0.317, abs=0.04)


def test_focus_points(call) -> None:
    # 1.001 s is frame 30 exactly; given times are often rounded up a little.
    payload = call("reframe_video", {
        "input": WIDE, "resolution": 240, "focus_x": 0.3,
        "focus_points": [{"time": 1.002, "x": 0.7}, {"time": 2, "x": 0.4, "move": 0.5}],
    })
    seen = {
        frame: _seen(payload["output"], 0.5, 0.5, frame)[0]
        for frame in (0, 29, 30, 59, 67, 76, 88)
    }
    assert seen == pytest.approx(
        {0: 0.3, 29: 0.3, 30: 0.7, 59: 0.7, 67: 0.56, 76: 0.4, 88: 0.4}, abs=0.03
    )


def test_many_points(call) -> None:
    points = [{"time": i * 0.015, "x": 0.3 + 0.4 * (i % 2)} for i in range(199)]
    payload = call("reframe_video", {"input": WIDE, "resolution": 240,
                                     "focus_points": points})
    # Frame 60 falls on point 134, and frame 63 on point 141.
    assert _seen(payload["output"], 0.5, 0.5, 60)[0] == pytest.approx(0.3, abs=0.03)
    assert _seen(payload["output"], 0.5, 0.5, 63)[0] == pytest.approx(0.7, abs=0.03)


def test_blur_shows_the_whole_picture(call) -> None:
    payload = call("reframe_video", {"input": WIDE, "mode": "blur", "resolution": 240})
    output = payload["output"]
    # 240 x 135 in the middle of 240 x 426.
    assert _seen(output, 0, 0.5)[0] == pytest.approx(0, abs=0.04)
    assert _seen(output, 1, 0.5)[0] == pytest.approx(1, abs=0.04)
    assert _seen(output, 0.5, 0.36)[1] == pytest.approx(0, abs=0.1)
    assert _seen(output, 0.5, 0.64)[1] == pytest.approx(1, abs=0.1)
    # Above and below is a darker copy that fills the width.
    across, down = _seen(output, 0.5, 0.95)
    assert 0.2 < across < 0.45 and 0.55 < down < 0.8


def test_pixels_that_are_not_square(call) -> None:
    # Stored as 360x360, shown as 640x360.
    payload = call("reframe_video", {"input": DVD, "resolution": 240})
    assert _seen(payload["output"], 0, 0.5)[0] == pytest.approx(0.34, abs=0.03)
    assert _seen(payload["output"], 1, 0.5)[0] == pytest.approx(0.66, abs=0.03)


def test_colours_survive_the_step_to_hd() -> None:
    small, large = {"width": 640, "height": 360}, {"width": 1920, "height": 1080}
    assert "in_color_matrix=bt601:out_color_matrix=bt709" in reframe._matrix(
        small, 1080, 1920
    )
    assert reframe._matrix(large, 1080, 1920) == ""
    assert reframe._matrix({**small, "color_space": "smpte170m"}, 1080, 1920) == ""


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"aspect": "9x16"}, "aspect must be width:height"),
        ({"aspect": "1:9"}, "from 1:4 to 4:1"),
        ({"aspect": "0:16"}, "aspect must be width:height"),
        ({"mode": "zoom"}, "mode must be one of crop, blur"),
        ({"mode": "blur", "focus_x": 0.3}, "takes no focus_x"),
        ({"focus_x": 1.2}, "focus_x must be between"),
        ({"resolution": 100}, "resolution must be between"),
        ({"focus_points": [{"x": 0.3}]}, "an object with a 'time'"),
        ({"focus_points": [{"time": 1, "zoom": 2}]}, "unknown field(s): zoom"),
        ({"focus_points": [{"time": 1, "x": "left"}]}, "x must be a number"),
        ({"focus_points": [{"time": 9, "x": 0.3}]}, "beyond the end"),
        ({"focus_points": [{"time": 1, "x": 0.3, "move": 1}, {"time": 1.5}]},
         "must come after the point before it has been reached (2s)"),
        ({"input": SOUND}, "has no picture"),
    ],
)
def test_rejected(call_error, arguments, message) -> None:
    assert message in call_error("reframe_video", {"input": WIDE, **arguments})
