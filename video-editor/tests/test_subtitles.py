"""Subtitle files in add_captions: reading .srt files and rendering them.

Run: pytest tests/test_subtitles.py
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from video_editor import project
from video_editor.media import probe
from video_editor.tools import captions as captions_mod
from video_editor.tools import runner
from video_editor.tools.subtitles import Cue, parse_srt, read_srt, without_overlaps

CLIP = "input/footage/___srt_clip.mp4"  # 4 s of plain gray, 640x360 at 25 fps
W, H = 640, 360


@pytest.fixture(scope="module", autouse=True)
def clip(media) -> None:
    media.generate(
        ["-f", "lavfi", "-i", f"color=0x606060:s={W}x{H}:r=25:d=4",
         "-f", "lavfi", "-i", "sine=d=4", "-c:v", "libx264", "-pix_fmt", "yuv420p"],
        dest="footage", name=Path(CLIP).name, timeout=60,
    )


def _srt(name: str, content: str | bytes) -> str:
    path = project.RESOURCES_DIR / "other" / name
    data = content if isinstance(content, bytes) else content.encode("utf-8")
    path.write_bytes(data)
    return f"input/resources/other/{name}"


def _frames(relative: str) -> list[bytes]:
    source = project.PROJECT_ROOT / relative
    raw_path = source.with_suffix(".gray")
    try:
        runner.run_ffmpeg(
            ["-hide_banner", "-loglevel", "error", "-i", str(source),
             "-f", "rawvideo", "-pix_fmt", "gray", str(raw_path)], timeout=60,
        )
        raw = raw_path.read_bytes()
    finally:
        raw_path.unlink(missing_ok=True)
    return [raw[i:i + W * H] for i in range(0, len(raw), W * H)]


def _has_text(frame: bytes) -> bool:
    return max(frame) > 200


def _difference(a: bytes, b: bytes) -> int:
    return max(abs(x - y) for x, y in zip(a, b))


# ---------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------


def test_reads_the_usual_variations() -> None:
    cues = parse_srt(
        "1\r\n00:00:01,000 --> 00:00:02,500\r\nHello\r\nthere\r\n\r\n"
        # A blank line inside, formatting, and a text that is a number.
        "2\r\n00:00:03,000 --> 00:00:04,000 X1:40 X2:600\r\n"
        "{\\an8}<i>One</i>\r\n\r\n<font color=\"red\">two &amp; 3 < 4</font>\r\n\r\n"
        "3\r\n01:00:05.5 --> 01:00:06.25\r\n1984\r\n\r\n"
        # No number, no hours, and no text.
        "10:00,000 --> 10:01,000\r\n\r\n", "x.srt",
    )
    assert cues == [
        Cue(1.0, 2.5, "Hello\nthere"),
        Cue(3.0, 4.0, "One\ntwo & 3 < 4"),
        Cue(3605.5, 3606.25, "1984"),
        Cue(600.0, 601.0, ""),
    ]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "cp1252"])
def test_encodings(tmp_path: Path, encoding: str) -> None:
    path = tmp_path / "x.srt"
    path.write_bytes("1\n00:00:00,000 --> 00:00:01,000\ncafé – ok\n".encode(encoding))
    assert read_srt(path) == [Cue(0.0, 1.0, "café – ok")]


@pytest.mark.parametrize("content, message", [
    ("", "contains no subtitles"),
    ("just some text", "contains no subtitles"),
    ("1\n00:00:01,000 --> later\nHi", "line 2: expected a time range"),
])
def test_unreadable(content: str, message: str) -> None:
    with pytest.raises(ToolError, match=message):
        parse_srt(content, "x.srt")


def test_overlaps_are_stacked() -> None:
    cues = [Cue(2, 5, "B"), Cue(1, 3, "A"), Cue(5, 6, "C")]
    assert without_overlaps(cues) == [
        Cue(1, 2, "A"), Cue(2, 3, "A\nB"), Cue(3, 5, "B"), Cue(5, 6, "C"),
    ]


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------

TRICKY = "It's 100%: \"a\"; [b], c:\\dir\\n {x} %{pts} text=no:x=0 #\\"


@pytest.mark.parametrize("style", [
    {},
    {"font": "georgia bold", "halign": "left", "box_opacity": 0.5},
    {"shadow": True, "shadow_blur": 4, "fade_in": 0.2, "slide_out": 0.2},
])
def test_same_picture_as_written_out_captions(call, style) -> None:
    texts = [(0.5, 1.5, "First"), (1.5, 2.3, TRICKY), (2.7, 3.5, "Last 'one'")]
    # The same line width for both: only subtitle files wrap by themselves.
    style = {**style, "size": 20, "max_chars_per_line": 90}
    stem = f"___srt_same_{len(style)}"
    written = call("add_captions", {
        "input": CLIP, "output_name": f"{stem}_a.mp4",
        "captions": [
            {**style, "text": text, "start": start, "end": end}
            for start, end, text in texts
        ],
    })
    content = "".join(
        f"{i}\n00:00:0{start:.3f} --> 00:00:0{end:.3f}\n{text}\n\n"
        for i, (start, end, text) in enumerate(texts, 1)
    )
    payload = call("add_captions", {
        "input": CLIP, "output_name": f"{stem}_b.mp4",
        "subtitle_file": _srt(f"{stem}.srt", content), "subtitle_style": style,
    })
    assert payload["caption_count"] == written["caption_count"] == 3
    assert payload["subtitles_skipped"] == 0
    expected, actual = _frames(written["output"]), _frames(payload["output"])
    assert len(expected) == len(actual) == 100
    # 0.5 s, 1.5 s, 2.3 s, 2.7 s and 3.5 s are frames 13, 38, 58, 68 and 88;
    # frames next to a change may differ, since written captions include their
    # last moment.
    edges = {12, 13, 37, 38, 57, 58, 67, 68, 87, 88}
    for index in set(range(100)) - edges:
        assert _difference(expected[index], actual[index]) < 40, index
    shown = [_has_text(actual[i]) for i in (5, 25, 45, 62, 78, 95)]
    assert shown == [False, True, True, False, True, False]


def test_default_style_fits_the_picture(call) -> None:
    long_line = "This single line is much too long to fit in the picture " * 2
    payload = call("add_captions", {
        "input": CLIP, "output_name": "___srt_fit.mp4",
        "subtitle_file": _srt(
            "fit.srt", f"1\n00:00:00,000 --> 00:00:09,000\n{long_line}\n\n"
                       "2\n00:00:20,000 --> 00:00:21,000\nToo late\n"),
        "captions": [{"text": "Both", "start": 0, "end": 1, "align": "top",
                      "size": 20}],
    })
    assert payload["caption_count"] == 2
    assert payload["subtitles_skipped"] == 1
    frame = _frames(payload["output"])[10]
    bright = [i for i, value in enumerate(frame) if value > 200]
    assert min(i % W for i in bright) > 10 and max(i % W for i in bright) < W - 10
    rows = {i // W for i in bright}
    assert min(rows) < H * 0.2 and max(rows) > H * 0.8


def test_upright_phone_video(call, media) -> None:
    media.generate(
        ["-display_rotation:v", "90", "-i",
         str(project.PROJECT_ROOT / CLIP), "-map", "0:v", "-c", "copy"],
        dest="footage", name="___srt_phone.mp4", timeout=60,
    )
    path = project.FOOTAGE_DIR / "___srt_phone.mp4"
    video = probe.probe_media(path)["video"][0]
    assert (video["height"], abs(video["rotation"])) == (W, 90)
    srt = project.PROJECT_ROOT / _srt(
        "phone.srt", "1\n00:00:00,000 --> 00:00:02,000\n" + "word " * 12)
    captions, *_ = captions_mod._parse_subtitles(srt, None, 4.0, video)
    # Wrapped for 360 pixels wide, not 640.
    assert captions[0]["size"] == 20
    assert max(map(len, captions[0]["text"].split("\n"))) <= 28


def test_many_subtitles_stay_one_filter(tmp_path: Path) -> None:
    content = "".join(
        f"{i}\n00:{i // 60:02}:{i % 60:02},000 --> 00:{i // 60:02}:{i % 60:02},900\n"
        f"Line {i}\n\n" for i in range(1500)
    )
    path = tmp_path / "long.srt"
    path.write_text(content, encoding="utf-8")
    captions, used, skipped = captions_mod._parse_subtitles(
        path, None, 1500.0, {"width": W, "height": H})
    assert (used, skipped) == (1500, 0)
    graph = ",".join(captions_mod._subtitle_filters(captions, tmp_path))
    assert graph.count("drawtext@") == 1 and len(graph) < 1000


@pytest.mark.parametrize("args, message", [
    ({}, "provide captions, a subtitle_file, or both"),
    ({"captions": [], "subtitle_file": "ok"}, "non-empty list"),
    ({"captions": [{"text": "a", "start": 0, "end": 1}], "subtitle_style": {}},
     "needs a subtitle_file"),
    ({"subtitle_file": CLIP}, "must be an .srt file"),
    ({"subtitle_file": "../x.srt"}, "escapes the project root"),
    ({"subtitle_file": "late"}, "no subtitle that falls inside the video"),
    ({"subtitle_file": "ok", "subtitle_style": "big"}, "must be an object"),
    ({"subtitle_file": "ok", "subtitle_style": {"start": 1}}, "cannot set start"),
    ({"subtitle_file": "ok", "subtitle_style": {"size": 0}}, "subtitle_style[0].size"),
    ({"subtitle_file": "ok", "subtitle_style": {"colour": "red"}}, "unknown field"),
])
def test_rejected(call_error, args: dict[str, Any], message: str) -> None:
    files = {
        "ok": "1\n00:00:01,000 --> 00:00:02,000\nHi\n",
        "late": "1\n00:01:01,000 --> 00:01:02,000\nHi\n",
    }
    name = args.get("subtitle_file")
    if name in files:
        args = {**args, "subtitle_file": _srt(f"{name}.srt", files[name])}
    text = call_error("add_captions", {
        "input": CLIP, "output_name": "___srt_bad.mp4", **args,
    })
    assert message in text, text
