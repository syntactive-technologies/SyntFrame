"""Upright phone videos are stored sideways, with a note to turn them.

Every tool must work with the size as shown: 180x320 here, not 320x180.
"""

from __future__ import annotations

import pytest

from video_editor import project
from video_editor.media import probe as probe_mod
from video_editor.tools import runner

UPRIGHT = "input/footage/___up_phone.mp4"
OTHER_WAY = "input/footage/___up_other_way.mp4"
UPRIGHT_FILE = "input/footage/___up_real.mp4"  # upright without a rotation
WIDE = "input/footage/___up_wide.mp4"
W, H = 180, 320


@pytest.fixture(scope="module", autouse=True)
def clips(media) -> None:
    def white(name, size):
        return media.generate(
            [
                "-f", "lavfi", "-i", f"color=c=white:s={size}:r=25:d=1",
                "-f", "lavfi", "-i", "sine=440:d=1",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            ],
            dest="footage", name=name, timeout=60,
        )

    wide = white("___up_wide.mp4", f"{H}x{W}")
    white("___up_real.mp4", f"{W}x{H}")
    for path, degrees in ((UPRIGHT, "90"), (OTHER_WAY, "-90")):
        runner.run_ffmpeg(
            ["-v", "error", "-y", "-display_rotation:v", degrees, "-i", str(wide),
             "-c", "copy", str(project.PROJECT_ROOT / path)],
            timeout=60,
        )


def _size(output: str) -> tuple[int, int]:
    video = probe_mod.probe_media(project.PROJECT_ROOT / output)["video"][0]
    return video["width"], video["height"]


def _has_bars(output: str) -> bool:
    """True when any edge of the first frame is not white."""
    raw = project.OUTPUT_DIR / "___up.raw"
    runner.run_ffmpeg(
        ["-v", "error", "-y", "-i", str(project.PROJECT_ROOT / output),
         "-frames:v", "1", "-pix_fmt", "gray", "-f", "rawvideo", str(raw)],
        timeout=60,
    )
    data = raw.read_bytes()
    raw.unlink()
    width, height = _size(output)
    assert len(data) == width * height
    return min(data) < 200


def test_media_info_gives_the_size_as_shown(call) -> None:
    video = call("get_media_info", {"path": UPRIGHT})["video"][0]
    assert (video["width"], video["height"], abs(video["rotation"])) == (W, H, 90)


@pytest.mark.parametrize(
    ("tool", "arguments", "size"),
    [
        ("wipe_video", {"outgoing": UPRIGHT, "incoming": UPRIGHT, "duration": 0.5}, (W, H)),
        # Joins that must not be copied without encoding.
        ("concatenate_videos", {"inputs": [UPRIGHT, UPRIGHT_FILE]}, (W, H)),
        ("concatenate_videos", {"inputs": [UPRIGHT, OTHER_WAY]}, (W, H)),
        ("concatenate_videos", {"inputs": [UPRIGHT, UPRIGHT]}, (W, H)),
        ("apply_pixelate", {"input": UPRIGHT}, (W, H)),
        (
            "crop_video",
            {"input": UPRIGHT, "x": 0, "y": 100, "width": 100, "height": 200},
            (100, 200),
        ),
        (
            "blur_region",
            {"input": UPRIGHT, "x": 10, "y": 250, "width": 40, "height": 40},
            (W, H),
        ),
    ],
)
def test_keeps_its_shape(call, request, tool, arguments, size) -> None:
    label = "".join(c if c.isalnum() else "_" for c in request.node.callspec.id)
    payload = call(tool, {**arguments, "output_name": f"___up_{label}.mp4"})
    assert _size(payload["output"]) == size
    assert not _has_bars(payload["output"])


def test_different_rotations_are_encoded(call) -> None:
    payload = call(
        "concatenate_videos",
        {"inputs": [UPRIGHT, OTHER_WAY], "output_name": "___up_mixed.mp4"},
    )
    assert payload["method"] == "re-encode"


def test_timeline(call) -> None:
    name = "___up_project"
    call("create_timeline_project", {"name": name})
    for frames in (0, 5):
        call(
            "add_timeline_clip",
            {"name": name, "path": UPRIGHT, "source_in_frame": frames},
        )
    for tool, arguments in (
        ("render_composite", {}),
        ("build_timeline", {"clip_ids": ["clip_1", "clip_2"]}),
    ):
        payload = call(tool, {"name": name, **arguments})
        assert _size(payload["output"]) == (W, H), tool
        assert not _has_bars(payload["output"]), tool


def test_placed_on_a_wide_video(call) -> None:
    name = "___up_layout"
    call("create_timeline_project", {"name": name})
    track = call("add_timeline_track", {"name": name, "kind": "video"})["track"]["id"]
    call("add_timeline_clip", {"name": name, "path": WIDE})
    call("add_timeline_clip", {"name": name, "path": UPRIGHT, "track": track})
    call(
        "set_timeline_clip_layout",
        {"name": name, "clip_id": "clip_2", "position": "left", "width": 0.25},
    )
    payload = call("render_composite", {"name": name})
    assert _size(payload["output"]) == (H, W)
    assert not _has_bars(payload["output"])
