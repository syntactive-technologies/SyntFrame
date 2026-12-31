"""Tests for clips placed in part of the frame, and still images.

Solid colours show exactly where each clip ends up in a render.
"""

from __future__ import annotations

import pytest

from video_editor import layout, project, timeline
from video_editor.tools import runner

F = "input/footage/___ly_"
WHITE, RED, BLUE, TALL = (
    f"{F}{name}.mp4" for name in ("white", "red", "blue", "tall")
)
LOGO = "input/resources/images/___ly_logo.png"
PHOTO = "input/resources/images/___ly_photo.jpg"
W, H = 320, 180
WHITE_RGB, RED_RGB, BLUE_RGB = (255, 255, 255), (255, 0, 0), (0, 0, 255)
ORANGE = (230, 120, 30)


@pytest.fixture(scope="module", autouse=True)
def clips(media) -> None:
    for name, colour, size in (
        ("white", "white", f"{W}x{H}"), ("red", "red", "640x360"),
        ("blue", "blue", "160x120"), ("tall", "red", "180x320"),
    ):
        media.generate(
            [
                "-f", "lavfi", "-i", f"color=c={colour}:s={size}:r=25:d=2",
                "-c:v", "libx264", "-crf", "5", "-pix_fmt", "yuv420p",
            ],
            dest="footage", name=f"___ly_{name}.mp4", timeout=60,
        )
    images = project.RESOURCES_DIR / "images"
    colour = "0x{:02x}{:02x}{:02x}".format(*ORANGE)
    # The left half of the logo is transparent.
    runner.run_ffmpeg(
        ["-v", "error", "-y", "-f", "lavfi", "-i", f"color=c={colour}:s=200x100",
         "-vf", "format=rgba,geq=r='p(X,Y)':g='p(X,Y)':b='p(X,Y)'"
         ":a='255*gte(X,W/2)'", "-frames:v", "1", "-update", "1",
         "-f", "image2", str(images / "___ly_logo.png")],
        timeout=60,
    )
    runner.run_ffmpeg(
        ["-v", "error", "-y", "-f", "lavfi", "-i", f"color=c={colour}:s=200x100",
         "-frames:v", "1", "-q:v", "1", str(project.PROJECT_ROOT / PHOTO)],
        timeout=60,
    )


@pytest.fixture
def make(call, request):
    """Create a project with one clip per track; the first is the lowest."""
    name = "___ly_" + "".join(c if c.isalnum() else "_" for c in request.node.name)

    def _make(*paths, **last):
        call("create_timeline_project", {"name": name})
        for index, path in enumerate(paths):
            track = "track_1"
            if index:
                track = call(
                    "add_timeline_track", {"name": name, "kind": "video"}
                )["track"]["id"]
            extra = last if index == len(paths) - 1 else {}
            call(
                "add_timeline_clip",
                {"name": name, "path": path, "track": track, **extra},
            )
        return name

    return _make


def _frames(output: str) -> list[bytes]:
    raw = project.OUTPUT_DIR / "___ly.raw"
    try:
        runner.run_ffmpeg(
            ["-v", "error", "-y", "-i", str(project.PROJECT_ROOT / output),
             "-vf", "scale=flags=accurate_rnd+full_chroma_int,format=rgb24",
             "-f", "rawvideo", str(raw)],
            timeout=60,
        )
        data = raw.read_bytes()
    finally:
        raw.unlink(missing_ok=True)
    size = W * H * 3
    return [data[i:i + size] for i in range(0, len(data), size)]


def _pixel(frame: bytes, x: int, y: int) -> tuple[int, ...]:
    at = (y * W + x) * 3
    return tuple(frame[at:at + 3])


def _area(frame: bytes, background: tuple[int, ...]) -> tuple[int, int, int, int]:
    """Left, top, right, bottom of everything that is not *background*."""
    spots = [
        (x, y)
        for y in range(H)
        for x in range(W)
        if max(abs(a - b) for a, b in zip(_pixel(frame, x, y), background)) > 120
    ]
    xs, ys = [x for x, _ in spots], [y for _, y in spots]
    return min(xs), min(ys), max(xs) + 1, max(ys) + 1


def _render(call, name: str) -> list[bytes]:
    return _frames(call("render_composite", {"name": name})["output"])


# ---------------------------------------------------------------------------
# placing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("top", "settings", "area"),
    [
        # 0.3 of the frame, 0.02 from the edges.
        (RED, {"position": "top-right"}, (218, 6, 314, 60)),
        (RED, {"position": "bottom-left"}, (6, 120, 102, 174)),
        (RED, {"position": "right", "width": 0.5}, (160, 46, 320, 136)),
        (RED, {"x": 0.25, "y": 0.5, "width": 0.25}, (80, 90, 160, 134)),
        # An edge outside the frame: moved back inside.
        (RED, {"x": 0.9, "y": 0.9, "width": 0.25}, (240, 136, 320, 180)),
        # Another shape: no black bars, and never taller than the frame.
        (TALL, {"width": 0.8}, (110, 0, 212, 180)),
        # Fill a box: half the frame, cropped.
        (
            RED,
            {"position": "left", "width": 0.5, "height": 1, "fit": "cover"},
            (0, 0, 160, 180),
        ),
        (
            RED,
            {"position": "left", "width": 0.5, "height": 1, "fit": "contain"},
            (0, 46, 160, 136),
        ),
    ],
)
def test_place(call, make, top, settings, area) -> None:
    name = make(WHITE, top)
    call("set_timeline_clip_layout", {"name": name, "clip_id": "clip_2", **settings})
    frame = _render(call, name)[20]
    assert _area(frame, WHITE_RGB) == pytest.approx(area, abs=2)
    middle = ((area[0] + area[2]) // 2, (area[1] + area[3]) // 2)
    assert _pixel(frame, *middle) == pytest.approx(RED_RGB, abs=8)


def test_split_screen(call, make) -> None:
    name = make(RED, BLUE)
    for clip_id, side in (("clip_1", "left"), ("clip_2", "right")):
        call(
            "set_timeline_clip_layout",
            {
                "name": name, "clip_id": clip_id, "position": side,
                "width": 0.5, "height": 1, "fit": "cover",
            },
        )
    result = call("render_composite", {"name": name})
    assert (result["plan"]["output_width"], result["plan"]["output_height"]) == (640, 360)
    raw = project.OUTPUT_DIR / "___ly_split.raw"
    runner.run_ffmpeg(
        ["-v", "error", "-y", "-i", str(project.PROJECT_ROOT / result["output"]),
         "-frames:v", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", str(raw)],
        timeout=60,
    )
    data = raw.read_bytes()
    raw.unlink()
    for x, colour in ((2, RED_RGB), (314, RED_RGB), (326, BLUE_RGB), (637, BLUE_RGB)):
        for y in (2, 357):
            at = (y * 640 + x) * 3
            assert tuple(data[at:at + 3]) == pytest.approx(colour, abs=10), (x, y)


def test_opacity(call, make) -> None:
    name = make(WHITE, RED)
    call(
        "set_timeline_clip_layout",
        {"name": name, "clip_id": "clip_2", "opacity": 0.4},
    )
    frame = _render(call, name)[20]
    assert _pixel(frame, 160, 90) == pytest.approx((255, 153, 153), abs=6)


def test_settings_add_up_until_reset(call, make) -> None:
    name = make(WHITE, RED)

    def change(**settings):
        arguments = {"name": name, "clip_id": "clip_2", **settings}
        return call("set_timeline_clip_layout", arguments)["clip"].get("layout")

    change(position="top-left")
    stored = change(opacity=0.5)
    assert (stored["position"], stored["width"], stored["opacity"]) == (
        "top-left", 0.3, 0.5,
    )
    stored = change(x=0.1, y=0.2)
    assert (stored["position"], stored["x"], stored["width"]) == (None, 0.1, 0.3)
    assert change(position="center")["x"] is None
    assert change(reset=True, width=0.6)["opacity"] == 1
    assert change(reset=True) is None
    assert _pixel(_render(call, name)[20], 3, 3) == pytest.approx(RED_RGB, abs=8)


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({}, "at least one setting"),
        ({"position": "middle"}, "position must be one of"),
        ({"width": 1.5}, "width must be a number from"),
        ({"opacity": -0.1}, "opacity must be a number from"),
        ({"x": 0.1}, "x and y must be given together"),
        ({"x": 0.1, "y": 0.1, "position": "top"}, "not both"),
        ({"fit": "stretch", "height": 1}, "fit must be one of"),
        ({"fit": "cover"}, "needs a height"),
        ({"clip_id": "clip_9", "width": 0.5}, "is not in timeline project"),
    ],
)
def test_rejected(call_error, call, make, settings, message) -> None:
    name = make(WHITE, RED)
    before = timeline.load_project(name)
    text = call_error(
        "set_timeline_clip_layout", {"name": name, "clip_id": "clip_2", **settings}
    )
    assert message in text
    assert timeline.load_project(name) == before


def test_broken_layout_in_the_file_is_reported(call, make) -> None:
    name = make(WHITE)
    data = timeline.load_project(name)
    data["clips"][0]["layout"] = {**layout.DEFAULT, "width": 7}
    errors, _ = timeline.validate_document(data)
    assert any("width must be" in error for error in errors)


# ---------------------------------------------------------------------------
# transitions between placed clips
# ---------------------------------------------------------------------------


def _pair(call, make, second: dict, transition: str = "fade") -> list[bytes]:
    """Red then blue on the upper track, with a transition of 20 frames."""
    name = make(WHITE, RED)
    call("add_timeline_clip", {"name": name, "path": BLUE, "track": "track_3"})
    box = {"width": 0.25, "height": 0.4, "fit": "cover", "margin": 0}
    for clip_id, settings in (("clip_2", {"position": "top-left"}), ("clip_3", second)):
        call(
            "set_timeline_clip_layout",
            {"name": name, "clip_id": clip_id, **box, **settings},
        )
    call(
        "set_timeline_transition",
        {
            "name": name, "clip_id": "clip_3", "transition": transition,
            "duration_frames": 20,
        },
    )
    call("add_timeline_clip", {"name": name, "path": WHITE})
    return _render(call, name)


def test_transition_in_the_same_place(call, make) -> None:
    frames = _pair(call, make, {"position": "top-left"}, "wipe")
    # Halfway, the wipe has crossed half of the 80 pixel box.
    assert _pixel(frames[40], 20, 36) == pytest.approx(BLUE_RGB, abs=10)
    assert _pixel(frames[40], 60, 36) == pytest.approx(RED_RGB, abs=10)
    assert _pixel(frames[40], 100, 36) == pytest.approx(WHITE_RGB, abs=6)
    assert _pixel(frames[60], 60, 36) == pytest.approx(BLUE_RGB, abs=10)


def test_transition_between_two_places_keeps_colours(call, make) -> None:
    frames = _pair(call, make, {"position": "bottom-right"})
    # Halfway, each is half transparent over white, not mixed with black.
    assert _pixel(frames[40], 40, 36) == pytest.approx((255, 128, 128), abs=10)
    assert _pixel(frames[40], 280, 144) == pytest.approx((128, 128, 255), abs=10)
    assert _pixel(frames[40], 160, 90) == pytest.approx(WHITE_RGB, abs=6)
    assert _pixel(frames[20], 40, 36) == pytest.approx(RED_RGB, abs=10)
    assert _pixel(frames[60], 40, 36) == pytest.approx(WHITE_RGB, abs=6)


def test_transition_from_full_frame_to_placed(call, make) -> None:
    name = make(WHITE, RED)
    call("add_timeline_clip", {"name": name, "path": BLUE, "track": "track_3"})
    call(
        "set_timeline_clip_layout",
        {"name": name, "clip_id": "clip_3", "position": "top-left", "margin": 0},
    )
    call(
        "set_timeline_transition",
        {"name": name, "clip_id": "clip_3", "duration_frames": 20},
    )
    call("add_timeline_clip", {"name": name, "path": WHITE})
    frames = _render(call, name)
    assert _pixel(frames[20], 250, 150) == pytest.approx(RED_RGB, abs=10)
    assert _pixel(frames[40], 250, 150) == pytest.approx((255, 128, 128), abs=10)
    assert _pixel(frames[60], 250, 150) == pytest.approx(WHITE_RGB, abs=6)
    assert _pixel(frames[60], 40, 30) == pytest.approx(BLUE_RGB, abs=10)


# ---------------------------------------------------------------------------
# still images
# ---------------------------------------------------------------------------


def test_logo_shows_for_its_duration_and_keeps_transparency(call, make) -> None:
    name = make(WHITE, LOGO, start_frame=10, duration_frames=20)
    call(
        "set_timeline_clip_layout",
        {"name": name, "clip_id": "clip_2", "position": "top-left", "margin": 0,
         "width": 0.5},
    )
    frames = _render(call, name)
    assert len(frames) == 50
    for index, colour in (
        (9, WHITE_RGB), (10, ORANGE), (29, ORANGE), (30, WHITE_RGB),
    ):
        assert _pixel(frames[index], 120, 40) == pytest.approx(colour, abs=6), index
    assert _pixel(frames[20], 40, 40) == pytest.approx(WHITE_RGB, abs=6)


def test_photo_defaults(call, make) -> None:
    name = make(WHITE, PHOTO)
    clip = timeline.load_project(name)["clips"][1]
    assert clip["duration_frames"] == 125
    call("update_timeline_clip", {"name": name, "clip_id": "clip_2", "duration_frames": 30})
    result = call("render_composite", {"name": name})
    # The video decides the size of the frame, not the photo.
    assert (result["plan"]["output_width"], result["plan"]["output_height"]) == (W, H)
    frames = _frames(result["output"])
    assert _pixel(frames[29], 160, 90) == pytest.approx(ORANGE, abs=6)
    assert _pixel(frames[30], 160, 90) == pytest.approx(WHITE_RGB, abs=6)


def test_images_with_a_transition(call, make) -> None:
    name = make(WHITE, PHOTO, duration_frames=30)
    call(
        "add_timeline_clip",
        {"name": name, "path": LOGO, "track": "track_3", "duration_frames": 20},
    )
    call(
        "set_timeline_transition",
        {"name": name, "clip_id": "clip_3", "duration_frames": 10},
    )
    frames = _render(call, name)
    assert _pixel(frames[10], 160, 90) == pytest.approx(ORANGE, abs=6)
    assert _pixel(frames[35], 240, 90) == pytest.approx(ORANGE, abs=6)
    assert _pixel(frames[35], 80, 90) == pytest.approx(WHITE_RGB, abs=6)


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"path": RED, "duration_frames": 10}, "only for still images"),
        ({"path": PHOTO, "duration_frames": 0}, "invalid duration_frames"),
        ({"path": PHOTO, "source_out_frame": 5}, "cannot take a source trim"),
    ],
)
def test_image_arguments(call_error, make, arguments, message) -> None:
    name = make(WHITE)
    text = call_error(
        "add_timeline_clip", {"name": name, "start_frame": 50, **arguments}
    )
    assert message in text


def test_build_timeline_refuses_images(call_error, make) -> None:
    name = make(WHITE, LOGO)
    text = call_error("build_timeline", {"name": name, "clip_ids": ["clip_1", "clip_2"]})
    assert "render_composite" in text
