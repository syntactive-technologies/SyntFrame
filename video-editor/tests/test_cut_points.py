"""find_cut_points tests: shot changes, pauses, and inputs missing one of them.

Run: pytest tests/test_cut_points.py
"""

from __future__ import annotations

from pathlib import Path

import pytest

SHOTS = "input/footage/___cut_shots.mkv"
ONE_SHOT = "input/footage/___cut_one.mkv"
VOICE = "input/resources/audio/___cut_voice.wav"
STILL = "input/resources/images/___cut_still.png"


@pytest.fixture(scope="module", autouse=True)
def clips(media) -> None:
    """Three shots at 30 fps (cuts at 2 s and 3.5 s), and a voice with pauses."""
    # The last two shots look alike: the hard case for the threshold.
    shots = (
        "testsrc2=s=320x180:r=30:d=2,setsar=1[a];"
        "gradients=s=320x180:r=30:d=1.5:c0=0x223344:c1=0x556677:seed=1,setsar=1[b];"
        "gradients=s=320x180:r=30:d=2.5:c0=0x334433:c1=0x667766:seed=2,setsar=1[c];"
        "[a][b][c]concat=n=3,format=yuv420p[v]"
    )
    # Sound at 1-2 s, 2.3-3 s and 4-5 s, over faint noise.
    voice = (
        "aevalsrc='0.4*sin(2*PI*440*t)*(between(t,1,2)+between(t,2.3,3)"
        "+between(t,4,5))+0.002*(random(0)-0.5)':d=6:s=48000"
    )
    media.generate(
        ["-filter_complex", f"{shots};{voice}[s]", "-map", "[v]", "-map", "[s]",
         "-c:v", "libx264", "-c:a", "pcm_s16le"],
        dest="footage", name=Path(SHOTS).name, timeout=60,
    )
    # One shot that moves and then fades to black.
    media.generate(
        ["-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=3", "-vf",
         "fade=out:st=2:d=0.8", "-c:v", "libx264", "-pix_fmt", "yuv420p"],
        dest="footage", name=Path(ONE_SHOT).name, timeout=60,
    )
    media.generate(["-f", "lavfi", "-i", voice], dest="audio",
                   name=Path(VOICE).name, timeout=60)
    media.generate(["-f", "lavfi", "-i", "testsrc2=s=64x64", "-frames:v", "1"],
                   dest="images", name=Path(STILL).name, timeout=60)


def _spans(payload) -> list[tuple[float, float]]:
    return [(pause["start"], pause["end"]) for pause in payload["pauses"]]


def test_finds_shot_changes_and_pauses(call) -> None:
    payload = call("find_cut_points", {"path": SHOTS})
    assert [(c["time"], c["frame"]) for c in payload["scene_changes"]] == [
        (2.0, 60), (3.5, 105),
    ], payload
    assert payload["scene_change_count"] == 2
    # The 0.3 s gap is too short to report by default.
    spans = _spans(payload)
    assert len(spans) == payload["pause_count"] == 3
    for span, expected in zip(spans, [(0, 1), (3, 4), (5, 6)]):
        assert span == pytest.approx(expected, abs=0.06)
    assert payload["truncated"] is False


def test_frame_number_when_the_picture_starts_late(call, media) -> None:
    # Common after joining clips: the picture starts a little after 0. Rounding
    # would give frame 26, and a timeline trim at 26/25 s skips the first frame.
    media.generate(
        ["-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=1", "-f", "lavfi", "-i",
         "color=white:s=320x180:r=25:d=1", "-f", "lavfi", "-i", "anullsrc=d=2",
         "-filter_complex",
         "[0]setsar=1[a];[1]setsar=1[b];[a][b]concat=n=2,format=yuv420p,"
         "settb=1/1000,setpts=PTS+21[v]",
         "-map", "[v]", "-map", "2:a", "-fps_mode", "passthrough",
         "-enc_time_base:v", "1/1000", "-c:v", "libx264", "-c:a", "pcm_s16le"],
        dest="footage", name="___cut_late.mkv", timeout=60,
    )
    payload = call("find_cut_points", {"path": "input/footage/___cut_late.mkv"})
    (change,) = payload["scene_changes"]
    assert change["time"] == pytest.approx(1.021, abs=0.002)
    assert change["frame"] == 25


def test_min_pause(call) -> None:
    short = call("find_cut_points", {"path": VOICE, "min_pause": 0.25})
    assert short["pause_count"] == 4
    assert _spans(short)[1] == pytest.approx((2.0, 2.3), abs=0.06)
    assert call("find_cut_points", {"path": VOICE, "min_pause": 2})["pauses"] == []


def test_scene_threshold(call) -> None:
    payload = call("find_cut_points", {"path": SHOTS, "scene_threshold": 100})
    assert payload["scene_changes"] == []


def test_motion_and_fades_are_not_cuts(call) -> None:
    payload = call("find_cut_points", {"path": ONE_SHOT})
    assert payload["scene_changes"] == []
    assert payload["pauses"] is None and payload["pause_count"] is None


def test_audio_file_has_no_scene_changes(call) -> None:
    payload = call("find_cut_points", {"path": VOICE})
    assert payload["scene_changes"] is None
    assert payload["pause_count"] == 3


@pytest.mark.parametrize("args, message", [
    ({"path": SHOTS, "min_pause": 0.1}, "min_pause must be between"),
    ({"path": SHOTS, "scene_threshold": 0}, "scene_threshold must be between"),
    ({"path": STILL}, "known duration"),
    ({"path": "input/footage/nope.mp4"}, "not an existing file"),
])
def test_rejected(call_error, args, message) -> None:
    assert message in call_error("find_cut_points", args)
