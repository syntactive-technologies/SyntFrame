"""reduce_noise tests: how much noise goes, what stays, sync, and inputs.

Run: pytest tests/test_noise.py
"""

from __future__ import annotations

import array
import math
from pathlib import Path

import pytest

from video_editor import project
from video_editor.media import probe
from video_editor.tools import ducking, runner

HISS = "input/footage/___noise_hiss.mkv"
HUM = "input/resources/audio/___noise_hum.wav"
CLEAN = "input/resources/audio/___noise_clean.wav"
BUSY = "input/resources/audio/___noise_busy.wav"
LATE = "input/footage/___noise_late.mkv"
COVER = "input/resources/audio/___noise_cover.mp3"
MUTE = "input/footage/___noise_mute.mkv"
RATE = 48000

# A "voice" at 1-2 s and 3-4 s that changes pitch twice a second.
VOICE = (
    "0.3*sin(2*PI*t*(500+300*mod(floor(t*2),2)))"
    "*(between(t,1,2)+between(t,3,4))"
)
HUMMING = "0.03*(sin(2*PI*50*t)+sin(2*PI*150*t)/2+sin(2*PI*250*t)/3)"


@pytest.fixture(scope="module", autouse=True)
def clips(media) -> None:
    def audio(path: str, expression: str) -> None:
        media.generate(
            ["-f", "lavfi", "-i", f"aevalsrc='{expression}':d=5:s={RATE}"],
            dest="audio", name=Path(path).name, timeout=60,
        )

    picture = ["-f", "lavfi", "-i", "testsrc=duration=5:size=160x120:rate=25"]
    media.generate(
        [*picture, "-f", "lavfi", "-i",
         f"aevalsrc='{VOICE}+0.06*(random(0)-0.5)':d=5:s={RATE}",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le"],
        dest="footage", name=Path(HISS).name, timeout=60,
    )
    media.generate([*picture, "-c:v", "libx264", "-pix_fmt", "yuv420p"],
                   dest="footage", name=Path(MUTE).name, timeout=60)
    # The sound starts 1 s after the picture: voice at 2-3 s and 4-5 s.
    media.generate(
        [*picture, "-itsoffset", "1", "-f", "lavfi", "-i",
         f"aevalsrc='{VOICE}+0.06*(random(0)-0.5)':d=5:s={RATE}",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le"],
        dest="footage", name=Path(LATE).name, timeout=60,
    )
    media.generate(
        ["-f", "lavfi", "-i",
         f"aevalsrc='{VOICE}+0.06*(random(0)-0.5)':d=5:s={RATE}",
         "-f", "lavfi", "-i", "color=red:size=64x64:rate=1:duration=1",
         "-c:v", "mjpeg", "-disposition:v", "attached_pic"],
        dest="audio", name=Path(COVER).name, timeout=60,
    )
    audio(HUM, f"{VOICE}+{HUMMING}|{VOICE}+{HUMMING}")
    audio(CLEAN, VOICE)
    audio(BUSY, "0.3*sin(2*PI*440*t)")


def _samples(relative: str) -> array.array:
    source = project.PROJECT_ROOT / relative
    raw_path = source.with_suffix(".pcm")
    try:
        runner.run_ffmpeg(
            ["-hide_banner", "-loglevel", "error", "-i", str(source), "-map",
             "0:a:0", "-ac", "1", "-ar", str(RATE), "-f", "s16le", str(raw_path)],
            timeout=60,
        )
        return array.array("h", raw_path.read_bytes())
    finally:
        raw_path.unlink(missing_ok=True)


def _level(samples: array.array, start: float, end: float) -> float:
    part = samples[round(start * RATE):round(end * RATE)]
    return 10 * math.log10(max(sum(x * x for x in part) / len(part), 0.01))


@pytest.mark.parametrize("source, strength", [(HISS, 12), (HISS, 20), (HUM, 12)])
def test_noise_drops_and_the_voice_stays(call, source, strength) -> None:
    stem = f"{Path(source).stem}_{strength}"
    extension = ".mp4" if source == HISS else ".wav"
    payload = call("reduce_noise", {
        "input": source, "strength_db": strength, "output_name": stem + extension,
    })
    before, after = _samples(source), _samples(payload["output"])
    for pause in ((0.1, 0.9), (2.1, 2.9), (4.1, 4.8)):
        change = _level(after, *pause) - _level(before, *pause)
        assert -strength - 3 < change < -strength * 0.7, (pause, change)
    for voice in ((1.1, 1.9), (3.1, 3.9)):
        assert abs(_level(after, *voice) - _level(before, *voice)) < 0.5
    # -35 dB hiss: 0.06 wide and evenly spread is 0.06 / sqrt(12).
    if source == HISS:
        assert payload["noise_level_db"] == pytest.approx(-35.2, abs=0.5)


def test_sound_stays_in_sync(call) -> None:
    payload = call("reduce_noise", {
        "input": HISS, "output_name": "___noise_sync.mp4",
    })
    before, after = _samples(HISS), _samples(payload["output"])
    assert abs(len(after) - len(before)) <= 1024
    # The pitch changes at 1.5 s, so only the true offset lines up well. The
    # filter alone would be 1200 samples late.
    window = range(round(1.4 * RATE), round(1.6 * RATE), 3)
    scores = {
        lag: sum(before[i] * after[i + lag] for i in window)
        for lag in range(-1500, 1501, 4)
    }
    assert abs(max(scores, key=scores.__getitem__)) <= 4


def test_picture_is_copied(call) -> None:
    payload = call("reduce_noise", {"input": HISS})
    assert payload["output"] == "output/___noise_hiss_denoised.mp4"

    def picture(relative: str) -> str:
        return runner.run_ffmpeg([
            "-hide_banner", "-loglevel", "error", "-i",
            str(project.PROJECT_ROOT / relative), "-map", "0:v:0",
            "-f", "md5", "-",
        ], timeout=60)

    assert picture(payload["output"]) == picture(HISS)


def test_audio_file_keeps_its_channels_and_format(call) -> None:
    payload = call("reduce_noise", {"input": HUM, "output_name": "___noise.flac"})
    summary = probe.probe_media(project.PROJECT_ROOT / payload["output"])
    assert summary["video"] == []
    assert summary["audio"][0]["codec"] == "flac"
    assert summary["audio"][0]["channels"] == 2


def test_chosen_noise_sample(call) -> None:
    payload = call("reduce_noise", {
        "input": HISS, "noise_start": 0.2, "noise_end": 0.6,
        "output_name": "___noise_chosen.mp4",
    })
    assert payload["noise_sample"] == {"start": 0.2, "end": 0.6}
    before, after = _samples(HISS), _samples(payload["output"])
    assert _level(after, 2.1, 2.9) < _level(before, 2.1, 2.9) - 8


def test_sound_that_starts_later_than_the_picture(call) -> None:
    payload = call("reduce_noise", {"input": LATE})
    sample = payload["noise_sample"]
    assert 3 <= sample["start"] < sample["end"] <= 4 or sample["end"] <= 2, sample
    assert payload["noise_level_db"] == pytest.approx(-35.2, abs=0.5)
    after = _samples(payload["output"])
    assert _level(after, 2.1, 2.9) > 70 > 55 > _level(after, 1.1, 1.9)
    assert _level(after, 4.1, 4.9) > 70 > 55 > _level(after, 3.1, 3.9)


def test_shared_measurement_uses_the_time_of_the_file(call) -> None:
    pauses = call("find_cut_points", {"path": LATE})["pauses"]
    assert [round(pause["end"]) for pause in pauses[:2]] == [2, 4]
    onsets = call("analyze_audio", {"path": LATE})["onsets"]
    assert abs(onsets[0]["time"] - 2) < 0.15
    sounds = ducking.find_sound(project.PROJECT_ROOT / LATE, bridge=0.5)
    assert [(round(start), round(end)) for start, end in sounds] == [(2, 3), (4, 5)]


def test_audio_file_with_cover_art_stays_audio(call) -> None:
    payload = call("reduce_noise", {"input": COVER})
    assert payload["output"] == "output/___noise_cover_denoised.m4a"
    assert probe.probe_media(project.PROJECT_ROOT / payload["output"])["video"] == []


@pytest.mark.parametrize("args, message", [
    ({"input": MUTE}, "has no sound"),
    ({"input": BUSY}, "no pause to learn the noise from"),
    ({"input": CLEAN}, "no noticeable noise"),
    ({"input": HISS, "strength_db": 0}, "strength_db must be between"),
    ({"input": HISS, "noise_start": 1.0}, "go together"),
    ({"input": HISS, "noise_start": 2.0, "noise_end": 9.0}, "within the file"),
    ({"input": HISS, "noise_start": 2.0, "noise_end": 2.1}, "at least 0.3 s"),
    ({"input": HUM, "output_name": "___noise.txt"}, "unsupported audio extension"),
])
def test_rejected(call_error, args, message) -> None:
    text = call_error("reduce_noise", args)
    assert message in text, text
