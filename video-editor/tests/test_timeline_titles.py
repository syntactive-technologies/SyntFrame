"""Tests for titles on a timeline.

Titles are drawn on plain blue clips, so every other colour is the title.
"""

from __future__ import annotations

import pytest

from video_editor import project, timeline
from video_editor.media import probe as probe_mod
from video_editor.tools import runner, title_graph

F = "input/footage/___tt_"
WIDE, TALL = f"{F}wide.mp4", f"{F}tall.mp4"
SIZES = {WIDE: (640, 360), TALL: (180, 320)}


@pytest.fixture(scope="module", autouse=True)
def clips(media) -> None:
    for path, (width, height) in SIZES.items():
        media.generate(
            [
                "-f", "lavfi", "-i", f"color=c=blue:s={width}x{height}:r=25:d=2",
                "-c:v", "libx264", "-crf", "5", "-pix_fmt", "yuv420p",
            ],
            dest="footage", name=path.rsplit("/", 1)[1], timeout=60,
        )


@pytest.fixture
def make(call, request):
    name = "___tt_" + "".join(c if c.isalnum() else "_" for c in request.node.name)

    def _make(path=WIDE, **clip):
        call("create_timeline_project", {"name": name})
        call("add_timeline_clip", {"name": name, "path": path, **clip})
        return name

    return _make


class Picture:
    """One frame of a render."""

    def __init__(self, output: str, frame: int, size: tuple[int, int]) -> None:
        raw = project.OUTPUT_DIR / "___tt.raw"
        try:
            runner.run_ffmpeg(
                ["-v", "error", "-y", "-i", str(project.PROJECT_ROOT / output),
                 "-vf", f"select='eq(n,{frame})'", "-frames:v", "1",
                 "-pix_fmt", "rgb24", "-f", "rawvideo", str(raw)],
                timeout=60,
            )
            self.data = raw.read_bytes()
        finally:
            raw.unlink(missing_ok=True)
        self.width, self.height = size
        assert len(self.data) == self.width * self.height * 3

    def pixel(self, x: int, y: int) -> tuple[int, ...]:
        offset = (y * self.width + x) * 3
        return tuple(self.data[offset:offset + 3])

    def area(self, test) -> tuple[int, int, int, int] | None:
        """left, top, right, bottom of the pixels that pass *test*."""
        found = [
            (x, y) for y in range(self.height) for x in range(self.width)
            if test(*self.pixel(x, y))
        ]
        if not found:
            return None
        xs, ys = [x for x, _ in found], [y for _, y in found]
        return min(xs), min(ys), max(xs), max(ys)


def _white(r, g, b) -> bool:
    return min(r, g, b) > 200


def _changed(r, g, b) -> bool:
    return r > 60 or g > 60 or b < 170


def _render(call, name, **extra):
    return call("render_composite", {"name": name, **extra})


def test_title_shows_during_its_frames(make, call) -> None:
    name = make()
    title = call(
        "set_timeline_title",
        {"name": name, "text": "Hello", "start_frame": 10, "duration_frames": 20,
         "animation": "none"},
    )["title"]
    assert title == {
        "id": "title_1", "text": "Hello", "start_frame": 10, "duration_frames": 20,
        "style": "title", "animation": "none",
    }
    result = _render(call, name)
    size = SIZES[WIDE]
    assert Picture(result["output"], 9, size).area(_changed) is None
    for frame in (10, 29):
        left, top, right, bottom = Picture(result["output"], frame, size).area(_white)
        assert (left + right) / 2 == pytest.approx(size[0] / 2, abs=3)
        assert (top + bottom) / 2 == pytest.approx(size[1] / 2, abs=8)
    assert Picture(result["output"], 30, size).area(_changed) is None
    assert result["plan"]["titles"] == [
        {"title_id": "title_1", "text": "Hello",
         "timeline_start_frame": 10, "timeline_end_frame": 30}
    ]


def test_lower_third_with_subtitle(make, call) -> None:
    name = make()
    arguments = {
        "name": name, "text": "Sam Example", "subtitle": "Engineer",
        "style": "lower_third", "duration_frames": 50, "background": "#00FF00",
        "color": "#FF0000",
    }
    call("set_timeline_title", arguments)
    result = _render(call, name)
    width, height = SIZES[WIDE]
    picture = Picture(result["output"], 25, (width, height))
    left, top, right, bottom = picture.area(_changed)
    assert left == pytest.approx(0.06 * width, abs=3)
    assert bottom == pytest.approx(0.94 * height, abs=3)
    assert right < width / 2 and top > height * 0.7
    # The text keeps its colour, and some of the box on every side.
    text = picture.area(lambda r, g, b: r > 180 and g < 90)
    assert text[0] > left + 4 and text[2] < right - 4
    assert text[1] > top + 2 and text[3] < bottom - 2
    assert picture.pixel(left + 3, top + 3)[1] > 230
    # It slides in from the left, and fades.
    early = Picture(result["output"], 4, (width, height))
    assert early.area(_changed)[0] < left - 3
    assert early.pixel((left + right) // 2, top + 3)[1] < 230


def test_lines_are_balanced() -> None:
    words = "Everything floats so everything needs a place".split()
    widths = {word: float(len(word)) for word in words}
    assert title_graph._wrap([words], widths, 1, 40)[1] == "place"
    lines = title_graph._balance([words], widths, 1, 40)
    assert lines == ["Everything floats so", "everything needs a place"]
    assert title_graph._balance([["one"], ["two"]], {"one": 3, "two": 3}, 1, 40) == [
        "one", "two"
    ]


def test_see_through_text(make, call) -> None:
    name = make()
    call("set_timeline_title", {"name": name, "text": "III", "size": 0.5,
                                "color": "#FFFFFF80", "animation": "none",
                                "background": "#000000", "duration_frames": 50})
    picture = Picture(_render(call, name)["output"], 5, SIZES[WIDE])
    brightest = max(
        picture.pixel(x, y)[0] for x in range(0, 640, 2) for y in range(0, 360, 4)
    )
    assert brightest == pytest.approx(128, abs=8)


@pytest.mark.parametrize(
    ("path", "text", "size"),
    [
        (WIDE, "A long title that does not fit on a single line of this frame", 0.2),
        (TALL, "Donaudampfschifffahrtsgesellschaft", 0.3),
        (TALL, "word " * 39, 0.3),
    ],
)
def test_long_text_stays_in_the_frame(make, call, path, text, size) -> None:
    name = make(path)
    call("set_timeline_title", {"name": name, "text": text, "size": size,
                                "duration_frames": 50, "animation": "none"})
    picture = Picture(_render(call, name)["output"], 5, SIZES[path])
    left, top, right, bottom = picture.area(_white)
    width, height = SIZES[path]
    assert left >= 0.05 * width and right <= 0.95 * width
    assert top >= 0.05 * height and bottom <= 0.95 * height
    assert right - left > 0.5 * width


def test_line_breaks_draw_no_boxes(make, call) -> None:
    """FFmpeg 8.0 draws an empty box where a line ends."""
    name = make()
    call("set_timeline_title", {"name": name, "text": "........\n\n.", "size": 0.3,
                                "duration_frames": 50, "animation": "none"})
    picture = Picture(_render(call, name)["output"], 5, SIZES[WIDE])
    # Full stops leave everything above the first line's baseline empty.
    left, top, right, bottom = picture.area(_white)
    centre = (left + right) // 2
    between = range(top + 25, bottom - 25)
    assert len(between) > 20
    assert not any(
        _white(*picture.pixel(x, y)) for y in between for x in range(SIZES[WIDE][0])
    )
    assert _white(*picture.pixel(centre, bottom - 4))


def test_title_cards_before_and_after_the_clips(make, call) -> None:
    name = make(start_frame=20)
    call("set_timeline_title", {"name": name, "text": "Start", "duration_frames": 20})
    call("set_timeline_title", {"name": name, "text": "End", "start_frame": 70,
                                "duration_frames": 30})
    result = _render(call, name)
    probe = probe_mod.probe_media(project.PROJECT_ROOT / result["output"])
    assert probe["format"]["duration_seconds"] == pytest.approx(4, abs=0.06)
    for frame in (10, 85):
        picture = Picture(result["output"], frame, SIZES[WIDE])
        assert picture.pixel(5, 5) == pytest.approx((0, 0, 0), abs=5)
        assert picture.area(_white) is not None
    # Rendering chosen clips does not add the titles that come after them.
    part = _render(call, name, clip_ids=["clip_1"], output_name="___tt_part.mp4")
    assert part["plan"]["total_frames"] == 70
    assert [title["title_id"] for title in part["plan"]["titles"]] == ["title_1"]


def test_change_and_remove(make, call, call_error) -> None:
    name = make()
    call("set_timeline_title", {"name": name, "text": "One", "subtitle": "Two",
                                "color": "red"})
    title = call("set_timeline_title", {"name": name, "title_id": "title_1",
                                        "subtitle": "", "style": "lower_third"})["title"]
    assert title == {"id": "title_1", "text": "One", "start_frame": 0,
                     "duration_frames": 100, "style": "lower_third", "color": "red"}
    removed = call("remove_timeline_title", {"name": name, "title_id": "title_1"})
    assert removed["title"] == title
    assert timeline.load_project(name)["titles"] == []
    added = call("set_timeline_title", {"name": name, "text": "Three"})
    assert added["title"]["id"] == "title_2"
    assert "title 'title_1' is not in" in call_error(
        "remove_timeline_title", {"name": name, "title_id": "title_1"}
    )
    built = call("build_timeline", {"name": name, "clip_ids": ["clip_1"]})
    assert any("does not draw titles" in w for w in built["validation_warnings"])


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({}, "text must be a non-empty string"),
        ({"text": "  "}, "text must be a non-empty string"),
        ({"text": "x" * 201}, "at most 200 characters"),
        ({"text": "x", "style": "big"}, "style must be one of"),
        ({"text": "x", "position": "middle"}, "position must be one of"),
        ({"text": "x", "animation": "spin"}, "animation must be one of"),
        ({"text": "x", "size": 0.9}, "size must be a number from"),
        ({"text": "x", "start_frame": -1}, "start_frame must be an integer"),
        ({"text": "x", "duration_frames": 0}, "duration_frames must be an integer"),
        ({"text": "x", "color": "#12"}, "color must be a color"),
        ({"text": "x", "background": "rgb(0,0,0)"}, "background must be a color"),
        ({"text": "x", "font": "___no_such_font"}, "not found"),
        ({"text": "x", "title_id": "title_9"}, "is not in timeline project"),
    ],
)
def test_rejected(make, call_error, arguments, message) -> None:
    name = make()
    assert message in call_error("set_timeline_title", {"name": name, **arguments})
    assert not timeline.load_project(name).get("titles")


def test_edited_document_is_checked(make, call, call_error) -> None:
    name = make()
    call("set_timeline_title", {"name": name, "text": "One"})
    data = timeline.load_project(name)
    data["titles"][0]["start_frame"] = "soon"
    timeline.save_project(data)
    assert "title 'title_1': start_frame" in call_error(
        "render_composite", {"name": name}
    )
