"""Captions and labels of several lines, drawn in both possible ways.

FFmpeg 8.0 draws an empty box at line breaks, so there every line gets a filter
of its own. The tests also do that on other versions, where the result must look
like the usual way.
"""

from __future__ import annotations

from typing import Any

import pytest

from video_editor import config, project
from video_editor.tools import captions, drawn_text, runner

CLIP = "input/footage/___lb_clip.mp4"
SRT = "input/resources/other/___lb.srt"
W, H = 480, 270
TEXT = "Two lines gyp\nand a longer second One"


@pytest.fixture(scope="module", autouse=True)
def clip(media) -> None:
    media.generate(
        ["-f", "lavfi", "-i", f"color=black:s={W}x{H}:r=25:d=2",
         "-c:v", "libx264", "-crf", "5", "-pix_fmt", "yuv420p"],
        dest="footage", name="___lb_clip.mp4", timeout=60,
    )


def _write_srt(content: str) -> None:
    (project.PROJECT_ROOT / SRT).write_text(content, encoding="utf-8")


@pytest.fixture
def separate(monkeypatch):
    """Choose whether every line gets its own filter."""
    def choose(wanted: bool) -> None:
        monkeypatch.setitem(
            drawn_text._broken, config.get_toolchain().ffmpeg, wanted
        )
    return choose


def _frame(output: str, number: int) -> bytes:
    raw = project.OUTPUT_DIR / "___lb.raw"
    try:
        runner.run_ffmpeg(
            ["-v", "error", "-y", "-i", str(project.PROJECT_ROOT / output),
             "-vf", f"select='eq(n,{number})'", "-frames:v", "1",
             "-pix_fmt", "gray", "-f", "rawvideo", str(raw)],
            timeout=60,
        )
        return raw.read_bytes()
    finally:
        raw.unlink(missing_ok=True)


def _edges(frame: bytes) -> tuple[int, int, int, int]:
    """left, top, right and bottom of what is drawn."""
    lit = [index for index, value in enumerate(frame) if value > 30]
    xs = [index % W for index in lit]
    return min(xs), lit[0] // W, max(xs), lit[-1] // W


def _difference(a: bytes, b: bytes) -> float:
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


@pytest.mark.parametrize("kind", ["caption", "subtitle", "label"])
def test_no_boxes_at_line_breaks(call, kind) -> None:
    """Full stops leave the space above them empty, unless a box is drawn."""
    text = "........\n........"
    if kind == "caption":
        output = call("add_captions", {"input": CLIP, "output_name": "___lb_written.mp4", "captions": [
            {"text": text, "start": 0, "end": 2, "size": 60, "outline_width": 0}
        ]})["output"]
    elif kind == "subtitle":
        _write_srt(f"1\n00:00:00,000 --> 00:00:02,000\n{text}\n")
        output = call("add_captions", {
            "input": CLIP, "output_name": "___lb_read.mp4", "subtitle_file": SRT,
            "subtitle_style": {"size": 60, "outline_width": 0},
        })["output"]
    else:
        # Wrapped after 24 characters.
        output = call("annotate_video", {
            "input": CLIP, "time_seconds": 1, "x": 0.5, "y": 0.2, "marker_size": 0.05,
            "color": "black", "text": "." * 20 + " " + "." * 20,
        })["output"]
    frame = _frame(output, 55 if kind == "label" else 10)
    rows = [max(frame[y * W:(y + 1) * W]) for y in range(H)]
    rows = [light > max(rows) / 2 for light in rows]
    drawn = [y for y in range(1, H) if rows[y] and not rows[y - 1]]
    assert len(drawn) == 2, "two rows of full stops"
    first, second = drawn
    assert sum(rows[first:second]) < (second - first) / 4, "nothing taller"


STYLES: dict[str, dict[str, Any]] = {
    "plain": {},
    "top left": {"align": "top", "halign": "left", "margin_x": 10},
    "right": {"halign": "right", "align": "center"},
    "box": {"box_color": "#4040FF80", "box_padding": 8},
    "soft shadow": {"shadow": True, "shadow_blur": 5, "shadow_color": "white"},
    "moving": {"box_color": "#4040FF", "slide_in": 0.8, "fade_in": 0.8},
}


@pytest.mark.parametrize("style", STYLES)
def test_both_ways_look_the_same(call, separate, monkeypatch, style) -> None:
    _write_srt(
        f"1\n00:00:00,000 --> 00:00:01,000\n{TEXT}\n\n"
        "2\n00:00:01,000 --> 00:00:01,400\nOnly one line\n\n"
        "3\n00:00:01,400 --> 00:00:02,000\nA\nbb\nccc\n"
    )
    frames = {}
    for wanted in (True, False):
        separate(wanted)
        written = call("add_captions", {
            "input": CLIP, "output_name": f"___lb_caption_{wanted}.mp4",
            "captions": [{"text": TEXT, "start": 0, "end": 2, "size": 30,
                          **STYLES[style]}],
        })["output"]
        read = call("add_captions", {
            "input": CLIP, "output_name": f"___lb_subtitle_{wanted}.mp4",
            "subtitle_file": SRT, "subtitle_style": {"size": 30, **STYLES[style]},
        })["output"]
        frames[wanted] = [
            _frame(written, 10), _frame(written, 30),
            *(_frame(read, number) for number in (10, 30, 45)),
        ]
        for output in (written, read):
            (project.PROJECT_ROOT / output).unlink()
    # One line is not affected by the bug.
    assert _difference(frames[True][3], frames[False][3]) < 0.3
    monkeypatch.setattr(drawn_text, "_broken", {})
    if _has_the_bug():
        return
    for apart, together in zip(frames[True], frames[False]):
        assert _edges(apart) == pytest.approx(_edges(together), abs=2)


def _has_the_bug() -> bool:
    font = captions._resolve_font("arial", "font")
    tmp_dir = captions._make_tmp_dir()
    try:
        return drawn_text.breaks_show(font, tmp_dir)
    finally:
        for path in tmp_dir.iterdir():
            path.unlink()
        tmp_dir.rmdir()
