"""Tests for ``remove_pauses``.

In the test clips the picture is white exactly while a tone plays, so after the
cuts both must still change at the same moments.
"""

from __future__ import annotations

import array
from fractions import Fraction

import pytest

from video_editor import project
from video_editor.media import probe as probe_mod
from video_editor.tools import pauses, runner

F = "input/footage/___rp_"
# Tones in the clip: 1-2 s, 4-5 s (soft), 5.4-6 s; the clip lasts 8 s.
TALK, NTSC, SOUND = f"{F}talk.mp4", f"{F}ntsc.mp4", f"{F}talk.wav"
STEADY, SILENT, MUTE = f"{F}steady.mp4", f"{F}silent.mp4", f"{F}mute.mp4"
RATE = 48000
W, H = 160, 120
_LEVEL = "(0.5*between(t,1,2)+0.05*between(t,4,5)+0.5*between(t,5.4,6))"
_LIGHT = "(between(T,1,1.999)+between(T,4,4.999)+between(T,5.4,5.999))"


@pytest.fixture(scope="module", autouse=True)
def clips(media) -> None:
    def make(name, level, rate="25", codecs=("-c:v", "libx264", "-c:a", "aac")):
        sound = [
            "-f", "lavfi", "-i",
            f"aevalsrc='{level}*sin(2*PI*440*t)+0.0005*sin(2*PI*97*t)':d=8:s={RATE}",
        ]
        picture = [
            "-f", "lavfi", "-i",
            f"color=black:s={W}x{H}:r={rate}:d=8,format=gray,geq='255*{_LIGHT}'",
            "-pix_fmt", "yuv420p",
        ]
        media.generate(
            [*sound, *(picture if codecs else []), *codecs],
            dest="footage", name=name, timeout=60,
        )

    make("___rp_talk.mp4", _LEVEL)
    make("___rp_ntsc.mp4", _LEVEL, "30000/1001")
    make("___rp_talk.wav", _LEVEL, codecs=())
    make("___rp_steady.mp4", "0.5")
    make("___rp_silent.mp4", "0")
    make("___rp_mute.mp4", "0", codecs=("-c:v", "libx264", "-an"))


def _raw(path: str, *arguments: str) -> bytes:
    raw = project.OUTPUT_DIR / "___rp.raw"
    try:
        runner.run_ffmpeg(
            ["-v", "error", "-y", "-i", str(project.PROJECT_ROOT / path),
             *arguments, str(raw)],
            timeout=60,
        )
        return raw.read_bytes()
    finally:
        raw.unlink(missing_ok=True)


def _changes(active: list[bool], step: float) -> list[float]:
    """Times at which *active* switches on or off."""
    return [
        index * step
        for index in range(1, len(active))
        if active[index] != active[index - 1]
    ]


def _heard(path: str) -> list[float]:
    samples = array.array("h", _raw(
        path, "-vn", "-ac", "1", "-ar", str(RATE), "-f", "s16le"))
    size = RATE // 100
    return _changes(
        [max(map(abs, samples[i:i + size])) > 500 for i in range(0, len(samples), size)],
        0.01,
    )


def _seen(path: str, fps: float) -> list[float]:
    data = _raw(path, "-an", "-pix_fmt", "gray", "-f", "rawvideo")
    size = W * H
    return _changes([data[i + size // 2] > 128 for i in range(0, len(data), size)], 1 / fps)


def _duration(path: str) -> float:
    return probe_mod.probe_media(project.PROJECT_ROOT / path)["format"]["duration_seconds"]


@pytest.mark.parametrize(("source", "fps"), [(TALK, 25), (NTSC, 30000 / 1001)])
def test_picture_and_sound_stay_together(call, source, fps) -> None:
    payload = call("remove_pauses", {"input": source})
    output = payload["output"]
    # The gap of 0.4 s is no pause. 0.3 s is left of the other one, and half
    # of that at the beginning and end. Sound is measured in steps of 0.05 s,
    # so up to 0.1 s more can stay.
    _check(_heard(output))
    assert _seen(output, fps) == pytest.approx(_heard(output), abs=1.5 / fps)
    assert _duration(output) == pytest.approx(3.7, abs=0.15)
    assert payload["pauses_cut"] == 3
    assert payload["removed_seconds"] == pytest.approx(4.3, abs=0.15)
    assert [(cut["start"], cut["end"]) for cut in payload["cuts"]] == [
        (pytest.approx(start, abs=0.12), pytest.approx(end, abs=0.12))
        for start, end in ((0, 0.85), (2.15, 3.85), (6.15, 8))
    ]


def _check(changes: list[float]) -> None:
    lengths = [b - a for a, b in zip([0, *changes], changes)]
    low = [0.15, 1, 0.3, 1, 0.4, 0.6]
    for length, shortest, extra in zip(lengths, low, (0.06, 0, 0.12, 0, 0, 0)):
        assert shortest - 0.04 <= length <= shortest + extra + 0.04, changes
    assert len(changes) == 6


def test_settings(call) -> None:
    short = call(
        "remove_pauses",
        {"input": TALK, "min_pause": 0.3, "keep_pause": 0.1,
         "output_name": "___rp_short.mp4"},
    )
    assert short["pauses_cut"] == 4
    assert _duration(short["output"]) == pytest.approx(3.05, abs=0.2)
    # The soft tone is 20 dB quieter than the others.
    strict = call(
        "remove_pauses",
        {"input": TALK, "quiet_db": 10, "output_name": "___rp_strict.mp4"},
    )
    assert strict["pauses_cut"] == 3
    assert _duration(strict["output"]) == pytest.approx(2.3, abs=0.15)


def test_audio_file(call) -> None:
    payload = call("remove_pauses", {"input": SOUND})
    assert payload["output"].endswith("___rp_talk_tight.m4a")
    _check(_heard(payload["output"]))


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"input": STEADY}, "no pauses of 0.7 seconds"),
        ({"input": SILENT}, "silent from beginning to end"),
        ({"input": MUTE}, "has no sound"),
        ({"input": TALK, "keep_pause": 0.7}, "must be less than min_pause"),
        ({"input": TALK, "min_pause": 0.1}, "min_pause must be between"),
        ({"input": TALK, "quiet_db": 50}, "quiet_db must be between"),
        ({"input": SOUND, "output_name": "___rp_x.txt"}, "unsupported audio extension"),
    ],
)
def test_rejected(call_error, arguments, message) -> None:
    assert message in call_error("remove_pauses", arguments)


def test_many_cuts_do_not_drift(tmp_path) -> None:
    """The sound of every piece comes from its own frame, to the sample."""
    grid = Fraction(30000, 1001)
    cuts = [(50 * i + 20, 50 * i + 41) for i in range(600)]
    total = 50 * 600
    samples = round(total / grid * 8000)
    whole, short = tmp_path / "whole.pcm", tmp_path / "short.pcm"
    # Each sample holds the number of its frame, as far as 16 bits allow.
    ramp = array.array("h", (i * 30000 // (1001 * 8000) % 30000 for i in range(samples)))
    whole.write_bytes(ramp.tobytes())
    pauses.cut_sound(whole, short, cuts, total, grid, 8000, 1)

    result = array.array("h", short.read_bytes())
    kept = [n for i in range(600) for n in (*range(50 * i, 50 * i + 20),
                                            *range(50 * i + 41, 50 * i + 50))]
    assert len(result) == round(len(kept) / grid * 8000)
    for index in range(0, len(kept), 7):
        late = int((index + 0.9) / grid * 8000)  # after the crossfade
        assert abs(result[late] - kept[index] % 30000) <= 1, index

    # The picture keeps the same frames.
    expression = pauses._select(cuts, total)
    assert len(expression) < 30_000
    code = compile(expression.replace("if(", "choose("), "select", "eval")
    names = {"choose": lambda test, yes, no: yes if test else no, "lt": lambda a, b: a < b}
    chosen = [n for n in range(0, total, 13) if eval(code, {**names, "n": n})]
    remaining = set(kept)
    assert chosen == [n for n in range(0, total, 13) if n in remaining]


def test_cut_is_blended(tmp_path) -> None:
    """Without a crossfade, a jump between two levels is a click."""
    rate = 8000
    # Before the cut the sound stays at 8000, and after it at -8000.
    level = array.array("h", [8000] * (rate * 3 // 2) + [-8000] * (rate * 3 // 2))
    whole, short = tmp_path / "whole.pcm", tmp_path / "short.pcm"
    whole.write_bytes(level.tobytes())
    pauses.cut_sound(whole, short, [(100, 200)], 300, Fraction(100), rate, 1)
    result = array.array("h", short.read_bytes())
    assert len(result) == 2 * rate
    assert (result[rate - 1], result[rate + 200]) == (8000, -8000)
    assert max(abs(a - b) for a, b in zip(result, result[1:])) < 200
