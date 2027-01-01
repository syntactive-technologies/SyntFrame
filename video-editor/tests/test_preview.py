"""``render_composite`` with preview=true: small, fast, and otherwise the same."""

from __future__ import annotations

import pytest

from video_editor import project
from video_editor.media import probe
from video_editor.tools import runner

F = "input/footage/___pv_"
STILL = "input/resources/images/___pv_still.png"
W, H = 320, 180  # the size at which frames are compared


@pytest.fixture(scope="module", autouse=True)
def files(media) -> None:
    # Blurred, since shrinking changes hard edges a lot.
    for name, source in (
        ("a", "testsrc2=s=1280x720:r=25:d=2,gblur=sigma=12"),
        ("b", "color=0x804020:s=1280x720:r=25:d=2"),
    ):
        media.generate(
            ["-f", "lavfi", "-i", source, "-f", "lavfi", "-i",
             "sine=440:d=2", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-crf", "12"],
            dest="footage", name=f"___pv_{name}.mp4", timeout=60,
        )
    media.generate(
        ["-f", "lavfi", "-i", "color=0x20A040:s=300x200", "-frames:v", "1"],
        dest="images", name="___pv_still.png", timeout=60,
    )


@pytest.fixture
def film(call, request) -> str:
    """Two clips with a transition, a still in the corner, and a title."""
    name = f"___pv_{request.node.name}"[:40].replace("[", "_").replace("]", "")
    call("create_timeline_project", {"name": name})
    clips = [
        call("add_timeline_clip", {"name": name, "path": f"{F}{clip}.mp4",
                                   "start_frame": start})["clip"]["id"]
        for clip, start in (("a", 0), ("b", 50))
    ]
    call("set_timeline_transition", {"name": name, "clip_id": clips[1],
                                     "transition": "fade", "duration_frames": 10})
    track = call("add_timeline_track", {"name": name, "kind": "video"})["track"]["id"]
    still = call("add_timeline_clip", {
        "name": name, "path": STILL, "start_frame": 10, "track": track,
        "duration_frames": 60,
    })["clip"]["id"]
    call("set_timeline_clip_layout", {"name": name, "clip_id": still,
                                      "position": "top-right", "width": 0.25})
    call("set_timeline_title", {
        "name": name, "text": "A title that takes more than one line here",
        "start_frame": 5, "duration_frames": 70, "background": "#000080",
        "position": "bottom-left",
    })
    return name


def _frame(output: str, number: int) -> bytes:
    raw = project.OUTPUT_DIR / "___pv.raw"
    try:
        runner.run_ffmpeg(
            ["-v", "error", "-y", "-i", str(project.PROJECT_ROOT / output), "-vf",
             # As a player does: a big picture without a tag is BT.709.
             f"select='eq(n,{number})',setparams=colorspace=bt709,"
             f"scale={W}:{H}:flags=area,format=rgb24",
             "-frames:v", "1", "-f", "rawvideo", str(raw)], timeout=60,
        )
        return raw.read_bytes()
    finally:
        raw.unlink(missing_ok=True)


def test_looks_like_the_full_render(call, film) -> None:
    full = call("render_composite", {"name": film})
    small = call("render_composite", {"name": film, "preview": True})
    assert small["preview"] is True and "preview" not in full
    assert small["output"] == f"output/{film}_preview1.mp4"
    plans = [
        (r["plan"]["output_width"], r["plan"]["output_height"]) for r in (full, small)
    ]
    assert plans == [(1280, 720), (640, 360)]
    assert small["output_duration_seconds"] == full["output_duration_seconds"]
    assert small["output_fps"] == full["output_fps"]
    summary = probe.probe_media(project.PROJECT_ROOT / small["output"])
    video = summary["video"][0]
    assert (video["width"], video["height"]) == (640, 360)
    assert video["color_space"] == "bt709", "or players show other colours"
    assert summary["audio"]
    # The title and the still can be a pixel off: FFmpeg puts layers on even
    # pixels, which are further apart in a small picture. Frame 50 is in the
    # transition, and frame 80 has only the second clip.
    for number, limit in ((30, 6), (50, 6), (80, 2)):
        a, b = _frame(full["output"], number), _frame(small["output"], number)
        assert len(a) == len(b) == W * H * 3
        assert sum(abs(x - y) for x, y in zip(a, b)) / len(a) < limit
    # In the middle of the still image: the same green.
    spot = (25 * W + int(W * 0.87)) * 3
    a, b = (_frame(r["output"], 30)[spot:spot + 3] for r in (full, small))
    assert max(abs(x - y) for x, y in zip(a, b)) <= 6


def test_previews_are_numbered_and_not_builds(call, film) -> None:
    names = [
        call("render_composite", {"name": film, "preview": True})["output"]
        for _ in range(2)
    ]
    assert names == [f"output/{film}_preview{number}.mp4" for number in (1, 2)]
    shown = call("get_timeline_project", {"name": film})
    assert "_preview1" not in str(shown)
    named = call("render_composite", {
        "name": film, "preview": True, "output_name": "___pv_mine.mp4"})
    assert named["output"] == "output/___pv_mine.mp4"


def test_small_projects_keep_their_size(call, media) -> None:
    media.generate(["-f", "lavfi", "-i", "color=gray:s=240x320:r=25:d=1", "-pix_fmt",
                    "yuv420p"], dest="footage", name="___pv_small.mp4", timeout=60)
    call("create_timeline_project", {"name": "___pv_small"})
    call("add_timeline_clip", {"name": "___pv_small", "path": f"{F}small.mp4",
                               "start_frame": 0})
    plan = call("render_composite", {"name": "___pv_small", "preview": True})["plan"]
    assert (plan["output_width"], plan["output_height"]) == (240, 320)


def test_colours_without_a_tag(call) -> None:
    """Players go by the size then, so the small picture has to say it."""
    call("create_timeline_project", {"name": "___pv_plain"})
    call("add_timeline_clip", {"name": "___pv_plain", "path": f"{F}b.mp4",
                               "start_frame": 0})
    output = call("render_composite", {"name": "___pv_plain", "preview": True})["output"]
    video = probe.probe_media(project.PROJECT_ROOT / output)["video"][0]
    assert video["color_space"] == "bt709"
