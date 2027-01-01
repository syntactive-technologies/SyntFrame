"""Music ducking for ``compose_media``: lower the music under other sound.

The video's own audio is measured first, then turned into a gain curve that
FFmpeg multiplies the music with. Compared with ``sidechaincompress`` the
music drops by exactly the requested amount, is already down when a sentence
starts, and stays down in the short pauses between words.

Detection is by level, not by voice: a sound counts when it comes close to
the loudest parts of the recording, so quiet room noise is ignored while
loud traffic is treated like speech.
"""

from __future__ import annotations

import array
import math
import sys
import uuid
from operator import mul
from pathlib import Path

from ..media.audio_analysis import ANALYSIS_SAMPLE_RATE
from .analysis import _cleanup_pcm, _decode_to_pcm, _read_pcm, _scratch_dir

CURVE_RATE = 1000  # gain values per second

WINDOW = 0.05  # seconds per level measurement
_FLOOR_DB = -60.0  # below this nothing counts as sound
_RANGE_DB = 18.0  # how far below the typical loud level still counts
_MIN_SOUND = 0.1  # shorter clicks are ignored
_FADE_DOWN = 0.3  # ends when the sound starts
_FADE_UP = 0.8  # starts when the sound ends
_BRIDGE = 1.5  # pauses up to this long keep the music down


def find_sound(source: Path, bridge: float = _BRIDGE) -> list[tuple[float, float]]:
    """Stretches of sound in *source*, in seconds.

    Pauses of up to *bridge* seconds count as part of the sound.
    """
    return loud_ranges(window_powers(source), bridge)


def window_powers(source: Path) -> list[float]:
    """Power of every :data:`WINDOW` seconds of *source*; 1.0 is full scale."""
    pcm_path = _decode_to_pcm(source)
    try:
        samples = _read_pcm(pcm_path)
    finally:
        _cleanup_pcm(pcm_path)
    size = round(ANALYSIS_SAMPLE_RATE * WINDOW)
    powers = []
    for offset in range(0, len(samples), size):
        window = samples[offset:offset + size]
        powers.append(sum(map(mul, window, window)) / len(window) / 32768**2)
    return powers


def loud_ranges(
    powers: list[float], bridge: float = _BRIDGE, range_db: float = _RANGE_DB
) -> list[tuple[float, float]]:
    """Merge the windows that are loud enough into (start, end) seconds.

    A window counts down to *range_db* below the typical loud level.
    """
    floor = 10 ** (_FLOOR_DB / 10)
    audible = [power for power in powers if power > floor]
    if not audible:
        return []
    # Average twice, as loudness meters do, so that long quiet stretches do
    # not pull the reference down to the level of the background noise.
    gate = sum(audible) / len(audible) / 10
    loud = [power for power in audible if power > gate]
    limit = max(sum(loud) / len(loud) * 10 ** (-range_db / 10), floor)

    runs: list[list[int]] = []
    for index, power in enumerate(powers):
        if power <= limit:
            continue
        if runs and runs[-1][1] == index:
            runs[-1][1] = index + 1
        else:
            runs.append([index, index + 1])
    ranges: list[tuple[float, float]] = []
    for first, last in runs:
        start, end = first * WINDOW, last * WINDOW
        if end - start < _MIN_SOUND - 1e-9:
            continue
        if ranges and start - ranges[-1][1] <= bridge:
            ranges[-1] = (ranges[-1][0], end)
        else:
            ranges.append((start, end))
    return ranges


def gain_curve(
    ranges: list[tuple[float, float]], duck_db: float, duration: float
) -> array.array:
    """Gain for every 1/:data:`CURVE_RATE` second, as 16-bit samples."""
    curve = array.array("h", [32767]) * math.ceil(duration * CURVE_RATE)

    def lower(time: float, amount: float) -> None:
        index = round(time * CURVE_RATE)
        if 0 <= index < len(curve):
            eased = (1 - math.cos(math.pi * amount)) / 2
            gain = round(32767 * 10 ** (-duck_db * eased / 20))
            curve[index] = min(curve[index], gain)

    down, up = round(_FADE_DOWN * CURVE_RATE), round(_FADE_UP * CURVE_RATE)
    low = round(32767 * 10 ** (-duck_db / 20))
    for start, end in ranges:
        for step in range(down):
            lower(start - _FADE_DOWN + step / CURVE_RATE, step / down)
        for step in range(up):
            lower(end + step / CURVE_RATE, 1 - step / up)
        first = min(round(start * CURVE_RATE), len(curve))
        last = min(round(end * CURVE_RATE), len(curve))
        curve[first:last] = array.array("h", [low]) * (last - first)
    return curve


def write_curve(curve: array.array) -> Path:
    """Write *curve* as raw s16le audio; the caller deletes the file."""
    path = _scratch_dir() / f"duck_{uuid.uuid4().hex}.pcm"
    if sys.byteorder != "little":
        curve = curve[:]
        curve.byteswap()
    path.write_bytes(curve.tobytes())
    return path
