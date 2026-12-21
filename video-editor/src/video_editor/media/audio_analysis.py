"""Pure-Python audio analysis for the analyze_audio tool.

No external dependencies (DECISIONS.md D-008): the tool decodes any input's
audio track to mono 16-bit PCM at ANALYSIS_SAMPLE_RATE with FFmpeg first, and
everything here operates on plain sequences of int16 samples. The pipeline is
the classic onset/tempo recipe: RMS envelope -> smoothed positive envelope
differences -> peak picking for onsets -> autocorrelation of the difference
signal for tempo -> binned loudness profile.

All estimates are heuristic. Tempo is a global-max autocorrelation over
BPM_RANGE with parabolic peak refinement (no octave correction), so sparse or
drifting material can land on a harmonic; treat the numbers as planning aids
for cutting to the beat, not ground truth.
"""

from __future__ import annotations

import math
from typing import Sequence

# Everything downstream assumes PCM decoded at this rate (the tool enforces
# it with ``-ar``); window/hop/stride follow the standard onset-detection
# recipe at 22.05 kHz.
ANALYSIS_SAMPLE_RATE = 22050
WINDOW = 1024  # ~46 ms analysis frame
HOP = 512  # ~23 ms between frames
STRIDE = 4  # subsample every STRIDE-th sample when summing squares (speed)

ONSET_RELATIVE_THRESHOLD = 0.25  # fraction of the strongest diff
ONSET_MIN_GAP_SECONDS = 0.28  # ~215 BPM ceiling between two onsets
MAX_ONSETS = 500  # payload cap; excess is reported via onsets_truncated

BPM_RANGE: tuple[float, float] = (60.0, 200.0)  # autocorrelation search span

LEVEL_BIN_SECONDS = 0.5  # loudness profile bin width


def rms_envelope(samples: Sequence[int], sample_rate: int) -> tuple[list[float], list[float]]:
    """RMS envelope: one value per full WINDOW/HOP frame.

    Returns ``(levels, times)``: ``levels[i]`` is the RMS of frame *i*
    normalized to full scale (1.0 = every sampled value at ±32768), ``times[i]``
    is the frame centre in seconds. Only frames fully inside *samples* are
    produced, so an input shorter than WINDOW yields two empty lists.
    """
    n = len(samples)
    if n < WINDOW:
        return [], []
    levels: list[float] = []
    times: list[float] = []
    frame_samples = WINDOW // STRIDE
    for start in range(0, n - WINDOW + 1, HOP):
        total = 0.0
        for j in range(start, start + WINDOW, STRIDE):
            v = samples[j]
            total += v * v
        levels.append(math.sqrt(total / frame_samples) / 32768.0)
        times.append((start + WINDOW / 2.0) / sample_rate)
    return levels, times


def envelope_diffs(levels: Sequence[float]) -> list[float]:
    """Smoothed positive frame-to-frame differences of the envelope.

    A 5-tap moving average first suppresses single-frame noise, then
    ``diffs[i] = max(0, smoothed[i + 1] - smoothed[i])``: the energy rise into
    frame *i+1*, attributed to frame *i* (the rise happens across the hop).
    Returns an empty list when there are fewer than two frames.
    """
    count = len(levels)
    if count < 2:
        return []
    smoothed: list[float] = []
    for i in range(count):
        lo = max(0, i - 2)
        hi = min(count, i + 3)
        smoothed.append(sum(levels[lo:hi]) / (hi - lo))
    return [max(0.0, smoothed[i + 1] - smoothed[i]) for i in range(count - 1)]


def pick_onsets(diffs: Sequence[float], times: Sequence[float]) -> list[tuple[float, float]]:
    """Peak-pick onsets from the positive envelope differences.

    A diff is an onset candidate when it reaches ONSET_RELATIVE_THRESHOLD of
    the strongest diff; consecutive onsets must be at least
    ONSET_MIN_GAP_SECONDS apart (the earlier one wins). Returns ``(time,
    strength)`` pairs with strength normalized to [0, 1] against the strongest
    diff.
    """
    if not diffs:
        return []
    dmax = max(diffs)
    if dmax <= 0.0:
        return []
    threshold = ONSET_RELATIVE_THRESHOLD * dmax
    onsets: list[tuple[float, float]] = []
    last = -math.inf
    for i, d in enumerate(diffs):
        if d >= threshold and times[i] - last >= ONSET_MIN_GAP_SECONDS:
            onsets.append((round(times[i], 3), round(d / dmax, 3)))
            last = times[i]
    return onsets


def estimate_tempo(
    diffs: Sequence[float], sample_rate: int
) -> dict[str, float] | None:
    """Autocorrelation tempo estimate over BPM_RANGE.

    The mean-centered difference signal is autocorrelated over the lags that
    map onto BPM_RANGE; the strongest lag (parabolically refined for
    sub-frame accuracy) becomes the beat period. Returns None when the signal
    is too short or has no periodic structure worth reporting. The dict holds:

    * ``bpm`` — estimated tempo, rounded to 0.1;
    * ``confidence`` — peak autocorrelation over zero-lag energy, in [-1, 1];
    * ``beat_period_seconds`` — 60 / bpm;
    * ``first_beat_seconds`` — grid anchor: the phase within one beat period
      (from the start of the difference signal) that maximizes the summed
      difference signal, i.e. where the beat grid starts.
    """
    n = len(diffs)
    if n == 0:
        return None
    hop = HOP / sample_rate
    min_lag = max(2, math.floor(60.0 / BPM_RANGE[1] / hop))
    max_lag = math.ceil(60.0 / BPM_RANGE[0] / hop)
    if max_lag <= min_lag or n < max_lag + 8:
        return None

    mean = sum(diffs) / n
    centered = [d - mean for d in diffs]
    energy = sum(c * c for c in centered)
    if energy <= 0.0:
        return None

    scores: dict[int, float] = {}
    best_lag: int | None = None
    best_score: float | None = None
    for lag in range(min_lag, max_lag + 1):
        terms = n - lag
        score = 0.0
        for i in range(terms):
            score += centered[i] * centered[i + lag]
        score /= terms
        scores[lag] = score
        if best_score is None or score > best_score:
            best_lag, best_score = lag, score
    if best_lag is None or best_score <= 0.0:
        return None

    # Parabolic interpolation of the peak for sub-frame lag accuracy.
    lag = float(best_lag)
    if min_lag < best_lag < max_lag:
        y0, y1, y2 = scores[best_lag - 1], scores[best_lag], scores[best_lag + 1]
        denom = y0 - 2.0 * y1 + y2
        if denom < 0.0:  # concave at the peak
            delta = 0.5 * (y0 - y2) / denom
            if -0.5 <= delta <= 0.5:
                lag = best_lag + delta

    bpm = 60.0 / (lag * hop)

    # Beat-grid anchor: the phase within one beat period that maximizes the
    # summed difference signal (where the first beat sits).
    best_phase = 0
    best_phase_score: float | None = None
    for phase in range(best_lag):
        score = 0.0
        for i in range(phase, n, best_lag):
            score += diffs[i]
        if best_phase_score is None or score > best_phase_score:
            best_phase, best_phase_score = phase, score

    return {
        "bpm": round(bpm, 1),
        "confidence": round(best_score / energy, 3),
        "beat_period_seconds": round(60.0 / bpm, 3),
        "first_beat_seconds": round(best_phase * hop, 3),
    }


def loudness_profile(levels: Sequence[float], times: Sequence[float]) -> dict:
    """Loudness in LEVEL_BIN_SECONDS bins, normalized to the loudest moment.

    Each bin's level is the mean envelope value in that bin divided by the
    global maximum, so 1.0 is the loudest bin and 0.0 silence. Returns
    ``{mean_level, peak_level, profile: [{time, level}, ...]}`` with *time*
    the bin start in seconds; empty inputs give an empty profile.
    """
    if not levels:
        return {"mean_level": 0.0, "peak_level": 0.0, "profile": []}
    mmax = max(levels)
    sums: dict[int, float] = {}
    counts: dict[int, int] = {}
    for level, t in zip(levels, times):
        b = int(t // LEVEL_BIN_SECONDS)
        sums[b] = sums.get(b, 0.0) + level
        counts[b] = counts.get(b, 0) + 1
    profile = []
    for b in sorted(sums):
        avg = sums[b] / counts[b]
        profile.append(
            {
                "time": round(b * LEVEL_BIN_SECONDS, 1),
                "level": round(avg / mmax, 3) if mmax > 0.0 else 0.0,
            }
        )
    bin_levels = [p["level"] for p in profile]
    return {
        "mean_level": round(sum(bin_levels) / len(bin_levels), 3) if bin_levels else 0.0,
        "peak_level": round(max(bin_levels), 3) if bin_levels else 0.0,
        "profile": profile,
    }


def analyze_pcm(
    samples: Sequence[int], sample_rate: int, *, max_onsets: int = MAX_ONSETS
) -> dict:
    """Run the full analysis pipeline over mono PCM samples.

    *samples* is a sequence of int16 values (an ``array.array('h')`` or a
    list). Returns the payload body shared by the analyze_audio tool:
    ``duration_seconds``, the ``tempo`` estimate (or None), ``onset_count``
    (total detected), ``onsets_truncated``, the capped ``onsets`` list, and
    the ``loudness`` profile.
    """
    levels, times = rms_envelope(samples, sample_rate)
    duration = len(samples) / sample_rate if sample_rate > 0 else 0.0
    diffs = envelope_diffs(levels)
    all_onsets = pick_onsets(diffs, times)
    truncated = len(all_onsets) > max_onsets
    onsets = all_onsets[:max_onsets] if truncated else all_onsets
    return {
        "duration_seconds": round(duration, 3),
        "tempo": estimate_tempo(diffs, sample_rate),
        "onset_count": len(all_onsets),
        "onsets_truncated": truncated,
        "onsets": [{"time": t, "strength": s} for t, s in onsets],
        "loudness": loudness_profile(levels, times),
    }