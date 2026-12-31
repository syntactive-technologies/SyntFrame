"""Music ducking tests: detection, the gain curve, and complete renders.

Run: pytest tests/test_ducking.py
"""

from __future__ import annotations

import array
import math
from pathlib import Path
from typing import Any

import pytest

from video_editor import project
from video_editor.tools import ducking, runner

TALK = "input/footage/___duck_talk.mkv"
SILENT = "input/footage/___duck_silent.mkv"
MUTE = "input/footage/___duck_mute.mkv"
MUSIC = "input/resources/audio/___duck_music.wav"
STEREO = "input/resources/audio/___duck_stereo.wav"
MUSIC_HZ = 3000


@pytest.fixture(scope="module", autouse=True)
def clips(media) -> None:
    """8 s of footage: a 440 Hz "voice" at 2-3 s and 3.5-4.5 s over faint noise."""
    picture = ["-f", "lavfi", "-i", "testsrc=duration=8:size=160x120:rate=25"]
    encode = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le"]
    voice = "0.4*sin(2*PI*440*t)*(between(t,2,3)+between(t,3.5,4.5))"
    for path, audio in (
        (TALK, f"aevalsrc='{voice}+0.002*(random(0)-0.5)':d=8:s=48000"),
        (SILENT, "anullsrc=d=8:r=48000"),
    ):
        media.generate(
            [*picture, "-f", "lavfi", "-i", audio, *encode],
            dest="footage", name=Path(path).name, timeout=120,
        )
    media.generate([*picture, *encode], dest="footage", name=Path(MUTE).name,
                   timeout=120)
    # Shorter than the video, so the track also loops while it is ducked.
    tone = f"0.4*sin(2*PI*{MUSIC_HZ}*t)"
    for path, source in (
        (MUSIC, f"aevalsrc='{tone}':d=5:s=48000"),
        (STEREO, f"aevalsrc='{tone}|{tone}':d=5:s=44100"),
    ):
        media.generate(["-f", "lavfi", "-i", source], dest="audio",
                       name=Path(path).name, timeout=120)


def _music_levels(relative: str) -> list[float]:
    """Level of the music tone alone, in dB, for every 0.1 s of a render."""
    source = project.PROJECT_ROOT / relative
    raw_path = source.with_suffix(".pcm")
    try:
        runner.run_ffmpeg(
            ["-hide_banner", "-loglevel", "error", "-i", str(source), "-map",
             "0:a:0", "-ac", "1", "-ar", "48000", "-f", "s16le", str(raw_path)],
            timeout=60,
        )
        samples = array.array("h", raw_path.read_bytes())
    finally:
        raw_path.unlink(missing_ok=True)
    step = 2 * math.pi * MUSIC_HZ / 48000
    levels = []
    for offset in range(0, len(samples) - 4799, 4800):
        real = sum(samples[offset + i] * math.cos(step * i) for i in range(4800))
        imag = sum(samples[offset + i] * math.sin(step * i) for i in range(4800))
        levels.append(20 * math.log10(max(math.hypot(real, imag) / 2400, 1)))
    return levels


def _render(call, name: str, source: str = TALK, **music: Any) -> dict[str, Any]:
    return call("compose_media", {
        "input": source, "output_name": name,
        "music": {"file": MUSIC, **music},
    })


@pytest.mark.parametrize("music", [MUSIC, STEREO])
def test_music_drops_by_the_requested_amount(call, music) -> None:
    name = Path(music).stem
    payload = _render(call, f"{name}_12.mp4", file=music, duck_db=12)
    plain = _music_levels(_render(call, f"{name}_off.mp4", file=music)["output"])
    ducked = _music_levels(payload["output"])
    change = [b - a for a, b in zip(plain, ducked)]
    assert len(change) >= 79
    # Untouched before and after; already down when the voice starts, and
    # still down in the half-second pause at 3-3.5 s.
    assert all(abs(x) < 0.5 for x in change[1:16] + change[55:78]), change
    assert all(abs(x + 12) < 0.7 for x in change[20:45]), change
    assert payload["music_ducked_seconds"] == pytest.approx(2.5, abs=0.11)


def test_ducking_with_track_offset_and_late_music(call) -> None:
    options = {"start": 1.0, "start_in_track": 2.0}
    plain = _music_levels(_render(call, "___duck_late_off.mp4", **options)["output"])
    ducked = _music_levels(
        _render(call, "___duck_late.mp4", duck_db=6, **options)["output"]
    )
    assert max(ducked[0:9]) < 20
    # The curve follows the video's time, not the music's.
    assert all(abs(b - a + 6) < 0.7 for a, b in zip(plain[20:45], ducked[20:45]))


def test_silent_video_leaves_the_music_alone(call) -> None:
    payload = _render(call, "___duck_none.mp4", source=SILENT, duck_db=12)
    assert payload["music_ducked_seconds"] == 0


@pytest.mark.parametrize("source, music, message", [
    (TALK, {"duck_db": -1}, "between 0 and 40"),
    (TALK, {"duck_db": 41}, "between 0 and 40"),
    (TALK, {"duck_db": "12"}, "number of decibels"),
    (TALK, {"duck_db": True}, "number of decibels"),
    (TALK, {"duck_db": 12, "mode": "replace"}, "needs mode 'mix'"),
    (MUTE, {"duck_db": 12}, "has no audio"),
])
def test_rejected(call_error, source, music, message) -> None:
    text = call_error("compose_media", {
        "input": source, "music": {"file": MUSIC, **music},
        "output_name": "___duck_bad.mp4",
    })
    assert message in text, text


def test_detection() -> None:
    def ranges(*parts: tuple[float, float]) -> list[tuple[float, float]]:
        return ducking._loud_ranges(
            [10 ** (db / 10) for seconds, db in parts for _ in range(round(seconds * 20))]
        )

    assert ranges((5, -80)) == []
    # A little speech in a long recording with room noise.
    assert ranges((60, -50), (3, -20), (60, -50)) == [pytest.approx((60, 63))]
    # Short pauses are bridged, long ones are not, and clicks are ignored.
    assert ranges((1, -20), (1.4, -80), (1, -20)) == [pytest.approx((0, 3.4))]
    assert len(ranges((1, -20), (1.7, -80), (1, -20))) == 2
    assert ranges((1, -20), (3, -80), (0.05, -20), (3, -80)) == [pytest.approx((0, 1))]


def test_gain_curve_is_smooth_and_exact() -> None:
    curve = ducking.gain_curve([(1.0, 2.0), (3.9, 9.0)], 20, 4.0)
    assert len(curve) == 4000
    assert curve[0] == curve[699] == curve[2801] == 32767
    assert set(curve[1000:2000]) == {3277}
    assert max(abs(a - b) for a, b in zip(curve, curve[1:])) < 300
