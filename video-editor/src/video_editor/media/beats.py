"""Find the beats of a piece of music, in plain Python.

The tempo of :mod:`.audio_analysis` is one number for a whole file. Cutting on
the beat needs the time of every beat, also when the music speeds up a little.
This follows the usual recipe (Ellis, "Beat Tracking by Dynamic Programming",
2007): measure how much louder each part of the sound gets, find the tempo in
that, and choose the series of beats that fits both best.
"""

from __future__ import annotations

import array
import math
from dataclasses import dataclass
from operator import mul

RATE = 22050  # samples per second of the sound that is analysed
STEP = 220  # samples per measurement, about 10 ms
# Low, middle and high sounds, so that a drum is heard through a loud melody.
BANDS = ((None, 150), (150, 800), (800, 4000), (4000, None))
# Drums and bass carry the beat; a hi-hat often plays between the beats.
_WEIGHTS = (1.5, 1.0, 1.0, 0.6)

# 0.5 is the amplitude; a smaller number lets soft sounds count for more.
_LOUDNESS = 0.3
_TEMPI = (60.0, 200.0)
_USUAL_TEMPO = 120.0  # settles whether music is counted slow or twice as fast
_STEADY = 4000.0  # how strongly the beats keep to the tempo
_BAR = 4


@dataclass(frozen=True)
class Beats:
    times: list[float]  # seconds
    first_of_bar: int  # index of the first beat that starts a bar of four
    bpm: float
    clarity: float  # 0-1: how well the rhythm repeats


def rises(samples: array.array) -> list[list[float]]:
    """How much louder each band gets, for every :data:`STEP`.

    *samples* holds the bands as interleaved channels.
    """
    channels = len(BANDS)
    result = []
    for band in range(channels):
        sound = samples[band::channels]
        levels = []
        for start in range(0, len(sound) - STEP + 1, STEP):
            part = sound[start:start + STEP]
            # A root, as hearing has it: loud counts more, but not in proportion.
            levels.append((sum(map(mul, part, part)) / STEP) ** _LOUDNESS)
        # Compared with two steps back, since a beat takes longer than one.
        rise = [
            max(0.0, level - levels[max(index - 2, 0)])
            for index, level in enumerate(levels)
        ]
        result.append(rise)
    return result


def _flatten(values: list[float]) -> list[float]:
    """*values* less their surroundings, on a scale that suits loud and soft music."""
    reach = round(0.5 * RATE / STEP)
    total = [0.0]
    for value in values:
        total.append(total[-1] + value)
    count = len(values)
    flat = []
    for index, value in enumerate(values):
        low, high = max(index - reach, 0), min(index + reach + 1, count)
        flat.append(max(0.0, value - (total[high] - total[low]) / (high - low)))
    spread = math.sqrt(sum(value * value for value in flat) / max(count, 1))
    return [value / spread for value in flat] if spread > 0 else flat


def _similarity(values: list[float], lag: int) -> float:
    return sum(map(mul, values, values[lag:])) / max(len(values) - lag, 1)


def _period(values: list[float]) -> tuple[float, float] | None:
    """Steps between two beats, and how much alike the beats and bars are."""
    per_minute = 60 * RATE / STEP
    low, high = (round(per_minute / tempo) for tempo in reversed(_TEMPI))
    if len(values) < 6 * high:
        return None
    same = {
        lag: _similarity(values, lag) for lag in range(low - 1, _BAR * high + 3)
    }

    def score(lag: int) -> float:
        # Music also repeats after two beats and after a bar. Without those, a
        # tempo at which other notes happen to line up can win.
        double = max(same[2 * lag + d] for d in (-1, 0, 1))
        bar = max(same[_BAR * lag + d] for d in (-2, -1, 0, 1, 2))
        distance = math.log2(per_minute / lag / _USUAL_TEMPO)
        return (same[lag] + 0.5 * double + bar) * math.exp(
            -0.5 * (distance / 0.9) ** 2
        )

    best = max(range(low, high + 1), key=score)
    if same[best] <= 0:
        return None
    before, peak, after = same[best - 1], same[best], same[best + 1]
    bend = before - 2 * peak + after
    shift = 0.5 * (before - after) / bend if bend < 0 else 0.0
    whole = _similarity(values, 0)
    alike = max(
        peak, max(same[_BAR * best + d] for d in (-2, -1, 0, 1, 2))
    ) / whole
    return best + max(-0.5, min(0.5, shift)), min(alike, 1.0)


def _track(values: list[float], period: float) -> list[int]:
    """The series of beats about *period* apart that catches the most rises."""
    low, high = round(period / 2), round(period * 2)
    cost = [
        -_STEADY / 4 * math.log(gap / period) ** 2 for gap in range(low, high + 1)
    ]
    best: list[float] = []
    previous: list[int] = []
    for index, value in enumerate(values):
        score, origin = 0.0, -1
        if index >= low:
            first = max(index - high, 0)
            # best[first] belongs to the largest gap.
            options = list(map(
                sum, zip(best[first:index - low + 1], cost[index - first - low::-1])
            ))
            top = max(options)
            if top > 0:
                score, origin = top, first + options.index(top)
        best.append(value + score)
        previous.append(origin)
    last = max(range(max(len(best) - high, 0), len(best)), key=best.__getitem__)
    beats = []
    while last >= 0:
        beats.append(last)
        last = previous[last]
    return beats[::-1]


def find_beats(samples: array.array) -> Beats | None:
    """The beats in *samples*, or None when there is no clear tempo."""
    bands = [_flatten(rise) for rise in rises(samples)]
    total = [sum(map(mul, values, _WEIGHTS)) for values in zip(*bands)]
    # A little wider, so that beats need not fall on exactly the same step.
    wide = [
        sum(map(mul, (0.25, 0.5, 1.0, 0.5, 0.25), total[max(i - 2, 0):i + 3]))
        if 2 <= i < len(total) - 2 else 0.0
        for i in range(len(total))
    ]
    wide = _flatten(wide)
    found = _period(wide)
    if found is None:
        return None
    period, clarity = found
    beats = _track(wide, period)
    # Beats in the silence before and after the music are only guesses.
    strong = 0.3 * sum(wide[beat] for beat in beats) / max(len(beats), 1)
    while beats and wide[beats[0]] < strong:
        beats.pop(0)
    while beats and wide[beats[-1]] < strong:
        beats.pop()
    if len(beats) < 4:
        return None

    low = bands[0]
    # The bass drum and the bass most often mark the start of a bar.
    def weight(offset: int) -> float:
        chosen = beats[offset::_BAR]
        return sum(
            max(low[max(beat - 2, 0):beat + 3]) + 0.5 * wide[beat] for beat in chosen
        ) / len(chosen)

    weights = [weight(offset) for offset in range(_BAR)]
    # The earliest one, unless another is clearly heavier.
    first = next(i for i, value in enumerate(weights) if value >= 0.95 * max(weights))
    span = (beats[-1] - beats[0]) / (len(beats) - 1)
    return Beats(
        times=[beat * STEP / RATE for beat in beats],
        first_of_bar=first,
        bpm=60 * RATE / STEP / span,
        clarity=clarity,
    )
