"""One-off probe: run audio_analysis DSP on synthetic signals, print results."""
from __future__ import annotations

import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from video_editor.media import audio_analysis as aa

RATE = aa.ANALYSIS_SAMPLE_RATE


def clicks(duration: float, bpm: float, click_hz: float = 440.0, click_ms: float = 10.0):
    period = 60.0 / bpm
    n = int(duration * RATE)
    samples = [0] * n
    i = 0
    k = 0
    while True:
        t = k * period
        if t >= duration:
            break
        start = int(t * RATE)
        end = min(n, start + int(click_ms / 1000.0 * RATE))
        freq = click_hz
        for j in range(start, end):
            samples[j] = int(32767 * math.sin(2 * math.pi * freq * (j - start) / RATE))
        k += 1
    return samples


def tone(duration: float, freq: float = 440.0):
    n = int(duration * RATE)
    return [int(32767 * math.sin(2 * math.pi * freq * i / RATE)) for i in range(n)]


def dc(duration: float):
    return [32767] * int(duration * RATE)


def report(label: str, samples, max_onsets: int = aa.MAX_ONSETS):
    result = aa.analyze_pcm(samples, RATE, max_onsets=max_onsets)
    print(f"--- {label} ---")
    print("  duration:", result["duration_seconds"])
    print("  tempo:", result["tempo"])
    print("  onset_count:", result["onset_count"], "truncated:", result["onsets_truncated"])
    print("  onsets:", [o["time"] for o in result["onsets"]][:20])
    loud = result["loudness"]
    print("  loudness mean/peak:", loud["mean_level"], loud["peak_level"],
          "bins:", len(loud["profile"]))
    print("  profile:", [(p["time"], p["level"]) for p in loud["profile"]][:20])
    return result


print("== 1. synthetic 100 BPM click train, 6 s ==")
report("clicks_100bpm_6s", clicks(6.0, 100.0))

print("== 2. synthetic 120 BPM click train, 8 s (beat-fixture signal) ==")
report("clicks_120bpm_8s", clicks(8.0, 120.0))

print("== 3. 440 Hz sine, 3 s ==")
report("sine_440_3s", tone(3.0))

print("== 4. silence 1 s ==")
report("silence_1s", [0] * RATE)

print("== 5. DC 32767, 1 s ==")
report("dc_1s", dc(1.0))

print("== 6. empty-ish: 200 samples ==")
report("short_200", [100] * 200)

print("== 7. pick_onsets gap behaviour (spikes at 5, 8, 30 of 40 frames) ==")
levels = [0.0] * 40
levels[5] = 0.2
levels[8] = 0.2
levels[30] = 0.2
times = [(512 * i + 512) / RATE for i in range(40)]
diffs = aa.envelope_diffs(levels)
print("  diffs nonzero:", [(i, round(d, 3)) for i, d in enumerate(diffs) if d > 0])
picked = aa.pick_onsets(diffs, times)
print("  picked:", picked)

print("== 8. analyze_pcm truncation: max_onsets=2 on 120 BPM train ==")
r = aa.analyze_pcm(clicks(8.0, 120.0), RATE, max_onsets=2)
print("  onset_count:", r["onset_count"], "truncated:", r["onsets_truncated"],
      "onsets:", r["onsets"])

print("== 9. envelope basics ==")
sq = [32767 if (i // 220) % 2 == 0 else -32767 for i in range(RATE)]
lv, tm = aa.rms_envelope(sq, RATE)
print("  square level[0]:", lv[0], "times[0]:", tm[0], "expected times[0]:", 512 / RATE)
lv2, _ = aa.rms_envelope(tone(0.5), RATE)
print("  sine level[0]:", lv2[0], "expected ~", 1 / math.sqrt(2))
lv3, _ = aa.rms_envelope([0] * 2000, RATE)
print("  silence levels:", set(lv3), "count:", len(lv3))
lv4, _ = aa.rms_envelope(dc(0.5), RATE)
print("  dc level[0]:", lv4[0])