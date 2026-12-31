"""Sound that does not cover the whole picture must stay in sync.

The clips last 3 s. The sound of one plays from 1 s to the end, and that of the
other stops at 2 s. Every tool that
changes the timing of sound must keep it with the picture.
"""

from __future__ import annotations

import array

import pytest

from video_editor import project
from video_editor.tools import runner

LATE = "input/footage/___ls_late.mp4"
EARLY = "input/footage/___ls_early.mp4"  # its sound stops early
QUIET = "input/footage/___ls_quiet.mp4"


@pytest.fixture(scope="module", autouse=True)
def clips(media) -> None:
    picture = ["-f", "lavfi", "-i", "color=c=red:s=160x120:r=25:d=3"]
    codecs = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac"]
    media.generate(
        [*picture, "-itsoffset", "1", "-f", "lavfi", "-i", "sine=440:d=2", *codecs],
        dest="footage", name="___ls_late.mp4", timeout=60,
    )
    media.generate(
        [*picture, "-f", "lavfi", "-i", "sine=1760:d=2", *codecs],
        dest="footage", name="___ls_early.mp4", timeout=60,
    )
    media.generate(
        [*picture, "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=3", *codecs],
        dest="footage", name="___ls_quiet.mp4", timeout=60,
    )


def _heard(output: str) -> list[bool]:
    """Whether there is sound in each tenth of a second of *output*."""
    raw = project.OUTPUT_DIR / "___ls.raw"
    try:
        runner.run_ffmpeg(
            ["-v", "error", "-y", "-i", str(project.PROJECT_ROOT / output),
             "-af", "aresample=8000:async=1:first_pts=0", "-ac", "1",
             "-f", "s16le", str(raw)],
            timeout=60,
        )
        samples = array.array("h", raw.read_bytes())
    finally:
        raw.unlink(missing_ok=True)
    return [
        max(map(abs, samples[i:i + 800])) > 300 for i in range(0, len(samples), 800)
    ]


@pytest.mark.parametrize(
    ("tool", "arguments", "start", "end"),
    [
        ("wipe_video", {"outgoing": LATE, "incoming": QUIET}, 1.0, 3.0),
        ("wipe_video", {"outgoing": QUIET, "incoming": LATE}, 3.0, 5.0),
        (
            "overlay_video",
            {"background": QUIET, "overlay": LATE, "audio_mode": "overlay"},
            1.0, 3.0,
        ),
        (
            "overlay_video",
            {"background": QUIET, "overlay": LATE, "audio_mode": "mix"},
            1.0, 3.0,
        ),
        (
            "overlay_video",
            {"background": LATE, "overlay": QUIET, "audio_mode": "mix"},
            1.0, 3.0,
        ),
        ("compose_media", {"input": LATE, "music": {"file": QUIET}}, 1.0, 3.0),
        ("set_speed", {"input": LATE, "factor": 2}, 0.5, 1.5),
        ("reverse_video", {"input": LATE}, 0.0, 2.0),
        (
            "combine_effects",
            {"input": LATE, "effects": [{"type": "speed", "factor": 2}]},
            0.5, 1.5,
        ),
        (
            "combine_effects",
            {"input": LATE, "effects": [{"type": "reverse"}]},
            0.0, 2.0,
        ),
        ("reverse_video", {"input": EARLY}, 1.0, 3.0),
        (
            "combine_effects",
            {
                "input": EARLY,
                "effects": [{"type": "speed", "factor": 2}, {"type": "reverse"}],
            },
            0.5, 1.5,
        ),
    ],
)
def test_stays_in_sync(call, request, tool, arguments, start, end) -> None:
    number = "".join(c if c.isalnum() else "_" for c in request.node.callspec.id)
    payload = call(tool, {**arguments, "output_name": f"___ls_{tool}_{number}.mp4"})
    _check(_heard(payload["output"]), start, end)


def test_build_timeline_with_trim(call) -> None:
    name = "___ls_project"
    call("create_timeline_project", {"name": name})
    call("add_timeline_clip", {"name": name, "path": LATE, "source_in_frame": 10})
    payload = call("build_timeline", {"name": name, "clip_ids": ["clip_1"]})
    _check(_heard(payload["output"]), 0.6, 2.6)


def _check(heard: list[bool], start: float, end: float) -> None:
    """Sound plays from *start* to *end*, give or take a tenth of a second."""
    first, last = round(start * 10), round(end * 10)
    assert not any(heard[:max(first - 1, 0)]), heard
    assert all(heard[first + 1:last - 1]) and len(heard) >= last - 1, heard
    assert not any(heard[last + 1:]), heard
