"""stabilize_video tests: shake that goes, motion that stays, and inputs.

Run: pytest tests/test_stabilize.py
"""

from __future__ import annotations

from pathlib import Path

import pytest

from video_editor import project
from video_editor.media import probe
from video_editor.tools import runner, stabilize

SHAKY = "input/footage/___stab_shaky.mp4"
STEADY = "input/footage/___stab_steady.mp4"
ODD = "input/footage/___stab_odd.mkv"
FLAT = "input/footage/___stab_flat.mp4"
SOUND = "input/resources/audio/___stab_sound.wav"

# A window that slides over a larger still picture, with and without shake.
PAN = "40+n"
SHAKE_X = "+7*sin(n*2.1)+4*sin(n*3.7)"
SHAKE_Y = "+6*sin(n*2.6)+4*sin(n*1.7)"


@pytest.fixture(scope="module", autouse=True)
def clips(media) -> None:
    def picture(path: str, x: str, y: str, size: str, pixels: str) -> None:
        media.generate(
            ["-f", "lavfi", "-i",
             # Blurred noise: detail everywhere, and nothing that repeats.
             "nullsrc=size=600x440:rate=25:duration=3,"
             # (random() repeats itself in every thread of the filter.)
             "geq=lum='mod(abs(sin(X*12.9898+Y*78.233)*43758.5453),1)*255'"
             ":cb=128:cr=128,"
             "trim=end_frame=1,gblur=sigma=4,eq=contrast=6,"
             "loop=loop=74:size=1,setpts=N/25/TB,"
             f"crop={size}:x='{x}':y='{y}':exact=1",
             "-f", "lavfi", "-i", "sine=440:duration=3",
             "-c:v", "libx264", "-crf", "12", "-pix_fmt", pixels,
             "-c:a", "aac", "-aac_coder", "twoloop"],
            dest="footage", name=Path(path).name, timeout=60,
        )

    picture(SHAKY, PAN + SHAKE_X, "50" + SHAKE_Y, "480:320", "yuv420p")
    picture(STEADY, PAN, "50", "480:320", "yuv420p")
    picture(ODD, PAN + SHAKE_X, "50" + SHAKE_Y, "321:241", "yuv444p")
    media.generate(
        ["-f", "lavfi", "-i", "color=gray:size=320x240:rate=25:duration=1",
         "-pix_fmt", "yuv420p"],
        dest="footage", name=Path(FLAT).name, timeout=60,
    )
    media.generate(["-f", "lavfi", "-i", "sine=440:duration=1"],
                   dest="audio", name=Path(SOUND).name, timeout=60)


def _summary(relative: str) -> dict:
    return probe.probe_media(project.PROJECT_ROOT / relative)


def test_shake_goes_and_the_rest_stays(call) -> None:
    payload = call("stabilize_video", {"input": SHAKY})
    assert payload["output"] == "output/___stab_shaky_stabilized.mp4"
    assert payload["shake_before"] > 1
    assert payload["shake_after"] < payload["shake_before"] / 10

    before, after = _summary(SHAKY), _summary(payload["output"])
    assert (after["video"][0]["width"], after["video"][0]["height"]) == (480, 320)
    assert after["video"][0]["fps"] == before["video"][0]["fps"]
    assert after["audio"]
    assert after["format"]["duration_seconds"] == pytest.approx(3, abs=0.1)


def test_reported_shake_is_that_of_the_result(call) -> None:
    first = call("stabilize_video", {"input": SHAKY, "output_name": "___stab_1.mp4"})
    again = call("stabilize_video", {
        "input": first["output"], "output_name": "___stab_2.mp4",
    })
    assert again["shake_before"] == pytest.approx(first["shake_after"], abs=0.1)


def test_steady_pan_counts_as_no_shake(call) -> None:
    payload = call("stabilize_video", {"input": STEADY})
    assert payload["shake_before"] < 0.1
    assert payload["shake_after"] < 0.1


def test_max_zoom_limits_the_correction(call) -> None:
    payload = call("stabilize_video", {
        "input": SHAKY, "max_zoom": 1, "output_name": "___stab_limited.mp4",
    })
    # One pixel of correction cannot remove shake of about ten.
    assert payload["shake_after"] > payload["shake_before"] / 2


def test_odd_size(call) -> None:
    # The filter aborts on odd sizes, so one pixel is trimmed.
    payload = call("stabilize_video", {"input": ODD})
    video = _summary(payload["output"])["video"][0]
    assert (video["width"], video["height"]) == (320, 240)
    assert payload["shake_after"] < payload["shake_before"] / 3


def test_picture_without_detail(call) -> None:
    payload = call("stabilize_video", {"input": FLAT})
    assert payload["shake_before"] == payload["shake_after"] == 0


def test_build_without_the_filters(call_error, monkeypatch) -> None:
    monkeypatch.setattr(
        stabilize, "_run_ffmpeg_or_raise", lambda argv: "Unknown filter"
    )
    assert "libvidstab" in call_error("stabilize_video", {
        "input": SHAKY, "output_name": "___stab_none.mp4",
    })


@pytest.mark.parametrize("args, message", [
    ({"input": SOUND}, "no picture"),
    ({"input": SHAKY, "smoothness": 0}, "smoothness must be between"),
    ({"input": SHAKY, "max_zoom": 60}, "max_zoom must be between"),
])
def test_rejected(call_error, args, message) -> None:
    text = call_error("stabilize_video", args)
    assert message in text, text
