"""Captions that highlight the word being said (``highlight_color``)."""

from __future__ import annotations

from typing import Any

import pytest

from video_editor import project
from video_editor.tools import captions, runner, subtitles
from video_editor.tools.subtitles import Cue, parse_srt, spoken, without_overlaps

CLIP = "input/footage/___wc_clip.mp4"
SRT = "input/resources/other/___wc.srt"
W, H = 640, 360
TIMED = (
    "1\n00:00:00,200 --> 00:00:02,000\n"
    "<00:00:00,400>Jump <00:00:00,800>over\n<00:00:01,200>the <00:00:01,600>fence,\n\n"
    "2\n00:00:02,000 --> 00:00:03,000\n<00:00:02,000>It's <00:00:02,500>100%\n"
)
# Frame -> which word is red; None for none. Word 2 starts the second line.
SAID = {7: None, 15: 0, 25: 1, 35: 2, 45: 3, 55: 0, 70: 1}


@pytest.fixture(scope="module", autouse=True)
def clip(media) -> None:
    media.generate(
        ["-f", "lavfi", "-i", f"color=black:s={W}x{H}:r=25:d=3",
         "-c:v", "libx264", "-crf", "5", "-pix_fmt", "yuv420p"],
        dest="footage", name="___wc_clip.mp4", timeout=60,
    )


def _write(content: str) -> None:
    (project.PROJECT_ROOT / SRT).write_text(content, encoding="utf-8")


def _burn(call, name: str, **style: Any) -> dict[int, tuple[bytes, bytes]]:
    """The red and green parts of the frames in SAID."""
    output = call("add_captions", {
        "input": CLIP, "subtitle_file": SRT, "output_name": f"___wc_{name}.mp4",
        "subtitle_style": {"size": 48, **style},
    })["output"]
    path, raw = project.PROJECT_ROOT / output, project.OUTPUT_DIR / "___wc.raw"
    chosen = "+".join(f"eq(n,{number})" for number in SAID)
    try:
        runner.run_ffmpeg(
            ["-v", "error", "-y", "-i", str(path), "-vf", f"select='{chosen}'",
             "-fps_mode", "passthrough", "-pix_fmt", "rgb24", "-f", "rawvideo",
             str(raw)], timeout=60,
        )
        data = raw.read_bytes()
    finally:
        raw.unlink(missing_ok=True)
        path.unlink()
    size = W * H * 3
    frames = [data[i * size:(i + 1) * size] for i in range(len(SAID))]
    return {n: (frame[0::3], frame[1::3]) for n, frame in zip(SAID, frames)}


def _edges(lit: list[int]) -> tuple[int, int, int, int]:
    xs = [index % W for index in lit]
    return min(xs), lit[0] // W, max(xs), lit[-1] // W


STYLES: dict[str, dict[str, Any]] = {
    "centred": {},
    "left": {"halign": "left", "align": "top", "margin_x": 20},
    "right": {"halign": "right", "align": "center"},
    "box and shadow": {"box_color": "#0000FF", "shadow": True, "shadow_blur": 4},
    "sliding": {"slide_in": 0.9, "slide_distance": 100},
}


@pytest.mark.parametrize("style", STYLES)
def test_the_word_being_said_is_coloured_in_place(call, style) -> None:
    _write(TIMED)
    plain = _burn(call, "plain", **STYLES[style])
    lit = _burn(call, "lit", highlight_color="#FF0000", **STYLES[style])
    places = {}
    for number, said in SAID.items():
        before = [i for i, value in enumerate(plain[number][0]) if value > 128]
        after = [i for i, value in enumerate(lit[number][0]) if value > 128]
        assert _edges(after) == pytest.approx(_edges(before), abs=2)
        if number < 50 and style != "sliding":
            # Red and white are both bright in the red part, so the letters
            # look the same there as before the first word, unless they moved.
            calm = [i for i, value in enumerate(lit[7][0]) if value > 128]
            assert len(set(calm) ^ set(after)) < 0.15 * len(calm)
        green = lit[number][1]
        red = [i for i in after if green[i] < 70]
        if said is None:
            assert not red
        else:
            places[number] = _edges(red)
            assert 0.08 * len(after) < len(red) < 0.7 * len(after)
    assert places[15][2] < places[25][0], "Jump, then over"
    assert places[35][2] < places[45][0], "the, then fence"
    assert places[25][1] < places[35][1], "the second line comes next"
    assert places[55][2] < places[70][0], "It's, then 100%"


def test_word_times_do_not_show(call) -> None:
    _write(TIMED)
    timed = _burn(call, "timed")
    _write(subtitles._WORD_TIME_RE.sub("", TIMED))
    assert _burn(call, "untimed") == timed


def test_reads_word_times() -> None:
    first, second = parse_srt(TIMED, "x.srt")
    assert first.text == "Jump over\nthe fence,"
    assert first.words == ((0, 0.4), (4, 0.8), (8, 1.2), (11, 1.6))
    assert second.text == "It's 100%"
    (cue,) = parse_srt(
        "1\n00:00:00,000 --> 00:00:09,000\n"
        "<i><00:00:01.5>Salt &amp;</i> <00:02,000>pepper now", "x.srt",
    )
    assert cue.text == "Salt & pepper now"
    assert cue.words == ((0, 1.5), (5, 2.0))


def test_wrapping_and_capitals_keep_the_words_together() -> None:
    cue = Cue(0, 4, "die große Straße", ((0, 0.0), (3, 1.0), (8, 2.0)))
    text = "DIE GROSSE\nSTRASSE"
    found = spoken(captions._transformed_words(cue, "upper"), text)
    lines = text.split("\n")
    assert [
        (start, end, [lines[n][a:b] for n, a, b in parts])
        for start, end, parts in found
    ] == [(0, 1, ["DIE"]), (1, 2, ["GROSSE"]), (2, 4, ["STRASSE"])]
    # A word that was split over two lines is highlighted on both.
    (only,) = spoken(Cue(0, 1, "abcdef", ((0, 0.0),)), "abc\ndef")
    assert only[2] == [(0, 0, 3), (1, 0, 3)]


def test_overlapping_subtitles() -> None:
    cues = without_overlaps([
        Cue(0, 2, "a b", ((0, 0.0), (1, 1.5))), Cue(1, 3, "c", ((0, 1.0),)),
    ])
    assert [cue.words for cue in cues] == [
        ((0, 0.0), (1, 1.5)), ((0, 0.0), (1, 1.5), (2, 1.0)), ((0, 1.0),)
    ]
    said = [(s, e, parts[0][0]) for s, e, parts in spoken(cues[1], cues[1].text)]
    assert said == [(1, 1.5, 1), (1.5, 2, 0)]


@pytest.mark.parametrize("content, style, message", [
    ("1\n00:00:00,000 --> 00:00:01,000\nNo times\n",
     {"highlight_color": "red"}, "word_times=true"),
    (TIMED, {"highlight_color": "no such color"}, "highlight_color"),
])
def test_rejected(call_error, content, style, message) -> None:
    _write(content)
    assert message in call_error("add_captions", {
        "input": CLIP, "subtitle_file": SRT, "subtitle_style": style,
    })
