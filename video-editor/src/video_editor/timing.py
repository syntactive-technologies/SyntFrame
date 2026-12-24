"""Exact time arithmetic shared by every timeline code path (D-027).

Two frame clocks meet in a timeline project and must never be mixed:

* **source frames** — a clip's own video frames, counted at the source rate.
  ``source_in_frame`` (inclusive) and ``source_out_frame`` (exclusive) use
  this clock;
* **timeline frames** — the project's grid, counted at the project ``fps``.
  ``start_frame`` and every clip length used for placement use this clock.

The bridge between them is time in seconds, kept as :class:`Fraction` so
broadcast rates such as 30000/1001 do not drift. This module is pure
arithmetic + validation: no I/O and no knowledge of project documents.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

# "30000/1001", "25/1", "25" or "29.97". No exponents and bounded digits, so a
# hostile persisted string cannot expand into a gigantic integer.
_NUMBER = r"\d{1,20}(?:\.\d{1,20})?"
_RATE_PATTERN = re.compile(rf"({_NUMBER})(?:/({_NUMBER}))?", re.ASCII)


class TimingError(ValueError):
    """A rate, duration or source trim that cannot be interpreted safely."""


def parse_rate(value: Any) -> Fraction | None:
    """Parse a rate string such as ``"30000/1001"``; None unless positive."""
    match = _RATE_PATTERN.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    denominator = Fraction(match[2] or 1)
    if denominator == 0:
        return None
    return Fraction(match[1]) / denominator or None


def format_rate(rate: Fraction) -> str:
    """Normalized ``"numerator/denominator"`` form, e.g. ``"25/1"``."""
    return f"{rate.numerator}/{rate.denominator}"


def positive_fraction(value: Any, what: str) -> Fraction:
    """Exact value of a finite number > 0, taken from its decimal form."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise TimingError(f"{what} is invalid: {value!r} (expected a positive number)")
    return Fraction(value) if isinstance(value, int) else Fraction(str(value))


def source_rate(fps: Any, fps_rational: Any = None) -> Fraction | None:
    """Source video rate, or None when unknown.

    The exact rational wins when usable. Older snapshots only have the
    rounded numeric fps, which is taken at face value: the original broadcast
    rate cannot be recovered from it reliably.
    """
    exact = parse_rate(fps_rational)
    if exact is not None:
        return exact
    if fps is None:
        if fps_rational is not None:
            raise TimingError(f"fps_rational is invalid: {fps_rational!r}")
        return None
    return positive_fraction(fps, "source fps")


@dataclass(frozen=True)
class SourceRange:
    """A validated source selection, in seconds of source time.

    ``end`` is None unless the clip has an explicit ``source_out_frame``.
    ``length`` is the selected duration, or None when it is unknown.
    """

    start: Fraction
    end: Fraction | None
    length: Fraction | None
    trimmed: bool


def _frame(value: Any, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise TimingError(f"invalid {field} {value!r} (expected an integer >= 0)")
    return value


def resolve_source_range(
    *,
    audio_only: bool,
    fps: Any,
    fps_rational: Any,
    duration_seconds: Any,
    source_in: Any,
    source_out: Any,
) -> SourceRange:
    """Validate a source trim against its media and return the selection.

    The exclusive source-frame bound is ``round(duration * rate)`` (ties to
    even). It is an estimate from the container duration, not a decoded frame
    count, so it can be off for VFR media or files with audio tails.
    """
    start = 0 if source_in is None else _frame(source_in, "source_in_frame")
    end = None if source_out is None else _frame(source_out, "source_out_frame")
    duration = (
        None
        if duration_seconds is None
        else positive_fraction(duration_seconds, "source duration")
    )
    trimmed = start != 0 or end is not None

    if audio_only:
        if trimmed:
            raise TimingError(
                "source_in_frame/source_out_frame count video frames, but this "
                "clip is audio-only; pre-trim the file instead and place it "
                "without a source trim"
            )
        return SourceRange(Fraction(0), None, duration, False)

    if end is not None and end <= start:
        raise TimingError(
            f"source_out_frame {end} must be greater than source_in_frame {start}"
        )
    rate = source_rate(fps, fps_rational)
    if rate is None or duration is None:
        if trimmed:
            missing = "fps" if rate is None else "duration"
            raise TimingError(
                f"a source trim needs a known source {missing}, which could not "
                f"be determined; pre-trim the clip with trim_video instead"
            )
        return SourceRange(Fraction(0), None, duration, False)

    bound = round(duration * rate)
    span = f"{bound} frames at {float(rate):g} fps"
    if bound == 0:
        raise TimingError(
            f"source duration {float(duration):g}s is too short to contain a "
            f"usable frame at {float(rate):g} fps"
        )
    if start >= bound:
        raise TimingError(
            f"source_in_frame {start} is beyond the clip's duration ({span}; "
            f"the last usable source_in_frame is {bound - 1})"
        )
    if end is not None and end > bound:
        raise TimingError(
            f"source_out_frame {end} is beyond the clip's duration ({span}; "
            f"source_out_frame is exclusive and may be at most {bound})"
        )
    stop = bound if end is None else end
    return SourceRange(
        start=start / rate,
        end=None if end is None else end / rate,
        length=(stop - start) / rate,
        trimmed=trimmed,
    )


def timeline_frames(length: Fraction, project_fps: Any) -> int:
    """Timeline frames covering *length* seconds, rounded up to the grid.

    Rounding up means a non-empty clip always occupies at least one frame.
    """
    return math.ceil(length * positive_fraction(project_fps, "project fps"))
