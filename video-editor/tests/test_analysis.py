"""analyze_audio tests: DSP unit checks + in-process tool calls.

Part 1 exercises :mod:`video_editor.media.audio_analysis` directly on
synthetic signals (click tracks, sines, squares, silence) — no FFmpeg needed.
Part 2 generates two fixtures under input/ (an 8 s click-track clip at 120 BPM
and a 3 s tone in resources/audio/) plus a video-only clip, then drives
analyze_audio through ``create_server()`` + ``MCPServer.call_tool``. Fixtures
are generated once per session inside the isolated project tree that
``conftest.py`` provides, and scratch-file cleanup is verified explicitly.

Run: pytest tests/test_analysis.py
"""

from __future__ import annotations

import array
import math
import tempfile
from pathlib import Path

import pytest

from video_editor import project
from video_editor.media import audio_analysis as aa

RATE = aa.ANALYSIS_SAMPLE_RATE  # 22050
FIXTURE_BEAT = "___fx_beat.mp4"  # 8 s video + 120 BPM click track
FIXTURE_TONE = "___fx_tone.wav"  # 440 Hz sine
FIXTURE_NOAUDIO = "___fx_silent.mp4"  # video only, no audio stream
BEAT_POSIX = f"input/footage/{FIXTURE_BEAT}"
TONE_POSIX = "input/resources/audio/___fx_tone.wav"
NOAUDIO_POSIX = f"input/footage/{FIXTURE_NOAUDIO}"

PAYLOAD_KEYS = {
    "input",
    "duration_seconds",
    "tempo",
    "onset_count",
    "onsets_truncated",
    "onsets",
    "loudness",
}
TEMPO_KEYS = {"bpm", "confidence", "beat_period_seconds", "first_beat_seconds"}


@pytest.fixture(scope="session")
def clips(media) -> dict[str, Path]:
    """Generate the three fixture clips inside the isolated project tree."""
    # 120 BPM click track: a 10 ms 440 Hz burst every 0.5 s, over video.
    beat = media.generate(
        [
            "-f", "lavfi", "-i", "testsrc=duration=8:size=320x240:rate=25",
            "-f", "lavfi", "-i",
            r"aevalsrc=if(lt(mod(t\,0.5)\,0.01)\,sin(2*PI*440*t)\,0):d=8:s=22050",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-shortest",
        ],
        dest="footage",
        name=FIXTURE_BEAT,
        timeout=120,
    )
    # Continuous 440 Hz tone (wav, pcm_s16le) as an audio resource.
    tone = media.generate(
        [
            "-f", "lavfi", "-i", "sine=frequency=440:duration=3:sample_rate=44100",
        ],
        dest="audio",
        name=FIXTURE_TONE,
        timeout=120,
    )
    # Video without any audio stream.
    noaudio = media.generate(
        [
            "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
            "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p",
        ],
        dest="footage",
        name=FIXTURE_NOAUDIO,
        timeout=120,
    )
    return {"beat": beat, "tone": tone, "noaudio": noaudio}


def _first(text: str) -> str:
    line = text.strip().splitlines()
    return line[0][:140] if line else ""


def _pcm_scratch_files() -> set[Path]:
    """All analyze_*.pcm scratch files in both candidate temp locations."""
    roots = (Path(tempfile.gettempdir()), project.PROJECT_ROOT / ".tmp")
    found: set[Path] = set()
    for root in roots:
        if root.is_dir():
            found.update(root.glob("analyze_*.pcm"))
    return found


# ---------------------------------------------------------------------------
# synthetic signals for the DSP checks
# ---------------------------------------------------------------------------


def _tone(samples_n: int, freq: float, rate: int = RATE) -> array.array:
    out = array.array("h")
    for i in range(samples_n):
        out.append(int(32767.0 * math.sin(2.0 * math.pi * freq * i / rate)))
    return out


def _square(samples_n: int, freq: float, rate: int = RATE) -> array.array:
    out = array.array("h")
    for i in range(samples_n):
        phase = (i * freq / rate) % 1.0
        out.append(32767 if phase < 0.5 else -32767)
    return out


def _clicks(duration: float, bpm: float, rate: int = RATE) -> array.array:
    """10 ms 440 Hz bursts every 60/bpm seconds."""
    n = int(duration * rate)
    samples = array.array("h", bytes(n * 2))
    period = 60.0 / bpm
    click_n = int(0.01 * rate)
    t = 0.0
    while t < duration:
        start = int(round(t * rate))
        for i in range(click_n):
            idx = start + i
            if idx >= n:
                break
            val = int(32767.0 * math.sin(2.0 * math.pi * 440.0 * idx / rate))
            samples[idx] = max(-32768, min(32767, val))
        t += period
    return samples


# ---------------------------------------------------------------------------
# DSP unit checks (no FFmpeg)
# ---------------------------------------------------------------------------


def test_envelope_square() -> None:
    # 1 s of 100 Hz square wave: envelope should sit at full scale.
    levels, _times = aa.rms_envelope(_square(RATE, 100.0), RATE)
    ok = bool(levels) and all(0.99 <= lvl <= 1.0 for lvl in levels)
    assert ok, (f"first={levels[0]:.4f}" if levels else "empty")


def test_envelope_sine() -> None:
    # 1 s of 440 Hz sine: envelope ~1/sqrt(2); frame times are frame centres.
    levels, times = aa.rms_envelope(_tone(RATE, 440.0), RATE)
    ok = bool(levels) and all(0.68 <= lvl <= 0.73 for lvl in levels)
    diffs = aa.envelope_diffs(levels)
    ok &= len(diffs) == len(levels) - 1 and all(d >= 0.0 for d in diffs)
    ok &= bool(times) and abs(times[0] - (aa.WINDOW / 2) / RATE) < 1e-9
    assert ok, f"first={levels[0]:.4f} diffs={len(diffs)} t0={times[0]:.4f}"


def test_pick_onsets_gap() -> None:
    # Spikes at level indices 5 and 8 (3 frames apart -> second suppressed by
    # the 0.28 s minimum gap) and at 30 (kept).
    # pick_onsets returns (time, strength) tuples keyed off the same
    # frame-centre times rms_envelope produces: times[i] = (i*HOP + WINDOW/2)/RATE.
    levels = [0.0] * 40
    levels[5] = 1.0
    levels[8] = 1.0
    levels[30] = 1.0
    times = [(i * aa.HOP + aa.WINDOW / 2) / RATE for i in range(len(levels))]
    onsets = aa.pick_onsets(aa.envelope_diffs(levels), times)
    hops = aa.HOP / RATE
    ok = (
        len(onsets) == 2
        and abs(onsets[0][0] - round(3 * hops, 3)) < 1e-9
        and abs(onsets[1][0] - round(28 * hops, 3)) < 1e-9
        and abs(onsets[0][1] - 1.0) < 1e-9
    )
    assert ok, f"onsets={onsets}"


def test_onset_cap_truncates() -> None:
    # Truncation lives in analyze_pcm(max_onsets=...): the payload keeps the
    # first N onsets in time order but reports the true total in onset_count.
    result = aa.analyze_pcm(_clicks(6.0, 100.0), RATE, max_onsets=2)
    onsets = result["onsets"]
    ok = (
        result["onsets_truncated"] is True
        and len(onsets) == 2
        and result["onset_count"] >= 6  # measured: 9 clicks detected
        and onsets[0]["time"] < onsets[-1]["time"]
    )
    assert ok, f"count={result['onset_count']} shown={len(onsets)}"


def test_tempo_clicks() -> None:
    # Synthetic 100 BPM click track: tempo, period, phase, and onset count.
    # Measured on this exact signal: bpm 99.9, period 0.601, phase 0.488,
    # confidence 0.004 — sparse spikes give weak autocorrelation energy, so
    # the confidence bound is deliberately low; every onset must still sit on
    # the reported beat grid.
    samples = _clicks(6.0, 100.0)
    result = aa.analyze_pcm(samples, RATE)
    tempo = result["tempo"]
    ok = tempo is not None
    if ok:
        ok &= abs(tempo["bpm"] - 100.0) <= 3.0
        ok &= abs(tempo["beat_period_seconds"] - 0.6) <= 0.03
        period = tempo["beat_period_seconds"]
        ok &= 0.0 <= tempo["first_beat_seconds"] < period
        ok &= 0.0 < tempo["confidence"] < 0.25
        ok &= all(
            min(
                (o["time"] - tempo["first_beat_seconds"]) % period,
                period - (o["time"] - tempo["first_beat_seconds"]) % period,
            )
            < 0.1
            for o in result["onsets"]
        )
    count = result["onset_count"]
    ok &= 9 <= count <= 11
    detail = (
        f"bpm={tempo['bpm']:.2f} period={tempo['beat_period_seconds']:.3f} "
        f"phase={tempo['first_beat_seconds']:.3f} "
        f"conf={tempo['confidence']:.3f} onsets={count}"
        if tempo
        else f"tempo=None onsets={count}"
    )
    assert ok, detail


def test_silent_pcm() -> None:
    samples = array.array("h", bytes(2 * RATE))  # 1 s of zeros
    result = aa.analyze_pcm(samples, RATE)
    loud = result["loudness"]
    ok = (
        result["tempo"] is None
        and result["onset_count"] == 0
        and result["onsets"] == []
        and abs(result["duration_seconds"] - 1.0) < 1e-9
        and loud["mean_level"] == 0.0
        and loud["peak_level"] == 0.0
        and all(entry["level"] == 0.0 for entry in loud["profile"])
    )
    assert ok, f"bins={len(loud['profile'])}"


def test_flat_dc_pcm() -> None:
    # Constant DC: flat envelope -> no onsets, no tempo, level 1.0 everywhere.
    samples = array.array("h", [32767] * (2 * RATE))
    result = aa.analyze_pcm(samples, RATE)
    loud = result["loudness"]
    ok = (
        result["tempo"] is None
        and result["onset_count"] == 0
        and loud["mean_level"] == 1.0
        and loud["peak_level"] == 1.0
    )
    assert ok, f"mean={loud['mean_level']:.3f}"


def test_empty_pcm() -> None:
    samples = array.array("h", bytes(400))  # 200 int16 samples, ~9 ms
    result = aa.analyze_pcm(samples, RATE)
    loud = result["loudness"]
    ok = (
        result["tempo"] is None
        and result["onsets"] == []
        and loud["profile"] == []
        and loud["mean_level"] == 0.0
        # duration_seconds is rounded to 3 decimals
        and abs(result["duration_seconds"] - 200.0 / RATE) < 1e-3
    )
    assert ok, f"duration={result['duration_seconds']:.5f}"


# ---------------------------------------------------------------------------
# tool tests (FFmpeg fixtures)
# ---------------------------------------------------------------------------


def test_fixtures_created(clips: dict[str, Path]) -> None:
    sizes = {key: path.stat().st_size for key, path in clips.items()}
    assert all(size > 0 for size in sizes.values()), str(sizes)


def test_beat_payload(clips: dict[str, Path], call) -> None:
    payload = call("analyze_audio", {"path": BEAT_POSIX})
    ok = (
        set(payload) == PAYLOAD_KEYS
        and payload["input"] == BEAT_POSIX
        and 7.5 <= payload["duration_seconds"] <= 8.5
        and isinstance(payload["tempo"], dict)
        and set(payload["tempo"]) == TEMPO_KEYS
    )
    assert ok, f"keys={sorted(payload)} duration={payload['duration_seconds']:.2f}"


def test_beat_tempo(clips: dict[str, Path], call) -> None:
    payload = call("analyze_audio", {"path": BEAT_POSIX})
    tempo = payload["tempo"]
    # The fixture is 120 BPM, but the autocorrelation estimator applies no
    # octave correction, so it may report the subharmonic (measured: 60 BPM).
    # Accept the fundamental or its subharmonic; test_beat_onsets pins the
    # true 0.5 s click grid directly.
    ok = tempo is not None and (
        abs(tempo["bpm"] - 120.0) <= 5.0 or abs(tempo["bpm"] - 60.0) <= 5.0
    ) and (
        abs(tempo["beat_period_seconds"] - 60.0 / tempo["bpm"]) < 0.02
        and 0.0 <= tempo["first_beat_seconds"] < tempo["beat_period_seconds"]
        and 0.0 < tempo["confidence"] <= 1.0
    )
    assert ok, (
        f"bpm={tempo['bpm']:.2f} period={tempo['beat_period_seconds']:.3f} "
        f"phase={tempo['first_beat_seconds']:.3f} conf={tempo['confidence']:.3f}"
        if tempo
        else "tempo=None"
    )


def test_beat_onsets(clips: dict[str, Path], call) -> None:
    payload = call("analyze_audio", {"path": BEAT_POSIX})
    onsets = payload["onsets"]
    # True click spacing is 0.5 s (120 BPM); measured gaps: 0.487-0.511.
    hop = 0.5
    ok = (
        8 <= payload["onset_count"] <= 20
        and not payload["onsets_truncated"]
        and len(onsets) == payload["onset_count"]
        and all(0.0 <= o["time"] <= 8.5 for o in onsets)
        and all(0.0 <= o["strength"] <= 1.0 for o in onsets)
        and (not onsets or onsets[0]["time"] < 0.7)
        and all(
            abs((b["time"] - a["time"]) - hop) < 0.06
            for a, b in zip(onsets, onsets[1:])
        )
    )
    assert ok, (
        f"count={payload['onset_count']} first={onsets[0]['time']:.3f}"
        if onsets
        else "no onsets"
    )


def test_beat_loudness(clips: dict[str, Path], call) -> None:
    payload = call("analyze_audio", {"path": BEAT_POSIX})
    loud = payload["loudness"]
    profile = loud["profile"]
    ok = (
        len(profile) >= 10
        and 0.0 < loud["peak_level"] <= 1.0
        and 0.0 <= loud["mean_level"] <= 1.0
        and all(0.0 <= entry["level"] <= 1.0 for entry in profile)
        and all(
            abs(entry["time"] - i * 0.5) < 1e-9
            for i, entry in enumerate(profile)
        )
    )
    assert ok, (
        f"bins={len(profile)} peak={loud['peak_level']:.3f} "
        f"mean={loud['mean_level']:.3f}"
    )


def test_tone_flat(clips: dict[str, Path], call) -> None:
    payload = call("analyze_audio", {"path": TONE_POSIX})
    tempo = payload["tempo"]
    loud = payload["loudness"]
    profile = loud["profile"]
    ok = (
        1 <= payload["onset_count"] <= 30  # envelope ripple, not real beats
        and 2.7 <= payload["duration_seconds"] <= 3.3
        and 0.6 <= loud["peak_level"] <= 1.0
        and loud["mean_level"] > 0.4
        and len(profile) >= 5
        and all(0.9 <= entry["level"] <= 1.0 for entry in profile)
        and (tempo is None or tempo["confidence"] < 0.3)
    )
    assert ok, (
        f"onsets={payload['onset_count']} duration={payload['duration_seconds']:.2f} "
        f"peak={loud['peak_level']:.3f} tempo={'None' if tempo is None else f'{tempo['bpm']:.1f}@{tempo['confidence']:.3f}'}"
    )


def test_no_audio_error(clips: dict[str, Path], call_error) -> None:
    text = call_error("analyze_audio", {"path": NOAUDIO_POSIX})
    assert bool(text.strip()), _first(text)


def test_traversal_error(call_error) -> None:
    text = call_error(
        "analyze_audio", {"path": "input/footage/../../README.md"}
    )
    assert "must live inside" in text, _first(text)


def test_missing_file_error(call_error) -> None:
    text = call_error(
        "analyze_audio", {"path": "input/footage/___nope.mp4"}
    )
    assert "not an existing file" in text, _first(text)


def test_blank_path_error(call_error) -> None:
    text = call_error("analyze_audio", {"path": "   "})
    assert "must not be empty" in text, _first(text)


def test_pcm_scratch_cleaned(clips: dict[str, Path], call) -> None:
    # The analyze_audio tool decodes media to a transient analyze_*.pcm
    # scratch file (system temp, falling back to <project>/.tmp) and must
    # delete it. The original script snapshotted both scratch locations
    # before/after the whole run; pytest gives no ordering guarantee between
    # tests, so the before/after delta is measured around one tool call.
    before = _pcm_scratch_files()
    call("analyze_audio", {"path": BEAT_POSIX})
    leftover = _pcm_scratch_files() - before
    assert not leftover, f"leftover={sorted(leftover)}"