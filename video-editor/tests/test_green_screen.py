"""replace_background tests: exact colours, soft parts, timing, and inputs.

Run: pytest tests/test_green_screen.py
"""

from __future__ import annotations

import pytest

from video_editor import project
from video_editor.media import probe
from video_editor.tools import runner

GREEN = "input/footage/___gs_green.mp4"
BLUE = "input/footage/___gs_blue.mp4"
NO_SCREEN = "input/footage/___gs_none.mp4"
SOUND = "input/resources/audio/___gs_sound.wav"
WALL = "input/footage/___gs_wall.mp4"
PHOTO = "input/resources/images/___gs_photo.jpg"

WIDTH, HEIGHT = 640, 360
WALL_COLOUR = (180, 60, 150)
PHOTO_COLOUR = (230, 120, 30)
SOLID, GLASS = (150, 100, 80), (200, 200, 200)
# Middle of the solid box, of the half transparent box, and two bare spots.
IN_SOLID, IN_GLASS, LEFT, RIGHT = (160, 180), (440, 180), (20, 180), (620, 180)


def _hex(colour: tuple[int, int, int]) -> str:
    return "0x" + "".join(f"{value:02x}" for value in colour)


def _fake_screen(colour: tuple[int, int, int], falloff: float) -> str:
    """Screen with noise and a solid and a half transparent box.

    The light drops by *falloff* from left to right.
    """
    light = f"*(1-{falloff}*X/W)"
    red, green, blue = (f"'{value}{light}'" for value in colour)
    return (
        f"nullsrc=s={WIDTH}x{HEIGHT}:d=2:r=25,format=gbrp,"
        f"geq=r={red}:g={green}:b={blue},"
        f"drawbox=x=100:y=100:w=120:h=160:color={_hex(SOLID)}:t=fill,"
        f"drawbox=x=380:y=100:w=120:h=160:color={_hex(GLASS)}@0.5:t=fill,"
        "noise=alls=6:allf=t,"
        "scale=out_color_matrix=bt709:out_range=tv:flags=accurate_rnd,format=yuv420p"
    )


@pytest.fixture(scope="module", autouse=True)
def clips(media) -> None:
    def video(path: str, source: str, sound: bool) -> None:
        audio = ["-f", "lavfi", "-i", "sine=440:duration=2"] if sound else []
        media.generate(
            ["-f", "lavfi", "-i", source, *audio, "-c:v", "libx264", "-crf", "12",
             "-c:a", "aac"],
            dest="footage", name=path.rsplit("/", 1)[1], timeout=60,
        )

    # Green is lit unevenly, blue evenly.
    video(GREEN, _fake_screen((70, 220, 92), 0.35), sound=True)
    video(BLUE, _fake_screen((47, 85, 230), 0), sound=False)
    video(NO_SCREEN, f"color={_hex(SOLID)}:s=320x240:r=25:d=1,format=yuv420p", False)
    # Shorter, with another shape and frame rate than the input.
    video(WALL, f"color={_hex(WALL_COLOUR)}:s=320x320:r=10:d=0.5,format=gbrp,"
          "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p", False)
    media.generate(
        ["-f", "lavfi", "-i", f"color={_hex(PHOTO_COLOUR)}:s=1600x1200,format=gbrp,"
         "scale=out_color_matrix=smpte170m:out_range=pc,format=yuvj444p",
         "-frames:v", "1", "-q:v", "1"],
        dest="images", name="___gs_photo.jpg", timeout=60,
    )
    media.generate(["-f", "lavfi", "-i", "sine=440:duration=1"],
                   dest="audio", name="___gs_sound.wav", timeout=60)


def _pixels(relative: str, time: float, *spots: tuple[int, int]) -> list[tuple]:
    """Average colour of 9x9 pixels around each spot."""
    source = project.PROJECT_ROOT / relative
    raw = source.with_suffix(".rgb")
    try:
        runner.run_ffmpeg([
            "-hide_banner", "-loglevel", "error", "-ss", str(time), "-i", str(source),
            "-frames:v", "1", "-vf",
            "scale=in_color_matrix=bt709:in_range=tv:"
            "flags=accurate_rnd+full_chroma_int,format=rgb24",
            "-f", "rawvideo", str(raw),
        ], timeout=60)
        data = raw.read_bytes()
    finally:
        raw.unlink(missing_ok=True)
    result = []
    for x, y in spots:
        offsets = [((y + dy) * WIDTH + x + dx) * 3
                   for dy in range(-4, 5) for dx in range(-4, 5)]
        result.append(tuple(
            sum(data[offset + i] for offset in offsets) / 81 for i in range(3)
        ))
    return result


@pytest.mark.parametrize("source, name", [(GREEN, "green"), (BLUE, "blue")])
def test_screen_becomes_background(call, source, name) -> None:
    payload = call("replace_background", {"input": source, "background": WALL})
    assert payload["screen"] == name
    # Also near the end, where the short background has been repeated.
    for time in (0.2, 1.8):
        solid, glass, left, right = _pixels(
            payload["output"], time, IN_SOLID, IN_GLASS, LEFT, RIGHT
        )
        assert left == pytest.approx(WALL_COLOUR, abs=5)
        assert right == pytest.approx(WALL_COLOUR, abs=5)
        assert solid == pytest.approx(SOLID, abs=5)
        # On an uneven screen, half transparent parts cannot be exact.
        if name == "blue":
            mixed = [(a + b) / 2 for a, b in zip(GLASS, WALL_COLOUR)]
            assert glass == pytest.approx(mixed, abs=12)


def test_size_length_and_sound_are_kept(call) -> None:
    payload = call("replace_background", {
        "input": GREEN, "background": WALL, "output_name": "___gs_kept.mp4",
    })
    after = probe.probe_media(project.PROJECT_ROOT / payload["output"])
    video = after["video"][0]
    assert (video["width"], video["height"], video["fps"]) == (WIDTH, HEIGHT, 25)
    assert after["format"]["duration_seconds"] == pytest.approx(2, abs=0.1)
    assert after["audio"]


def test_photo_keeps_its_colours(call) -> None:
    payload = call("replace_background", {
        "input": GREEN, "background": PHOTO, "output_name": "___gs_photo.mp4",
    })
    left, right = _pixels(payload["output"], 1, LEFT, RIGHT)
    assert left == pytest.approx(PHOTO_COLOUR, abs=4)
    assert right == pytest.approx(PHOTO_COLOUR, abs=4)


def test_tolerance(call) -> None:
    def glass(tolerance: float) -> float:
        payload = call("replace_background", {
            "input": BLUE, "background": WALL, "tolerance": tolerance,
            "output_name": f"___gs_{tolerance:g}.mp4",
        })
        (_, green, _), = _pixels(payload["output"], 1, IN_GLASS)
        return green

    # The background has less green than the glass, so more of it shows.
    assert glass(0.9) < glass(0.5) - 5


@pytest.mark.parametrize("args, message", [
    ({"input": NO_SCREEN, "background": WALL}, "no green or blue screen"),
    ({"input": GREEN, "background": WALL, "screen": "blue"}, "no blue screen"),
    ({"input": GREEN, "background": WALL, "screen": "red"}, "screen must be"),
    ({"input": GREEN, "background": WALL, "tolerance": 2}, "tolerance must be"),
    ({"input": GREEN, "background": SOUND}, "no picture"),
    ({"input": SOUND, "background": WALL}, "not a video"),
])
def test_rejected(call_error, args, message) -> None:
    error = call_error("replace_background", {**args, "output_name": "___gs_no.mp4"})
    assert message in error, error
