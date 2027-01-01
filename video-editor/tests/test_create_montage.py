"""Tests for ``create_montage`` and the beat tracker."""

from __future__ import annotations

import array
import math
import random
import wave
from typing import Any

import pytest

from video_editor import project
from video_editor.media import beats as beat_finder
from video_editor.tools import montage, runner

F = "input/footage/___mo_"
RED, GREEN, BLUE, SCENES = (f"{F}{n}.mp4" for n in ("red", "green", "blue", "scenes"))
AUDIO = "input/resources/audio/___mo_"
SONG, TALK, MUTE = f"{AUDIO}song.wav", f"{AUDIO}talk.wav", f"{F}mute.mp4"
RATE = 22050
TEMPO, START = 117.0, 0.7


def _song(path, tempo: float, seconds: float, drift: float = 0.0) -> list[float]:
    """Kick, snare and a hi-hat that also plays between the beats."""
    dice = random.Random(1)
    sound = array.array("h", bytes(2 * int(RATE * seconds)))

    def hit(time: float, pitch: float | None, loud: int, decay: float) -> None:
        first = int(time * RATE)
        for step in range(min(int(5 * decay * RATE), len(sound) - first)):
            wave_form = (
                math.sin(2 * math.pi * pitch * step / RATE) if pitch
                else dice.uniform(-1, 1)
            )
            value = loud * math.exp(-step / (decay * RATE)) * wave_form
            total = sound[first + step] + int(value)
            sound[first + step] = max(-32768, min(32767, total))

    beats, time = [], START
    while time < seconds - 0.5:
        number = len(beats)
        beats.append(time)
        step = 60 / (tempo * (1 + drift * time / seconds))
        if number % 2 == 0:
            hit(time, 70, 20000 if number % 4 == 0 else 13000, 0.05)
        else:
            hit(time, None, 9000, 0.04)
        hit(time + step / 2, None, 2500, 0.01)
        time += step
    with wave.open(str(path), "wb") as file:
        file.setparams((1, 2, RATE, 0, "NONE", ""))
        file.writeframes(sound.tobytes())
    return beats


@pytest.fixture(scope="module", autouse=True)
def files(media) -> list[float]:
    def make(name, source, *options):
        media.generate(
            ["-f", "lavfi", "-i", source, *options, "-pix_fmt", "yuv420p",
             "-c:v", "libx264"], dest="footage", name=f"___mo_{name}.mp4", timeout=60,
        )

    make("red", "color=red:s=640x360:r=25:d=6")
    make("green", "color=lime:s=360x640:r=30:d=5")
    make("blue", "color=blue:s=1280x720:r=60000/1001:d=7", "-colorspace", "bt709",
         "-color_primaries", "bt709", "-color_trc", "bt709")
    make("mute", "color=gray:s=320x180:r=25:d=3")
    make("scenes", "color=red:s=320x180:r=25:d=3[a];color=lime:s=320x180:r=25:d=3[b];"
         "color=blue:s=320x180:r=25:d=3[c];[a][b][c]concat=n=3")
    media.generate(
        ["-f", "lavfi", "-i", "anoisesrc=d=20:c=pink:a=0.3:seed=1", "-ar", "22050"],
        dest="audio", name="___mo_talk.wav", timeout=60,
    )
    return _song(project.PROJECT_ROOT / SONG, TEMPO, 24)


def _colours(output: str) -> str:
    """The strongest colour of every frame, as r, g or b."""
    raw = project.OUTPUT_DIR / "___mo.raw"
    try:
        runner.run_ffmpeg(
            ["-v", "error", "-y", "-i", str(project.PROJECT_ROOT / output),
             "-vf", "scale=2:2:flags=area", "-fps_mode", "passthrough",
             "-pix_fmt", "rgb24", "-f", "rawvideo", str(raw)], timeout=60,
        )
        data = raw.read_bytes()
    finally:
        raw.unlink(missing_ok=True)
    return "".join(
        "rgb"[max(range(3), key=lambda c: data[i + c])] for i in range(0, len(data), 12)
    )


def test_clips_change_on_the_beat(call, files) -> None:
    result = call("create_montage", {
        "clips": [RED, GREEN, BLUE], "music": SONG, "beats_per_clip": 2, "duration": 12,
    })
    assert result["output"] == "output/___mo_song_montage.mp4"
    assert result["bpm"] == pytest.approx(TEMPO, abs=0.5)
    assert result["beats_clear"] is True
    assert (result["width"], result["height"]) == (640, 360)
    assert result["output_fps"] == 25
    assert result["output_duration_seconds"] == pytest.approx(12, abs=0.6)
    colours = _colours(result["output"])
    assert len(colours) == round(result["output_duration_seconds"] * 25)
    cuts = [i for i in range(1, len(colours)) if colours[i] != colours[i - 1]]
    assert [colours[i] for i in (0, *cuts)] == list("rgb" * 4)
    for cut, shot in zip((0, *cuts), result["shots"]):
        assert shot["time"] == pytest.approx(cut / 25, abs=0.001)
        heard = result["music_start"] + cut / 25
        # Half a frame, and the precision of the beats.
        assert min(abs(heard - beat) for beat in files) < 0.035
    assert [shot["input"] for shot in result["shots"][:3]] == [RED, GREEN, BLUE]


def test_shape_start_and_intro(call, files) -> None:
    result = call("create_montage", {
        "clips": [{"input": BLUE, "start": 2}, RED], "music": SONG, "duration": 6,
        "music_start": 5, "aspect": "9:16", "resolution": 240,
        "output_name": "___mo_tall.mp4",
    })
    assert (result["width"], result["height"]) == (240, 426)
    assert result["music_start"] >= 5
    assert result["output_fps"] == pytest.approx(59.94, abs=0.01)
    blue = [s["source_start"] for s in result["shots"] if s["input"] == BLUE]
    assert blue[0] == 2
    assert blue[1] == pytest.approx(4.05, abs=0.1), "continues where it stopped"
    assert result["output_duration_seconds"] == pytest.approx(6, abs=1.1)


def test_shots_avoid_the_cuts_in_the_footage(call) -> None:
    result = call("create_montage", {
        "clips": [SCENES], "music": SONG, "duration": 8, "output_name": "___mo_sc.mp4",
    })
    assert result["shot_count"] == 4
    colours = _colours(result["output"])
    frames = [round(shot["time"] * 25) for shot in result["shots"]] + [len(colours)]
    for first, last in zip(frames, frames[1:]):
        assert len(set(colours[first:last])) == 1


def test_without_a_clear_beat(call) -> None:
    result = call("create_montage", {
        "clips": [RED], "music": TALK, "duration": 4, "output_name": "___mo_noise.mp4",
    })
    assert result["beats_clear"] is False


@pytest.mark.parametrize("tempo, drift", [(75, 0), (92, 0), (128, 0), (100, 0.06)])
def test_finds_every_beat(tmp_path, tempo, drift) -> None:
    path = tmp_path / "song.wav"
    beats = _song(path, tempo, 20, drift)
    found = montage.find_music_beats(path, 0, 20)
    assert len(found.times) == pytest.approx(len(beats), abs=1)
    for time in found.times:
        assert min(abs(time - beat) for beat in beats) < 0.02
    assert found.clarity > montage._UNCLEAR
    later = montage.find_music_beats(path, 6, 14)
    assert later.times[0] >= 6
    assert min(abs(later.times[3] - beat) for beat in beats) < 0.02


def test_silence_has_no_beats() -> None:
    samples = array.array("h", bytes(2 * len(beat_finder.BANDS) * RATE * 10))
    assert beat_finder.find_beats(samples) is None
    assert beat_finder.find_beats(samples[:4000]) is None


def test_cut_times() -> None:
    beats = [float(number) for number in range(20)]
    assert montage.cut_times(beats, 1, 4, 9) == [1, 5, 9]
    assert montage.cut_times(beats, 0, 4, 1) == [0, 4], "at least one shot"
    assert montage.cut_times(beats, 2, 4, 100) == [2, 6, 10, 14, 18]
    assert montage.cut_times(beats[:4], 0, 4, 10) == []


def test_starts_do_not_overlap() -> None:
    clip = montage.Clip(project.PROJECT_ROOT, {}, 10.0, None, (4.0,))
    starts = sorted(montage.choose_starts(clip, [2.0] * 3))
    assert all(b - a >= 2 - 1e-9 for a, b in zip(starts, starts[1:]))
    assert all(start + 2 <= 4 or start >= 4 for start in starts)
    # More shots than there is room for: parts are used again.
    again = montage.choose_starts(clip, [3.0] * 8)
    assert all(0 <= start <= 7 for start in again)
    chosen = montage.Clip(project.PROJECT_ROOT, {}, 10.0, 5.0)
    assert montage.choose_starts(chosen, [2.0] * 3) == [5.0, 7.0, 5.0]


@pytest.mark.parametrize("args, message", [
    ({"clips": []}, "1 to 50"),
    ({"clips": [5]}, "clips[0]"),
    ({"clips": [{"input": RED, "end": 3}]}, "unknown fields: end"),
    ({"clips": [{"input": RED, "start": 9}]}, "past the end"),
    ({"clips": [SONG]}, "no picture"),
    ({"music": MUTE}, "no sound"),
    ({"music_start": 99}, "past the end"),
    ({"beats_per_clip": 0}, "beats_per_clip"),
    ({"beats_per_clip": 32, "music_start": 10}, "too few beats"),
    ({"clips": [MUTE], "beats_per_clip": 8}, "fewer beats_per_clip"),
    ({"aspect": "wide"}, "aspect"),
    ({"resolution": 100}, "resolution"),
    ({"duration": 0}, "duration"),
])
def test_rejected(call_error, args: dict[str, Any], message: str) -> None:
    error = call_error("create_montage", {
        "clips": [RED], "music": SONG, "output_name": "___mo_bad.mp4", **args
    })
    assert message in error
    assert not (project.OUTPUT_DIR / "___mo_bad.mp4").exists()
