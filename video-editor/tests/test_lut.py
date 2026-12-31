"""apply_lut tests: exact colours, strength, colour systems, and bad files.

Run: pytest tests/test_lut.py
"""

from __future__ import annotations

import pytest

from video_editor import project
from video_editor.media import probe
from video_editor.tools import runner

HD = "input/footage/___lut_hd.mp4"
UNTAGGED = "input/footage/___lut_untagged.mp4"
SD = "input/footage/___lut_sd.mp4"
SOUND = "input/resources/audio/___lut_sound.wav"
OTHER = "input/resources/other"

COLOURS = [(200, 60, 40), (50, 170, 80), (40, 70, 190), (128, 128, 128)]
GRID = [(r, g, b) for b in (0, 1) for g in (0, 1) for r in (0, 1)]


def look(r: float, g: float, b: float) -> tuple[float, float, float]:
    """A linear look, so that a table of 2 points per side holds it exactly."""
    return 0.1 + 0.8 * r, 0.7 * g + 0.2 * r, 0.9 * b


def cube(rows, head: str = "LUT_3D_SIZE 2") -> str:
    return head + "\n" + "".join(
        " ".join(f"{value:.6f}" for value in row) + "\n" for row in rows
    )


LOOK = cube([look(*point) for point in GRID])


@pytest.fixture(scope="module", autouse=True)
def clips(media) -> None:
    def bars(path: str, size: str, matrix: str, extra: list[str]) -> None:
        width, height = map(int, size.split("x"))
        inputs = [
            item for r, g, b in COLOURS for item in (
                "-f", "lavfi", "-i",
                f"color=0x{r:02x}{g:02x}{b:02x}:s={width // 4}x{height}:r=5:d=1,"
                "format=gbrp",
            )
        ]
        media.generate(
            [*inputs, "-f", "lavfi", "-i", "sine=440:duration=1",
             "-filter_complex",
             f"hstack=4,scale=out_color_matrix={matrix}:out_range=tv,"
             f"format=yuv420p{''.join(extra)}",
             "-c:v", "libx264", "-crf", "4", "-c:a", "aac"],
            dest="footage", name=path.rsplit("/", 1)[1], timeout=60,
        )

    bars(HD, "1280x720", "bt709", [])
    bars(UNTAGGED, "1280x720", "bt709", [",setparams=colorspace=unknown"])
    bars(SD, "640x480", "smpte170m", [])
    media.generate(["-f", "lavfi", "-i", "sine=440:duration=1"],
                   dest="audio", name="___lut_sound.wav", timeout=60)
    media.write("other", "___lut_look.cube", LOOK)


def _colours(relative: str, matrix: str) -> list[tuple[int, ...]]:
    """The middle of each bar, read the way a player would."""
    source = project.PROJECT_ROOT / relative
    raw = source.with_suffix(".rgb")
    try:
        runner.run_ffmpeg([
            "-hide_banner", "-loglevel", "error", "-i", str(source),
            "-frames:v", "1", "-vf",
            f"scale=in_color_matrix={matrix}:in_range=tv:"
            "flags=accurate_rnd+full_chroma_int,format=rgb24",
            "-f", "rawvideo", str(raw),
        ], timeout=60)
        data = raw.read_bytes()
    finally:
        raw.unlink(missing_ok=True)
    width = 640 if matrix == "smpte170m" else 1280
    row = len(data) // 2 // (width * 3) * width * 3
    middles = [row + (width * (2 * bar + 1) // 8) * 3 for bar in range(4)]
    return [tuple(data[i:i + 3]) for i in middles]


def _assert_look(source, output, matrix, strength=1.0) -> None:
    for before, after in zip(_colours(source, matrix), _colours(output, matrix)):
        full = look(*(value / 255 for value in before))
        wanted = [
            255 * new * strength + old * (1 - strength)
            for new, old in zip(full, before)
        ]
        assert after == pytest.approx(wanted, abs=3), (before, after)


@pytest.mark.parametrize("source, matrix", [
    (HD, "bt709"), (UNTAGGED, "bt709"), (SD, "smpte170m"),
])
def test_colours_are_exact(call, source, matrix) -> None:
    payload = call("apply_lut", {
        "input": source, "lut": f"{OTHER}/___lut_look.cube",
    })
    assert payload["lut"] == f"{OTHER}/___lut_look.cube"
    _assert_look(source, payload["output"], matrix)
    after = probe.probe_media(project.PROJECT_ROOT / payload["output"])
    assert after["audio"]
    assert after["video"][0]["pix_fmt"] == "yuv420p"


def test_fixture_is_untagged() -> None:
    def video(path: str) -> dict:
        return probe.probe_media(project.PROJECT_ROOT / path)["video"][0]

    assert video(HD)["color_space"] == "bt709"
    assert "color_space" not in video(UNTAGGED)


def test_strength(call) -> None:
    payload = call("apply_lut", {
        "input": HD, "lut": f"{OTHER}/___lut_look.cube", "strength": 0.5,
        "output_name": "___lut_half.mp4",
    })
    _assert_look(HD, payload["output"], "bt709", strength=0.5)


@pytest.mark.parametrize("name, text", [
    ("bom", "\ufeff" + LOOK),
    ("extras", 'TITLE "My look"\n# note\n\nDOMAIN_MIN 0 0 0\nDOMAIN_MAX 1 1 1\n' + LOOK),
    ("range", cube([look(*p) for p in GRID],
                   "LUT_3D_SIZE 2\nLUT_3D_INPUT_RANGE 0.0 1.0")),
])
def test_variants_of_the_format(call, media, name, text) -> None:
    media.write("other", f"___lut_{name}.cube", text)
    payload = call("apply_lut", {
        "input": HD, "lut": f"{OTHER}/___lut_{name}.cube",
        "output_name": f"___lut_{name}.mp4",
    })
    _assert_look(HD, payload["output"], "bt709")


def test_one_dimensional_table(call, media) -> None:
    media.write("other", "___lut_1d.cube",
                cube([(1, 0, 0.2), (0, 1, 0.8)], "LUT_1D_SIZE 2"))
    payload = call("apply_lut", {
        "input": HD, "lut": f"{OTHER}/___lut_1d.cube",
        "output_name": "___lut_1d.mp4",
    })
    for (r, g, b), after in zip(_colours(HD, "bt709"),
                                _colours(payload["output"], "bt709")):
        assert after == pytest.approx((255 - r, g, 51 + 0.6 * b), abs=3)


@pytest.mark.parametrize("text, message", [
    ("", "LUT_3D_SIZE or LUT_1D_SIZE is missing"),
    (cube(GRID[:-1]), "should list 8 colours, but has 7"),
    (cube(GRID).replace("1.000000 1.000000 1.000000", "1 x 1"), "line 9"),
    (cube(GRID).replace("1.000000 1.000000 1.000000", "nan 1 1"), "invalid number"),
    (cube(GRID).replace("1.000000 1.000000 1.000000", "1 1"), "three numbers"),
    (cube(GRID, "LUT_3D_SIZE 500"), "between 2 and 129"),
    (cube(GRID, "LUT_1D_SIZE 2\nLUT_3D_SIZE 2"), "two tables"),
    (cube(GRID, "LUT_3D_SIZE 2\nDOMAIN_MAX 4 4 4"), "input range of 0 to 1"),
])
def test_unusable_files(call_error, media, text, message) -> None:
    media.write("other", "___lut_bad.cube", text)
    error = call_error("apply_lut", {
        "input": HD, "lut": f"{OTHER}/___lut_bad.cube",
        "output_name": "___lut_bad.mp4",
    })
    assert message in error, error


@pytest.mark.parametrize("args, message", [
    ({"input": SOUND, "lut": f"{OTHER}/___lut_look.cube"}, "no picture"),
    ({"input": HD, "lut": SOUND}, "must be a .cube file"),
    ({"input": HD, "lut": f"{OTHER}/___lut_look.cube", "strength": 0}, "strength"),
    ({"input": HD, "lut": f"{OTHER}/___missing.cube"}, "___missing.cube"),
])
def test_rejected(call_error, args, message) -> None:
    error = call_error("apply_lut", {**args, "output_name": "___lut_no.mp4"})
    assert message in error, error
